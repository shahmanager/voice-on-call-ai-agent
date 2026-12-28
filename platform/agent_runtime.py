"""Local standalone replacement for the Vantage platform's `agent_runtime`.

WHY THIS FILE EXISTS
--------------------
`src/oncall_engineer.py` and `src/agent_toolkit.py` import `agent_runtime` from the Vantage
platform (`../launch_sprint/service_ops_demo/`). That folder is not part of this repository and
is not present on every machine, so the agent could not be imported, tested, or demonstrated
standalone. This module reimplements the contract the voice agent actually depends on, so the
repo runs on its own — on a lab machine, a fresh laptop, or a grader's box.

It preserves the four guarantees the architecture docs call non-negotiable:

  1. A model never executes anything — only a registered `Tool` handler runs.
  2. Arguments are schema-validated BEFORE a handler is called.
  3. A side-effect tool is REFUSED without an approval record (`ApprovalRequired`).
  4. Every step is traced to the database.

Scope note: this is the tool-calling and approval core. The full platform version also carries
fleet scheduling and multi-agent orchestration, which the voice agent does not use.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable


# ============================================================== errors


class AgentError(RuntimeError):
    """Base class for every refusal this runtime raises."""


class ApprovalRequired(AgentError):
    """A side-effect tool was called with no approval record. The write did NOT happen."""


class PermissionDenied(AgentError):
    """The caller's permission set does not cover this tool."""


class ToolNotFound(AgentError):
    """A tool was requested that is not registered, or not allowed for this run."""


class SchemaError(AgentError, ValueError):
    """Arguments failed validation before the handler was reached."""


def utc_now() -> str:
    """One timestamp format for the whole system: ISO-8601, UTC, seconds precision."""
    return datetime.now(UTC).isoformat(timespec="seconds")


# ============================================================== schema validation

_TYPES: dict[str, tuple[type, ...]] = {
    "string": (str,),
    "number": (int, float),
    "integer": (int,),
    "boolean": (bool,),
    "object": (dict,),
    "array": (list, tuple),
}


def validate_arguments(schema: dict, arguments: dict) -> dict:
    """Check `arguments` against a small JSON-Schema subset, returning a clean copy.

    Deliberately strict: unknown keys are rejected rather than dropped, because a model that
    invents an argument name is a model that misunderstood the tool, and silently ignoring it
    hides the bug until it matters. Supports the keywords this codebase's tools actually use:
    type, properties, required, additionalProperties, maxLength, enum.
    """
    if not isinstance(arguments, dict):
        raise SchemaError(f"arguments must be an object, got {type(arguments).__name__}")
    properties = schema.get("properties", {})
    required = schema.get("required", [])

    for name in required:
        if name not in arguments or arguments[name] in (None, ""):
            raise SchemaError(f"missing required argument {name!r}")

    if schema.get("additionalProperties") is False:
        unknown = set(arguments) - set(properties)
        if unknown:
            raise SchemaError(f"unknown argument(s): {', '.join(sorted(unknown))}")

    clean: dict[str, Any] = {}
    for name, value in arguments.items():
        rule = properties.get(name, {})
        expected = rule.get("type")
        if expected and expected in _TYPES:
            # bool is a subclass of int in Python; a boolean is never a valid number here.
            if expected in {"number", "integer"} and isinstance(value, bool):
                raise SchemaError(f"{name!r} must be a {expected}, got boolean")
            if not isinstance(value, _TYPES[expected]):
                raise SchemaError(
                    f"{name!r} must be a {expected}, got {type(value).__name__}")
        if "enum" in rule and value not in rule["enum"]:
            raise SchemaError(f"{name!r} must be one of {rule['enum']}, got {value!r}")
        if isinstance(value, str) and "maxLength" in rule:
            value = value[: int(rule["maxLength"])]
        clean[name] = value
    return clean


# ============================================================== tools


@dataclass(frozen=True)
class Tool:
    """One capability the agent may invoke. The handler is ordinary Python, never a model.

    `side_effect=True` marks a tool that changes the world (opens a ticket, hands off a call).
    Those are refused without an approval id — see `AgentRunner.call_tool`.
    """

    name: str
    description: str
    schema: dict
    handler: Callable[..., Any]
    permission: str = "platform.read"
    side_effect: bool = False


