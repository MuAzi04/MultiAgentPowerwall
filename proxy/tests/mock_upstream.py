"""Fake OpenAI-compatible upstream for tests, imitating OpenRouter / llama.cpp stream quirks.

    python tests/mock_upstream.py --port 8901

Behaviour is picked by the requested model:
    mock/orchestrator  reasoning (+reasoning_details), text, 2 spawn tool calls; summary once tool results arrive
    mock/worker        llama.cpp-style reasoning_content, text containing a fake API key, send_message call
    mock/429           HTTP 429 with Retry-After
    mock/midstream     some text, then an OpenRouter mid-stream error chunk
    mock/image         an output image in delta.images
    mock/slow          60 small chunks, 0.1 s apart
    mock/drop          one chunk, then the connection is cut (like a gateway timeout)
Non-streaming requests get a complete JSON response. GET /_requests returns what was received.
"""

import argparse
import asyncio
import base64
import json
import struct
import time
import zlib

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
received: list[dict] = []
FAKE_KEY = "sk-or-v1-" + "a1b2c3d4" * 6


def tiny_png() -> str:
    def chunk(tag, body):
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + b"".join(bytes((x * 30, y * 30, 200)) for x in range(8)) for y in range(8))
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


def sse(obj) -> str:
    return f"data: {json.dumps(obj)}\n\n"


def chunk(model, delta=None, finish=None, **extra):
    return {"id": "gen-1", "object": "chat.completion.chunk", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}], **extra}


def split(s: str, n: int = 7) -> list[str]:
    return [s[i:i + n] for i in range(0, len(s), n)]


def has_tool_results(body) -> bool:
    return any(m.get("role") == "tool" for m in body.get("messages", []))


async def stream_for(model: str, body: dict):
    usage = {"prompt_tokens": 120, "completion_tokens": 42, "total_tokens": 162,
             "completion_tokens_details": {"reasoning_tokens": 9}, "cost": 0.00042}
    if model == "mock/orchestrator":
        yield ": OPENROUTER PROCESSING\n\n"
        if has_tool_results(body):
            for word in "Summary: both workers finished. All good.".split(" "):
                yield sse(chunk(model, {"role": "assistant", "content": word + " "}))
            yield sse(chunk(model, {}, "stop"))
            yield sse(chunk(model, {}, "stop", usage=usage))  # OpenRouter: usage chunk repeats finish_reason
            yield "data: [DONE]\n\n"
            return
        for piece in ["Plan the ", "work, then ", "delegate."]:
            # OpenRouter sends both fields; the proxy must not show the text twice
            yield sse(chunk(model, {"reasoning": piece, "reasoning_details": [{"type": "reasoning.text", "text": piece}]}))
        yield ": OPENROUTER PROCESSING\n\n"
        for word in "I'll split this between two workers.".split(" "):
            yield sse(chunk(model, {"content": word + " "}))
        tasks = ["Write the sorting benchmark for the report", "Collect the latency numbers from the logs"]
        for i, task in enumerate(tasks):
            args = json.dumps({"role": "coder" if i == 0 else "analyst", "task": task})
            frags = split(args)
            yield sse(chunk(model, {"tool_calls": [{"index": i, "id": f"call_spawn_{i}", "type": "function",
                                                    "function": {"name": "spawn_worker", "arguments": ""}}]}))
            for f in frags:
                yield sse(chunk(model, {"tool_calls": [{"index": i, "function": {"arguments": f}}]}))
        yield sse(chunk(model, {}, "tool_calls"))
        yield sse(chunk(model, {}, "tool_calls", usage=usage))
        yield "data: [DONE]\n\n"
    elif model == "mock/worker":
        include_usage = (body.get("stream_options") or {}).get("include_usage")
        if has_tool_results(body):
            for word in "Done. Benchmark written.".split(" "):
                yield sse(chunk(model, {"content": word + " "}))
            yield sse(chunk(model, {}, "stop"))
        else:
            for piece in ["Need to ", "tell the boss."]:
                yield sse(chunk(model, {"reasoning_content": piece}))
            text = f"Using key {FAKE_KEY} to fetch data now."
            for f in split(text, 5):
                yield sse(chunk(model, {"content": f}))
            args = json.dumps({"to": "orch", "message": "Starting on the benchmark now"})
            yield sse(chunk(model, {"tool_calls": [{"index": 0, "id": "call_msg_0", "type": "function",
                                                    "function": {"name": "send_message", "arguments": args}}]}))
            yield sse(chunk(model, {}, "tool_calls"))
        if include_usage:  # vLLM / llama.cpp style: separate chunk with empty choices
            yield sse({"id": "gen-2", "object": "chat.completion.chunk", "model": model, "choices": [], "usage": usage})
        yield "data: [DONE]\n\n"
    elif model == "mock/midstream":
        yield sse(chunk(model, {"content": "Starting... "}))
        yield sse({"id": "gen-3", "object": "chat.completion.chunk", "model": model, "provider": "X",
                   "error": {"code": 502, "message": "Provider returned error"},
                   "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "error"}]})
    elif model == "mock/image":
        yield sse(chunk(model, {"content": "Here is the image: "}))
        yield sse(chunk(model, {"images": [{"type": "image_url", "image_url": {"url": tiny_png()}}]}))
        yield sse(chunk(model, {}, "stop"))
        yield "data: [DONE]\n\n"
    elif model == "mock/drop":
        yield sse(chunk(model, {"content": "Hel"}))
        raise ConnectionAbortedError("simulated: upstream cut the stream")
    elif model == "mock/slow":
        for i in range(60):
            yield sse(chunk(model, {"content": f"tick{i} "}))
            await asyncio.sleep(0.1)
        yield sse(chunk(model, {}, "stop"))
        yield "data: [DONE]\n\n"


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    received.append({"headers": {k: v for k, v in request.headers.items()
                                 if k in ("authorization", "x-openrouter-title", "x-title")}, "body": body})
    model = body.get("model", "")
    if model == "mock/429":
        return JSONResponse({"error": {"code": 429, "message": "Rate limit exceeded"}}, 429, headers={"Retry-After": "2"})
    if not body.get("stream"):
        return JSONResponse({
            "id": "gen-ns", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": "Non-streamed answer.", "reasoning": "short thought",
                "tool_calls": [{"id": "call_ns_0", "type": "function",
                                "function": {"name": "web_search", "arguments": "{\"query\": \"powerwall\"}"}}]}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001},
        })
    return StreamingResponse(stream_for(model, body), media_type="text/event-stream")


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "mock/orchestrator", "object": "model"}]}


@app.get("/_requests")
async def requests_log():
    return received


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8901)
    uvicorn.run(app, host="127.0.0.1", port=p.parse_args().port, log_level="warning")
