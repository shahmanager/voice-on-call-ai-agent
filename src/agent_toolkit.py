"""Customizable agent action toolkit — the tools the agent uses to log work to the dashboard.

WHY THIS EXISTS
---------------
The agent must *do* things, not just talk: capture an order, raise a service ticket, schedule a
callback, log a complaint. Different clients need different actions, so this module makes the
set of actions **data, not code** — a client declares what the agent may log (fields, whether it
is a side effect) in its manifest, and neither the agent nor the dashboard changes.

ONE BACKEND, TWO CALLERS
------------------------
This module is the single source of truth for agent actions. Both callers go through it:
  * the **agent** (voice/text) calls `log_action(...)` in-process — transactional, no network hop,
    because it runs on the same box and SQLite file as the dashboard;
  * the **dashboard** UI calls it over the platform HTTP API (`/api/v1/oncall/action`,
    `/toolkit`, `/dashboard`) — the same API is the seam if the dashboard is ever hosted apart.

ROUTING
-------
Known targets (`order`, `ticket`, `escalation`) route to the already-tested
`oncall_engineer.record_order` / `record_agent_action` writers, so existing dashboards and the
approval + idempotency guarantees keep working unchanged. Any client-defined target persists to a
generic `oncall_records` table — a new action type needs **no schema migration**.

SAFETY
------
Side-effect actions require an `approval_id`: on a screen that is a human clicking confirm; on a
call it is the caller's explicit "yes". The gate is enforced here for generic records and by the
underlying writers for order/ticket/escalation — never by the model. `bool` is rejected where a
number is expected (a subclass-of-int trap this codebase has been bitten by twice).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_runtime import ApprovalRequired, utc_now
import oncall_engineer


class ToolkitError(ValueError):
    """An action definition or payload violated the toolkit contract."""


# --------------------------------------------------------------------------- action definitions


@dataclass(frozen=True)
class Field:
    """One field the agent (or a dispatcher) fills to perform an action."""

    name: str
    label: str = ""
    type: str = "text"            # text | number | choice
    required: bool = False
    choices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.type not in {"text", "number", "choice"}:
            raise ToolkitError(f"unsupported field type {self.type!r}")
        object.__setattr__(self, "label", self.label or self.name.replace("_", " ").title())

    def coerce(self, value: Any) -> Any:
        """Validate and normalize one value, or raise. Returns '' for an absent optional field."""
        if value is None or value == "":
            if self.required:
                raise ToolkitError(f"{self.label} is required")
            return ""
        if self.type == "number":
            # bool is a subclass of int; a checkbox must never satisfy a numeric field.
            if isinstance(value, bool):
                raise ToolkitError(f"{self.label} must be a number, not a boolean")
            try:
                number = float(value)
            except (TypeError, ValueError) as exc:
                raise ToolkitError(f"{self.label} must be a number") from exc
            return int(number) if number.is_integer() else number
        text = str(value).strip()[:400]
        if self.type == "choice" and self.choices and text not in self.choices:
            raise ToolkitError(f"{self.label} must be one of: {', '.join(self.choices)}")
        return text

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "label": self.label, "type": self.type,
                "required": self.required, "choices": list(self.choices)}


@dataclass(frozen=True)
class ActionType:
    """A thing the agent can log. `target` decides where it is written."""

    key: str
    label: str
    description: str
    fields: tuple[Field, ...]
    side_effect: bool = True
    target: str = "record"        # order | ticket | escalation | record

    def __post_init__(self) -> None:
        if self.target not in {"order", "ticket", "escalation", "record"}:
            raise ToolkitError(f"unsupported target {self.target!r} for action {self.key!r}")

    def validate(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Coerce a raw payload to a clean one, enforcing required fields and types."""
        clean: dict[str, Any] = {}
        for f in self.fields:
            value = f.coerce(payload.get(f.name))
            if value != "":
                clean[f.name] = value
        for f in self.fields:
            if f.required and f.name not in clean:
                raise ToolkitError(f"{f.label} is required")
        return clean

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "description": self.description,
                "side_effect": self.side_effect, "target": self.target,
                "fields": [f.as_dict() for f in self.fields]}

    def tool_schema(self) -> dict[str, Any]:
        """JSON-Schema properties for exposing this action as a model/agent tool."""
        props: dict[str, Any] = {}
        required: list[str] = []
        for f in self.fields:
            spec: dict[str, Any] = {"type": "number" if f.type == "number" else "string",
                                    "description": f.label}
            if f.type == "choice" and f.choices:
                spec["enum"] = list(f.choices)
            props[f.name] = spec
            if f.required:
                required.append(f.name)
        return {"type": "object", "properties": props, "required": required,
                "additionalProperties": False}