class ToolRegistry:
    """The set of tools that exist. A name not in here cannot be called, by anyone."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise AgentError(f"tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFound(f"no tool named {name!r}") from None

    def names(self) -> list[str]:
        return sorted(self._tools)

    def manifest(self) -> list[dict]:
        return [{"name": t.name, "description": t.description, "schema": t.schema,
                 "side_effect": t.side_effect, "permission": t.permission}
                for t in self._tools.values()]


# ============================================================== run context + spec


@dataclass
class RunContext:
    """Who is running, with what authority, against which database."""

    db_path: Path
    actor: str
    permissions: frozenset[str] = frozenset()
    approval_id: int | None = None
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentSpec:
    """The static description of an agent: what it is for and what it may use."""

    key: str
    title: str
    purpose: str
    instructions: str
    tools: list[str] = field(default_factory=list)
    max_steps: int = 6
    max_tool_calls: int = 8
    requires_permission: str = "platform.read"


# ============================================================== storage


def initialize_agent_schema(db_path: Path) -> None:
    """The audit tables. Every run and every step is recorded — that is the point."""
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_key TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'running',
                payload TEXT NOT NULL DEFAULT '',
                answer TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER,
                agent_key TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                tool TEXT NOT NULL DEFAULT '',
                arguments TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT '',
                approval_id INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_steps_run ON agent_steps(run_id, id);
            """
        )
        db.commit()


def _trace(context: RunContext, *, agent_key: str, tool: str, arguments: dict,
           outcome: str, run_id: int | None = None) -> None:
    """Record one step. Tracing must never break a call, so a trace failure is swallowed."""
    try:
        with closing(sqlite3.connect(Path(context.db_path))) as db:
            db.execute(
                "INSERT INTO agent_steps "
                "(run_id, agent_key, actor, tool, arguments, outcome, approval_id, created_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (run_id, agent_key, context.actor, tool,
                 json.dumps(arguments, ensure_ascii=False)[:2000], outcome[:500],
                 context.approval_id, utc_now()),
            )
            db.commit()
    except sqlite3.Error:
        pass


# ============================================================== the runner


