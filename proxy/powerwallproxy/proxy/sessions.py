"""Conversation diffing.

Chat Completions is stateless: every request resends the whole history. To show
only what's new, each agent keeps the message hashes of its recent requests
("sessions"). A request that extends a known one is a continuation; anything
else starts a new session, which tells the frontend to clear the agent's view.
"""

import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Optional

_IGNORED_PART_KEYS = {"cache_control"}  # clients add/move these freely; not part of the conversation


def _content(c: Any) -> Any:
    if c is None:
        return []
    if isinstance(c, str):
        return [{"type": "text", "text": c}] if c else []
    if isinstance(c, list):
        return [{k: v for k, v in p.items() if k not in _IGNORED_PART_KEYS} if isinstance(p, dict) else p for p in c]
    return c


def message_hash(m: dict) -> str:
    role = m.get("role")
    norm = {
        "role": "system" if role == "developer" else role,
        "content": _content(m.get("content")),
        "name": m.get("name"),
        "tool_call_id": m.get("tool_call_id"),
        "tool_calls": [
            (tc.get("id"), (tc.get("function") or {}).get("name"), (tc.get("function") or {}).get("arguments"))
            for tc in m.get("tool_calls") or [] if isinstance(tc, dict)
        ],
    }
    return hashlib.sha1(json.dumps(norm, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def _prefix_len(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


@dataclass
class Session:
    session_id: str
    hashes: list[str]
    last_used: float
    turns: int = 0


@dataclass
class Match:
    session: Session
    start: int  # index of the first message not seen before
    reset_reason: Optional[str]  # set when the frontend should clear the agent's view


class SessionTracker:
    def __init__(self, max_sessions: int = 8):
        self.max_sessions = max_sessions
        self.sessions: list[Session] = []

    def match(self, messages: list[dict], explicit: Optional[str] = None) -> Match:
        hashes = [message_hash(m) for m in messages if isinstance(m, dict)]
        if explicit:
            session = next((s for s in self.sessions if s.session_id == explicit), None)
            if session and _prefix_len(session.hashes, hashes) == len(session.hashes):
                result = Match(session, len(session.hashes), None)
            else:
                reason = "context rewritten" if session else "new conversation"
                if session is None:
                    session = self._add(explicit)
                result = Match(session, 0, reason)
        else:
            continuations = [s for s in self.sessions
                             if len(s.hashes) <= len(hashes) and _prefix_len(s.hashes, hashes) == len(s.hashes)]
            if continuations:
                session = max(continuations, key=lambda s: len(s.hashes))
                result = Match(session, len(session.hashes), None)
            else:
                # Same opening but different history further on: compaction/truncation of that conversation.
                overlap = max(self.sessions, key=lambda s: _prefix_len(s.hashes, hashes), default=None)
                rewritten = overlap is not None and _prefix_len(overlap.hashes, hashes) >= 2
                if rewritten:
                    self.sessions.remove(overlap)
                session = self._add(f"s_{uuid.uuid4().hex[:12]}")
                result = Match(session, 0, "context rewritten" if rewritten else "new conversation")
        session.hashes = hashes
        session.last_used = time.time()
        return result

    def _add(self, session_id: str) -> Session:
        session = Session(session_id=session_id, hashes=[], last_used=time.time())
        self.sessions.append(session)
        if len(self.sessions) > self.max_sessions:
            self.sessions.remove(min(self.sessions, key=lambda s: s.last_used))
        return session
