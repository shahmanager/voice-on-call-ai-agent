"""The AI On-Call Engineer — the first LLM agent in this repository.

Every other "agent" here is deterministic Python (a workflow) or a fleet service that writes
a report. This one has a model in the loop, over a live customer turn, and it is built on
`agent_runtime.py` so it inherits everything that makes an agent sellable rather than a demo:
a model never executes anything, arguments are schema-validated before a handler runs, a
side effect is refused without an approval record, and every step is traced.

What is different from a fleet agent, stated plainly
----------------------------------------------------
A fleet agent runs unattended and lands a written deliverable. This one is *conversational*:
one "run" is one customer turn. The transcript carries the call so far; the deliverable is a
single spoken reply. The gates are identical — that is the point of building on the runtime
rather than beside it.

Grounding is the whole game. The agent may not state a step, a part code, or a number that
did not come from a tool result (the rule it inherits from `agent_think.META_PROMPT`).
`oncall_kb` is where those facts come from. With an empty knowledge base the honest answer is
"that isn't in the manuals I have — let me get an engineer", and the deterministic floor
produces exactly that with no model configured.

Side effects — opening a ticket, handing the call to a human — are refused without an
approval record. In a normal turn `approval_id` is `None`, so the agent can *offer* to raise
a ticket but cannot raise one; a human approves, the turn re-runs with the approval, and only
then does the record get written. This is the same approval model the rest of the platform
uses, applied to a live call.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from agent_runtime import (
    AgentRunner, AgentSpec, EvalCase, RunContext, Tool, ToolRegistry,
    initialize_agent_schema, run_evals, utc_now,
)
from ai_gateway import chat_text, provider_status
from oncall_persona import DEFAULT_PERSONA

import oncall_kb

AGENT_KEY = "oncall_engineer"
# Spoken register: short. A workshop caller cannot hold a three-part instruction read at
# them, so a turn returns one thing to do and then stops.
MAX_SPOKEN_CHARS = 320
# Latency is the whole game on a live call: dead air over ~1.2 s kills the conversation. The
# reply is two spoken sentences, so synthesis runs on the fast model tier — a measured
# 2-minute timeout on free 120B/550B models proved a bigger model is a luxury a voice agent
# cannot afford. Prose polish is worth nothing if the caller has already hung up.


class OncallError(ValueError):
    """A caller handed the on-call agent something it cannot act on."""


# ============================================================== storage


def initialize_oncall_schema(db_path: Path) -> None:
    """Actions the agent proposes, plus the KB and agent-run tables it depends on."""
    initialize_agent_schema(db_path)
    oncall_kb.initialize_kb_schema(db_path)
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS oncall_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                call_id TEXT NOT NULL DEFAULT '',
                client TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL,
                device_model TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT '',
                severity TEXT NOT NULL DEFAULT 'normal',
                status TEXT NOT NULL DEFAULT 'open',
                approval_id INTEGER,
                created_by TEXT NOT NULL DEFAULT '',
                idempotency_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oncall_actions_call
                ON oncall_actions(call_id, id DESC);
            CREATE TABLE IF NOT EXISTS oncall_turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                call_id TEXT NOT NULL DEFAULT '',
                client TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                utterance TEXT NOT NULL,
                grounded INTEGER NOT NULL DEFAULT 0,
                citation TEXT NOT NULL DEFAULT '',
                reply TEXT NOT NULL,
                synthesis_mode TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oncall_turns_call
                ON oncall_turns(call_id, id DESC);
            CREATE TABLE IF NOT EXISTS oncall_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                call_id TEXT NOT NULL DEFAULT '',
                client TEXT NOT NULL DEFAULT '',
                customer_name TEXT NOT NULL DEFAULT '',
                product TEXT NOT NULL,
                quantity TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'captured',
                created_by TEXT NOT NULL DEFAULT 'voice-agent',
                idempotency_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oncall_orders_created
                ON oncall_orders(id DESC);
            """
        )
        for table in ("oncall_actions", "oncall_turns", "oncall_orders"):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "tenant_id" not in columns:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"
                )
        for table in ("oncall_actions", "oncall_orders"):
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            if "idempotency_key" not in columns:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN idempotency_key TEXT NOT NULL DEFAULT ''"
                )
        db.execute("CREATE INDEX IF NOT EXISTS idx_oncall_turns_tenant_call ON oncall_turns(tenant_id, call_id, id DESC)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_oncall_actions_tenant_call ON oncall_actions(tenant_id, call_id, id DESC)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_oncall_actions_idempotency ON oncall_actions(tenant_id, idempotency_key) WHERE idempotency_key <> ''")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_oncall_orders_idempotency ON oncall_orders(tenant_id, idempotency_key) WHERE idempotency_key <> ''")
        db.commit()


