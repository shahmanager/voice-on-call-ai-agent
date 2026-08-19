"""Voice I/O boundary — speech-to-text and text-to-speech behind one swappable interface.

The brain (`oncall_engineer`) knows nothing about audio. This module is the seam between it
and whatever turns a caller's voice into text and its answer back into speech. Today that is
the Sarvam API (Saaras STT, Bulbul TTS), reached with the subscription key in the environment.
Tomorrow it is self-hosted VEXYL/AI4Bharat on the client's GPU box — and because callers reach
the brain through `transcribe()`/`synthesize()` and nothing else, that switch is a base-URL and
a provider name, not a rewrite. The same argument the model gateway makes for the LLM.

What stays true across providers:
  - the key lives in the process environment, never the database or the code (existing rule);
  - an unconfigured provider says so plainly and the caller degrades, it does not pretend;
  - audio is handled as bytes and never logged — a recording is personal data.

No `requests` dependency: the multipart upload is built by hand on `urllib`, keeping this to the
repository's stdlib-first stack.
"""

from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "https://api.sarvam.ai"
DEFAULT_STT_MODEL = "saaras:v3"
DEFAULT_TTS_MODEL = "bulbul:v2"        # v2 is stable; v3 is beta — pin the predictable one
MAX_TTS_CHARS = 1500
HTTP_TIMEOUT = 40


class VoiceError(RuntimeError):
    """The voice provider could not complete the request. Callers degrade or report it."""


class VoiceUnconfigured(VoiceError):
    """No voice provider key is set on this deployment."""


def _key() -> str:
    key = os.environ.get("SARVAM_API_KEY", "").strip()
    if not key:
        raise VoiceUnconfigured(
            "no SARVAM_API_KEY is configured; voice input/output is unavailable on this "
            "deployment (text still works)")
    return key


