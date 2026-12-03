"""End-to-end test of the proxy against the mock upstream (no API key or LLM needed).

    python tests/test_proxy.py

Starts tests/mock_upstream.py and the proxy as subprocesses, plays a small
multi-agent conversation through it, and checks both what the agent software
receives and what the display receives.
"""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from mock_upstream import FAKE_KEY, tiny_png  # noqa: E402
from powerwallproxy.events import EventAdapter  # noqa: E402

UP_PORT, PROXY_PORT = 8901, 8902
PROXY = f"http://127.0.0.1:{PROXY_PORT}"
UPSTREAM_KEY = "upstream-secret-key-123"
CONFIG = f"""
upstreams:
  fake:
    base_url: http://127.0.0.1:{UP_PORT}/v1
    api_key: {UPSTREAM_KEY}
default_upstream: fake
model_aliases:
  boss: mock/orchestrator
agents:
  - match: "analyst*"
    name: Analyst (config)
"""
SPAWN_TOOL = {"type": "function", "function": {"name": "spawn_worker", "description": "Start a worker",
              "parameters": {"type": "object", "properties": {"role": {"type": "string"}, "task": {"type": "string"}}}}}
MSG_TOOL = {"type": "function", "function": {"name": "send_message", "parameters": {"type": "object"}}}
SEARCH_TOOL = {"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}

failures: list[str] = []


def check(cond, what: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        failures.append(what)


async def chat(client, path, body, headers=None, read_chunks=None):
    """Streams a request like an OpenAI client; returns (status, chunks, assistant message)."""
    chunks, content, calls = [], "", {}
    async with client.stream("POST", PROXY + path, json=body, headers=headers or {}) as r:
        if r.status_code != 200 or not body.get("stream"):
            data = await r.aread()
            return r.status_code, data, r.headers
        async for line in r.aiter_lines():
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            c = json.loads(line[6:])
            chunks.append(c)
            for ch in c.get("choices") or []:
                d = ch.get("delta") or {}
                content += d.get("content") or ""
                for tc in d.get("tool_calls") or []:
                    slot = calls.setdefault(tc["index"], {"id": None, "type": "function",
                                                          "function": {"name": "", "arguments": ""}})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["function"]["name"] += fn.get("name") or ""
                    slot["function"]["arguments"] += fn.get("arguments") or ""
            if read_chunks and len(chunks) >= read_chunks:
                break  # simulate a client that disconnects
    msg = {"role": "assistant", "content": content or None}
    if calls:
        msg["tool_calls"] = [calls[i] for i in sorted(calls)]
    return 200, chunks, msg


async def scenario(events: list) -> None:
    async with httpx.AsyncClient(timeout=30) as client:
        print("orchestrator turn 1 (alias model, body extension, image + secret in context)")
        orch_msgs = [
            {"role": "system", "content": "You are the orchestrator."},
            {"role": "user", "content": [
                {"type": "text", "text": f"Benchmark our sorting code. My key is {FAKE_KEY}."},
                {"type": "image_url", "image_url": {"url": tiny_png()}},
            ]},
        ]
        status, chunks, orch_reply = await chat(client, "/a/orch/v1/chat/completions", {
            "model": "boss", "stream": True, "messages": orch_msgs, "tools": [SPAWN_TOOL, MSG_TOOL],
            "powerwall": {"name": "Orchestrator", "role": "orchestrator"}})
        check(status == 200 and len(orch_reply.get("tool_calls", [])) == 2, "client got both spawn tool calls")
        check(json.loads(orch_reply["tool_calls"][0]["function"]["arguments"])["role"] == "coder",
              "client tool-call arguments intact")

        print("worker coder-1 (header identity, upstream prefix, parent inferred from task text)")
        coder_msgs = [{"role": "system", "content": "You are a coder."},
                      {"role": "user", "content": "Write the sorting benchmark for the report"}]
        status, chunks, coder_reply = await chat(client, "/v1/chat/completions", {
            "model": "fake/mock/worker", "stream": True, "messages": coder_msgs, "tools": [SEARCH_TOOL, MSG_TOOL]},
            headers={"X-Powerwall-Agent": "coder-1"})
        check(FAKE_KEY in (coder_reply["content"] or ""), "client stream is not redacted (only the display is)")
        check(all(c.get("choices") for c in chunks), "injected usage chunk hidden from client that didn't ask")
        coder_msgs += [coder_reply, {"role": "tool", "tool_call_id": "call_msg_0", "content": "delivered"}]
        await chat(client, "/v1/chat/completions", {"model": "fake/mock/worker", "stream": True,
                                                   "messages": coder_msgs}, headers={"X-Powerwall-Agent": "coder-1"})

        print("worker analyst-1 (pw: API key identity, explicit parent, config name)")
        status, chunks, _ = await chat(client, "/v1/chat/completions", {
            "model": "mock/worker", "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "Collect the latency numbers from the logs"}],
            "powerwall": {"parent": "orch"}}, headers={"Authorization": "Bearer pw:analyst-1"})
        check(any(not c.get("choices") and c.get("usage") for c in chunks), "usage chunk kept when client asked")

        print("orchestrator turn 2 (tool results), then an identical retry")
        orch_msgs += [orch_reply,
                      {"role": "tool", "tool_call_id": "call_spawn_0", "content": "Coder: benchmark done"},
                      {"role": "tool", "tool_call_id": "call_spawn_1", "content": [{"type": "text", "text": "p99=12ms"}]}]
        turn2 = {"model": "boss", "stream": True, "messages": orch_msgs, "tools": [SPAWN_TOOL, MSG_TOOL]}
        await chat(client, "/a/orch/v1/chat/completions", turn2)
        await chat(client, "/a/orch/v1/chat/completions", turn2)

        print("errors, images, non-streaming, cancellation, misc endpoints")
        status, body, headers = await chat(client, "/a/orch/v1/chat/completions",
                                           {"model": "mock/429", "stream": True, "messages": orch_msgs[:2]})
        check(status == 429 and headers.get("retry-after") == "2", "429 and Retry-After passed to client")
        await chat(client, "/a/flaky/v1/chat/completions",
                   {"model": "mock/midstream", "stream": True, "messages": [{"role": "user", "content": "go"}]})
        status, chunks, msg = await chat(client, "/a/dropper/v1/chat/completions", {
            "model": "mock/drop", "stream": True, "messages": [{"role": "user", "content": "go"}]})
        check(status == 200 and msg["content"] == "Hel" and chunks[-1].get("error", {}).get("code") == 502,
              "upstream cut mid-stream -> client gets an error chunk, not a broken stream")
        await chat(client, "/a/painter/v1/chat/completions",
                   {"model": "mock/image", "stream": True, "messages": [{"role": "user", "content": "draw"}]})
        status, body, _ = await chat(client, "/a/plain/v1/chat/completions",
                                     {"model": "mock/x", "messages": [{"role": "user", "content": "hi"}]})
        check(status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "Non-streamed answer.",
              "non-streaming response passed through")
        await chat(client, "/a/slow/v1/chat/completions",
                   {"model": "mock/slow", "stream": True, "messages": [{"role": "user", "content": "go"}]},
                   read_chunks=5)
        await chat(client, "/v1/chat/completions", {"model": "mock/image", "stream": True, "messages": [
            {"role": "system", "content": "You are anonymous."}, {"role": "user", "content": "hi"}]})
        models = (await client.get(PROXY + "/v1/models")).json()
        check([m["id"] for m in models["data"]][:2] == ["boss", "mock/orchestrator"], "/v1/models: aliases + upstream")
        r = await client.post(PROXY + "/v1/embeddings", json={"input": "x"})
        check(r.status_code == 404, "unknown /v1 endpoints passed through to upstream (its 404, not ours)")

        print("orchestrator context rewritten (compaction)")
        await chat(client, "/a/orch/v1/chat/completions", {"model": "boss", "stream": True, "messages": [
            *orch_msgs[:2], {"role": "user", "content": "Summary of earlier work: done."}]})

        r = await client.post(PROXY + "/proxy/agents/plain/done")
        check(r.json() == {"ok": True}, "agent marked done via /proxy/agents/<id>/done")
        r = await client.post(PROXY + "/proxy/agents/nobody/done")
        check(r.json() == {"ok": False}, "unknown agent: done is a no-op")

        await asyncio.sleep(1.5)  # slow turn notices the disconnect; let the last events arrive
        upstream_requests = (await client.get(f"http://127.0.0.1:{UP_PORT}/_requests")).json()
        blob_url = next((p["blob"]["url"] for e in events if e["type"] == "context.message"
                         for p in e["data"]["parts"] if p["type"] == "image"), None)
        blob = await client.get(PROXY + blob_url) if blob_url else None
        check(blob is not None and blob.status_code == 200 and blob.headers["content-type"] == "image/png",
              "context image decoded and served from /blobs")
    verify(events, upstream_requests)


def verify(events: list, upstream_requests: list) -> None:
    print("display events")
    for e in events:
        EventAdapter.validate_python(e)
    check(True, f"{len(events)} events match the schema")
    text, starts = {}, {}
    for e in events:
        d = e["data"]
        if e["type"] == "block.start":
            text[d["block_id"]], starts[d["block_id"]] = "", e
        elif e["type"] == "block.delta":
            text[d["block_id"]] += d["text"]
    ends = [e for e in events if e["type"] == "block.end"]
    check(all(text[e["data"]["block_id"]] == e["data"]["content"] for e in ends), "block content == joined deltas")
    check(FAKE_KEY not in json.dumps(events) and UPSTREAM_KEY not in json.dumps(events), "no secrets on the display")

    agents = {}
    for e in events:
        if e["type"] == "agent.upsert":
            agents[e["agent_id"]] = e["data"]
    check(agents.get("orch", {}).get("role") == "orchestrator" and agents["orch"]["name"] == "Orchestrator",
          "orchestrator identity from body extension")
    check(agents.get("coder-1", {}).get("parent_id") == "orch", "coder-1 parent inferred from spawn task text")
    check(agents.get("analyst-1", {}).get("parent_id") == "orch" and agents["analyst-1"]["name"] == "Analyst (config)",
          "analyst-1 explicit parent + name from config rule")
    check(any(a.startswith("agent-") for a in agents), "agent without identity gets a system-prompt id")
    spawn_tools = [t for t in agents["orch"]["tools"] if t["name"] == "spawn_worker"]
    check(spawn_tools and spawn_tools[0]["kind"] == "spawn", "spawn_worker classified as spawn tool")

    links = [(e["data"]["kind"], e["data"]["source_agent"], e["data"]["target_agent"], e["data"]["call_id"])
             for e in events if e["type"] == "agent.link"]
    check(("spawn", "orch", "coder-1", "call_spawn_0") in links, "spawn link orch -> coder-1 with call id")
    check(("spawn", "orch", "analyst-1", "call_spawn_1") in links, "spawn link orch -> analyst-1 with call id")
    check(("message", "coder-1", "orch", "call_msg_0") in links, "message link coder-1 -> orch from send_message")

    def turns_of(agent):
        return [e["data"]["turn_id"] for e in events if e["type"] == "turn.start" and e["agent_id"] == agent]

    def of_turn(turn_id, kind=None):
        return [e for e in events if e["data"].get("turn_id") == turn_id and (kind is None or e["type"] == kind)]

    t1, t2, t_retry, t_429, t_compact = turns_of("orch")
    reasoning = [e["data"]["content"] for e in of_turn(t1, "block.end") if e["data"]["kind"] == "reasoning"]
    check(reasoning == ["Plan the work, then delegate."], "reasoning shown once (reasoning + reasoning_details)")
    ctx = of_turn(t1, "context.message")
    check([c["data"]["role"] for c in ctx] == ["system", "user"], "turn 1 context: system + user")
    check([p["type"] for p in ctx[1]["data"]["parts"]] == ["text", "image"], "user message: text + image part")
    check("[REDACTED]" in ctx[1]["data"]["parts"][0]["text"], "secret in context redacted")
    end1 = of_turn(t1, "turn.end")[0]["data"]
    check(end1["finish_reason"] == "tool_calls" and end1["usage"]["cost_usd"] == 0.00042
          and end1["usage"]["reasoning_tokens"] == 9, "turn.end: finish reason, OpenRouter cost, reasoning tokens")
    calls = [e["data"] for e in of_turn(t1, "block.end") if e["data"]["kind"] == "tool_call"]
    check(len(calls) == 2 and calls[1]["arguments"]["task"] == "Collect the latency numbers from the logs",
          "tool-call blocks with parsed arguments")
    results = of_turn(t2, "tool.result")
    check([r["data"]["tool_name"] for r in results] == ["spawn_worker"] * 2 and not of_turn(t2, "context.message"),
          "turn 2 shows only the 2 new tool results (previous reply not repeated)")
    check(not of_turn(t_retry, "context.message") and not of_turn(t_retry, "tool.result"), "retry shows no new context")
    err = of_turn(t_429, "error")
    check(err and err[0]["data"]["code"] == "rate_limited" and err[0]["data"]["retry_in_ms"] == 2000, "429 -> error event")
    check(of_turn(t_429, "turn.end")[0]["data"]["finish_reason"] == "error", "429 -> turn ends with error")
    resets = [e["data"]["reason"] for e in events if e["type"] == "session.reset" and e["agent_id"] == "orch"]
    check(resets == ["new conversation", "context rewritten"], "compaction detected as context rewritten")

    coder_text = [e["data"]["content"] for t in turns_of("coder-1") for e in of_turn(t, "block.end")
                  if e["data"]["kind"] == "text"]
    check(coder_text and "[REDACTED]" in coder_text[0], "secret in streamed model output redacted")
    coder_reasoning = [e["data"]["content"] for e in of_turn(turns_of("coder-1")[0], "block.end")
                       if e["data"]["kind"] == "reasoning"]
    check(coder_reasoning == ["Need to tell the boss."], "llama.cpp reasoning_content shown")
    (tf,) = turns_of("flaky")
    check(of_turn(tf, "error")[0]["data"]["code"] == "502" and of_turn(tf, "turn.end")[0]["data"]["finish_reason"]
          == "error", "mid-stream error chunk -> error + finish error")
    (td,) = turns_of("dropper")
    check([e["data"]["code"] for e in of_turn(td, "error")] == ["upstream_disconnected"]
          and of_turn(td, "turn.end")[0]["data"]["finish_reason"] == "error", "upstream cut -> error event + finish error")
    (tp,) = turns_of("painter")
    images = [e for e in of_turn(tp, "block.end") if e["data"]["kind"] == "image"]
    check(images and images[0]["data"]["parts"][0]["type"] == "image", "output image -> image block")
    (tn,) = turns_of("plain")
    kinds = [e["data"]["kind"] for e in of_turn(tn, "block.end")]
    check(kinds == ["reasoning", "text", "tool_call"] and of_turn(tn, "block.end")[2]["data"]["arguments"]
          == {"query": "powerwall"}, "non-streaming response -> blocks")
    (ts,) = turns_of("slow")
    check(of_turn(ts, "turn.end")[0]["data"]["finish_reason"] == "cancelled", "client disconnect -> cancelled")

    gone = [e["type"] for e in events if e["agent_id"] == "plain" and e["type"] in ("agent.status", "agent.remove")]
    check(gone[-2:] == ["agent.status", "agent.remove"] and
          [e for e in events if e["agent_id"] == "plain" and e["type"] == "agent.status"][-1]["data"]["status"] == "done",
          "done agent -> status done, then agent.remove")

    print("what the upstream received")
    bodies = [r["body"] for r in upstream_requests]
    check(all("powerwall" not in b for b in bodies), "extension field stripped")
    check(all(r["headers"].get("authorization") == f"Bearer {UPSTREAM_KEY}" for r in upstream_requests),
          "upstream key used (pw: keys never forwarded)")
    check(bodies[0]["model"] == "mock/orchestrator" and bodies[1]["model"] == "mock/worker",
          "alias and upstream prefix resolved")
    check(bodies[1].get("stream_options") == {"include_usage": True}, "usage requested on the client's behalf")


async def collect(events: list, stop: asyncio.Event) -> None:
    async with websockets.connect(f"ws://127.0.0.1:{PROXY_PORT}/ws", max_size=None) as ws:
        while not stop.is_set():
            try:
                e = json.loads(await asyncio.wait_for(ws.recv(), 0.2))
            except asyncio.TimeoutError:
                continue
            if e["type"] not in ("hello", "replay.end"):
                events.append(e)


def wait_port(port: int) -> None:
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            httpx.get(f"http://127.0.0.1:{port}/", timeout=0.5)
            return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError(f"port {port} did not come up")


async def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.yaml"
        cfg.write_text(CONFIG, encoding="utf-8")
        procs = [
            subprocess.Popen([sys.executable, str(ROOT / "tests" / "mock_upstream.py"), "--port", str(UP_PORT)]),
            subprocess.Popen([sys.executable, "-m", "powerwallproxy", "serve", "--source", "proxy", "--host",
                              "127.0.0.1", "--port", str(PROXY_PORT), "--config", str(cfg)], cwd=ROOT,
                             stderr=open(Path(tmp) / "proxy.log", "w")),
        ]
        try:
            wait_port(UP_PORT)
            wait_port(PROXY_PORT)
            events, stop = [], asyncio.Event()
            collector = asyncio.create_task(collect(events, stop))
            await asyncio.sleep(0.5)
            await scenario(events)
            stop.set()
            await collector
        finally:
            for p in procs:
                p.terminate()
                p.wait()
            log = (Path(tmp) / "proxy.log").read_text(encoding="utf-8", errors="replace")
            problems = [l for l in log.splitlines() if "Traceback" in l or "WARNING" in l and "access_keys" not in l and "upstream connection lost" not in l
                        or "ERROR" in l]
            check(not problems, "proxy log has no errors" + (": " + " | ".join(problems[:3]) if problems else ""))
    print(f"\n{'FAILED: ' + str(len(failures)) if failures else 'all checks passed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