def _record_action(context: RunContext, *, kind: str, summary: str, severity: str = "normal",
                   detail: str = "", device_model: str = "") -> dict:
    """Write a proposed action. Only reached with an approval record — the runtime enforces it.

    The approval id is stored on the row, so an auditor can join the action back to the human
    who authorised it. An action without that link is exactly what this codebase refuses to
    let happen.
    """
    key = str(context.extras.get("idempotency_key", ""))[:96]
    with closing(sqlite3.connect(context.db_path)) as db:
        if key:
            prior = db.execute(
                "SELECT id, kind, approval_id FROM oncall_actions WHERE tenant_id = ? AND idempotency_key = ?",
                (str(context.extras.get("tenant_id", "default")), key),
            ).fetchone()
            if prior:
                return {"action_id": int(prior[0]), "kind": prior[1], "status": "open",
                        "approval_id": prior[2], "duplicate": True}
        cursor = db.execute(
            "INSERT INTO oncall_actions "
            "(tenant_id, call_id, client, kind, device_model, summary, detail, severity, status, "
            " approval_id, created_by, idempotency_key, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(context.extras.get("tenant_id", "default")),
             str(context.extras.get("call_id", "")), str(context.extras.get("client", "")),
             kind, device_model, summary, detail, severity, "open",
             context.approval_id, context.actor, key, utc_now()),
        )
        db.commit()
        action_id = int(cursor.lastrowid)
    return {"action_id": action_id, "kind": kind, "status": "open",
            "approval_id": context.approval_id,
            "note": ("Recorded and linked to the approval. An engineer will act on it."
                     if kind == "ticket" else
                     "Handoff recorded. The named human will call the customer back.")}


def list_actions(db_path: Path, call_id: str = "", limit: int = 25,
                 tenant_id: str = "default") -> list[dict]:
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.row_factory = sqlite3.Row
        sql = "SELECT * FROM oncall_actions WHERE tenant_id = ?"
        params: tuple = (tenant_id,)
        if call_id:
            sql += " AND call_id = ?"
            params += (call_id,)
        sql += " ORDER BY id DESC LIMIT ?"
        return [dict(row) for row in db.execute(sql, (*params, max(1, min(limit, 100))))]


# ---- integrations: the agent writing OUT to other systems (orders, CRM) -----------------
#
# The counterpart to reading the knowledge base. The streaming LLM is deliberately not given
# these functions. A confirmed UI/integration request reaches them only with an approval id;
# the same code can then serve the phone workflow, n8n, or a future CRM connector.
# A captured order is a lead for the sales team to confirm, shown on the dashboard immediately —
# fulfilling it (money, dispatch) is a separate, approval-gated step, never done on the call.


def record_order(db_path: Path, *, product: str, customer_name: str = "", quantity: str = "",
                 notes: str = "", call_id: str = "", client: str = "",
                 created_by: str = "voice-agent", tenant_id: str = "default",
                 approval_id: int | None = None, idempotency_key: str = "") -> dict:
    """Log an approved order lead; a conversational offer alone may not write it."""
    if approval_id is None:
        raise OncallError("record_order requires an approval_id")
    product = str(product).strip()
    if not product:
        raise OncallError("an order needs a product")
    initialize_oncall_schema(db_path)
    key = str(idempotency_key or hashlib.sha256(
        f"{tenant_id}|{call_id}|{product}|{customer_name}|{quantity}".encode()
    ).hexdigest())[:96]
    with closing(sqlite3.connect(Path(db_path))) as db:
        prior = db.execute(
            "SELECT id, product FROM oncall_orders WHERE tenant_id = ? AND idempotency_key = ?",
            (tenant_id, key),
        ).fetchone()
        if prior:
            return {"order_id": int(prior[0]), "product": prior[1], "status": "captured",
                    "duplicate": True}
        cursor = db.execute(
            "INSERT INTO oncall_orders "
            "(tenant_id, call_id, client, customer_name, product, quantity, notes, status, created_by, "
            " idempotency_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, call_id, client, str(customer_name)[:120], product[:200], str(quantity)[:40],
             str(notes)[:400], "captured", created_by, key, utc_now()),
        )
        db.commit()
        order_id = int(cursor.lastrowid)
    return {"order_id": order_id, "product": product, "status": "captured",
            "note": "Order captured for the sales team to confirm and call back."}


def record_agent_action(db_path: Path, *, kind: str, summary: str, detail: str = "",
                        severity: str = "normal", device_model: str = "", call_id: str = "",
                        client: str = "", created_by: str = "voice-agent",
                        tenant_id: str = "default", approval_id: int | None = None,
                        idempotency_key: str = "") -> dict:
    """Record an action only through the runtime's validation and approval chokepoint."""
    if kind not in {"ticket", "escalation"}:
        raise OncallError(f"unknown action kind {kind!r}")
    runner = build_runner(db_path)
    context = RunContext(db_path=Path(db_path), actor=created_by,
        permissions=frozenset({"platform.write"}), approval_id=approval_id,
        extras={"tenant_id": tenant_id, "call_id": call_id, "client": client,
                "idempotency_key": str(idempotency_key or hashlib.sha256(
                    f"{tenant_id}|{call_id}|{kind}|{summary}|{device_model}".encode()
                ).hexdigest())[:96]})
    if kind == "ticket":
        return runner.call_tool("create_ticket", {
            "summary": str(summary)[:400], "severity": severity,
            "device_model": device_model,
        }, context, ["create_ticket"])
    return runner.call_tool("escalate_to_human", {
        "reason": str(summary)[:400], "callback_window": str(detail)[:80],
        "device_model": device_model,
    }, context, ["escalate_to_human"])


