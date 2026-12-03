"""OpenAI-compatible proxy endpoints.

Requests go to the upstream unchanged apart from routing (model name, auth) and
our extension field; responses stream back as they arrive. A copy of every
chunk goes to TurnViz for the display.

    POST /a/{agent}/v1/chat/completions   one base URL per agent (recommended)
    POST /v1/chat/completions             identity from headers / body / API key
    GET  /v1/models                       default upstream's models + aliases
    *    /v1/{anything else}              raw passthrough (embeddings, ...), not visualized
    POST /proxy/reset                     forget all agents, clear the display
    POST /proxy/agents/{agent}/done       the agent finished: remove it from the display now
"""

import codecs
import hashlib
import json
import logging
from typing import Any, Optional

import anyio
import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..emit import Emitter
from .agents import AgentRegistry, Identity
from .config import ProxyConfig
from .content import ContentConverter, Redactor, text_of
from .turn import NullViz, TurnViz

log = logging.getLogger(__name__)

EXT_FIELD = "powerwall"  # body extension, e.g. openai SDK: extra_body={"powerwall": {...}}
KEY_PREFIX = "pw:"  # identity in the API key: pw:<agent>[:<role>[:<access key>]]
VALID_KINDS = {"regular", "communication", "spawn"}
HOP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-encoding", "content-length", "host"}


def _error(status: int, message: str, kind: str = "proxy_error") -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind, "code": status}}, status_code=status)


class SSEParser:
    """Splits a byte stream into SSE events: (raw event text, data payload or None for comments)."""

    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._buf = ""

    def feed(self, data: bytes) -> list[tuple[str, Optional[str]]]:
        self._buf += self._decoder.decode(data).replace("\r\n", "\n")
        out = []
        while (i := self._buf.find("\n\n")) >= 0:
            block, self._buf = self._buf[:i], self._buf[i + 2:]
            out.append(self._event(block))
        return out

    def flush(self) -> list[tuple[str, Optional[str]]]:
        rest, self._buf = self._buf + self._decoder.decode(b"", final=True), ""
        return [self._event(rest)] if rest.strip() else []

    @staticmethod
    def _event(block: str) -> tuple[str, Optional[str]]:
        data = [line[5:].removeprefix(" ") for line in block.split("\n") if line.startswith("data:")]
        return block + "\n\n", "\n".join(data) if data else None


def _parse_kinds(header: str) -> dict[str, str]:
    """"send_note=communication, make_helper=spawn" -> dict."""
    kinds = {}
    for item in header.split(","):
        name, _, kind = item.partition("=")
        if name.strip() and kind.strip() in VALID_KINDS:
            kinds[name.strip()] = kind.strip()
    return kinds


