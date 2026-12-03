"""Visualization of one proxied request.

The request handler feeds a copy of each upstream chunk into a queue; this
runs in its own task and turns them into turn/block events. So the client
stream is never delayed by it, and its errors never reach the client.
"""

import asyncio
import time
import json
import logging
import uuid
from typing import Any, Optional

from ..emit import Emitter
from ..events import BlockKind, ImagePart, TextPart, ToolCallInfo, Usage
from .agents import Agent, AgentRegistry
from .content import ContentConverter, StreamRedactor, text_of

log = logging.getLogger(__name__)

FINISH = {
    "stop": "stop", "end_turn": "stop", "eos": "stop",
    "tool_calls": "tool_calls", "function_call": "tool_calls", "tool_use": "tool_calls",
    "length": "length", "max_tokens": "length",
    "content_filter": "content_filter", "error": "error",
}
HTTP_ERROR_CODES = {400: "bad_request", 401: "auth_error", 402: "insufficient_credits", 403: "auth_error",
                    404: "not_found", 408: "timeout", 413: "too_large", 429: "rate_limited"}


def parse_usage(u: Any) -> Optional[Usage]:
    if not isinstance(u, dict):
        return None
    details = u.get("completion_tokens_details") or {}
    cost = u.get("cost")  # OpenRouter (credits = USD)
    return Usage(
        prompt_tokens=u.get("prompt_tokens"),
        completion_tokens=u.get("completion_tokens"),
        reasoning_tokens=details.get("reasoning_tokens") or None,
        cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
    )


def reasoning_of(d: dict) -> str:
    """`reasoning` (OpenRouter, vLLM), `reasoning_content` (llama.cpp, DeepSeek, older vLLM),
    else readable entries of OpenRouter's `reasoning_details`. Only one source, to avoid doubling."""
    r = d.get("reasoning") or d.get("reasoning_content")
    if isinstance(r, str) and r:
        return r
    out = []
    for item in d.get("reasoning_details") or []:
        if isinstance(item, dict) and item.get("type") in ("reasoning.text", "reasoning.summary"):
            out.append(item.get("text") or item.get("summary") or "")
    return "".join(out)