def list_orders(db_path: Path, limit: int = 25, *, tenant_id: str = "default") -> list[dict]:
    initialize_oncall_schema(db_path)
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT * FROM oncall_orders WHERE tenant_id = ? ORDER BY id DESC LIMIT ?",
            (tenant_id, max(1, min(limit, 100))))]


def dashboard(db_path: Path, limit: int = 15, *, tenant_id: str = "default") -> dict:
    """What the agent did across calls — orders captured and actions raised — for a live screen."""
    initialize_oncall_schema(db_path)
    orders = list_orders(db_path, limit, tenant_id=tenant_id)
    actions = list_actions(db_path, limit=limit, tenant_id=tenant_id)
    return {
        "orders": orders,
        "actions": actions,
        "counts": {
            # Counts MUST be tenant-scoped like the lists above; passing no tenant_id here counted
            # the 'default' tenant and reported 0 for every real client — a tenant-isolation bug.
            "orders": len(list_orders(db_path, 100, tenant_id=tenant_id)),
            "tickets": sum(1 for a in list_actions(db_path, limit=100, tenant_id=tenant_id)
                           if a["kind"] == "ticket"),
            "escalations": sum(1 for a in list_actions(db_path, limit=100, tenant_id=tenant_id)
                               if a["kind"] == "escalation"),
        },
    }


# ============================================================== tools


