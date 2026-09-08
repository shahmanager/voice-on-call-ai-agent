"""Allowlisted grounded tools for the Gemini Live S2S path — schemas + a fail-closed dispatcher.

Gemini is the conversation engine, not the database or the action authority (see
docs/S2S_FRIEND_HANDOFF.md). It may *propose* a function call; the voice application decides what
actually runs. This module is that boundary:

- `TOOL_SCHEMAS` — the ONLY functions Gemini is told about (read-only in Phase 1). Business writes
  (order/ticket) are Phase 2 and deliberately absent.
- `GroundedToolDispatcher.dispatch(name, args)` — validates the name against the allowlist, runs
  the real work through the tenant-scoped KB, and **fails closed**: a knowledge miss returns an
  explicit "not in the manuals" result, never an invented step or part number. A danger phrase in
  the caller's own words short-circuits to an escalation instruction before any lookup.

Kept free of `agent_runtime`/`ai_gateway` on purpose: the S2S path must not import Vantage business
infrastructure (handoff §5). It depends only on `oncall_kb` (stdlib + SQLite) and, for the optional
delegated diagnosis, the OpenAI-compatible `reasoner`.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Awaitable, Callable

import oncall_kb


class ToolDispatchError(ValueError):
    """The model proposed a call the voice application refuses to run."""


# Danger words in the caller's own speech override everything, model-independently — the same rule
# the cascade enforces. Kept local so the S2S path carries no dependency on the cascade brain.
_DANGER = re.compile(r"\b(burning|smoke|smell|spark|sparking|fire|shock|melting|leaking|leak)\b",
                     re.IGNORECASE)
_SAFETY_INSTRUCTION = ("Stop using the printer and unplug it from power right now. Please do not "
                       "touch it further — I am arranging for an engineer to help you safely.")


def danger_in(text: str) -> bool:
    """Whether the caller's words report a physical hazard (burning, smoke, sparks, leak)."""
    return bool(_DANGER.search(str(text or "")))


# --------------------------------------------------------------------------- tool declarations

# Plain JSON-schema dicts so this module has no pipecat dependency (gemini_live.py adapts them to
# the provider's FunctionSchema). Phase-1 = read-only knowledge + a grounded diagnosis; no writes.
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "search_printer_knowledge",
        "description": ("Look up a fact in the product manuals before stating any step, spec, error "
                        "code, or part. Call this for every technical claim. If it returns found=false, "
                        "tell the caller you do not have it and offer a specialist callback — never guess."),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "what to look up, in a few words"},
                "device_family": {"type": "string", "description": "the printer brand or family if known, e.g. 'logal'"},
                "error_code": {"type": "string", "description": "an error code if the caller read one"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "diagnose_printer",
        "description": ("Given a symptom and the model, retrieve the matching troubleshooting passage "
                        "and return the single next safe step, grounded in the manual. Use for a fault "
                        "('faded print', 'E-045', 'not switching on')."),
        "parameters": {
            "type": "object",
            "properties": {
                "symptom": {"type": "string"},
                "model": {"type": "string"},
            },
            "required": ["symptom"],
        },
    },
]

ALLOWED_TOOLS = frozenset(t["name"] for t in TOOL_SCHEMAS)


# Per-passage character cap. Every tool result is stored in the Gemini Live context for the REST
# of the call and re-billed on every subsequent turn, so passage length is a direct, recurring cost.
# 320 chars (~80 tokens) is enough for one grounded fact the agent reads aloud in a <40-word spoken
# reply; the old 600 was nearly double that and mostly padding the model never spoke. Measured on a
# real 4-minute call, tool results were the single fattest slice of the runaway context.
_PASSAGE_CHARS = 320


def _compact_passages(result: dict[str, Any], limit: int = 2) -> list[dict[str, str]]:
    """Trim a kb_search result to the few short, cited passages Gemini needs — nothing more."""
    out = []
    for row in (result.get("results") or [])[:limit]:
        body = str(row.get("body", "")).strip()
        out.append({"citation": str(row.get("citation", "")), "text": body[:_PASSAGE_CHARS]})
    return out


class GroundedToolDispatcher:
    """Runs the allowlisted tools against the tenant-scoped KB, failing closed on a miss.

    `reasoner_delegate` is an optional async callable for the expensive hidden diagnosis task
    (handoff §4). When absent, diagnose_printer returns the retrieved evidence directly — still
    grounded, just without the multi-step reasoner. Kept injectable so tests run offline.
    """

    def __init__(self, db_path: Path, *, tenant_id: str = "default", device_family: str = "",
                 reasoner_delegate: Callable[[dict, list], Awaitable[dict]] | None = None):
        self.db_path = Path(db_path)
        self.tenant_id = tenant_id
        self.device_family = device_family
        self._delegate = reasoner_delegate
        self.last_evidence_ids: list[str] = []

    async def dispatch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name not in ALLOWED_TOOLS:
            raise ToolDispatchError(f"tool {name!r} is not allowlisted")
        args = args or {}
        if name == "search_printer_knowledge":
            return self._search(args)
        return await self._diagnose(args)

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()
        if not query:
            raise ToolDispatchError("search_printer_knowledge needs a query")
        family = str(args.get("device_family") or self.device_family)
        result = oncall_kb.kb_search(self.db_path, query, tenant_id=self.tenant_id,
                                     device_family=family, error_code=str(args.get("error_code", "")),
                                     limit=3)
        if not result.get("found"):
            # Fail closed: no passage -> the model is told there is nothing, so it cannot invent one.
            return {"found": False,
                    "say": "That is not in the manuals I have. I can arrange a specialist callback."}
        passages = _compact_passages(result)
        self.last_evidence_ids = [p["citation"] for p in passages if p["citation"]]
        return {"found": True, "passages": passages, "evidence_ids": self.last_evidence_ids}

    async def _diagnose(self, args: dict[str, Any]) -> dict[str, Any]:
        symptom = str(args.get("symptom", "")).strip()
        if not symptom:
            raise ToolDispatchError("diagnose_printer needs a symptom")
        if danger_in(symptom):
            return {"found": True, "danger": True, "next_step": _SAFETY_INSTRUCTION,
                    "evidence_ids": []}
        model = str(args.get("model", ""))
        device = oncall_kb.resolve_device(self.db_path, model, tenant_id=self.tenant_id) if model else {"known": False}
        family = device.get("device_family", "") if device.get("known") else self.device_family
        retrieval = oncall_kb.kb_search(self.db_path, symptom, tenant_id=self.tenant_id,
                                        device_family=family, limit=3)
        if not retrieval.get("found"):
            return {"found": False,
                    "say": "I do not have a manual step for that. Let me arrange an engineer callback."}
        passages = _compact_passages(retrieval, limit=2)
        self.last_evidence_ids = [p["citation"] for p in passages if p["citation"]]
        if self._delegate is not None:
            state = {"symptom": symptom, "model": model, "device_family": family}
            assessment = await self._delegate(state, passages)
            assessment.setdefault("evidence_ids", self.last_evidence_ids)
            return assessment
        # No-delegate path: return ONLY the single next step, not the full passages array. Diagnose
        # previously returned both `passages` (2-3 items) AND `next_step` (a copy of passages[0]),
        # double-billing the same text into the permanent context. The agent speaks one step at a
        # time (persona rule), so one grounded step + its citations is all it needs to answer.
        return {"found": True, "evidence_ids": self.last_evidence_ids,
                "next_step": passages[0]["text"] if passages else ""}
