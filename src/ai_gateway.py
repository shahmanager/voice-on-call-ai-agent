from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import quote


MAX_FACTS_CHARACTERS = 8_000
MAX_RESPONSE_CHARACTERS = 6_000
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
Transport = Callable[[str, dict[str, str], dict[str, Any], int], dict[str, Any]]


DEFAULT_OPENROUTER_MODEL = "nvidia/nemotron-3-super-120b-a12b:free"
DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"

# OpenRouter model ids carry a vendor prefix and an optional ":free" variant tag, neither of
# which the Gemini pattern allows. Both patterns exist to keep an id out of a URL path
# unless we put it there.
OPENROUTER_MODEL_PATTERN = re.compile(r"^[A-Za-z0-9._/-]{1,80}(:[A-Za-z0-9-]{1,20})?$")


def provider_status() -> dict[str, Any]:
    """Which model provider this deployment will actually use, if any.

    OpenRouter wins when both are set: it is the one that can be pointed at a self-hosted
    or on-prem model later without touching this file. The order is a deliberate choice,
    not an accident of which key was read first.
    """
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

    if openrouter_key:
        model = os.environ.get("OPENROUTER_MODEL", DEFAULT_OPENROUTER_MODEL).strip()
        if not OPENROUTER_MODEL_PATTERN.fullmatch(model):
            model = DEFAULT_OPENROUTER_MODEL
        provider = "openrouter"
    elif gemini_key:
        model = os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip()
        if not MODEL_PATTERN.fullmatch(model):
            model = DEFAULT_GEMINI_MODEL
        provider = "gemini"
    else:
        model, provider = None, "deterministic"

    configured = provider != "deterministic"
    return {
        "active_provider": provider,
        "configured": configured,
        "model": model if configured else None,
        "model_reasoning": "available" if configured else "not_configured",
        "workflow_runtime": "available",
        "fallback": "deterministic_business_logic",
    }


def _http_transport(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout: int,
) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status != 200:
            raise RuntimeError("The model provider returned an unsuccessful response")
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise RuntimeError("The model provider response exceeded the size limit")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("The model provider returned an invalid response")
    return parsed


SYSTEM_INSTRUCTION = (
    "You are a business operations writer for an Indian company. Use only the supplied "
    "facts. Do not invent records, outcomes, people, commitments, or actions. "
    "Do not claim that a draft was sent. Be concise and operational. "
    # A model left to itself renders bare numbers as dollars. A cash brief that says $28m
    # instead of Rs 2.8 crore is worse than no brief -- the owner stops trusting the page.
    "All amounts are Indian rupees: write them with the rupee sign and Indian digit "
    "grouping (Rs 27,99,950), never as dollars, and never convert a figure. "
    # Caught in a live run: the model wrote "down from previous period" with no prior
    # period in the facts. A comparison nobody can check is the fastest way to lose an
    # owner's trust in the whole page.
    "Never state a trend, comparison, or change over time unless the facts contain the "
    "earlier figure. If they do not, describe only the present position."
)


def _openrouter_text(payload: dict[str, Any]) -> str:
    """Parse an OpenAI-shaped chat completion.

    OpenRouter answers HTTP 200 with an `error` object when an upstream model refuses or
    is rate limited, so a 200 is not on its own a success -- the same trap Tally sets.
    """
    if isinstance(payload.get("error"), dict):
        raise RuntimeError(str(payload["error"].get("message", "the model provider refused")))
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("The model provider returned no answer")
    choice = choices[0]
    message = choice.get("message") or {}
    text = str(message.get("content") or "").strip()
    if not text:
        # Measured against qwen3:4b on Ollama: a reasoning model spends the whole
        # max_tokens budget inside its thinking block and returns empty content with
        # finish_reason "length". "returned no text" alone sent three separate
        # investigations down the wrong path -- the reason has to travel with the error.
        reason = str(choice.get("finish_reason") or "unknown")
        thinking = message.get("reasoning") or message.get("reasoning_content") or ""
        hint = (" It spent the token budget on reasoning; raise max_tokens or use a "
                "non-reasoning model." if thinking or reason == "length" else "")
        raise RuntimeError(f"The model returned no text (finish_reason={reason}).{hint}")
    return text[:MAX_RESPONSE_CHARACTERS]