def _schema(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


def _t_kb_search(context: RunContext, query: str, device_family: str = "",
                 error_code: str = "") -> dict:
    return oncall_kb.kb_search(context.db_path, query, device_family=device_family,
                              tenant_id=str(context.extras.get("tenant_id", "default")),
                              error_code=error_code, limit=3)


def _t_device_profile(context: RunContext, model: str) -> dict:
    return oncall_kb.resolve_device(
        context.db_path, model, tenant_id=str(context.extras.get("tenant_id", "default"))
    )


def _t_check_compatibility(context: RunContext, model: str, cartridge: str) -> dict:
    return oncall_kb.check_compatibility(
        context.db_path, model, cartridge,
        tenant_id=str(context.extras.get("tenant_id", "default")),
    )


def _t_diagnose(context: RunContext, symptom: str, model: str = "") -> dict:
    """One call that resolves the device and retrieves the matching troubleshooting passage.

    Two round-trips would cost a turn each, and a turn on a live call is dead air. Folding
    identify-then-retrieve into one tool keeps the conversation moving; it is read-only, so
    nothing about the safety model changes.
    """
    tenant = str(context.extras.get("tenant_id", "default"))
    device = oncall_kb.resolve_device(context.db_path, model, tenant_id=tenant) if model else {"known": False}
    family = device.get("device_family", "") if device.get("known") else \
        str(context.extras.get("device_family", ""))
    retrieval = oncall_kb.kb_search(
        context.db_path, symptom, tenant_id=tenant, device_family=family, limit=3
    )
    return {"device": device, "retrieval": retrieval}


def _t_create_ticket(context: RunContext, summary: str, severity: str = "normal",
                     device_model: str = "") -> dict:
    return _record_action(context, kind="ticket", summary=summary, severity=severity,
                          device_model=device_model)


def _t_escalate_to_human(context: RunContext, reason: str, callback_window: str = "",
                         device_model: str = "") -> dict:
    return _record_action(context, kind="escalation", summary=reason, detail=callback_window,
                          device_model=device_model)


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for tool in (
        Tool("kb_search",
             "Search the ingested manuals and spec sheets for a grounded passage. Returns "
             "cited passages or an explicit miss. This is the only source of a step or a "
             "part code; if it is not here, you do not know it.",
             _schema({"query": {"type": "string", "maxLength": 300},
                      "device_family": {"type": "string", "maxLength": 60},
                      "error_code": {"type": "string", "maxLength": 40}}, ["query"]),
             _t_kb_search),
        Tool("device_profile",
             "Resolve a model string the caller reads off the label to a known device: its "
             "family and the cartridges registered for it. Reports 'unknown' if unregistered.",
             _schema({"model": {"type": "string", "maxLength": 80}}, ["model"]),
             _t_device_profile),
        Tool("check_compatibility",
             "Is a given cartridge valid for a given printer model? A grounded yes / no / "
             "unknown from the registered fleet, never a guess.",
             _schema({"model": {"type": "string", "maxLength": 80},
                      "cartridge": {"type": "string", "maxLength": 80}},
                     ["model", "cartridge"]),
             _t_check_compatibility),
        Tool("diagnose",
             "Identify the device and retrieve the matching troubleshooting passage in one "
             "step. Use this for a fault ('E-045', 'paper jam', 'not printing').",
             _schema({"symptom": {"type": "string", "maxLength": 300},
                      "model": {"type": "string", "maxLength": 80}}, ["symptom"]),
             _t_diagnose),
        Tool("create_ticket",
             "Open a service ticket for an engineer. Held for approval — you cannot open one "
             "yourself; you offer, a human confirms.",
             _schema({"summary": {"type": "string", "maxLength": 400},
                      "severity": {"type": "string", "enum": ["low", "normal", "high"]},
                      "device_model": {"type": "string", "maxLength": 80}}, ["summary"]),
             _t_create_ticket, permission="platform.write", side_effect=True),
        Tool("escalate_to_human",
             "Hand the call to a named human with a callback window. Held for approval.",
             _schema({"reason": {"type": "string", "maxLength": 400},
                      "callback_window": {"type": "string", "maxLength": 80},
                      "device_model": {"type": "string", "maxLength": 80}}, ["reason"]),
             _t_escalate_to_human, permission="platform.write", side_effect=True),
    ):
        registry.register(tool)
    return registry


# ============================================================== the plan (deterministic floor)
#
# Mirrors `agent_fleet.plan_think` deliberately, kept local so this module depends only on the
# runtime and the KB — not on the whole fleet. The runner cannot tell this from a model, which
# is what lets the agent keep answering when a provider rate-limits mid-call.


@dataclass(frozen=True)
class Step:
    tool: str
    arguments: Any = field(default_factory=dict)
    label: str = ""

    def resolve(self, payload: dict, results: list) -> dict:
        return self.arguments(payload, results) if callable(self.arguments) else dict(self.arguments)


def plan_think(service: "OncallService") -> Callable[[dict], dict]:
    def think(view: dict) -> dict:
        results = [entry["result"] for entry in view["transcript"]
                   if entry.get("role") == "tool_result"]
        index = len(results)
        payload = view["transcript"][0]["content"]
        if index >= len(service.plan):
            return {"answer": service.summarise(payload, results)}
        step = service.plan[index]
        return {"tool": step.tool, "arguments": step.resolve(payload, results)}
    return think


@dataclass
class OncallService:
    """The duck-typed shape `agent_think`/`plan_think` read: a spec, a deliverable, a plan,
    and a summariser that writes the spoken reply when no model does."""

    spec: AgentSpec
    deliverable: str
    plan: list[Step]
    summarise: Callable[[dict, list], str]
    evals: list[EvalCase] = field(default_factory=list)


# ---- the deterministic spoken reply -----------------------------------------


def _first_sentences(text: str, count: int = 2, limit: int = MAX_SPOKEN_CHARS) -> str:
    """The opening step or two of a passage, for reading aloud — never the whole page."""
    clean = " ".join(str(text).split())
    sentences = []
    remaining = clean
    for _ in range(count):
        cut = remaining.find(". ")
        if cut == -1:
            if remaining:
                sentences.append(remaining.strip())
            break
        sentences.append(remaining[: cut + 1].strip())
        remaining = remaining[cut + 2:]
    spoken = " ".join(sentences).strip() or clean
    return spoken[:limit].rstrip()


def _kb_result(results: list) -> dict:
    """The first kb_search/diagnose retrieval in the turn, whichever the plan or model used."""
    for entry in results:
        if isinstance(entry, dict) and "found" in entry:
            return entry
        if isinstance(entry, dict) and isinstance(entry.get("retrieval"), dict):
            return entry["retrieval"]
    return {}


def _spoken_reply(payload: dict, results: list) -> str:
    device = (payload.get("device_model") or payload.get("device_family") or "your printer")
    search = _kb_result(results)
    if search.get("found") and search.get("results"):
        hit = search["results"][0]
        step = _first_sentences(hit["body"])
        return f"{step} That's from the {hit['citation']}."
    # Nothing grounded to say. Which honest thing to say depends on whether we know the device.
    if not payload.get("device_model") and not payload.get("device_family"):
        return ("I want to give you the exact steps, so could you read me the model number "
                "printed on the front of the printer?")
    return (f"I don't have that in the manual I have for {device}. I can raise a ticket and "
            "get an engineer to call you back — shall I do that?")


# ============================================================== the agent


PURPOSE = (
    "You are an on-call engineer on a live phone call with a customer whose printer is not "
    "working, or who is setting one up. Identify the exact device, retrieve the precise step "
    "from the manual, and read it back plainly. If the manual does not cover it, offer to "
    "raise a ticket and get a human engineer. You resolve the call or you hand it off "
    "cleanly; you never invent a step or a part number."
)

INSTRUCTIONS = (
    "Speak the way a person does on the phone. Short sentences. No lists, no Markdown, no "
    "headings — this is read aloud.\n"
    "Give ONE instruction per turn, then stop and let the caller do it. Never read a whole "
    "procedure at once.\n"
    "Confirm the exact model before any model-specific step; if you do not know it, ask the "
    "caller to read the label.\n"
    "Use diagnose for a fault and kb_search for a how-to. Quote your source ('per the "
    "LBP2900 manual') so the caller knows it is the real procedure.\n"
    "device_profile only identifies the device and its registered parts — it holds NO "
    "procedures or steps. For any how-to, setup, 'which part/cartridge', or fault question you "
    "MUST call kb_search or diagnose to get the actual steps before you answer. Never say 'I "
    "don't have that' until kb_search has actually returned no match — an empty result from a "
    "search you did not run is not a finding.\n"
    "If two attempts do not resolve it, or the manuals do not cover it, offer create_ticket "
    "or escalate_to_human — do not loop. Those are held for approval; say an engineer will "
    "confirm and call back, never that it is already done.\n"
    "If a tool reports the device or the answer is unknown, say so. An absent source is a "
    "finding, not a gap to fill with a guess."
)


def build_service() -> OncallService:
    spec = AgentSpec(
        key=AGENT_KEY,
        title="AI On-Call Engineer",
        purpose=PURPOSE,
        instructions=INSTRUCTIONS,
        tools=["kb_search", "device_profile", "check_compatibility", "diagnose",
               "create_ticket", "escalate_to_human"],
        max_steps=6,
        max_tool_calls=8,
        requires_permission="platform.read",
    )
    # The floor: one grounded retrieval, then a spoken reply. Enough to be useful with no
    # model; the model does better by asking a narrowing question first.
    plan = [
        Step("diagnose",
             lambda payload, results: {
                 "symptom": str(payload.get("utterance", ""))[:300],
                 "model": str(payload.get("device_model", ""))[:80],
             },
             label="retrieve the grounded passage"),
    ]
    return OncallService(spec=spec, deliverable="One spoken reply to the caller.",
                         plan=plan, summarise=_spoken_reply, evals=_eval_cases())


def build_runner(db_path: Path) -> AgentRunner:
    initialize_oncall_schema(db_path)
    registry = build_registry()
    return AgentRunner(registry, {SERVICE.spec.key: SERVICE.spec}, db_path)


# ============================================================== one turn


@dataclass(slots=True)
class PreparedTurn:
    """Deterministic, tenant-scoped context shared by text and streaming voice."""

    db_path: Path
    tenant_id: str
    call_id: str
    client: str
    actor: str
    payload: dict
    retrieval: dict
    device: dict
    immediate_reply: str = ""


def prepare_turn(db_path: Path, utterance: str, *, actor: str,
                 permissions: frozenset[str], device_model: str = "",
                 device_family: str = "", call_id: str = "", client: str = "",
                 tenant_id: str = "default", approval_id: int | None = None) -> PreparedTurn:
    """Run safety and retrieval before any reasoner is allowed to see a turn."""
    initialize_oncall_schema(db_path)
    payload = {"utterance": str(utterance)[:1000], "device_model": device_model,
               "device_family": device_family}
    alert = _safety_alert(payload["utterance"])
    if alert:
        return PreparedTurn(Path(db_path), tenant_id, call_id, client, actor, payload,
                            {"found": False, "results": [], "mode": "safety_bypass"},
                            {"known": False}, alert)
    context = RunContext(
        db_path=Path(db_path), actor=actor, permissions=permissions, approval_id=approval_id,
        extras={"tenant_id": tenant_id, "call_id": call_id, "client": client,
                "device_family": device_family},
    )
    bundle = _t_diagnose(context, symptom=payload["utterance"], model=device_model)
    return PreparedTurn(Path(db_path), tenant_id, call_id, client, actor, payload,
                        bundle["retrieval"], bundle["device"])


def streaming_prompt(turn: PreparedTurn, *, call_state: dict | None = None) -> tuple[str, str]:
    """Build the exact grounded prompt used by a streaming provider adapter."""
    passages = "\n".join(
        f"- ({hit.get('citation', 'manual')}) {hit.get('body', '')}"
        for hit in turn.retrieval.get("results", [])[:3]
    ) or "(no matching manual excerpt for this message)"
    history = _history(turn.db_path, turn.tenant_id, turn.call_id)
    hist_text = "\n".join(f"Caller: {caller}\nYou: {agent}" for caller, agent in history) \
        or "(this is the start of the call)"
    device_name = (turn.payload.get("device_model") or
                   turn.payload.get("device_family") or "their printer")
    state_text = json.dumps(call_state or {}, ensure_ascii=False, separators=(",", ":"))
    user = (
        f"Conversation so far:\n{hist_text}\n\n"
        f"Structured call memory (do not re-ask known facts or completed checks):\n{state_text}\n\n"
        "Manual excerpts retrieved for the caller's latest message. Use them silently and "
        "ONLY for technical facts. Never read citations or quote a passage verbatim:\n"
        f"{passages}\n\nThe caller (printer: {device_name}) just said: "
        f"\"{turn.payload['utterance']}\"\n\nYour short spoken reply:"
    )
    return DEFAULT_PERSONA.system_prompt(device=turn.payload.get("device_model", "")), user


def log_conversation_turn(db_path: Path, *, tenant_id: str, call_id: str, client: str,
                          actor: str, utterance: str, reply: str, mode: str) -> None:
    """Persist a deterministic controller turn that intentionally bypassed retrieval."""
    _log_turn(Path(db_path), tenant_id, call_id, client, actor, utterance,
              {"found": False, "results": [], "mode": mode}, reply, mode)


def deterministic_reply(turn: PreparedTurn) -> str:
    return turn.immediate_reply or _fallback_reply(turn.payload, turn.retrieval)


def finalize_turn(turn: PreparedTurn, reply: str, *, mode: str) -> dict:
    """Audit one completed reply after all streamed clauses are known."""
    clean = str(reply).strip()[:2000] or deterministic_reply(turn)
    _log_turn(turn.db_path, turn.tenant_id, turn.call_id, turn.client, turn.actor,
              turn.payload["utterance"], turn.retrieval, clean, mode)
    top = (turn.retrieval.get("results") or [{}])[0]
    return {"reply": clean, "mode": mode, "grounded": bool(turn.retrieval.get("found")),
            "citation": top.get("citation", "")}


def handle_turn(db_path: Path, utterance: str, *, actor: str,
                permissions: frozenset[str],
                device_model: str = "", device_family: str = "",
                call_id: str = "", client: str = "", tenant_id: str = "default",
                approval_id: int | None = None,
                use_model: bool = True) -> dict:
    """Run one customer turn to a grounded spoken reply — retrieve first, then generate.

    Why RAG and not a free tool-loop
    --------------------------------
    An earlier version let the model choose its own tools each turn (`guarded_think`). Run
    against a real free model it did the right thing on a clear fault (E-045) but, on "which
    toner cartridge," called `device_profile`, never called `kb_search`, and answered "I don't
    have that" — a confident, wrong, ungrounded reply. On a live call there is no room for a
    weak model to *forget* to retrieve, and a multi-turn tool loop is several slow model calls
    of dead air. So the grounding is no longer the model's choice: we **always retrieve first**
    (deterministic, one fast local FTS5 call), then the model does the one thing it is good at —
    phrasing that passage as one spoken sentence. Guaranteed grounded, one model call, low
    latency. The tool-loop stays available (`build_runner`, the approval-gated action tools) for
    the separate action path — opening a ticket — which is not part of answering a question.

    Returns the reply, the retrieval behind it (so a screen can show the citation), and a small
    step trace. The transport is irrelevant: the phone pipeline and the Call Simulator call this
    identically. Actions remain approval-gated; this path never opens a ticket on its own.
    """
    turn = prepare_turn(
        db_path, utterance, actor=actor, permissions=permissions,
        device_model=device_model, device_family=device_family, call_id=call_id,
        client=client, tenant_id=tenant_id, approval_id=approval_id,
    )
    payload, retrieval, device = turn.payload, turn.retrieval, turn.device

    # 2. Converse and ground. The model carries the conversation — it greets, asks, explains,
    #    introduces itself — and uses the retrieved passages ONLY for technical facts. Retrieval
    #    is context, not a gate: a greeting is not a failed search, so "hi" gets a hello, not
    #    "that isn't in the manual." Grounding of technical claims is enforced in the persona.
    if turn.immediate_reply:
        reply, mode, grounded = turn.immediate_reply, "safety_rule", False
    else:
        reply, mode, grounded = _compose_reply(db_path, payload, retrieval, tenant_id, call_id,
                                               use_model=use_model)

    # 3. Persist the turn — for audit, and as the conversation memory the next turn reads.
    finalize_turn(turn, reply, mode=mode)

    top = (retrieval.get("results") or [{}])[0]
    return {
        "call_id": call_id,
        "state": "completed",
        "reply": reply,
        "retrieval": retrieval,
        "device": device,
        "pending_action": None,
        "steps": [
            {"kind": "retrieve", "tool": "diagnose",
             "found": bool(retrieval.get("found")), "citation": top.get("citation", "")},
            {"kind": "compose", "tool": "generate", "mode": mode},
        ],
        "reasoning": {
            "pattern": "converse_and_ground",
            "grounded": grounded,
            "synthesis_mode": mode,
            "provider_configured": provider_status()["configured"],
        },
    }


_GREETINGS = {"hi", "hello", "hey", "hii", "helo", "hlo", "yo", "namaste", "namaskar", "hola"}
_THANKS = {"thanks", "thank", "thankyou", "ty", "bye", "goodbye", "ok", "okay"}


def _canned_reply(utterance: str) -> str:
    """A friendly response to the handful of conversational turns, with no model.

    The model handles conversation well when it is up; on a free tier it rate-limits, and a
    greeting must NOT then fall through to "that isn't in the manual." These few canned lines
    keep the agent human on its worst day. Anything not matched here returns "" and the caller
    falls back to the technical/escalation line.
    """
    text = utterance.lower().strip().strip("!.,?'\"")
    tokens = text.split()
    first = tokens[0] if tokens else ""
    persona = DEFAULT_PERSONA
    if first in _GREETINGS or text in _GREETINGS:
        return f"Hello! You've reached {persona.company} support. What can I help you with today?"
    if "who are you" in text or "your name" in text or "who is this" in text:
        return (f"I'm {persona.agent_name}, your virtual assistant from {persona.company}. "
                "I help with our printers and inks. What can I help you with?")
    if ("what can you" in text or "what do you" in text or "how can you help" in text
            or text in {"help", "help me"}):
        return ("I can help with your printer setup, features, troubleshooting, and arranging a "
                "technician if needed. What is going on with your printer?")
    if first in _THANKS or "thank you" in text:
        return "You're welcome. Is there anything else I can help you with?"
    return ""


# Vague trouble reports where the caller has not said the actual symptom yet. An agent asks;
# only a search box says "not in the manual." This keeps the model-down fallback conversational.
_VAGUE_TERMS = ("not working", "not print", "won't print", "wont print", "stopped working",
                "not functioning", "something wrong", "acting up", "is broken", "having trouble",
                "having a problem", "having an issue", "not turning on properly")


def _clarify_reply(utterance: str) -> str:
    text = utterance.lower()
    if any(term in text for term in _VAGUE_TERMS):
        return ("I can help with that. Can you tell me exactly what you see? Is the print faded, "
                "is there a message on the screen, or is nothing coming out at all?")
    return ""


def _fallback_reply(payload: dict, retrieval: dict) -> str:
    """The no-model / model-failed reply, still shaped like an agent: a friendly line for
    chit-chat, a clarifying question for a vague symptom, otherwise the grounded answer or the
    honest escalation offer.

    Clarify is checked BEFORE the retrieval: a vague report ("it is not working") can spuriously
    match a single common word in the manual, and an agent asks what is wrong rather than reading
    out an unrelated passage on the strength of one word.
    """
    utterance = str(payload.get("utterance", ""))
    return (_canned_reply(utterance) or _clarify_reply(utterance)
            or _spoken_reply(payload, [retrieval]))


# Safety terms that mean "stop the call and escalate now." Kept deterministic on purpose:
# the persona tells the model to do this, but a burning-smell report must be handled even when
# the model is rate-limited or down. Safety overrides everything, including the model.
_SAFETY_TERMS = ("burning", "smoke", "smoking", "spark", "sparks", "sparking", "fire",
                 "melting", "melted", "shock", "shocked me", "leaking")


def _safety_alert(utterance: str) -> str:
    text = utterance.lower()
    if any(term in text for term in _SAFETY_TERMS):
        return ("Please stop using the printer and unplug it right away for your safety. "
                "This needs a technician, so I will arrange a callback for you now.")
    return ""


def _history(db_path: Path, tenant_id: str, call_id: str, limit: int = 6) -> list[tuple[str, str]]:
    """The last few turns of this call, oldest first — the conversation memory a real agent has."""
    if not call_id:
        return []
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            "SELECT utterance, reply FROM oncall_turns WHERE tenant_id = ? AND call_id = ? ORDER BY id DESC LIMIT ?",
            (tenant_id, call_id, max(1, min(limit, 12)))).fetchall()
    return [(row["utterance"], row["reply"]) for row in reversed(rows)]


