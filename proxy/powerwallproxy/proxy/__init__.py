"""OpenAI-compatible proxy that visualizes the traffic passing through it."""

from .app import Proxy
from .config import ProxyConfig

__all__ = ["Proxy", "ProxyConfig"]
