"""Local standalone replacement for the Vantage platform's `ai_gateway`.

WHY THIS FILE EXISTS
--------------------
`src/oncall_engineer.py` imports `chat_text` and `provider_status` from the Vantage platform
(`../launch_sprint/service_ops_demo/`), which is not part of this repository. This module
reimplements that boundary so the brain runs standalone.

THE ONE RULE THIS FILE ENFORCES
-------------------------------
**With no key configured, it degrades deterministically and SAYS SO.** It returns the caller's
`fallback` text with `mode="deterministic"`. It never fabricates model output and never
silently pretends a model ran. Every caller reads `mode` to badge the reply honestly, and the
Call Simulator shows that badge on screen.

Provider config matches `src/reasoner.py` exactly (same env vars, same defaults), so the
turn-based path and the streaming path can never drift onto different models.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Same table as reasoner.py — one place to add a provider, two paths that stay in sync.
_PROVIDERS: dict[str, tuple[str, str, str, str]] = {
    # name:        (default base url,                                        key env,             model env,          default model)
    "openrouter": ("https://openrouter.ai/api/v1",                           "OPENROUTER_API_KEY", "OPENROUTER_MODEL", "google/gemini-2.5-flash-lite"),
    "nvidia":     ("https://integrate.api.nvidia.com/v1",                    "NVIDIA_API_KEY",     "NVIDIA_MODEL",     "meta/llama-3.1-8b-instruct"),
    "gemini":     ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY",    "GEMINI_MODEL",     "gemini-3.5-flash-lite"),
    "local":      ("http://127.0.0.1:8000/v1",                               "LOCAL_LLM_API_KEY",  "LOCAL_LLM_MODEL",  "Qwen3-8B-AWQ"),
}

# A spoken reply is two sentences. The fast tier is not a cost compromise, it is a latency
# requirement: measured 2-minute timeouts on free 120B/550B models proved a bigger model is a
# luxury a live voice call cannot afford (see docs/PROGRESS_ONCALL.md, P1 lesson 2).
_TIER_TIMEOUTS = {"fast": 12.0, "standard": 25.0, "write": 45.0}


def _provider_name() -> str:
    name = str(os.environ.get("ONCALL_REASONER_PROVIDER", "openrouter")).lower().strip()
    return name if name in _PROVIDERS else "openrouter"


def _resolve(name: str) -> dict[str, str]:
    default_base, key_env, model_env, default_model = _PROVIDERS[name]
    base = os.environ.get(f"{name.upper()}_BASE_URL", default_base).rstrip("/")
    return {"provider": name, "base_url": base,
            "api_key": os.environ.get(key_env, "").strip(),
            "model": (os.environ.get(model_env, "").strip() or default_model)[:160]}


def _is_configured(cfg: dict[str, str]) -> bool:
    # A local server needs no key; every hosted provider does.
    return bool(cfg["model"] and (cfg["api_key"] or cfg["provider"] == "local"))


def _check_url(cfg: dict[str, str]) -> None:
    """HTTPS everywhere, with one exception: a loopback local model may use plain HTTP."""
    parsed = urllib.parse.urlparse(cfg["base_url"])
    loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if parsed.scheme == "https":
        return
    if cfg["provider"] == "local" and parsed.scheme == "http" and loopback:
        return
    raise ValueError("LLM base URL must use HTTPS; only a loopback local model may use HTTP")


def provider_status() -> dict[str, Any]:
    """Report configuration WITHOUT leaking the key. `configured` gates every model call."""
    cfg = _resolve(_provider_name())
    return {
        "configured": _is_configured(cfg),
        "provider": cfg["provider"],
        "model": cfg["model"],
        "base_url": cfg["base_url"],
        "has_key": bool(cfg["api_key"]),
        "fallbacks": [n for n in _fallback_chain() if n != cfg["provider"]],
    }


def _fallback_chain() -> list[str]:
    """Ordered provider list: the primary, then each configured fallback."""
    primary = _provider_name()
    raw = os.environ.get("ONCALL_REASONER_FALLBACKS", "")
    chain = [primary]
    for name in (n.strip().lower() for n in raw.split(",")):
        if name in _PROVIDERS and name not in chain:
            chain.append(name)
    return chain


def chat_text(system: str, user: str, *, tier: str = "fast", max_tokens: int = 180,
              fallback: str = "", temperature: float = 0.4) -> dict[str, Any]:
    """One non-streaming chat completion, or an honest deterministic degrade.

    Returns `{"text", "mode", "provider", "model", "error"}` where **mode** is the contract:

      * `"model"`         — a real model produced this text.
      * `"deterministic"` — no provider was configured, or every provider failed. The text is
                            the caller's `fallback`, and the caller badges it as such.

    Callers MUST read `mode`. `oncall_engineer._compose_reply` does exactly this, so a
    rate-limited free tier degrades to a grounded canned line that is visibly labelled rather
    than a fabricated answer presented as the model's.
    """
    timeout = _TIER_TIMEOUTS.get(tier, _TIER_TIMEOUTS["fast"])
    errors: list[str] = []

    for name in _fallback_chain():
        cfg = _resolve(name)
        if not _is_configured(cfg):
            continue
        try:
            _check_url(cfg)
            text = _post_chat(cfg, system, user, max_tokens=max_tokens,
                              temperature=temperature, timeout=timeout)
        except Exception as exc:                # try the next provider, never repeat a reply
            errors.append(f"{name}: {type(exc).__name__}")
            continue
        if text.strip():
            return {"text": text.strip(), "mode": "model", "provider": name,
                    "model": cfg["model"], "error": ""}
        errors.append(f"{name}: empty completion")

    return {"text": fallback, "mode": "deterministic", "provider": "",
            "model": "", "error": "; ".join(errors) or "no provider configured"}


def _post_chat(cfg: dict[str, str], system: str, user: str, *, max_tokens: int,
               temperature: float, timeout: float) -> str:
    """One OpenAI-compatible /chat/completions call on urllib — no `requests` dependency."""
    body = json.dumps({
        "model": cfg["model"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "max_tokens": int(max_tokens),
        "temperature": float(temperature),
        "stream": False,
    }).encode("utf-8")

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    if cfg["provider"] == "openrouter":
        headers["HTTP-Referer"] = os.environ.get("OPENROUTER_SITE_URL", "https://vantage.local")
        headers["X-Title"] = "Voice On-Call AI Agent"

    request = urllib.request.Request(
        f"{cfg['base_url']}/chat/completions", data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8"))

    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return str(message.get("content") or "")