class Proxy:
    def __init__(self, config: ProxyConfig, emitter: Emitter):
        self.config = config
        self.em = emitter
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(connect=15, read=600, write=60, pool=15))
        upstream_keys = [u.key() for u in config.upstreams.values() if u.key()]
        self.redactor = Redactor(config.redact, config.redact_patterns, [*upstream_keys, *config.access_keys])
        self.content = ContentConverter(emitter.blobs, self.http, self.redactor, config.fetch_remote_images)
        self.registry = AgentRegistry(config, emitter)
        self.router = self._routes()

    async def run(self) -> None:
        """Background task for the server's lifetime: idle-agent removal; closes the HTTP client."""
        try:
            while True:
                await anyio.sleep(5)
                if self.config.agent_idle_remove_s > 0:
                    self.registry.reap(self.config.agent_idle_remove_s)
        finally:
            await self.http.aclose()

    def _routes(self) -> APIRouter:
        r = APIRouter()
        for prefix in ("", "/a/{agent}"):
            for base in ("/v1", ""):
                r.add_api_route(f"{prefix}{base}/chat/completions", self.chat, methods=["POST"])
                r.add_api_route(f"{prefix}{base}/models", self.models, methods=["GET"])
            r.add_api_route(f"{prefix}/v1/{{path:path}}", self.passthrough,
                            methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
        r.add_api_route("/proxy/reset", self.reset, methods=["POST"])
        r.add_api_route("/proxy/agents/{agent}/done", self.agent_done, methods=["POST"])
        return r

    # -- identity / auth ------------------------------------------------------

    def _identity(self, request: Request, path_agent: Optional[str], ext: dict, messages: list
                  ) -> tuple[Identity, Optional[str], Optional[str]]:
        """Returns (identity, client key to forward or None, access secret presented)."""
        h = request.headers
        auth = h.get("authorization", "")
        key = auth[7:].strip() if auth.lower().startswith("bearer ") else (h.get("x-api-key") or None)
        ident = Identity()
        secret, forward_key = key, key
        if key and key.startswith(KEY_PREFIX):
            parts = key[len(KEY_PREFIX):].split(":")
            ident.agent_id = parts[0]
            ident.role = parts[1] if len(parts) > 1 and parts[1] else None
            secret = parts[2] if len(parts) > 2 else None
            forward_key = None

        def pick(field: str) -> Optional[str]:
            value = ext.get(field) if isinstance(ext.get(field), str) else None
            return value or h.get(f"x-powerwall-{field}") or None

        ident.agent_id = path_agent or pick("agent") or ident.agent_id or ""
        ident.name = pick("name")
        ident.role = pick("role") or ident.role
        ident.parent = pick("parent")
        ident.session = pick("session")
        ident.tool_kinds = _parse_kinds(h.get("x-powerwall-tool-kinds", ""))
        if isinstance(ext.get("tool_kinds"), dict):
            ident.tool_kinds.update({k: v for k, v in ext["tool_kinds"].items() if v in VALID_KINDS})
        if isinstance(ext.get("meta"), dict):
            ident.meta = ext["meta"]
        if not ident.agent_id:
            # No identity given: same system prompt = same agent.
            system = "\n".join(text_of(m.get("content")) for m in messages
                               if isinstance(m, dict) and m.get("role") in ("system", "developer"))
            ident.agent_id = "agent-" + hashlib.sha1(system.encode()).hexdigest()[:6] if system else "agent"
        ident.agent_id = ident.agent_id[:128]
        rule = self.config.rule_for(ident.agent_id)
        if rule:
            ident.name = ident.name or rule.name
            ident.role = ident.role or rule.role
        if forward_key in self.config.access_keys:
            forward_key = None
        return ident, forward_key, secret

    def _denied(self, secret: Optional[str]) -> bool:
        return bool(self.config.access_keys) and secret not in self.config.access_keys

    def _upstream_headers(self, upstream, client_key: Optional[str], stream: bool = False) -> dict[str, str]:
        headers = {"Content-Type": "application/json", **upstream.headers}
        key = upstream.key() or client_key  # without a configured key, the client's own key is used
        if key:
            headers["Authorization"] = f"Bearer {key}"
        if stream:
            headers["Accept"] = "text/event-stream"
        return headers

    # -- chat completions --------------------------------------------------------

    async def chat(self, request: Request, agent: Optional[str] = None):
        try:
            body = await request.json()
        except ValueError:
            return _error(400, "request body is not valid JSON", "invalid_request_error")
        if not isinstance(body, dict):
            return _error(400, "request body must be a JSON object", "invalid_request_error")
        ext = body.pop(EXT_FIELD, None)
        ext = ext if isinstance(ext, dict) else {}
        messages = body.get("messages") if isinstance(body.get("messages"), list) else []
        ident, client_key, secret = self._identity(request, agent, ext, messages)
        if self._denied(secret):
            return _error(401, "invalid powerwallproxy access key", "authentication_error")

        route = self.config.route(body.get("model"), ident.agent_id)
        forward = {**body, "model": route.model} if route.model else dict(body)
        stream = bool(body.get("stream"))
        hide_usage = False
        if stream and route.upstream.inject_usage and not (body.get("stream_options") or {}).get("include_usage"):
            forward["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
            hide_usage = True

        viz = self._start_viz(ident, body.get("model"), body, messages)
        url = route.upstream.base_url.rstrip("/") + "/chat/completions"
        try:
            req = self.http.build_request("POST", url, json=forward,
                                          headers=self._upstream_headers(route.upstream, client_key, stream))
            resp = await self.http.send(req, stream=True)
        except httpx.HTTPError as e:
            viz.fail("upstream_unreachable", f"{route.name}: {type(e).__name__} {e}")
            return _error(502, f"upstream '{route.name}' unreachable: {type(e).__name__} {e}")

        content_type = resp.headers.get("content-type", "")
        if resp.status_code >= 400:
            data = await resp.aread()
            await resp.aclose()
            viz.http_error(resp.status_code, data, resp.headers.get("retry-after"))
            return Response(data, resp.status_code, media_type=content_type or "application/json",
                            headers=self._passthrough_headers(resp, ("retry-after",)))
        if "text/event-stream" not in content_type:  # non-streaming (or upstream ignored stream=true)
            data = await resp.aread()
            await resp.aclose()
            viz.full(data)
            return Response(data, resp.status_code, media_type=content_type or "application/json")
        return StreamingResponse(self._relay(resp, viz, hide_usage), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def _relay(self, resp: httpx.Response, viz, hide_usage: bool):
        parser = SSEParser()
        complete = False
        try:
            async for data in resp.aiter_bytes():
                for raw, payload in parser.feed(data):
                    chunk = self._json(payload)
                    viz.chunk(chunk)
                    if hide_usage and chunk is not None and not chunk.get("choices") and "usage" in chunk:
                        continue  # usage chunk we asked for on the client's behalf
                    yield raw
            for raw, payload in parser.flush():
                viz.chunk(self._json(payload))
                yield raw
            complete = True
        except httpx.HTTPError as e:  # upstream dropped the stream (e.g. a gateway timeout while queued)
            message = f"upstream connection lost: {type(e).__name__}: {e}"
            log.warning(message)
            viz.fail("upstream_disconnected", message)
            complete = True
            # Same shape as OpenRouter's mid-stream errors, so clients see an error, not a truncated stream.
            yield ("data: " + json.dumps({"error": {"code": 502, "message": message}, "choices": [
                {"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]}) + "\n\n").encode()
        finally:
            viz.end(cancelled=not complete)  # before awaiting: we may be cancelled (client disconnect)
            with anyio.CancelScope(shield=True):
                await resp.aclose()

    @staticmethod
    def _json(payload: Optional[str]) -> Optional[dict]:
        if not payload or payload.strip() == "[DONE]":
            return None
        try:
            data = json.loads(payload)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _start_viz(self, ident: Identity, model: Optional[str], body: dict, messages: list):
        try:
            tools = body.get("tools") if isinstance(body.get("tools"), list) else None
            agent = self.registry.observe(ident, model, tools)
            first = not agent.sessions.sessions
            match = agent.sessions.match(messages, ident.session)
            new = [m for m in messages[match.start:] if isinstance(m, dict)]
            if match.reset_reason is None and match.session.turns > 0 and new and new[0].get("role") == "assistant":
                new = new[1:]  # our previous response, already shown while it streamed
            match.session.turns += 1
            if match.reset_reason == "new conversation":
                opening = "\n".join(text_of(m.get("content")) for m in messages[:6]
                                    if isinstance(m, dict) and m.get("role") in ("system", "developer", "user"))
                self.registry.on_new_session(agent, opening[:50_000], first)
            else:
                self.registry.publish(agent)
            return TurnViz(self.em, self.registry, self.content, agent, match.session.session_id,
                           match.reset_reason, model, messages, new)
        except Exception:
            log.exception("visualization setup failed; forwarding anyway")
            return NullViz()

    # -- other endpoints --------------------------------------------------------

    async def models(self, request: Request, agent: Optional[str] = None):
        ident, client_key, secret = self._identity(request, agent, {}, [])
        if self._denied(secret):
            return _error(401, "invalid powerwallproxy access key", "authentication_error")
        upstream = self.config.upstreams[self.config.default_upstream]
        try:
            resp = await self.http.get(upstream.base_url.rstrip("/") + "/models",
                                       headers=self._upstream_headers(upstream, client_key))
            data = resp.json() if resp.status_code < 400 else {"object": "list", "data": []}
        except (httpx.HTTPError, ValueError):
            data = {"object": "list", "data": []}
        if not isinstance(data.get("data"), list):
            data = {"object": "list", "data": []}
        data["data"] = [{"id": alias, "object": "model", "owned_by": "powerwallproxy"}
                        for alias in self.config.model_aliases] + data["data"]
        return JSONResponse(data)

    async def passthrough(self, request: Request, path: str, agent: Optional[str] = None):
        ident, client_key, secret = self._identity(request, agent, {}, [])
        if self._denied(secret):
            return _error(401, "invalid powerwallproxy access key", "authentication_error")
        upstream = self.config.upstreams[self.config.default_upstream]
        headers = self._upstream_headers(upstream, client_key)
        headers["Content-Type"] = request.headers.get("content-type", "application/json")
        try:
            req = self.http.build_request(request.method, f"{upstream.base_url.rstrip('/')}/{path}",
                                          params=request.query_params, content=await request.body(), headers=headers)
            resp = await self.http.send(req, stream=True)
        except httpx.HTTPError as e:
            return _error(502, f"upstream unreachable: {type(e).__name__} {e}")

        async def body():
            try:
                async for chunk in resp.aiter_bytes():  # decoded: we drop content-encoding
                    yield chunk
            finally:
                with anyio.CancelScope(shield=True):
                    await resp.aclose()

        return StreamingResponse(body(), resp.status_code, headers=self._passthrough_headers(resp),
                                 media_type=resp.headers.get("content-type"))

    @staticmethod
    def _passthrough_headers(resp: httpx.Response, only: Optional[tuple] = None) -> dict[str, str]:
        return {k: v for k, v in resp.headers.items()
                if k.lower() not in HOP_HEADERS and k.lower() != "content-type" and (only is None or k.lower() in only)}

    async def reset(self, request: Request):
        if self._denied(self._identity(request, None, {}, [])[2]):
            return _error(401, "invalid powerwallproxy access key", "authentication_error")
        self.registry.clear()
        self.em.world_reset("proxy reset")
        return {"ok": True}

    async def agent_done(self, request: Request, agent: str):
        if self._denied(self._identity(request, None, {}, [])[2]):
            return _error(401, "invalid powerwallproxy access key", "authentication_error")
        return {"ok": self.registry.remove(agent[:128], "done")}
