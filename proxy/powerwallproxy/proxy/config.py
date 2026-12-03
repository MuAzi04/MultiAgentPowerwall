"""Proxy configuration (YAML). Everything has defaults: with OPENROUTER_API_KEY set,
no config file is needed. See powerwall.example.yaml for all options.
"""

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field, model_validator


class Upstream(BaseModel):
    base_url: str
    api_key: Optional[str] = None
    api_key_env: Optional[str] = None  # read the key from this environment variable
    headers: dict[str, str] = Field(default_factory=dict)
    # Add stream_options.include_usage so we get token counts (hidden from clients that didn't ask).
    # OpenRouter always sends usage, so it's off there.
    inject_usage: bool = True

    def key(self) -> Optional[str]:
        return self.api_key or (os.environ.get(self.api_key_env) if self.api_key_env else None)


def default_upstreams() -> dict[str, Upstream]:
    return {
        "openrouter": Upstream(
            base_url="https://openrouter.ai/api/v1", api_key_env="OPENROUTER_API_KEY", inject_usage=False,
            headers={"X-OpenRouter-Title": "powerwallproxy", "X-Title": "powerwallproxy"},
        ),
        "vllm": Upstream(base_url="http://localhost:8000/v1", api_key_env="VLLM_API_KEY"),
        "llamacpp": Upstream(base_url="http://localhost:8080/v1", api_key_env="LLAMACPP_API_KEY"),
    }


class AgentRule(BaseModel):
    """Per-agent overrides, matched by glob on the agent id. First match wins."""

    match: str = "*"
    name: Optional[str] = None  # display name, if the software doesn't send one
    role: Optional[str] = None  # e.g. "orchestrator", if the software doesn't send one
    model: Optional[str] = None  # force this model (may carry an upstream prefix)
    upstream: Optional[str] = None  # force this upstream


class ToolKinds(BaseModel):
    """Glob patterns (case-insensitive) on tool names. Agents can also declare kinds explicitly."""

    spawn: list[str] = Field(default_factory=lambda: [
        "spawn*", "create_agent*", "create_subagent*", "*subagent*", "delegate*", "start_agent*", "launch_agent*",
        "assign_task*", "task",
    ])
    communication: list[str] = Field(default_factory=lambda: [
        "send_message*", "message_*", "*_message", "send_to_*", "transfer_to_*", "handoff*", "hand_off*",
        "broadcast*", "reply_to*", "notify_*", "ask_agent*", "chat_with*",
    ])

    def classify(self, name: str) -> str:
        lower = name.lower()
        if any(fnmatch.fnmatchcase(lower, p.lower()) for p in self.spawn):
            return "spawn"
        if any(fnmatch.fnmatchcase(lower, p.lower()) for p in self.communication):
            return "communication"
        return "regular"


@dataclass
class Route:
    name: str
    upstream: Upstream
    model: Optional[str]


class ProxyConfig(BaseModel):
    upstreams: dict[str, Upstream] = Field(default_factory=default_upstreams)
    default_upstream: str = "openrouter"
    model_aliases: dict[str, str] = Field(default_factory=dict)
    agents: list[AgentRule] = Field(default_factory=list)
    tool_kinds: ToolKinds = Field(default_factory=ToolKinds)
    # If set, clients must present one of these as API key (or as the last part of a pw: key).
    access_keys: list[str] = Field(default_factory=list)
    redact: bool = True  # hide API keys/tokens from the display
    redact_patterns: list[str] = Field(default_factory=list)  # extra regexes
    fetch_remote_images: bool = True  # download http(s) images in context so the frontend can show them
    agent_idle_remove_s: float = 120  # remove agents from the display after this much inactivity (0 = never)

    @model_validator(mode="after")
    def _check_upstreams(self):
        names = [self.default_upstream, *(r.upstream for r in self.agents if r.upstream)]
        unknown = [n for n in names if n not in self.upstreams]
        if unknown:
            raise ValueError(f"unknown upstream(s) {unknown}; configured: {list(self.upstreams)}")
        return self

    @classmethod
    def load(cls, path: Optional[Path]) -> "ProxyConfig":
        if path is None:
            return cls()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        data = {k: v for k, v in data.items() if v is not None}  # "key:" with only comments under it
        # User upstreams extend/override the built-in ones instead of replacing them.
        upstreams = {**{k: v.model_dump() for k, v in default_upstreams().items()}, **(data.get("upstreams") or {})}
        return cls.model_validate({**data, "upstreams": upstreams})

    def rule_for(self, agent_id: str) -> Optional[AgentRule]:
        return next((r for r in self.agents if fnmatch.fnmatchcase(agent_id, r.match)), None)

    def route(self, model: Optional[str], agent_id: str) -> Route:
        """Model resolution: agent rule > alias > "<upstream>/<model>" prefix > default upstream."""
        rule = self.rule_for(agent_id)
        if rule and rule.model:
            model = rule.model
        if model:
            model = self.model_aliases.get(model, model)
        name = None
        if model and "/" in model:
            prefix, rest = model.split("/", 1)
            if prefix in self.upstreams:
                name, model = prefix, rest
        if rule and rule.upstream:
            name = rule.upstream
        name = name or self.default_upstream
        return Route(name=name, upstream=self.upstreams[name], model=model)