def _response_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise RuntimeError("The model provider returned no answer")
    content = candidates[0].get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    text_parts = [
        part.get("text", "")
        for part in parts
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    text = "\n".join(part.strip() for part in text_parts if part.strip()).strip()
    if not text:
        raise RuntimeError("The model provider returned no text")
    return text[:MAX_RESPONSE_CHARACTERS]


# --------------------------------------------------------------------------- model routing


class ModelUnavailable(RuntimeError):
    """The provider could not answer. Callers decide whether to degrade or stop."""


class ModelOutputInvalid(ModelUnavailable):
    """The provider answered, but not in the shape the caller requires.

    Separate from its parent because the two need different responses: an unreachable
    provider will not be fixed by asking again in the same second, while a model that wrote
    prose instead of JSON very often gets it right when told so. Small models fail this way
    constantly, and treating it as an outage is what makes them look unusable.
    """


# Not every step needs the same model. Classification and routing are the workloads where a
# small model matches a large one at a fraction of the cost, and they are most of what an
# agent actually does. Naming the tiers here means an agent declares intent ("this step is
# classification") and the deployment decides which weights serve it -- including a local
# one, since every tier resolves through the same OpenAI-compatible call.
MODEL_TIERS = ("fast", "balanced", "deep")

TIER_ENV = {
    "fast": "VANTAGE_MODEL_FAST",
    "balanced": "VANTAGE_MODEL_BALANCED",
    "deep": "VANTAGE_MODEL_DEEP",
}

# Free OpenRouter defaults, confirmed available on 1 August 2026. A deployment that wants a
# local model overrides the tier variable and OPENROUTER_BASE_URL; nothing else changes.
TIER_DEFAULTS = {
    "fast": "google/gemma-4-26b-a4b-it:free",
    "balanced": "nvidia/nemotron-3-super-120b-a12b:free",
    "deep": "nvidia/nemotron-3-ultra-550b-a55b:free",
}


def model_for_tier(tier: str) -> str:
    """Resolve a tier to a concrete model id.

    An unknown tier is a programming error and is refused rather than silently served by
    the default -- a step that asked for `deep` and quietly got a 4B model would produce
    plausible rubbish nobody could account for.
    """
    if tier not in MODEL_TIERS:
        raise ValueError(f"unknown model tier {tier!r}; expected one of {MODEL_TIERS}")
    configured = os.environ.get(TIER_ENV[tier], "").strip()
    if configured and OPENROUTER_MODEL_PATTERN.fullmatch(configured):
        return configured
    explicit = os.environ.get("OPENROUTER_MODEL", "").strip()
    if explicit and OPENROUTER_MODEL_PATTERN.fullmatch(explicit):
        return explicit
    return TIER_DEFAULTS[tier]


def routing_status() -> dict[str, Any]:
    """What the deployment will actually call, per tier. Shown on the agent console."""
    provider = provider_status()
    base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
    return {
        **provider,
        "base_url": base,
        # A local endpoint is a materially different privacy and cost story, so it is
        # reported rather than inferred from a URL nobody reads.
        "local": bool(LOCAL_HOST.match(base)),
        "timeout_seconds": chat_timeout(base),
        "tiers": {tier: model_for_tier(tier) for tier in MODEL_TIERS} if provider["configured"] else {},
    }


HOSTED_TIMEOUT_SECONDS = 60
# A model on the client's own CPU is slow and has no rate limit; a hosted one is fast and
# does. Measured: qwen3:4b on this box takes over a minute per turn, so the hosted timeout
# reported every local run as a transport failure and the first eval concluded "the
# provider refused" about a provider that was working fine and still thinking.
LOCAL_TIMEOUT_SECONDS = 600
LOCAL_HOST = re.compile(r"^https?://(127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\])")


def chat_timeout(base_url: str) -> int:
    configured = os.environ.get("VANTAGE_MODEL_TIMEOUT", "").strip()
    if configured.isdigit() and 5 <= int(configured) <= 3600:
        return int(configured)
    return LOCAL_TIMEOUT_SECONDS if LOCAL_HOST.match(base_url) else HOSTED_TIMEOUT_SECONDS


def chat_json(system: str, user: str, *, tier: str = "balanced", max_tokens: int = 900,
              temperature: float = 0.0, transport: Transport | None = None) -> dict[str, Any]:
    """One chat turn that must come back as a JSON object.

    Used by the agent loop to get a tool decision. Deliberately separate from
    `generate_grounded_text`, which writes prose and degrades to a fallback: a malformed
    decision has no safe fallback, so this raises and the caller decides.

    Small models fence their JSON in Markdown and add a sentence of preamble no matter what
    the prompt says. Repairing that here, once, is cheaper and more honest than pretending
    it does not happen -- and it is precisely what makes an SLM usable in this position.
    """
    status = provider_status()
    if not status["configured"]:
        raise ModelUnavailable("no model provider is configured on this deployment")
    if status["active_provider"] != "openrouter":
        raise ModelUnavailable(
            f"tool-calling requires the OpenAI-compatible path; active provider is "
            f"{status['active_provider']}")

    model = model_for_tier(tier)
    base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
    if not base.startswith(("http://", "https://")):
        raise ValueError("OPENROUTER_BASE_URL must be an http(s) URL")

    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
        # Honoured by the hosted models we default to and ignored by others, which is why
        # the repair below is not optional.
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ.get('OPENROUTER_API_KEY', '').strip()}",
        "HTTP-Referer": os.environ.get("OPENROUTER_SITE_URL", "https://vantage.local"),
        "X-Title": "Voice On-Call AI Agent",
    }

    try:
        response = (transport or _http_transport)(f"{base}/chat/completions", headers, body,
                                                  chat_timeout(base))
        text = _openrouter_text(response)
    except (TimeoutError, OSError, RuntimeError, ValueError, json.JSONDecodeError,
            urllib.error.HTTPError, urllib.error.URLError) as failure:
        raise ModelUnavailable(str(failure)[:300]) from failure

    decision = extract_json_object(text)
    if decision is None:
        raise ModelOutputInvalid(f"the model did not return a JSON object: {text[:200]}")
    return {"decision": decision, "model": str(response.get("model") or model), "raw": text[:2000]}