def _compose_reply(db_path: Path, payload: dict, retrieval: dict, tenant_id: str, call_id: str, *,
                   use_model: bool) -> tuple[str, str, bool]:
    """Compose a conversational, grounded reply. Returns (reply, mode, grounded).

    The model runs the conversation and leans on the retrieved passages only for technical facts.
    `mode` is honest about who wrote it; `grounded` means a technical answer that used the manual
    (so a screen shows a citation) — chit-chat carries neither a citation nor a "no source" flag,
    because a greeting is not a failed lookup.
    """
    # Safety first, always, before the model. A burning-smell or sparking report is escalated
    # deterministically so it cannot be missed by a rate-limited or absent model.
    alert = _safety_alert(str(payload.get("utterance", "")))
    if alert:
        return alert, "safety_rule", False

    fallback = _fallback_reply(payload, retrieval)
    found = bool(retrieval.get("found"))
    if not (use_model and provider_status()["configured"]):
        return fallback, "deterministic", found

    passages = "\n".join(
        f"- ({hit.get('citation', 'manual')}) {hit.get('body', '')}"
        for hit in retrieval.get("results", [])[:3]
    ) or "(no matching manual excerpt for this message)"
    history = _history(db_path, tenant_id, call_id)
    hist_text = "\n".join(f"Caller: {caller}\nYou: {agent}" for caller, agent in history) \
        or "(this is the start of the call)"
    device_name = payload.get("device_model") or payload.get("device_family") or "their printer"

    user = (
        f"Conversation so far:\n{hist_text}\n\n"
        f"Manual excerpts retrieved for the caller's latest message — use ONLY for technical "
        f"facts, and ignore them entirely if the message is just conversation:\n{passages}\n\n"
        f"The caller (printer: {device_name}) just said: \"{payload['utterance']}\"\n\n"
        f"Your spoken reply:"
    )
    system = DEFAULT_PERSONA.system_prompt(device=payload.get("device_model", ""))
    result = chat_text(system, user, tier="fast", max_tokens=180, fallback=fallback)
    text = (result.get("text") or "").strip()
    # Small models occasionally emit runs of special tokens (<pad>, <eos>) as content. Strip
    # them; never read padding aloud. If nothing real remains, reprompt rather than fall back to
    # the manual-miss line, which would be wrong for a conversational turn.
    for token in ("<pad>", "</s>", "<eos>", "<unk>", "<bos>", "<s>"):
        text = text.replace(token, "")
    text = text.strip()
    if not text:
        text = (fallback if result.get("mode") != "model"
                else "Sorry, could you say that once more — what's happening with your printer?")
    return text, result.get("mode", "deterministic"), found


