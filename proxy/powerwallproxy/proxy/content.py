"""Converts OpenAI message content into event parts, decodes media into the blob
store, and redacts secrets (the display is public)."""

import base64
import logging
import re
from typing import Any, Iterable, Optional

import httpx

from ..blobs import BlobStore
from ..events import AudioPart, BlobRef, FilePart, ImagePart, Part, TextPart

log = logging.getLogger(__name__)

MAX_REMOTE_BYTES = 25 * 1024 * 1024
REDACTED = "[REDACTED]"

SECRET_PATTERNS = [
    r"sk-or-v1-[A-Za-z0-9]{20,}",  # OpenRouter
    r"sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}",  # OpenAI / Anthropic
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"hf_[A-Za-z0-9]{30,}",  # Hugging Face
    r"AKIA[0-9A-Z]{16}",  # AWS access key id
    r"AIza[0-9A-Za-z_\-]{35}",  # Google
    r"xox[abprs]-[A-Za-z0-9\-]{10,}",  # Slack
    r"(?i)bearer\s+[A-Za-z0-9._\-]{20,}",
    r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",  # JWT
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
]


class Redactor:
    def __init__(self, enabled: bool, extra_patterns: Iterable[str] = (), literals: Iterable[str] = ()):
        patterns = [*SECRET_PATTERNS, *extra_patterns, *(re.escape(s) for s in literals if s and len(s) >= 8)]
        self._re = re.compile("|".join(f"(?:{p})" for p in patterns)) if enabled else None

    @property
    def enabled(self) -> bool:
        return self._re is not None

    def __call__(self, text: str) -> str:
        return self._re.sub(REDACTED, text) if self._re else text

    def stream(self) -> "StreamRedactor":
        return StreamRedactor(self)


class StreamRedactor:
    """Redacts streamed text. Secrets contain no whitespace, so text is released up to
    the last whitespace; at most one word is held back."""

    HOLD_MAX = 512

    def __init__(self, redactor: Redactor):
        self.redactor = redactor
        self.buf = ""

    def feed(self, text: str) -> str:
        if not self.redactor.enabled:
            return text
        self.buf += text
        cut = max(self.buf.rfind(" "), self.buf.rfind("\n"), self.buf.rfind("\t"))
        if cut < 0:
            if len(self.buf) < self.HOLD_MAX:
                return ""
            cut = len(self.buf) - 1
        out, self.buf = self.buf[:cut + 1], self.buf[cut + 1:]
        return self.redactor(out)

    def flush(self) -> str:
        out, self.buf = self.buf, ""
        return self.redactor(out) if out else ""


def text_of(content: Any) -> str:
    """Plain text of a message content (string or list of parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content
                         if isinstance(p, dict) and p.get("type") in ("text", "input_text", "output_text"))
    return ""


class ContentConverter:
    def __init__(self, blobs: BlobStore, http: httpx.AsyncClient, redact: Redactor, fetch_remote: bool):
        self.blobs = blobs
        self.http = http
        self.redact = redact
        self.fetch_remote = fetch_remote
        self._remote: dict[str, Optional[BlobRef]] = {}

    def text(self, text: str) -> TextPart:
        return TextPart(text=self.redact(text))

    async def parts(self, content: Any) -> list[Part]:
        if content is None:
            return []
        if isinstance(content, str):
            return [self.text(content)] if content else []
        if isinstance(content, dict):
            content = [content]
        if not isinstance(content, list):
            return [self.text(str(content))]
        out: list[Part] = []
        for p in content:
            if isinstance(p, str):
                out.append(self.text(p))
                continue
            if not isinstance(p, dict):
                continue
            kind = p.get("type")
            try:
                out.extend(await self._part(kind, p))
            except Exception as e:  # malformed media must never break the turn
                log.debug("could not convert %s part: %r", kind, e)
                out.append(TextPart(text=f"[unreadable {kind} content]"))
        return out

    async def _part(self, kind: Optional[str], p: dict) -> list[Part]:
        if kind in ("text", "input_text", "output_text"):
            return [self.text(p["text"])] if p.get("text") else []
        if kind in ("image_url", "input_image"):
            url = p.get("image_url")
            return [await self.image(url.get("url") if isinstance(url, dict) else url)]
        if kind == "image" and isinstance(p.get("source"), dict):  # Anthropic-style
            src = p["source"]
            if src.get("type") == "base64":
                return [ImagePart(blob=self.blobs.put(base64.b64decode(src["data"]), src.get("media_type", "image/png")))]
            return [await self.image(src.get("url"))]
        if kind == "input_audio":
            audio = p.get("input_audio") or {}
            fmt = audio.get("format", "wav")
            mime = {"mp3": "audio/mpeg"}.get(fmt, f"audio/{fmt}")
            return [AudioPart(blob=self.blobs.put(base64.b64decode(audio["data"]), mime))]
        if kind == "file":
            f = p.get("file") or {}
            data = f.get("file_data") or ""
            ref = self.blobs.put_data_uri(data) if data.startswith("data:") else None
            if ref:
                return [FilePart(blob=ref, filename=f.get("filename"))]
            return [TextPart(text=f"[file {f.get('filename') or f.get('file_id') or ''}]".replace(" ]", "]"))]
        return [TextPart(text=f"[{kind} content]")]

    async def image(self, url: Optional[str]) -> Part:
        if not url:
            return TextPart(text="[image]")
        if url.startswith("data:"):
            ref = self.blobs.put_data_uri(url)
            return ImagePart(blob=ref) if ref else TextPart(text="[image]")
        if not (self.fetch_remote and url.startswith(("http://", "https://"))):
            return TextPart(text=f"[image: {self.redact(url[:200])}]")
        if url not in self._remote:
            if len(self._remote) > 2000:
                self._remote.clear()
            self._remote[url] = await self._fetch(url)
        ref = self._remote[url]
        return ImagePart(blob=ref) if ref else TextPart(text=f"[image: {self.redact(url[:200])}]")

    async def _fetch(self, url: str) -> Optional[BlobRef]:
        try:
            async with self.http.stream("GET", url, timeout=5, follow_redirects=True) as r:
                mime = r.headers.get("content-type", "").split(";")[0].strip()
                if r.status_code != 200 or not mime.startswith("image/"):
                    return None
                data = bytearray()
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_REMOTE_BYTES:
                        return None
            return self.blobs.put(bytes(data), mime)
        except httpx.HTTPError as e:
            log.debug("could not fetch image %s: %r", url, e)
            return None