class TurnViz:
    def __init__(self, em: Emitter, registry: AgentRegistry, content: ContentConverter, agent: Agent,
                 session_id: str, reset_reason: Optional[str], model: Optional[str],
                 messages: list[dict], new_messages: list[dict]):
        self.em = em
        self.registry = registry
        self.content = content
        self.agent = agent
        self.session_id = session_id
        self.reset_reason = reset_reason
        self.model = model
        self.messages = messages
        self.new_messages = new_messages
        self.queue: asyncio.Queue = asyncio.Queue()
        self.turn_id: Optional[str] = None
        self.finish: Optional[str] = None
        self.usage: Optional[Usage] = None
        self._block: Optional[str] = None
        self._kind: Optional[BlockKind] = None
        self._red: Optional[StreamRedactor] = None
        self._tool: Optional[ToolCallInfo] = None
        self._tool_index: Optional[int] = None
        self._closed_tools: set[int] = set()
        agent.active_turns += 1
        self.task = asyncio.create_task(self._run())

    # -- producer side (request handler); never raises ----------------------

    def chunk(self, data: Optional[dict]) -> None:
        if data is not None:
            self.queue.put_nowait(("chunk", data))

    def full(self, body: bytes) -> None:
        self.queue.put_nowait(("full", body))
        self.end()

    def http_error(self, status: int, body: bytes, retry_after: Optional[str]) -> None:
        self.queue.put_nowait(("http_error", (status, body, retry_after)))
        self.end()

    def fail(self, code: str, message: str) -> None:
        self.queue.put_nowait(("fail", (code, message)))
        self.end()

    def end(self, cancelled: bool = False) -> None:
        self.queue.put_nowait(("end", cancelled))

    # -- consumer ------------------------------------------------------------

    async def _run(self) -> None:
        try:
            if self.reset_reason:
                self.em.session_reset(self.agent.agent_id, self.reset_reason, session_id=self.session_id)
            self.turn_id = self.em.turn_start(self.agent.agent_id, self.session_id, self.model, len(self.messages))
            await self._emit_context()
            while True:
                kind, payload = await self.queue.get()
                if kind == "end":
                    if payload and self.finish is None:
                        self.finish = "cancelled"
                    break
                if kind == "chunk":
                    await self._on_chunk(payload)
                elif kind == "full":
                    await self._on_full(payload)
                elif kind == "http_error":
                    self._on_http_error(*payload)
                elif kind == "fail":
                    self.em.error(self.agent.agent_id, payload[0], payload[1], self.turn_id)
                    self.finish = "error"
        except Exception as e:
            log.warning("visualization of a turn of %s stopped: %r", self.agent.agent_id, e)
        finally:
            self.agent.active_turns -= 1
            self.agent.last_seen = time.time()
            self.agent.last_finish = self.finish
            try:
                if self.turn_id:
                    self._close()
                    self.em.turn_end(self.turn_id, self.finish or "stop", self.usage)
            except Exception as e:  # e.g. world reset while streaming
                log.debug("could not end turn: %r", e)

    async def _emit_context(self) -> None:
        tool_names = {tc.get("id"): (tc.get("function") or {}).get("name")
                      for m in self.messages if isinstance(m, dict)
                      for tc in m.get("tool_calls") or [] if isinstance(tc, dict)}
        agent_id = self.agent.agent_id
        for m in self.new_messages:
            role = m.get("role")
            parts = await self.content.parts(m.get("content"))
            if role in ("tool", "function"):
                call_id = m.get("tool_call_id") or ""
                name = tool_names.get(call_id) or m.get("name") or "tool"
                self.em.tool_result(agent_id, self.turn_id, call_id, name, parts)
                continue
            for tc in m.get("tool_calls") or []:  # assistant history shown after a reset
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                parts.append(self.content.text(f"[tool call] {fn.get('name')}({fn.get('arguments') or ''})"))
            if parts:
                role = {"developer": "system"}.get(role, role)
                self.em.context_message(agent_id, self.turn_id, role if role in ("system", "user", "assistant") else "user",
                                        parts, m.get("name"))

    async def _on_chunk(self, data: dict) -> None:
        err = data.get("error")
        if isinstance(err, dict):  # OpenRouter mid-stream error
            self.em.error(self.agent.agent_id, str(err.get("code", "upstream_error")), str(err.get("message", "")),
                          self.turn_id)
            self.finish = "error"
        usage = parse_usage(data.get("usage"))
        if usage:
            self.usage = usage
        for ch in data.get("choices") or []:
            if not isinstance(ch, dict) or ch.get("index", 0) != 0:
                continue  # n > 1: only the first choice is shown
            await self._on_message(ch.get("delta") or {})
            self._set_finish(ch.get("finish_reason"))

    async def _on_full(self, body: bytes) -> None:
        data = json.loads(body)
        err = data.get("error")
        if isinstance(err, dict):
            self.em.error(self.agent.agent_id, str(err.get("code", "upstream_error")), str(err.get("message", "")),
                          self.turn_id)
            self.finish = "error"
        self.usage = parse_usage(data.get("usage")) or self.usage
        for ch in data.get("choices") or []:
            if isinstance(ch, dict) and ch.get("index", 0) == 0:
                msg = dict(ch.get("message") or {})
                msg["tool_calls"] = [{**tc, "index": i} for i, tc in enumerate(msg.get("tool_calls") or [])]
                await self._on_message(msg)
                self._set_finish(ch.get("finish_reason"))

    def _on_http_error(self, status: int, body: bytes, retry_after: Optional[str]) -> None:
        message = body.decode("utf-8", "replace")[:500]
        try:
            err = json.loads(body).get("error")
            message = err.get("message", message) if isinstance(err, dict) else str(err or message)
        except (ValueError, AttributeError):
            pass
        code = HTTP_ERROR_CODES.get(status, "upstream_error" if status >= 500 else f"http_{status}")
        retry_ms = None
        if retry_after:
            try:
                retry_ms = int(float(retry_after) * 1000)
            except ValueError:
                pass
        self.em.error(self.agent.agent_id, code, f"{status}: {message}", self.turn_id, retry_ms)
        self.finish = "error"

    def _set_finish(self, reason: Optional[str]) -> None:
        if reason and self.finish != "error":
            self.finish = FINISH.get(reason, "stop")

    async def _on_message(self, d: dict) -> None:
        """One delta (streaming) or a whole message (non-streaming)."""
        reasoning = reasoning_of(d)
        if reasoning:
            self._text("reasoning", reasoning)
        content = text_of(d.get("content"))
        if content:
            self._text("text", content)
        if isinstance(d.get("refusal"), str) and d["refusal"]:
            self._text("text", d["refusal"])
        for tc in d.get("tool_calls") or []:
            if isinstance(tc, dict):
                self._tool_delta(tc)
        for img in d.get("images") or []:  # image-output models (OpenRouter)
            url = img.get("image_url") if isinstance(img, dict) else None
            part = await self.content.image(url.get("url") if isinstance(url, dict) else url)
            self._close()
            block = self.em.block_start(self.turn_id, "image")
            self.em.block_end(block, parts=[part] if isinstance(part, (ImagePart, TextPart)) else [])

    # -- blocks --------------------------------------------------------------

    def _open(self, kind: BlockKind, tool: Optional[ToolCallInfo] = None) -> None:
        self._block = self.em.block_start(self.turn_id, kind, tool)
        self._kind = kind
        self._red = self.content.redact.stream()

    def _emit(self, text: str) -> None:
        out = self._red.feed(text)
        if out:
            self.em.block_delta(self._block, out)

    def _close(self) -> None:
        if not self._block:
            return
        rest = self._red.flush()
        if rest:
            self.em.block_delta(self._block, rest)
        content = self.em.block_end(self._block)
        if self._kind == "tool_call" and self._tool:
            self._closed_tools.add(self._tool_index)
            try:
                args = json.loads(content) if content.strip() else {}
            except ValueError:
                args = None
            self.registry.on_tool_call(self.agent, self._tool, args)
        self._block = self._kind = self._red = self._tool = self._tool_index = None

    def _text(self, kind: BlockKind, text: str) -> None:
        if self._kind != kind:
            self._close()
            self._open(kind)
        self._emit(text)

    def _tool_delta(self, tc: dict) -> None:
        index = tc.get("index", 0)
        call_id = tc.get("id")
        fn = tc.get("function") or {}
        same = (self._kind == "tool_call" and self._tool_index == index
                and (not call_id or call_id == self._tool.call_id))
        if not same:
            if not call_id and index in self._closed_tools:
                log.debug("late fragment for finished tool call %s dropped from display", index)
                return
            self._close()
            name = fn.get("name") or "tool"
            info = ToolCallInfo(call_id=call_id or f"call_{uuid.uuid4().hex[:12]}", name=name,
                                kind=self.registry.tool_kind(self.agent, name))
            self._open("tool_call", info)
            self._tool, self._tool_index = info, index
        args = fn.get("arguments")
        if isinstance(args, (dict, list)):
            args = json.dumps(args, ensure_ascii=False)
        if args:
            self._emit(args)


class NullViz:
    """Used when visualization setup failed: the proxy keeps working."""

    def chunk(self, data):
        pass

    def full(self, body):
        pass

    def http_error(self, status, body, retry_after):
        pass

    def fail(self, code, message):
        pass

    def end(self, cancelled=False):
        pass