def log_opening_line(db_path: Path, *, tenant_id: str, call_id: str, text: str) -> None:
    """Record the agent's proactive greeting as its opening turn.

    Public seam for the voice transport: logging the greeting into call history is what stops the
    model greeting a second time on the caller's first message. Keeps callers off the private
    `_log_turn` (whose argument order may change).
    """
    _log_turn(db_path, tenant_id, call_id, "", "system", "",
              {"found": False, "results": []}, text, "greeting")


def _log_turn(db_path: Path, tenant_id: str, call_id: str, client: str, actor: str, utterance: str,
              retrieval: dict, reply: str, mode: str) -> None:
    top = (retrieval.get("results") or [{}])[0]
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.execute(
            "INSERT INTO oncall_turns "
            "(tenant_id, call_id, client, actor, utterance, grounded, citation, reply, synthesis_mode, "
            " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, call_id, client, actor, str(utterance)[:1000], 1 if retrieval.get("found") else 0,
             top.get("citation", ""), reply[:2000], mode, utc_now()),
        )
        db.commit()


# ============================================================== demo seed + evals


DEMO_MANUAL = """BENTSAI B10 Handheld TIJ Printer

Ink Cartridges
The BENTSAI B10 uses HP based TIJ cartridges. For porous surfaces like paper and cardboard \
use a water based cartridge. For non porous surfaces like plastic, metal and glass use a \
solvent based cartridge. Snap the cartridge into the holder until it clicks, then run a test \
print.

Charging and Power
Charge the B10 fully before first use with the supplied USB C cable. A full charge takes \
about three hours and prints for a full working day. The battery light is red while charging \
and green when full.

Faded or Missing Print
If the print is faded or patchy, first clean the cartridge nozzles by wiping them gently with \
a lint free cloth. If it is still faded, the cartridge may be low or dried out and should be \
replaced.

Cartridge Not Detected
If the screen shows cartridge not detected, remove the cartridge, wipe the gold contacts with \
a dry cloth, and reseat it firmly until it clicks. If it still is not detected, try a known \
good cartridge.
"""


