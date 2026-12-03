"""A small real multi-agent run through the proxy, to see real models on the display.

    set OPENROUTER_API_KEY=...                       (PowerShell: $env:OPENROUTER_API_KEY="...")
    python -m powerwallproxy serve --source proxy
    python examples/demo_agents.py --model <openrouter model id> "Compare three ways to cool a server room"

An orchestrator gets the task and a spawn_worker tool. Every spawn_worker call
starts a worker agent (in parallel) with a calculator and a send_message tool;
the worker's final answer goes back to the orchestrator as the tool result.
This is also a reference for how custom agent software can identify agents:
one base URL per agent (/a/<agent-id>/v1) plus the "powerwall" body field.
"""

import argparse
import ast
import asyncio
import itertools
import json
import operator
import re
import sys

import httpx

SPAWN = {"type": "function", "function": {
    "name": "spawn_worker", "description": "Start a worker agent on a subtask. Returns the worker's final answer.",
    "parameters": {"type": "object", "required": ["role", "task"], "properties": {
        "role": {"type": "string", "description": "short role name, e.g. researcher"},
        "task": {"type": "string", "description": "self-contained instructions for the worker"}}}}}
CALC = {"type": "function", "function": {
    "name": "calculator", "description": "Evaluate an arithmetic expression, e.g. (3+4)*2/7.",
    "parameters": {"type": "object", "required": ["expression"], "properties": {"expression": {"type": "string"}}}}}
SEND = {"type": "function", "function": {
    "name": "send_message", "description": "Send a short note to another agent (e.g. the orchestrator).",
    "parameters": {"type": "object", "required": ["to", "message"], "properties": {
        "to": {"type": "string"}, "message": {"type": "string"}}}}}

_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Pow: operator.pow, ast.USub: operator.neg, ast.Mod: operator.mod}