def chat_text(system: str, user: str, *, tier: str = "fast", max_tokens: int = 300,
              temperature: float = 0.3, transport: Transport | None = None,
              fallback: str = "") -> dict[str, Any]:
    """One free-text chat turn with a caller-supplied system prompt, for conversational replies.

    `generate_grounded_text` carries a fixed business-writer system prompt and `chat_json` must
    return JSON; a voice agent needs neither — it needs to greet, ask, and explain in its own
    persona and get prose back. This degrades to `fallback` when no model can answer, so the
    agent stays conversational with a model and still says something sensible without one. The
    mode is honest: `model` only when a model actually wrote it.
    """
    status = provider_status()
    if not status["configured"] or status["active_provider"] != "openrouter":
        return {"text": fallback, "mode": "deterministic", "model": status.get("model")}

    model = model_for_tier(tier)
    base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ.get('OPENROUTER_API_KEY', '').strip()}",
        "HTTP-Referer": os.environ.get("OPENROUTER_SITE_URL", "https://vantage.local"),
        "X-Title": "Voice On-Call AI Agent",
    }
    try:
        response = (transport or _http_transport)(f"{base}/chat/completions", headers, body,
                                                  chat_timeout(base))
        text = _openrouter_text(response)
        return {"text": text, "mode": "model", "model": str(response.get("model") or model)}
    except (TimeoutError, OSError, RuntimeError, ValueError, json.JSONDecodeError,
            urllib.error.HTTPError, urllib.error.URLError) as failure:
        return {"text": fallback, "mode": "deterministic_fallback", "model": model,
                "detail": str(failure)[:200]}


FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Recover a JSON object from a model's answer, or return None.

    Three attempts, cheapest first: parse it; unwrap a Markdown fence; take the outermost
    balanced braces. Returning None rather than a guess matters -- a partially parsed tool
    call is how an agent ends up invoking something nobody asked for.
    """
    stripped = text.strip()

    # If the whole reply is valid JSON, that is the answer -- object or not. A well-formed
    # array is a contract violation, not a formatting artefact, and digging an object out of
    # it would silently pick one of several tool calls the model asked for. Ask again
    # instead of guessing which one it meant.
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        pass
    else:
        return parsed if isinstance(parsed, dict) else None

    # Only now, with the reply not valid JSON at all, try to recover an object from it.
    candidates = []
    fenced = FENCE.search(text)
    if fenced:
        candidates.append(fenced.group(1).strip())
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def _openrouter_completion(task: str, facts_json: str, fallback: str, model: str,
                           transport: Transport | None) -> dict[str, Any]:
    """OpenRouter, the OpenAI-compatible path.

    This is the provider that matters strategically: the same request shape reaches a
    hosted frontier model, a hosted small model, or a local Ollama/vLLM endpoint. Moving a
    client from a shared API to a model on their own hardware becomes a base-URL change,
    not a rewrite -- which is the whole argument for owning this boundary.
    """
    base = os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1").strip()
    if not base.startswith(("http://", "https://")):
        raise ValueError("OPENROUTER_BASE_URL must be an http(s) URL")

    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_INSTRUCTION},
            {"role": "user", "content": f"Task: {task}\nGrounded facts (JSON): {facts_json}"},
        ],
        "temperature": 0.1,
        "max_tokens": 1200,
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ.get('OPENROUTER_API_KEY', '').strip()}",
        # OpenRouter attributes traffic with these; they are not credentials.
        "HTTP-Referer": os.environ.get("OPENROUTER_SITE_URL", "https://vantage.local"),
        "X-Title": "Voice On-Call AI Agent",
    }
    try:
        response = (transport or _http_transport)(f"{base}/chat/completions", headers, body, 45)
        return {
            "text": _openrouter_text(response),
            "mode": "model",
            "provider": "openrouter",
            "model": str(response.get("model") or model),
            "response_id": str(response.get("id", ""))[:160] or None,
        }
    except (
        TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        json.JSONDecodeError,
        urllib.error.HTTPError,
        urllib.error.URLError,
    ) as failure:
        # A failed model call degrades to the computed summary rather than failing the run.
        # The mode says `deterministic_fallback`, never `model`, so the deliverable cannot
        # claim reasoning that did not happen.
        return {
            "text": fallback,
            "mode": "deterministic_fallback",
            "provider": "openrouter",
            "model": model,
            "response_id": None,
            "detail": f"The configured model could not complete this run: {failure}"[:400],
        }


def generate_grounded_text(
    task: str,
    facts: dict[str, Any],
    deterministic_fallback: str,
    *,
    transport: Transport | None = None,
) -> dict[str, Any]:
    clean_task = re.sub(r"\s+", " ", str(task).strip())[:240]
    fallback = str(deterministic_fallback).strip()[:MAX_RESPONSE_CHARACTERS]
    if not clean_task:
        raise ValueError("AI task is required")
    if not fallback:
        raise ValueError("A deterministic fallback is required")
    status = provider_status()
    if not status["configured"]:
        return {
            "text": fallback,
            "mode": "deterministic",
            "provider": "local_business_logic",
            "model": None,
            "response_id": None,
        }

    model = status["model"]
    facts_json = json.dumps(facts, ensure_ascii=False, separators=(",", ":"))
    if len(facts_json) > MAX_FACTS_CHARACTERS:
        raise ValueError("Grounding facts exceed the model context boundary")

    if status["active_provider"] == "openrouter":
        return _openrouter_completion(clean_task, facts_json, fallback, model, transport)

    token = os.environ.get("GEMINI_API_KEY", "").strip()
    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        f"{quote(model, safe='')}:generateContent"
    )
    # Google documents generateContent with system instructions and bounded contents here:
    # https://ai.google.dev/api/generate-content
    body = {
        "systemInstruction": {
            "parts": [
                {
                    "text": (
                        "You are a business operations writer. Use only the supplied facts. "
                        "Do not invent records, outcomes, people, commitments, or actions. "
                        "Do not claim that a draft was sent. Be concise and operational."
                    )
                }
            ]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": f"Task: {clean_task}\nGrounded facts (JSON): {facts_json}"
                    }
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1200,
        },
    }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": token,
    }
    try:
        response = (transport or _http_transport)(url, headers, body, 20)
        return {
            "text": _response_text(response),
            "mode": "model",
            "provider": "gemini",
            "model": model,
            "response_id": str(response.get("responseId", ""))[:160] or None,
        }
    except (
        TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        json.JSONDecodeError,
        urllib.error.HTTPError,
        urllib.error.URLError,
    ):
        return {
            "text": fallback,
            "mode": "deterministic_fallback",
            "provider": "gemini",
            "model": model,
            "response_id": None,
            "detail": "The configured model could not complete this run.",
        }


def augment_operator_result(
    query: str,
    operator_result: dict[str, Any],
    *,
    transport: Transport | None = None,
) -> dict[str, Any]:
    fallback = str(operator_result.get("answer", "")).strip()
    if not fallback:
        raise ValueError("Operator result requires an answer")
    facts = {
        "intent": operator_result.get("intent"),
        "title": operator_result.get("title"),
        "verified_answer": fallback,
        "records": [
            {
                key: record.get(key)
                for key in ("kind", "ref", "title", "subtitle", "status", "amount")
                if key in record
            }
            for record in operator_result.get("records", [])[:20]
            if isinstance(record, dict)
        ],
        "evidence": [
            {
                key: evidence.get(key)
                for key in ("source", "ref", "label", "excerpt")
                if key in evidence
            }
            for evidence in operator_result.get("evidence", [])[:20]
            if isinstance(evidence, dict)
        ],
        "approval_control": (
            {
                "status": operator_result["approval"].get("status"),
                "risk": operator_result["approval"].get("risk"),
            }
            if isinstance(operator_result.get("approval"), dict)
            else None
        ),
    }
    synthesis = generate_grounded_text(
        (
            f"Answer this company-operations question: {str(query).strip()[:500]}. "
            "Use the verified answer and cited records only. If an approval exists, say "
            "the action is prepared and not executed."
        ),
        facts,
        fallback,
        transport=transport,
    )
    augmented = dict(operator_result)
    augmented["answer"] = synthesis["text"]
    augmented["runtime"] = {
        "planning_mode": "deterministic_tool_registry",
        "synthesis_mode": synthesis["mode"],
        "provider": synthesis["provider"],
        "model": synthesis.get("model"),
        "response_id": synthesis.get("response_id"),
    }
    return augmented