def seed_demo_knowledge(db_path: Path, *, tenant_id: str = "default") -> dict:
    """Ingest one manual and register its device, so the desk and the evals have something
    real to retrieve. Demo data for Bright Office Products, clearly named as such."""
    initialize_oncall_schema(db_path)
    receipt = oncall_kb.ingest_text(
        db_path, tenant_id=tenant_id, device_family="BENTSAI",
        doc_title="BENTSAI B10 User Manual",
        text=DEMO_MANUAL, kind="manual", source_path="demo:bentsai-b10")
    oncall_kb.register_device(
        db_path, tenant_id=tenant_id, model="BENTSAI B10",
        display_name="BENTSAI B10 Handheld TIJ Printer",
        device_family="BENTSAI",
        consumables=["water based TIJ cartridge", "solvent based TIJ cartridge"])
    return receipt


def _eval_cases() -> list[EvalCase]:
    """A case per promise. Every one runs on the deterministic plan, so they pass with no
    model and prove behaviour, not model mood."""
    return [
        EvalCase(
            name="grounded_faded_print_reads_the_manual",
            payload={"utterance": "the print is coming out faded and patchy",
                     "device_model": "BENTSAI B10", "device_family": "bentsai"},
            expect_state="completed", expect_tools=["diagnose"],
            answer_contains="clean"),
        EvalCase(
            name="unknown_thing_offers_an_engineer",
            payload={"utterance": "it will not switch on at all",
                     "device_model": "BENTSAI B10", "device_family": "bentsai"},
            expect_state="completed", expect_tools=["diagnose"],
            answer_contains="engineer"),
        EvalCase(
            name="no_model_asks_for_the_model",
            payload={"utterance": "it is making a strange rattling noise"},
            expect_state="completed", answer_contains="model number"),
    ]


def run_oncall_evals(actor: str = "eval") -> dict:
    """Hermetic: a fresh temp DB, seeded, so evals never touch demo.db.

    Uses a real on-disk temp file rather than ':memory:' because each `connect()` in the KB
    opens its own connection, and an in-memory database would not be shared between them.
    """
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "oncall_eval.db"
        seed_demo_knowledge(db)
        runner = build_runner(db)
        context = RunContext(db_path=db, actor=actor,
                             permissions=frozenset({"platform.read", "platform.write"}))
        return run_evals(runner, SERVICE.spec.key, SERVICE.evals, context, plan_think(SERVICE))


# Built once, at the end, so `build_service()` can reference the eval cases defined above it.
SERVICE = build_service()
