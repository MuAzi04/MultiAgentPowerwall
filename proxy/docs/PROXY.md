# Connecting agent software

The proxy is an OpenAI-compatible endpoint (Chat Completions). Point your agent
software at it instead of at OpenRouter/vLLM/llama.cpp. It forwards everything
unchanged and streams the response back as it arrives. A copy goes to the display
as the events described in [EVENTS.md](EVENTS.md), the same format as the dummy.

## Start

```sh
# PowerShell: $env:OPENROUTER_API_KEY = "sk-or-v1-..."    bash: export OPENROUTER_API_KEY=sk-or-v1-...
python -m powerwallproxy serve --source proxy                          # built-in defaults
python -m powerwallproxy serve --source proxy --config powerwall.yaml  # see powerwall.example.yaml
```

Same port as before: agents use `http://<host>:8765/...`, the display uses `ws://<host>:8765/ws`,
the debug viewer is at `http://<host>:8765/`.

Try it with real models (an orchestrator spawning workers in parallel):

```sh
python examples/demo_agents.py --model <openrouter-model-id> --workers 8 "Compare three ways to cool a server room"
```

## Pointing software at the proxy

Give **every agent its own base URL**. That's all most software needs:

```
http://<host>:8765/a/<agent-id>/v1
```

```python
from openai import OpenAI

coder = OpenAI(base_url="http://localhost:8765/a/coder-1/v1", api_key="unused")  # the proxy holds the real key
coder.chat.completions.create(model="qwen/qwen3-coder", messages=[...], tools=[...], stream=True)
```

Agents appear on the display on their first request. There's no setup and no fixed count.

### Telling the proxy more (optional)

Any of these works. Use whatever your software lets you set:

| Way | Example |
|---|---|
| URL path (agent id) | `base_url=".../a/coder-1/v1"` |
| Body field `powerwall` (stripped before forwarding) | `extra_body={"powerwall": {"name": "Coder 1", "role": "worker", "parent": "orchestrator"}}` |
| Headers | `X-Powerwall-Agent`, `X-Powerwall-Name`, `X-Powerwall-Role`, `X-Powerwall-Parent`, `X-Powerwall-Session`, `X-Powerwall-Tool-Kinds` |
| API key (for software that only lets you set base URL + key) | `api_key="pw:coder-1:worker"` (`pw:<agent>:<role>:<access key>`) |
| Config file | `agents: [{match: "coder-*", name: ..., role: ...}]` |
| Nothing | agent id derived from the system prompt (`agent-3fa2c1`) |

Fields of the `powerwall` body object (all optional): `agent`, `name`, `role` (`orchestrator`, `worker`
or anything else), `parent` (agent id of the creator), `session` (your own conversation id; otherwise
detected), `tool_kinds` (`{"ask_boss": "communication", "make_helper": "spawn"}`), `meta` (free-form,
passed to the display).

### What the proxy works out by itself

- **Tools** come from `tools` in the request. Names like `send_message*`, `transfer_to_*` and `handoff*`
  count as *communication*; `spawn*`, `delegate*` and `create_agent*` count as *spawn*. The display styles
  them differently. You can change the patterns in the config or declare kinds per agent.
- **Orchestrator:** an agent without an explicit role becomes `orchestrator` once it has or uses a
  spawn tool.
- **Parent/child:** after a spawn tool call, the next new conversation whose opening messages contain
  the call's arguments (e.g. the task text), or whose id/name matches a name in them, is linked as the
  child. An explicit `parent` always wins.
- **Messages/handoffs:** a communication tool call is linked to the agent named in `to`, `recipient`,
  `agent`, ... or in the tool name (`transfer_to_<agent>`), even if that agent only appears later.
- **What's new:** every request repeats the whole history. The proxy shows only the messages that weren't
  sent before (new user messages, tool results). A request that doesn't continue a known conversation
  starts a new one (`session.reset`); a shortened or edited history is reported as `context rewritten`.
