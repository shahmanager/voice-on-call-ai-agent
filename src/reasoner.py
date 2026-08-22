"""Provider-neutral OpenAI-compatible streaming reasoner and speech text shaping."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import AsyncIterator, Iterable


class ReasonerError(RuntimeError):
    """A configured reasoner could not safely complete a request."""


_PROVIDERS = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY", "NVIDIA_MODEL"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "GEMINI_MODEL"),
    "local": ("http://127.0.0.1:8000/v1", "LOCAL_LLM_API_KEY", "LOCAL_LLM_MODEL"),
}


@dataclass(frozen=True, slots=True)
class ReasonerConfig:
    provider: str
    base_url: str
    api_key: str
    model: str
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(cls, provider: str | None = None) -> "ReasonerConfig":
        name = str(provider or os.environ.get("ONCALL_REASONER_PROVIDER", "openrouter")).lower().strip()
        if name not in _PROVIDERS:
            raise ValueError(f"unsupported reasoner provider: {name}")
        default_base, key_name, model_name = _PROVIDERS[name]
        prefix = name.upper()
        base = os.environ.get(f"{prefix}_BASE_URL", default_base).rstrip("/")
        parsed = urllib.parse.urlparse(base)
        local_host = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if parsed.scheme != "https" and not (name == "local" and parsed.scheme == "http" and local_host):
            raise ValueError("reasoner URL must use HTTPS; local loopback may use HTTP")
        model = os.environ.get(model_name, "").strip()
        if not model:
            model = {
                "openrouter": "google/gemini-2.5-flash-lite",
                "nvidia": "meta/llama-3.1-8b-instruct",
                "gemini": "gemini-3.5-flash-lite",   # 2.5-flash-lite is retired for new keys (404)
                "local": "Qwen3-8B-AWQ",
            }[name]
        return cls(name, base, os.environ.get(key_name, "").strip(), model[:160])

    @property
    def configured(self) -> bool:
        return bool(self.model and (self.api_key or self.provider == "local"))


class OpenAICompatibleReasoner:
    """Streams token deltas without changing prompts or tool contracts by provider."""

    def __init__(self, config: ReasonerConfig):
        self.config = config

    async def stream(self, system: str, user: str, *, max_tokens: int = 180) -> AsyncIterator[str]:
        if not self.config.configured:
            raise ReasonerError(f"{self.config.provider} is not configured")
        loop = asyncio.get_running_loop()
        # Unbounded by design: a cancelled/barge-in consumer must never leave the producer
        # thread blocked on a full queue. The request itself is capped at five hundred tokens.
        queue: asyncio.Queue[object] = asyncio.Queue()
        done = object()

        def produce() -> None:
            try:
                for token in self._stream_sync(system, user, max_tokens=max_tokens):
                    asyncio.run_coroutine_threadsafe(queue.put(token), loop).result()
            except BaseException as exc:  # transported to the owning event loop
                asyncio.run_coroutine_threadsafe(queue.put(exc), loop).result()
            finally:
                asyncio.run_coroutine_threadsafe(queue.put(done), loop).result()

        thread = threading.Thread(target=produce, daemon=True, name="oncall-reasoner-stream")
        thread.start()
        while True:
            item = await queue.get()
            if item is done:
                break
            if isinstance(item, BaseException):
                raise ReasonerError(f"{self.config.provider} streaming request failed") from item
            yield str(item)

    def _stream_sync(self, system: str, user: str, *, max_tokens: int) -> Iterable[str]:
        payload = json.dumps({
            "model": self.config.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": True,
            # A little warmth beats a flat monotone script; tune per client. 0 = robotic.
            "temperature": float(os.environ.get("ONCALL_LLM_TEMPERATURE", "0.45")),
            "max_tokens": max(32, min(max_tokens, 500)),
        }).encode()
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if self.config.provider == "openrouter":
            headers["HTTP-Referer"] = os.environ.get("OPENROUTER_SITE_URL", "https://vantage.local")
            headers["X-Title"] = "On-Call Voice Agent"
        request = urllib.request.Request(
            f"{self.config.base_url}/chat/completions", data=payload, headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                for raw in response:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    obj = json.loads(data)
                    token = (((obj.get("choices") or [{}])[0].get("delta") or {}).get("content"))
                    if token:
                        yield str(token)
        except (OSError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
            raise ReasonerError("reasoner transport or response error") from exc


def configured_reasoners_from_env() -> list[ReasonerConfig]:
    """Primary plus ordered, explicitly configured failover providers."""
    primary = os.environ.get("ONCALL_REASONER_PROVIDER", "openrouter").strip().lower()
    names = [primary]
    names.extend(item.strip().lower() for item in
                 os.environ.get("ONCALL_REASONER_FALLBACKS", "nvidia,gemini,local").split(","))
    unique: list[ReasonerConfig] = []
    for name in names:
        if name and name in _PROVIDERS and name not in {item.provider for item in unique}:
            config = ReasonerConfig.from_env(name)
            if config.configured:
                unique.append(config)
    return unique


class FallbackReasoner:
    """Fail over before the first token; never repeat a partially spoken answer."""

    def __init__(self, configs: list[ReasonerConfig]):
        self.configs = list(configs)
        self.active_config: ReasonerConfig | None = self.configs[0] if self.configs else None

    @property
    def configured(self) -> bool:
        return bool(self.configs)

    async def stream(self, system: str, user: str, *, max_tokens: int = 180) -> AsyncIterator[str]:
        last_error: ReasonerError | None = None
        for config in self.configs:
            emitted = False
            self.active_config = config
            try:
                async for token in OpenAICompatibleReasoner(config).stream(
                    system, user, max_tokens=max_tokens
                ):
                    emitted = True
                    yield token
                return
            except ReasonerError as exc:
                if emitted:
                    raise
                last_error = exc
        raise ReasonerError("all configured reasoners failed before first token") from last_error


class ClauseAggregator:
    """Emit complete clauses early while avoiding tiny, unnatural TTS fragments."""

    _BOUNDARY = re.compile(r"(?<=[.!?])(?:\s+|$)|(?<=[,;:])\s+")

    def __init__(self, *, min_chars: int = 18, max_chars: int = 140):
        self.min_chars = max(1, int(min_chars))
        self.max_chars = max(self.min_chars, int(max_chars))
        self._buffer = ""

    def feed(self, text: str) -> list[str]:
        self._buffer += str(text)
        out: list[str] = []
        while self._buffer:
            matches = list(self._BOUNDARY.finditer(self._buffer))
            cut = next((m.end() for m in matches if m.end() >= self.min_chars), None)
            if cut is None and len(self._buffer) >= self.max_chars:
                cut = self._buffer.rfind(" ", self.min_chars, self.max_chars + 1)
                if cut < self.min_chars:
                    cut = self.max_chars
            if cut is None:
                break
            clause = self._buffer[:cut].strip()
            self._buffer = self._buffer[cut:].lstrip()
            if clause:
                out.append(clause)
        return out

    def flush(self) -> list[str]:
        tail = self._buffer.strip()
        self._buffer = ""
        return [tail] if tail else []


# The agent asks for an action by ending its reply with a machine tag the caller never hears:
#   [[ACTION:log_order product="B10 black ink" quantity="2"]]
# The controller extracts these, strips them from the spoken text, and runs them through the
# toolkit (which validates + approval-gates). The tag is emitted ONLY after the caller confirms,
# so its presence IS the caller's yes. Kept deliberately simple (no tool-calling API needed):
# plain streamed text, a strict regex, and the toolkit as the real gate.
_ACTION_TAG = re.compile(r"\[\[\s*ACTION\s*:\s*([a-zA-Z0-9_]+)\s*(.*?)\]\]", re.DOTALL)
_ACTION_FIELD = re.compile(r'([a-zA-Z0-9_]+)\s*=\s*"([^"]*)"')


def extract_actions(text: str) -> tuple[str, list[dict]]:
    """Pull any [[ACTION:...]] tags out of a reply.

    Returns (clean_text_without_tags, [{"key": str, "fields": {name: value}}, ...]). The clean
    text is what gets spoken; the actions are what the agent wants logged. A malformed tag simply
    yields no fields and is still removed from the spoken text, so a caller never hears one.
    """
    actions: list[dict] = []
    for match in _ACTION_TAG.finditer(str(text)):
        fields = {name: value for name, value in _ACTION_FIELD.findall(match.group(2))}
        actions.append({"key": match.group(1), "fields": fields})
    clean = _ACTION_TAG.sub("", str(text))
    return clean, actions


_MARKDOWN = re.compile(r"[*_`#>|\[\]{}]")


def normalize_for_speech(text: str) -> str:
    """Remove visual syntax and normalize common support-call pronunciations."""
    value = _MARKDOWN.sub("", str(text or ""))
    value = re.sub(r"\bUSB[- ]?C\b", "U S B C", value, flags=re.IGNORECASE)
    value = re.sub(r"\b(\d{1,2}):(\d{2})\b", lambda m: f"{_small_number(int(m[1]))} {_small_number(int(m[2]))}", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value[:2000]


def _small_number(number: int) -> str:
    ones = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
            "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
            "seventeen", "eighteen", "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty"]
    if number < 20:
        return ones[number]
    return tens[number // 10] + (f" {ones[number % 10]}" if number % 10 else "")