class AgentRunner:
    """Executes tools on behalf of an agent, enforcing the four guarantees in the docstring."""

    def __init__(self, registry: ToolRegistry, specs: dict[str, AgentSpec], db_path: Path):
        self.registry = registry
        self.specs = specs
        self.db_path = Path(db_path)
        initialize_agent_schema(self.db_path)

    # ---- the chokepoint every side effect passes through --------------------

    def call_tool(self, name: str, arguments: dict, context: RunContext,
                  allowed: list[str] | None = None, *, agent_key: str = "",
                  run_id: int | None = None) -> Any:
        """Validate, authorise, then run one tool. The ONLY path to a handler.

        Order matters and is deliberate:
          allowed-list -> permission -> APPROVAL -> schema -> handler.
        The approval check sits before schema validation on purpose: an unapproved side effect
        must be refused as unapproved, not reported as a malformed argument, or the audit trail
        would record the wrong reason for the refusal.
        """
        if allowed is not None and name not in allowed:
            _trace(context, agent_key=agent_key, tool=name, arguments=arguments,
                   outcome="refused: not in the allowed tool list", run_id=run_id)
            raise ToolNotFound(f"tool {name!r} is not available to this agent")

        tool = self.registry.get(name)

        if tool.permission and tool.permission not in context.permissions:
            _trace(context, agent_key=agent_key, tool=name, arguments=arguments,
                   outcome=f"refused: missing permission {tool.permission}", run_id=run_id)
            raise PermissionDenied(f"{name!r} requires the {tool.permission} permission")

        if tool.side_effect and context.approval_id is None:
            _trace(context, agent_key=agent_key, tool=name, arguments=arguments,
                   outcome="refused: side effect with no approval", run_id=run_id)
            raise ApprovalRequired(
                f"{name!r} changes the world and needs an approval record before it runs")

        clean = validate_arguments(tool.schema, arguments)
        result = tool.handler(context, **clean)
        _trace(context, agent_key=agent_key, tool=name, arguments=clean,
               outcome="ok", run_id=run_id)
        return result

    # ---- the deliberate loop -------------------------------------------------

    def run(self, spec_key: str, payload: dict, context: RunContext,
            think: Callable[[dict], dict]) -> dict:
        """Drive one agent run to an answer.

        `think` is handed a view of the transcript and returns either
        `{"tool": name, "arguments": {...}}` or `{"answer": text}`. It may be a model or — as
        the voice agent uses it — a deterministic plan. The runner cannot tell the difference,
        which is exactly what lets the agent keep working when a provider rate-limits.
        """
        spec = self.specs.get(spec_key)
        if spec is None:
            raise AgentError(f"no agent spec registered under {spec_key!r}")
        if spec.requires_permission and spec.requires_permission not in context.permissions:
            raise PermissionDenied(
                f"{spec_key!r} requires the {spec.requires_permission} permission")

        with closing(sqlite3.connect(self.db_path)) as db:
            cursor = db.execute(
                "INSERT INTO agent_runs (agent_key, actor, state, payload, created_at) "
                "VALUES (?,?,?,?,?)",
                (spec_key, context.actor, "running",
                 json.dumps(payload, ensure_ascii=False)[:2000], utc_now()),
            )
            db.commit()
            run_id = int(cursor.lastrowid)

        transcript: list[dict] = [{"role": "input", "content": payload}]
        tools_used: list[str] = []
        answer = ""
        state = "completed"
        error = ""

        try:
            for _ in range(max(1, spec.max_steps)):
                decision = think({"transcript": transcript, "spec": spec, "payload": payload})
                if "answer" in decision:
                    answer = str(decision["answer"])
                    break
                name = str(decision.get("tool", ""))
                if not name:
                    answer = ""
                    break
                if len(tools_used) >= spec.max_tool_calls:
                    state = "tool_budget_exhausted"
                    break
                arguments = decision.get("arguments") or {}
                result = self.call_tool(name, arguments, context, spec.tools or None,
                                        agent_key=spec_key, run_id=run_id)
                tools_used.append(name)
                transcript.append({"role": "tool_call", "tool": name, "arguments": arguments})
                transcript.append({"role": "tool_result", "tool": name, "result": result})
            else:
                state = "step_budget_exhausted"
        except ApprovalRequired as exc:
            state, error = "needs_approval", str(exc)
        except AgentError as exc:
            state, error = "failed", str(exc)

        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE agent_runs SET state = ?, answer = ?, error = ? WHERE id = ?",
                       (state, answer[:4000], error[:500], run_id))
            db.commit()

        return {"run_id": run_id, "state": state, "answer": answer, "error": error,
                "tools_used": tools_used, "transcript": transcript}


# ============================================================== evals


@dataclass(frozen=True)
class EvalCase:
    """One promise the agent makes, written down so it can be checked automatically."""

    name: str
    payload: dict
    expect_state: str = "completed"
    expect_tools: list[str] = field(default_factory=list)
    answer_contains: str = ""


def run_evals(runner: AgentRunner, spec_key: str, cases: list[EvalCase],
              context: RunContext, think: Callable[[dict], dict]) -> dict:
    """Run every case and report pass/fail with the reason. An agent without evals does not ship."""
    results = []
    passed = 0
    for case in cases:
        failures: list[str] = []
        try:
            out = runner.run(spec_key, case.payload, context, think)
        except Exception as exc:                       # a crash is a failed case, not a crash
            results.append({"name": case.name, "passed": False,
                            "failures": [f"raised {type(exc).__name__}: {exc}"]})
            continue

        if case.expect_state and out["state"] != case.expect_state:
            failures.append(f"state was {out['state']!r}, expected {case.expect_state!r}")
        for tool in case.expect_tools:
            if tool not in out["tools_used"]:
                failures.append(f"expected tool {tool!r} to be called")
        if case.answer_contains and case.answer_contains.lower() not in out["answer"].lower():
            failures.append(f"answer did not contain {case.answer_contains!r}")

        ok = not failures
        passed += ok
        results.append({"name": case.name, "passed": ok, "failures": failures,
                        "answer": out["answer"], "tools_used": out["tools_used"]})

    return {"agent": spec_key, "total": len(cases), "passed": passed,
            "failed": len(cases) - passed, "cases": results}