# The out-of-the-box set. A client overrides or extends this via its manifest (see from_config).
DEFAULT_ACTIONS: tuple[ActionType, ...] = (
    ActionType(
        "log_order", "Log an order", "Capture a product order or sales lead for the sales team.",
        # quantity is text, not number: on a call it arrives spoken ("two", "a dozen") as often
        # as a digit, and the order is a sales lead a human confirms — not an arithmetic field.
        (Field("product", required=True), Field("quantity", type="text"),
         Field("customer_name"), Field("notes")),
        side_effect=True, target="order"),
    ActionType(
        "raise_ticket", "Raise a service ticket",
        "Open a service ticket for an engineer when the issue is not fixable on the call.",
        (Field("summary", required=True),
         Field("severity", type="choice", choices=("low", "normal", "high")),
         Field("device_model")),
        side_effect=True, target="ticket"),
    ActionType(
        "escalate", "Escalate to a human",
        "Hand the call to a human specialist with a callback window.",
        (Field("reason", required=True), Field("callback_window"), Field("device_model")),
        side_effect=True, target="escalation"),
    ActionType(
        "schedule_callback", "Schedule a callback",
        "Promise a callback at a stated time — a lightweight record, not an engineer dispatch.",
        (Field("phone", required=True), Field("window", required=True), Field("reason")),
        side_effect=True, target="record"),
    ActionType(
        "log_complaint", "Log a complaint",
        "Record a customer complaint so it is tracked and answered.",
        (Field("summary", required=True),
         Field("severity", type="choice", choices=("low", "normal", "high"))),
        side_effect=True, target="record"),
)


class ToolkitRegistry:
    """The set of actions one client's agent may perform. Data-driven, so it is client-specific."""

    def __init__(self, actions: tuple[ActionType, ...] = DEFAULT_ACTIONS):
        self._actions: dict[str, ActionType] = {a.key: a for a in actions}

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "ToolkitRegistry":
        """Build from a client manifest. `config['actions']` overrides/extends the defaults.

        Each entry: {key, label, description, target, side_effect, fields:[{name,type,required,
        choices,label}]}. A `disabled: true` entry removes a default. Unspecified → defaults.
        """
        actions = {a.key: a for a in DEFAULT_ACTIONS}
        for raw in (config or {}).get("actions", []) or []:
            if not isinstance(raw, dict) or not raw.get("key"):
                raise ToolkitError("each action needs a 'key'")
            key = str(raw["key"])
            if raw.get("disabled"):
                actions.pop(key, None)
                continue
            base = actions.get(key)
            fields = tuple(
                Field(name=str(fd["name"]), label=str(fd.get("label", "")),
                      type=str(fd.get("type", "text")), required=bool(fd.get("required", False)),
                      choices=tuple(str(c) for c in fd.get("choices", [])))
                for fd in raw.get("fields", []) if isinstance(fd, dict) and fd.get("name")
            ) or (base.fields if base else ())
            actions[key] = ActionType(
                key=key,
                label=str(raw.get("label", base.label if base else key)),
                description=str(raw.get("description", base.description if base else "")),
                fields=fields,
                side_effect=bool(raw.get("side_effect", base.side_effect if base else True)),
                target=str(raw.get("target", base.target if base else "record")),
            )
        return cls(tuple(actions.values()))

    def get(self, key: str) -> ActionType:
        action = self._actions.get(str(key))
        if action is None:
            raise ToolkitError(f"unknown action {key!r}")
        return action

    def all(self) -> tuple[ActionType, ...]:
        return tuple(self._actions.values())

    def manifest(self) -> list[dict[str, Any]]:
        return [a.as_dict() for a in self._actions.values()]


# --------------------------------------------------------------------------- generic record store


def initialize_toolkit_schema(db_path: Path) -> None:
    """Create the generic records table. Idempotent; safe to re-run at startup."""
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS oncall_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL DEFAULT 'default',
                call_id TEXT NOT NULL DEFAULT '',
                client TEXT NOT NULL DEFAULT '',
                type TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'captured',
                created_by TEXT NOT NULL DEFAULT 'voice-agent',
                approval_id INTEGER,
                idempotency_key TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        db.execute("CREATE INDEX IF NOT EXISTS idx_oncall_records_tenant "
                   "ON oncall_records(tenant_id, type)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_oncall_records_idem "
                   "ON oncall_records(tenant_id, idempotency_key) WHERE idempotency_key != ''")
        db.commit()


def _insert_record(db_path: Path, action: ActionType, payload: dict[str, Any], *, tenant_id: str,
                   call_id: str, client: str, created_by: str, approval_id: int,
                   idempotency_key: str) -> dict[str, Any]:
    initialize_toolkit_schema(db_path)
    key = str(idempotency_key or hashlib.sha256(
        f"{tenant_id}|{call_id}|{action.key}|{json.dumps(payload, sort_keys=True)}".encode()
    ).hexdigest())[:96]
    with closing(sqlite3.connect(Path(db_path))) as db:
        prior = db.execute(
            "SELECT id FROM oncall_records WHERE tenant_id = ? AND idempotency_key = ?",
            (tenant_id, key)).fetchone()
        if prior:
            return {"action": action.key, "record_id": int(prior[0]), "status": "captured",
                    "duplicate": True}
        cursor = db.execute(
            "INSERT INTO oncall_records "
            "(tenant_id, call_id, client, type, label, payload_json, status, created_by, "
            " approval_id, idempotency_key, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (tenant_id, call_id, client, action.key, action.label, json.dumps(payload),
             "captured", created_by, int(approval_id), key, utc_now()))
        db.commit()
        record_id = int(cursor.lastrowid)
    return {"action": action.key, "record_id": record_id, "status": "captured",
            "duplicate": False}


