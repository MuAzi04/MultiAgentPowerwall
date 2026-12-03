"""Agent registry for the proxy: who is talking, which tools they have, and how
agents relate (spawn / message / handoff links).

Links are inferred from tool calls, because the protocol has no notion of agents:
- a spawn-kind call is remembered; the next new conversation whose opening text
  contains the call's arguments (or whose name matches) is linked as its child;
- a communication-kind call is linked to the agent named in its arguments
  (`to`, `recipient`, ...) or tool name (`transfer_to_<agent>`), now or as soon
  as that agent shows up.
"""

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from ..emit import Emitter
from ..events import ToolCallInfo, ToolDef
from .config import ProxyConfig
from .sessions import SessionTracker

TARGET_KEYS = ("to", "recipient", "target", "agent", "agent_id", "agent_name", "name", "role", "subagent_type",
               "worker", "assignee")
TEXT_KEYS = ("message", "content", "text", "summary", "task", "prompt", "instructions", "description", "query", "goal")
_HANDOFF = re.compile(r"^(?:transfer|handoff|hand_off|delegate)_to_(.+)$", re.I)
PENDING_TTL_S = 300
MIN_MATCH_TEXT = 12  # shorter argument strings are too generic to identify a conversation


def _norm(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


@dataclass
class Identity:
    agent_id: str = ""
    name: Optional[str] = None
    role: Optional[str] = None
    parent: Optional[str] = None
    session: Optional[str] = None
    tool_kinds: dict[str, str] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class Agent:
    agent_id: str
    name: str
    role: Optional[str] = None  # explicit; see effective_role
    parent_id: Optional[str] = None
    model: Optional[str] = None
    tools: list[ToolDef] = field(default_factory=list)
    tool_kinds: dict[str, str] = field(default_factory=dict)  # explicit kinds by tool name
    meta: dict[str, Any] = field(default_factory=dict)
    spawned: bool = False
    sessions: SessionTracker = field(default_factory=SessionTracker)
    last_seen: float = 0.0
    active_turns: int = 0
    last_finish: Optional[str] = None  # finish_reason of the last turn
    published: Any = None

    @property
    def effective_role(self) -> str:
        if self.role:
            return self.role
        return "orchestrator" if self.spawned or any(t.kind == "spawn" for t in self.tools) else "worker"


@dataclass
class _Pending:
    source: str
    call_id: Optional[str]
    kind: str  # spawn | message | handoff
    hints: list[str]  # names/ids the call refers to
    texts: list[str]  # argument strings to look for in the child's context (spawn)
    text: Optional[str]  # preview for the link
    ts: float
    claimed: bool = False


def _string_values(obj: Any, depth: int = 0) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if depth > 2:
        return []
    if isinstance(obj, dict):
        return [s for v in obj.values() for s in _string_values(v, depth + 1)]
    if isinstance(obj, list):
        return [s for v in obj for s in _string_values(v, depth + 1)]
    return []


class AgentRegistry:
    def __init__(self, config: ProxyConfig, emitter: Emitter):
        self.config = config
        self.em = emitter
        self.agents: dict[str, Agent] = {}
        self._pending: list[_Pending] = []

    def clear(self) -> None:
        self.agents.clear()
        self._pending.clear()

    def tool_kind(self, agent: Agent, name: str) -> str:
        return agent.tool_kinds.get(name) or self.config.tool_kinds.classify(name)

    # -- requests ----------------------------------------------------------

    def observe(self, ident: Identity, model: Optional[str], tools: Optional[list]) -> Agent:
        """Create or update the agent from a request. Doesn't publish; see publish()/on_new_session()."""
        agent = self.agents.get(ident.agent_id)
        if agent is None:
            agent = Agent(agent_id=ident.agent_id, name=ident.name or ident.agent_id)
            self.agents[agent.agent_id] = agent
        if ident.name:
            agent.name = ident.name
        if ident.role:
            agent.role = ident.role
        if ident.parent and ident.parent != agent.agent_id:
            agent.parent_id = ident.parent
        agent.tool_kinds.update(ident.tool_kinds)
        agent.meta.update(ident.meta)
        agent.model = model
        if tools is not None:
            agent.tools = self._tool_defs(agent, tools)
        agent.last_seen = time.time()
        return agent

    def _tool_defs(self, agent: Agent, tools: list) -> list[ToolDef]:
        out = []
        for t in tools:
            fn = t.get("function") if isinstance(t, dict) else None
            if not isinstance(fn, dict) or not fn.get("name"):
                continue
            params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
            out.append(ToolDef(name=fn["name"], description=fn.get("description") or "",
                               kind=self.tool_kind(agent, fn["name"]), parameters=params))
        return out

    def publish(self, agent: Agent) -> None:
        sig = (agent.name, agent.effective_role, agent.model, agent.parent_id,
               tuple((t.name, t.kind) for t in agent.tools), json.dumps(agent.meta, sort_keys=True, default=str))
        if sig != agent.published:
            agent.published = sig
            self.em.agent_upsert(agent.agent_id, agent.name, agent.effective_role, agent.model,
                                 parent_id=agent.parent_id, tools=agent.tools, meta=agent.meta)

    def on_new_session(self, agent: Agent, context_text: str, first: bool) -> None:
        """A conversation started: find the spawn call that created it, deliver pending messages.
        `first`: the agent's first conversation (a declared parent is linked even without a spawn call)."""
        self._expire()
        ctx = context_text.lower()
        best, best_score = None, 0
        for p in self._pending:
            if p.claimed or p.kind != "spawn" or p.source == agent.agent_id:
                continue
            if agent.parent_id and p.source != agent.parent_id:
                continue
            score = (2 if self._hints_match(p.hints, agent) else 0) + (3 if any(t.lower() in ctx for t in p.texts) else 0)
            if agent.parent_id:
                score += 1  # any open spawn of the declared parent will do
            if score > best_score:  # strict: ties go to the oldest call
                best, best_score = p, score
        if best:
            best.claimed = True
            agent.parent_id = agent.parent_id or best.source
        self.publish(agent)
        parent = self.agents.get(agent.parent_id) if agent.parent_id else None
        if parent and (best or first):
            self.em.link(parent.agent_id, agent.agent_id, "spawn", best.call_id if best else None,
                         best.text if best else None)
            self._mark_spawner(parent)
        for p in self._pending:
            if not p.claimed and p.kind != "spawn" and p.source != agent.agent_id and self._hints_match(p.hints, agent):
                p.claimed = True
                self.em.link(p.source, agent.agent_id, p.kind, p.call_id, p.text)

    def on_tool_call(self, agent: Agent, call: ToolCallInfo, args: Any) -> None:
        if call.kind == "regular":
            return
        hints = [args[k] for k in TARGET_KEYS if isinstance(args, dict) and isinstance(args.get(k), str)]
        handoff = _HANDOFF.match(call.name)
        if handoff:
            hints.insert(0, handoff.group(1))
        text = next((args[k] for k in TEXT_KEYS if isinstance(args, dict) and isinstance(args.get(k), str)), None)
        if text is None and isinstance(args, str):
            text = args
        if call.kind == "spawn":
            texts = [s for s in _string_values(args) if len(s) >= MIN_MATCH_TEXT]
            self._pending.append(_Pending(agent.agent_id, call.call_id, "spawn", hints, texts, text, time.time()))
            self._mark_spawner(agent)
            return
        kind = "handoff" if handoff or call.name.lower().startswith(("handoff", "hand_off")) else "message"
        target = self._find(hints, exclude=agent.agent_id)
        if target:
            self.em.link(agent.agent_id, target.agent_id, kind, call.call_id, text)
        else:
            self._pending.append(_Pending(agent.agent_id, call.call_id, kind, hints, [], text, time.time()))

    # -- housekeeping ------------------------------------------------------

    def reap(self, idle_s: float) -> None:
        """Remove agents without activity for idle_s. An agent whose last turn asked for tool calls is
        running tools (possibly sub-agents that take long), so it gets 10x; parents stay while children do."""
        now = time.time()
        parents = {a.parent_id for a in self.agents.values() if a.parent_id}
        for agent in list(self.agents.values()):
            limit = idle_s * (10 if agent.last_finish == "tool_calls" else 1)
            if agent.active_turns == 0 and agent.agent_id not in parents and now - agent.last_seen > limit:
                self.remove(agent.agent_id, "idle")

    def remove(self, agent_id: str, reason: str = "") -> bool:
        if self.agents.pop(agent_id, None):
            self.em.status(agent_id, "done")
            self._pending = [p for p in self._pending if p.source != agent_id]
            self.em.agent_remove(agent_id, reason)
            return True
        return False

    def _mark_spawner(self, agent: Agent) -> None:
        if not agent.spawned:
            agent.spawned = True
            self.publish(agent)

    def _expire(self) -> None:
        cutoff = time.time() - PENDING_TTL_S
        self._pending = [p for p in self._pending if not p.claimed and p.ts > cutoff]

    @staticmethod
    def _names(agent: Agent) -> list[str]:
        return [n for n in (_norm(agent.agent_id), _norm(agent.name), _norm(agent.role or "")) if n]

    def _hints_match(self, hints: list[str], agent: Agent) -> bool:
        names = self._names(agent)
        for hint in map(_norm, hints):
            if hint and any(n == hint or n.startswith(hint) for n in names):
                return True
        return False

    def _find(self, hints: list[str], exclude: str) -> Optional[Agent]:
        candidates = [a for a in self.agents.values() if a.agent_id != exclude]
        for hint in map(_norm, hints):
            if not hint:
                continue
            exact = [a for a in candidates if hint in self._names(a)]
            prefix = [a for a in candidates if any(n.startswith(hint) for n in self._names(a))]
            if exact or prefix:
                return (exact or prefix)[0]
        return None