def calculate(expr: str) -> str:
    def ev(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        raise ValueError("unsupported expression")
    try:
        return str(ev(ast.parse(expr, mode="eval").body))
    except Exception as e:
        return f"error: {e}"


class Retryable(Exception):
    """Rate limit or a dropped upstream stream: worth another try."""

    def __init__(self, retry_after=None, why="rate limited"):
        self.retry_after, self.why = retry_after, why


class Demo:
    def __init__(self, args):
        self.args = args
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(connect=10, read=600, write=30, pool=10))
        self.counter = itertools.count(1)
        self.headers = {"Authorization": f"Bearer {args.key}"} if args.key else {}

    async def chat(self, agent_id: str, body: dict) -> dict:
        """One request, retried with backoff on rate limits (free models hit them often) and dropped streams."""
        for attempt in range(5):
            try:
                return await self._chat_once(agent_id, body)
            except Retryable as e:
                wait = e.retry_after or 5 * 2 ** attempt
                print(f"  {agent_id}: {e.why}, retrying in {wait:.0f}s")
                await asyncio.sleep(wait)
        return await self._chat_once(agent_id, body)

    async def _chat_once(self, agent_id: str, body: dict) -> dict:
        content, calls = "", {}
        url = f"{self.args.proxy}/a/{agent_id}/v1/chat/completions"
        async with self.http.stream("POST", url, json={**body, "stream": True}, headers=self.headers) as r:
            if r.status_code == 429:
                retry = r.headers.get("retry-after")
                raise Retryable(float(retry) if retry and retry.replace(".", "", 1).isdigit() else None)
            if r.status_code != 200:
                raise RuntimeError(f"{agent_id}: HTTP {r.status_code} {(await r.aread()).decode()[:300]}")
            async for line in r.aiter_lines():
                if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                    continue
                chunk = json.loads(line[6:])
                if chunk.get("error"):
                    if chunk["error"].get("code") in (429, 502, 503):
                        raise Retryable(why=f"upstream error ({chunk['error'].get('message', '')[:60]})")
                    raise RuntimeError(f"{agent_id}: {chunk['error']}")
                for ch in chunk.get("choices") or []:
                    d = ch.get("delta") or {}
                    content += d.get("content") or ""
                    for tc in d.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function",
                                                                     "function": {"name": "", "arguments": ""}})
                        slot["id"] = tc.get("id") or slot["id"]
                        fn = tc.get("function") or {}
                        slot["function"]["name"] += fn.get("name") or ""
                        slot["function"]["arguments"] += fn.get("arguments") or ""
        msg = {"role": "assistant", "content": content or None}
        if calls:
            msg["tool_calls"] = [calls[i] for i in sorted(calls)]
        return msg

    async def agent_loop(self, agent_id: str, model: str, messages: list, tools: list, ext: dict, run_tool) -> str:
        for _ in range(self.args.max_steps):
            reply = await self.chat(agent_id, {"model": model, "messages": messages, "tools": tools, "powerwall": ext})
            messages.append(reply)
            if not reply.get("tool_calls"):
                return reply.get("content") or ""
            results = await asyncio.gather(*(run_tool(tc) for tc in reply["tool_calls"]))
            messages += [{"role": "tool", "tool_call_id": tc["id"], "content": res}
                         for tc, res in zip(reply["tool_calls"], results)]
        return messages[-1].get("content") or "(step limit reached)"

    async def worker(self, role: str, task: str) -> str:
        agent_id = f"{re.sub(r'[^a-z0-9]+', '-', role.lower()).strip('-') or 'worker'}-{next(self.counter)}"
        print(f"  spawned {agent_id}: {task[:80]}")

        async def run_tool(tc):
            fn = tc["function"]
            try:
                args = json.loads(fn["arguments"] or "{}")
            except ValueError:
                return "error: arguments are not valid JSON"
            if fn["name"] == "calculator":
                return calculate(str(args.get("expression", "")))
            if fn["name"] == "send_message":
                print(f"  {agent_id} -> {args.get('to')}: {args.get('message')}")
                return "delivered"
            return f"error: unknown tool {fn['name']}"

        messages = [{"role": "system", "content": f"You are a {role}. Solve your subtask concisely (under 200 words). "
                                                  "Use tools when useful. Your final message is your report."},
                    {"role": "user", "content": task}]
        answer = await self.agent_loop(agent_id, self.args.worker_model or self.args.model, messages, [CALC, SEND],
                                       {"name": f"{role.title()} {agent_id.rsplit('-', 1)[-1]}", "role": "worker",
                                        "parent": "orchestrator"}, run_tool)
        print(f"  {agent_id} finished")
        return answer

    async def run(self) -> None:
        async def run_tool(tc):
            if tc["function"]["name"] != "spawn_worker":
                return f"error: unknown tool {tc['function']['name']}"
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
                return await self.worker(str(args.get("role", "worker")), str(args.get("task", "")))
            except Exception as e:
                return f"error: worker failed: {e}"

        messages = [{"role": "system", "content": f"You are an orchestrator. Split the task into {self.args.workers} "
                                                  "subtasks and call spawn_worker for each, all in one turn so they run "
                                                  "in parallel. Then combine their reports into a final answer."},
                    {"role": "user", "content": self.args.task}]
        answer = await self.agent_loop("orchestrator", self.args.model, messages, [SPAWN],
                                       {"name": "Orchestrator", "role": "orchestrator"}, run_tool)
        print("\n=== final answer ===\n" + answer)
        await self.http.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("task")
    p.add_argument("--model", required=True, help="model id as the proxy routes it, e.g. an OpenRouter model id")
    p.add_argument("--worker-model", default=None, help="model for the workers (default: --model)")
    p.add_argument("--workers", type=int, default=3, help="how many workers to ask for (up to 8 for the display)")
    p.add_argument("--proxy", default="http://localhost:8765")
    p.add_argument("--key", default=None, help="proxy access key, if the proxy config sets access_keys")
    p.add_argument("--max-steps", type=int, default=6)
    sys.stdout.reconfigure(errors="replace")  # Windows consoles can't print every character models produce
    asyncio.run(Demo(p.parse_args()).run())


if __name__ == "__main__":
    main()