def _base_url() -> str:
    base = os.environ.get("SARVAM_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise VoiceError("SARVAM_BASE_URL must be an http(s) URL")
    return base


def provider_status() -> dict[str, Any]:
    """What the deployment will use for voice, if anything. Shown on the console."""
    configured = bool(os.environ.get("SARVAM_API_KEY", "").strip())
    return {
        "configured": configured,
        "provider": "sarvam" if configured else "none",
        "base_url": _base_url(),
        "stt_model": os.environ.get("SARVAM_STT_MODEL", DEFAULT_STT_MODEL) if configured else None,
        "tts_model": os.environ.get("SARVAM_TTS_MODEL", DEFAULT_TTS_MODEL) if configured else None,
        # A local base URL is a different privacy story (VEXYL on the client's box) and is
        # reported rather than inferred from a URL nobody reads.
        "local": _base_url().startswith(("http://127.0.0.1", "http://localhost")),
    }


# --------------------------------------------------------------------------- multipart


def _build_multipart(text_fields: dict[str, str], file_name: str, file_bytes: bytes,
                     file_field: str = "file", content_type: str = "audio/wav") -> tuple[bytes, str]:
    """Assemble a multipart/form-data body. os.urandom gives a boundary no payload will collide with."""
    boundary = "----VantageVoice" + os.urandom(12).hex()
    parts: list[bytes] = []
    for name, value in text_fields.items():
        parts.append(f"--{boundary}".encode())
        parts.append(f'Content-Disposition: form-data; name="{name}"'.encode())
        parts.append(b"")
        parts.append(str(value).encode())
    parts.append(f"--{boundary}".encode())
    parts.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{file_name}"'.encode())
    parts.append(f"Content-Type: {content_type}".encode())
    parts.append(b"")
    parts.append(file_bytes)
    parts.append(f"--{boundary}--".encode())
    parts.append(b"")
    return b"\r\n".join(parts), boundary


def _post(url: str, data: bytes, headers: dict[str, str]) -> dict[str, Any]:
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            raw = response.read(8_000_000)
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:300]
        raise VoiceError(f"voice provider returned HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise VoiceError(f"voice provider unreachable: {error}") from error
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as error:
        raise VoiceError("voice provider returned a non-JSON response") from error
    if not isinstance(parsed, dict):
        raise VoiceError("voice provider returned an unexpected shape")
    return parsed


# --------------------------------------------------------------------------- STT


def transcribe(audio_bytes: bytes, *, language: str = "en-IN", model: str | None = None,
               file_name: str = "audio.wav", content_type: str = "audio/wav") -> dict[str, Any]:
    """Audio in, text out. Saaras via the Sarvam API today; VEXYL on-box tomorrow.

    `language` may be a BCP-47 code or "unknown" to let the model auto-detect — useful when a
    caller code-switches and you do not know the language before they speak.
    """
    if not audio_bytes:
        raise VoiceError("no audio was supplied to transcribe")
    key = _key()
    model = model or os.environ.get("SARVAM_STT_MODEL", DEFAULT_STT_MODEL)
    body, boundary = _build_multipart(
        {"model": model, "language_code": language}, file_name, audio_bytes,
        content_type=content_type)
    parsed = _post(
        f"{_base_url()}/speech-to-text", body,
        {"api-subscription-key": key,
         "Content-Type": f"multipart/form-data; boundary={boundary}"})
    transcript = str(parsed.get("transcript", "")).strip()
    return {
        "transcript": transcript,
        "language_code": parsed.get("language_code") or language,
        "provider": "sarvam",
        "model": model,
        "request_id": parsed.get("request_id"),
    }


# --------------------------------------------------------------------------- TTS


def translate(text: str, *, target_language: str, source_language: str = "en-IN",
              model: str | None = None) -> dict[str, Any]:
    """Translate one short string so the caller can hear the grounded answer in their language.

    The brain answers in English (the manuals are English); this turns that answer into Hindi
    (or another Indic language) before Bulbul speaks it, and turns a Hindi question back into
    English before the brain searches. Same provider boundary as STT/TTS — swappable later.
    """
    clean = str(text).strip()[:1500]
    if not clean:
        return {"text": "", "provider": "sarvam"}
    if target_language == source_language:
        return {"text": clean, "provider": "sarvam"}
    key = _key()
    payload: dict[str, Any] = {
        "input": clean, "source_language_code": source_language,
        "target_language_code": target_language}
    model = model or os.environ.get("SARVAM_TRANSLATE_MODEL", "").strip()
    if model:
        payload["model"] = model
    parsed = _post(f"{_base_url()}/translate", json.dumps(payload).encode("utf-8"),
                   {"api-subscription-key": key, "Content-Type": "application/json"})
    return {"text": str(parsed.get("translated_text", "")).strip() or clean, "provider": "sarvam"}


def synthesize(text: str, *, language: str = "en-IN", model: str | None = None,
               speaker: str | None = None) -> dict[str, Any]:
    """Text in, WAV bytes out. Bulbul via the Sarvam API today; VEXYL on-box tomorrow."""
    clean = str(text).strip()[:MAX_TTS_CHARS]
    if not clean:
        raise VoiceError("no text was supplied to synthesize")
    key = _key()
    model = model or os.environ.get("SARVAM_TTS_MODEL", DEFAULT_TTS_MODEL)
    payload: dict[str, Any] = {"text": clean, "target_language_code": language, "model": model}
    speaker = speaker or os.environ.get("SARVAM_TTS_SPEAKER", "").strip()
    if speaker:
        payload["speaker"] = speaker
    parsed = _post(
        f"{_base_url()}/text-to-speech",
        json.dumps(payload).encode("utf-8"),
        {"api-subscription-key": key, "Content-Type": "application/json"})
    audios = parsed.get("audios")
    if not isinstance(audios, list) or not audios:
        raise VoiceError("voice provider returned no audio")
    try:
        audio = base64.b64decode(audios[0])
    except (ValueError, TypeError) as error:
        raise VoiceError("voice provider returned undecodable audio") from error
    return {
        "audio": audio,                       # raw WAV bytes
        "audio_b64": audios[0],               # as returned, for a JSON response to a browser
        "provider": "sarvam",
        "model": model,
        "request_id": parsed.get("request_id"),
    }