def list_records(db_path: Path, *, tenant_id: str = "default", type: str = "",
                 limit: int = 25) -> list[dict[str, Any]]:
    initialize_toolkit_schema(db_path)
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.row_factory = sqlite3.Row
        sql = "SELECT * FROM oncall_records WHERE tenant_id = ?"
        params: tuple = (tenant_id,)
        if type:
            sql += " AND type = ?"
            params += (type,)
        sql += " ORDER BY id DESC LIMIT ?"
        rows = [dict(r) for r in db.execute(sql, (*params, max(1, min(limit, 100))))]
    for row in rows:
        try:
            row["payload"] = json.loads(row.pop("payload_json") or "{}")
        except json.JSONDecodeError:
            row["payload"] = {}
    return rows


# --------------------------------------------------------------------------- the one entry point


def log_action(db_path: Path, action_key: str, payload: dict[str, Any], *,
               registry: ToolkitRegistry | None = None, tenant_id: str = "default",
               call_id: str = "", client: str = "", created_by: str = "voice-agent",
               approval_id: int | None = None, idempotency_key: str = "") -> dict[str, Any]:
    """Perform one agent action. The single write path for both the agent and the dashboard.

    Failure modes:
      * unknown action / bad payload  -> ToolkitError
      * side-effect action without approval -> ApprovalRequired (order/ticket/escalation raise
        their own OncallError/ApprovalRequired from the underlying writer)
    Returns a small, uniform result: {action, target, status, duplicate, <id key>}.
    """
    registry = registry or ToolkitRegistry()
    action = registry.get(action_key)
    clean = action.validate(payload)
    if action.side_effect and approval_id is None:
        raise ApprovalRequired(f"{action.label} needs confirmation before it is logged")

    if action.target == "order":
        out = oncall_engineer.record_order(
            db_path, product=str(clean.get("product", "")),
            customer_name=str(clean.get("customer_name", "")),
            quantity=str(clean.get("quantity", "")), notes=str(clean.get("notes", "")),
            call_id=call_id, client=client, created_by=created_by, tenant_id=tenant_id,
            approval_id=approval_id, idempotency_key=idempotency_key)
        return {"action": action.key, "target": "order", "status": out.get("status", "captured"),
                "duplicate": bool(out.get("duplicate")), "order_id": out.get("order_id")}
    if action.target in {"ticket", "escalation"}:
        summary = str(clean.get("summary") or clean.get("reason") or "")
        out = oncall_engineer.record_agent_action(
            db_path, kind=action.target, summary=summary,
            detail=str(clean.get("callback_window", "")),
            severity=str(clean.get("severity", "normal")),
            device_model=str(clean.get("device_model", "")), call_id=call_id, client=client,
            created_by=created_by, tenant_id=tenant_id, approval_id=approval_id,
            idempotency_key=idempotency_key)
        return {"action": action.key, "target": action.target,
                "status": out.get("status", "recorded"),
                "duplicate": bool(out.get("duplicate")), "action_id": out.get("action_id")}
    return {"target": "record",
            **_insert_record(db_path, action, clean, tenant_id=tenant_id, call_id=call_id,
                             client=client, created_by=created_by, approval_id=int(approval_id),
                             idempotency_key=idempotency_key)}


def workbench(db_path: Path, *, registry: ToolkitRegistry | None = None,
              tenant_id: str = "default", limit: int = 15) -> dict[str, Any]:
    """The full dashboard snapshot: orders + tickets + escalations + custom records + the toolkit.

    This is what the Agent Workbench screen renders. Reuses oncall_engineer.dashboard for the
    known targets and adds the generic records grouped by type.
    """
    registry = registry or ToolkitRegistry()
    base = oncall_engineer.dashboard(db_path, limit, tenant_id=tenant_id)
    records = list_records(db_path, tenant_id=tenant_id, limit=max(limit, 25))
    record_counts: dict[str, int] = {}
    for row in list_records(db_path, tenant_id=tenant_id, limit=100):
        record_counts[row["type"]] = record_counts.get(row["type"], 0) + 1
    base["records"] = records
    base["counts"]["records"] = len(records) if len(records) < 100 else len(
        list_records(db_path, tenant_id=tenant_id, limit=100))
    base["counts"]["by_type"] = record_counts
    base["toolkit"] = registry.manifest()
    return base