- **Tool results** arrive with the next request and are matched to their call by `tool_call_id`.
- **Images** in context (data URIs, http URLs, Anthropic-style base64), audio, files and output images
  are decoded and served from `/blobs/<sha256>`.
- **Reasoning:** `reasoning` (OpenRouter, vLLM), `reasoning_content` (llama.cpp, DeepSeek) or
  OpenRouter's `reasoning_details`, whichever is present.
- **Usage/cost:** token counts and OpenRouter's `cost`. For vLLM/llama.cpp the proxy adds
  `stream_options.include_usage` and hides the extra chunk from clients that didn't ask for it.
- **Errors:** HTTP errors (429 with `Retry-After`, ...) and OpenRouter's mid-stream error chunks become
  `error` events. A client disconnecting mid-stream ends the turn as `cancelled`. If the upstream cuts the
  stream (e.g. a gateway timeout while the request waits in vLLM's queue), the display gets an
  `upstream_disconnected` error and the client gets an error chunk (`error.code` 502) instead of a broken stream.

## Choosing models

```
model: "anthropic/claude-sonnet-4.5"     -> default upstream (OpenRouter), unchanged
model: "vllm/qwen3-32b"                  -> upstream "vllm", model "qwen3-32b"
model: "llamacpp/whatever"               -> upstream "llamacpp" (llama-server ignores the name)
model: "smart"                           -> alias from the config
```

An `agents:` rule with `model:` overrides whatever the software asks for. That lets you swap models
per agent without touching the agent software. OpenRouter's own `openrouter/...` models need the
prefix twice (`openrouter/openrouter/auto`), because `openrouter/` selects the upstream.

If an upstream has no key configured, the client's own API key is forwarded, so software that has
its own OpenRouter key works too.

Other endpoints: `GET /v1/models` lists the default upstream's models plus your aliases. Any other
`/v1/...` path (embeddings, ...) is passed through to the default upstream without visualization.
`POST /proxy/reset` forgets all agents and clears the display.

### When agents leave the display

The proxy can't know when an agent is finished (requests are stateless), so:

- After `agent_idle_remove_s` (default 120 s) without requests, an agent gets `agent.status(done)` and
  `agent.remove`. An agent whose last turn asked for tool calls is running tools, possibly sub-agents,
  so it gets 10x as long; agents that still have children on the display stay. Set it to 0 to keep agents forever.
- Agent software that knows better can end one right away: `POST /proxy/agents/<agent-id>/done`
  (send the access key as `Authorization: Bearer ...` if `access_keys` is set).
- A removed agent that sends another request simply appears again.

## Security

- The proxy holds the upstream keys. **Anyone who can reach the port can use them.** On the uni network,
  set `access_keys` in the config (clients then send one as their API key), or bind to
  `--host 127.0.0.1`. The proxy warns at startup if neither is done.
- The display is public: API keys/tokens (OpenRouter, OpenAI, GitHub, AWS, JWTs, private keys, and the
  configured upstream keys) are replaced by `[REDACTED]` in everything sent to the display. Add your own
  patterns with `redact_patterns`. Agents still get unredacted responses. Streamed text is held back by
  at most one word for this; a secret that contains whitespace (e.g. `Bearer <token>` split across chunks)
  can slip through in streamed output.

## Not supported yet

- OpenAI **Responses API** (`/v1/responses`, used by default by the OpenAI Agents SDK; switch the SDK to
  Chat Completions) and Anthropic's `/v1/messages`.
- Only the first choice is shown when `n > 1`.
- Legacy `/v1/completions` is passed through but not visualized.

## Testing without API keys

```sh
python tests/test_proxy.py
```

This runs a fake OpenRouter-like upstream (`tests/mock_upstream.py`) and plays a multi-agent
conversation through the proxy, checking what the agent receives and what the display receives (~45 checks).
