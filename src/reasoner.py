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
                "gemini": "gemini-3.5-flash-lite",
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
        queue: asyncio.Queue[object] = asyncio.Queue()
        done = object()
        stop_event = threading.Event()
        response_holder: dict[str, object | None] = {"response": None}

        def produce() -> None:
            try:
                for token in self._stream_sync(
                        system, user, max_tokens=max_tokens, stop_event=stop_event,
                        response_holder=response_holder):
                    if stop_event.is_set():
                        break
                    asyncio.run_coroutine_threadsafe(queue.put(token), loop).result()
            except BaseException as exc:  # transported to the owning event loop
                if not stop_event.is_set():
                    asyncio.run_coroutine_threadsafe(queue.put(exc), loop).result()
            finally:
                if not stop_event.is_set():
                    asyncio.run_coroutine_threadsafe(queue.put(done), loop).result()

        thread = threading.Thread(target=produce, daemon=True, name="oncall-reasoner-stream")
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is done:
                    break
                if isinstance(item, BaseException):
                    raise ReasonerError(f"{self.config.provider} streaming request failed") from item
                yield str(item)
        finally:
            stop_event.set()
            response = response_holder.get("response")
            if response is not None:
                try:
                    response.close()  # type: ignore[attr-defined]
                except OSError:
                    pass

    def _stream_sync(self, system: str, user: str, *, max_tokens: int,
                     stop_event: threading.Event | None = None,
                     response_holder: dict[str, object | None] | None = None) -> Iterable[str]:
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
                if response_holder is not None:
                    response_holder["response"] = response
                for raw in response:
                    if stop_event is not None and stop_event.is_set():
                        return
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
            if stop_event is not None and stop_event.is_set():
                return
            raise ReasonerError("reasoner transport or response error") from exc
        finally:
            if response_holder is not None:
                response_holder["response"] = None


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


class SpokenTurnStream:
    """Turn model deltas into natural spoken sentences without leaking control tags.

    Complete sentences are released as soon as the model finishes them.  An opening ``[[``
    starts the machine-only suffix, which is retained for validation at ``finish`` and never
    reaches TTS.  The prompt contract requires action tags to be the final output suffix.
    """

    _SENTENCE = re.compile(r"(?<=[.!?])(?:\s+|$)")

    def __init__(self, *, min_chars: int = 12, max_chars: int = 180):
        self.min_chars = max(1, int(min_chars))
        self.max_chars = max(self.min_chars, int(max_chars))
        self._raw = ""
        self._spoken_buffer = ""
        self._visible_consumed = 0

    def feed(self, text: str) -> list[str]:
        self._raw += str(text or "")
        marker = self._raw.find("[[")
        visible_end = marker if marker >= 0 else len(self._raw)
        if visible_end > self._visible_consumed:
            self._spoken_buffer += self._raw[self._visible_consumed:visible_end]
            self._visible_consumed = visible_end
        return self._drain(allow_tail=False)

    def _drain(self, *, allow_tail: bool) -> list[str]:
        out: list[str] = []
        while self._spoken_buffer:
            match = self._SENTENCE.search(self._spoken_buffer)
            cut = match.end() if match and match.end() >= self.min_chars else None
            if cut is None and len(self._spoken_buffer) >= self.max_chars:
                cut = self._spoken_buffer.rfind(" ", self.min_chars, self.max_chars + 1)
                if cut < self.min_chars:
                    cut = self.max_chars
            if cut is None:
                break
            sentence = normalize_for_speech(self._spoken_buffer[:cut])
            self._spoken_buffer = self._spoken_buffer[cut:].lstrip()
            if sentence:
                out.append(sentence)
        if allow_tail:
            tail = normalize_for_speech(self._spoken_buffer)
            self._spoken_buffer = ""
            if tail:
                out.append(tail)
        return out

    def finish(self) -> tuple[list[str], list[dict]]:
        clean, actions = extract_actions(self._raw)
        marker = clean.find("[[")
        visible_end = marker if marker >= 0 else len(clean)
        if visible_end > self._visible_consumed:
            self._spoken_buffer += clean[self._visible_consumed:visible_end]
            self._visible_consumed = visible_end
        return self._drain(allow_tail=True), actions


# The agent asks for an action by ending its reply with a machine tag the caller never hears:
#   [[ACTION:log_order product="B10 black ink" quantity="2"]]
# The controller strips the tag from speech and stores it as a proposal. Only a separate explicit
# caller confirmation can run the validated, approval-gated toolkit write. Kept deliberately
# provider-neutral: plain streamed text, a strict parser, and the toolkit as the real gate.
_ACTION_TAG = re.compile(r"\[\[\s*ACTION\s*:\s*([a-zA-Z0-9_]+)\s*(.*?)\]\]", re.DOTALL)
_ACTION_FIELD = re.compile(r'([a-zA-Z0-9_]+)\s*=\s*"([^"]*)"')


def extract_actions(text: str) -> tuple[str, list[dict]]:
    """Pull any [[ACTION:...]] tags out of a reply.

    Returns (clean_text_without_tags, [{"key": str, "fields": {name: value}}, ...]). The clean
    text is what gets spoken; the actions are proposals awaiting caller confirmation. A malformed
    tag yields no fields and is still removed from spoken text, so a caller never hears one.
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
