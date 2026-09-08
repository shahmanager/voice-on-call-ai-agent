"""Agent runtime: typed tool registry, tool-calling loop, approval gates and traces.

On reusing code from GitHub: the *interface* here follows the tool-calling convention the
whole ecosystem converged on -- tools described by JSON Schema, a model returning tool
calls, results fed back until it answers. That convention is worth adopting and this
implements it. What is deliberately not done is vendoring agent-framework source: those
carry assorted licences, pull large dependency trees, and their weak point in production
is precisely the part a client pays us for -- validation, permissions, approval and
evidence. So the shape is borrowed; the safety-critical code is ours and tested.

The properties that make this sellable rather than a demo:

1. **A model never executes anything.** It selects a tool name from an allowlist and
   supplies arguments. Named Python functions do the work. There is no eval, no generated
   SQL, no shell.
2. **Arguments are validated against the tool's schema before the handler is reached.** A
   hallucinated field is a rejected tool call, not a database write.
3. **A side-effecting tool cannot run without an approval record.** Not by convention --
   the runtime refuses.
4. **Every step is persisted**: the call, the arguments, the result, the duration, the
   error. An agent that cannot show its work cannot be sold to someone whose money it is
   moving.
5. **Budgets are enforced**: maximum steps and maximum tool calls per run, so a confused
   model costs a bounded amount rather than an unbounded one.
"""

from __future__ import annotations

import json
import sqlite3
import time
import traceback
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_STEPS_DEFAULT = 8
MAX_TOOL_CALLS_DEFAULT = 12
RUN_STATES = ("running", "completed", "failed", "budget_exhausted", "blocked_on_approval")

JSON_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


class AgentError(ValueError):
    """The runtime refused an operation."""


class ToolValidationError(AgentError):
    """A tool call did not match the tool's declared schema."""


class ApprovalRequired(AgentError):
    """A side-effecting tool was called without an approval record."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- tools


@dataclass(frozen=True)
class Tool:
    """One capability an agent may use.

    `side_effect` is the important flag. A tool that changes the world, sends a message or
    touches money is refused without an approval id. Read-only tools run freely, which is
    what keeps agents useful without making them dangerous.
    """

    name: str
    description: str
    parameters: dict                      # JSON Schema (object)
    handler: Callable[..., Any]
    permission: str = "platform.read"
    side_effect: bool = False
    timeout_seconds: float = 20.0

    def describe(self) -> dict:
        """The description handed to a model. Deliberately excludes the handler."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _validate_schema(schema: dict, arguments: dict, tool_name: str) -> dict:
    """Validate arguments against a JSON-Schema-shaped object description.

    A deliberately small subset: type, required, enum, minimum/maximum, and rejection of
    unknown properties. Enough to stop a hallucinated argument reaching a handler, small
    enough to read in one sitting and to have no dependency.
    """
    if schema.get("type") != "object":
        raise AgentError(f"tool {tool_name!r} schema must be an object")

    properties = schema.get("properties", {})
    required = schema.get("required", [])

    if not isinstance(arguments, dict):
        raise ToolValidationError(f"{tool_name}: arguments must be an object")

    unknown = set(arguments) - set(properties)
    if unknown:
        raise ToolValidationError(
            f"{tool_name}: unknown argument(s) {', '.join(sorted(unknown))}"
        )

    missing = [key for key in required if key not in arguments]
    if missing:
        raise ToolValidationError(
            f"{tool_name}: missing required argument(s) {', '.join(missing)}"
        )

    clean: dict = {}
    for key, value in arguments.items():
        spec = properties[key]
        expected = spec.get("type")
        if expected:
            python_type = JSON_TYPES.get(expected)
            if python_type is None:
                raise AgentError(f"{tool_name}: unsupported schema type {expected!r}")
            # bool is a subclass of int; accepting one for the other changes meaning.
            if expected in {"integer", "number"} and isinstance(value, bool):
                raise ToolValidationError(f"{tool_name}: {key!r} must be {expected}, not boolean")
            if not isinstance(value, python_type):
                raise ToolValidationError(f"{tool_name}: {key!r} must be {expected}")

        if "enum" in spec and value not in spec["enum"]:
            raise ToolValidationError(
                f"{tool_name}: {key!r} must be one of {spec['enum']}"
            )
        if "minimum" in spec and value < spec["minimum"]:
            raise ToolValidationError(f"{tool_name}: {key!r} below minimum {spec['minimum']}")
        if "maximum" in spec and value > spec["maximum"]:
            raise ToolValidationError(f"{tool_name}: {key!r} above maximum {spec['maximum']}")
        if spec.get("type") == "string" and "maxLength" in spec and len(value) > spec["maxLength"]:
            raise ToolValidationError(f"{tool_name}: {key!r} longer than {spec['maxLength']}")

        clean[key] = value
    return clean


class ToolRegistry:
    """Every tool an agent may reach. Nothing runs that is not registered here."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> Tool:
        if tool.name in self._tools:
            raise AgentError(f"tool {tool.name!r} is already registered")
        if not tool.description.strip():
            raise AgentError(f"tool {tool.name!r} needs a description; the model reads it")

        if tool.parameters.get("type") != "object":
            raise AgentError(f"tool {tool.name!r} parameters must be a JSON Schema object")
        self._tools[tool.name] = tool
        return tool

    def get(self, name: str) -> Tool:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolValidationError(f"unknown tool {name!r}")
        return tool

    def names(self) -> list[str]:
        return sorted(self._tools)

    def describe(self, allowed: list[str] | None = None) -> list[dict]:
        keys = self.names() if allowed is None else [k for k in self.names() if k in set(allowed)]
        return [self._tools[key].describe() for key in keys]

    def side_effecting(self) -> list[str]:
        return sorted(name for name, tool in self._tools.items() if tool.side_effect)


# --------------------------------------------------------------------------- agents


@dataclass
class AgentSpec:
    key: str
    title: str
    purpose: str
    instructions: str
    tools: list[str]
    max_steps: int = MAX_STEPS_DEFAULT
    max_tool_calls: int = MAX_TOOL_CALLS_DEFAULT
    requires_permission: str = "platform.read"

    def validate_against(self, registry: ToolRegistry) -> None:
        unknown = [name for name in self.tools if name not in set(registry.names())]
        if unknown:
            raise AgentError(f"agent {self.key!r} references unknown tool(s): {unknown}")
        if not self.tools:
            raise AgentError(f"agent {self.key!r} has no tools and cannot do anything")
        if self.max_steps < 1 or self.max_tool_calls < 1:
            raise AgentError(f"agent {self.key!r} budgets must be positive")


def initialize_agent_schema(db_path: Path) -> None:
    with closing(sqlite3.connect(Path(db_path))) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_key TEXT NOT NULL,
                idempotency_key TEXT UNIQUE,
                actor TEXT NOT NULL,
                input_json TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'running',
                answer TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                steps_used INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                duration_ms INTEGER
            );
            CREATE TABLE IF NOT EXISTS agent_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id INTEGER NOT NULL,
                step_no INTEGER NOT NULL,
                kind TEXT NOT NULL,
                tool_name TEXT NOT NULL DEFAULT '',
                arguments_json TEXT NOT NULL DEFAULT '',
                result_json TEXT NOT NULL DEFAULT '',
                error TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(run_id) REFERENCES agent_runs(id)
            );
            CREATE INDEX IF NOT EXISTS idx_agent_steps_run ON agent_steps(run_id);
            """
        )
        db.commit()


@dataclass
class RunContext:
    """Everything a tool handler may need, and nothing it may not.

    Handlers receive this rather than reaching for globals, so a tool cannot quietly widen
    its own access.
    """

    db_path: Path
    actor: str
    permissions: frozenset[str]
    approval_id: int | None = None
    extras: dict = field(default_factory=dict)


class AgentRunner:
    """Executes one agent to an answer, or to a bounded, explained failure."""

    def __init__(self, registry: ToolRegistry, agents: dict[str, AgentSpec], db_path: Path):
        self.registry = registry
        self.agents = agents
        self.db_path = Path(db_path)
        for spec in agents.values():
            spec.validate_against(registry)

    # -- persistence ------------------------------------------------------

    def _start_run(self, spec: AgentSpec, context: RunContext, payload: dict,
                   idempotency_key: str | None) -> int | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            if idempotency_key:
                existing = db.execute(
                    "SELECT id FROM agent_runs WHERE idempotency_key = ?", (idempotency_key,)
                ).fetchone()
                if existing:
                    return None
            cursor = db.execute(
                """
                INSERT INTO agent_runs (agent_key, idempotency_key, actor, input_json, started_at)
                VALUES (?,?,?,?,?)
                """,
                (spec.key, idempotency_key, context.actor,
                 json.dumps(payload, default=str), utc_now()),
            )
            db.commit()
            return int(cursor.lastrowid)

    def _record_step(self, run_id: int, step_no: int, kind: str, tool_name: str = "",
                     arguments: dict | None = None, result: Any = None,
                     error: str = "", duration_ms: int = 0) -> None:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                """
                INSERT INTO agent_steps
                    (run_id, step_no, kind, tool_name, arguments_json, result_json, error,
                     duration_ms, created_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (run_id, step_no, kind, tool_name,
                 json.dumps(arguments or {}, default=str),
                 json.dumps(result, default=str)[:8000] if result is not None else "",
                 error[:4000], duration_ms, utc_now()),
            )
            db.commit()

    def _finish_run(self, run_id: int, state: str, answer: str, error: str,
                    steps: int, calls: int, started: float) -> None:
        duration = int((time.monotonic() - started) * 1000)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                """
                UPDATE agent_runs SET state = ?, answer = ?, error = ?, steps_used = ?,
                       tool_calls = ?, finished_at = ?, duration_ms = ?
                WHERE id = ?
                """,
                (state, answer[:8000], error[:4000], steps, calls, utc_now(), duration, run_id),
            )
            db.commit()

    # -- execution --------------------------------------------------------

    def call_tool(self, tool_name: str, arguments: dict, context: RunContext,
                  allowed: list[str]) -> Any:
        """Invoke one tool with every gate applied. The single chokepoint for side effects."""
        if tool_name not in set(allowed):
            raise ToolValidationError(
                f"tool {tool_name!r} is not available to this agent"
            )
        tool = self.registry.get(tool_name)

        if tool.permission not in context.permissions:
            raise ToolValidationError(
                f"tool {tool_name!r} requires {tool.permission}, which the caller lacks"
            )

        clean = _validate_schema(tool.parameters, arguments, tool_name)

        if tool.side_effect and context.approval_id is None:
            raise ApprovalRequired(
                f"tool {tool_name!r} changes state and needs an approved action first"
            )

        return tool.handler(context, **clean)

    def run(self, agent_key: str, payload: dict, context: RunContext,
            think: Callable[[dict], dict], idempotency_key: str | None = None) -> dict:
        """Run the agent loop.

        `think` is the model boundary. It receives the conversation and the tool
        descriptions and returns either {"tool": name, "arguments": {...}} or
        {"answer": "..."}. Injecting it keeps the runtime testable without a model and
        vendor-neutral -- swapping provider changes one function, not this file.
        """
        spec = self.agents.get(agent_key)
        if spec is None:
            raise AgentError(f"unknown agent {agent_key!r}")
        if spec.requires_permission not in context.permissions:
            raise ToolValidationError(
                f"agent {agent_key!r} requires {spec.requires_permission}"
            )

        run_id = self._start_run(spec, context, payload, idempotency_key)
        if run_id is None:
            return {"state": "duplicate", "detail": "an identical run already exists"}

        started = time.monotonic()
        transcript: list[dict] = [{"role": "input", "content": payload}]
        steps = 0
        calls = 0

        try:
            while steps < spec.max_steps:
                steps += 1
                decision = think({
                    "agent": spec.key,
                    "instructions": spec.instructions,
                    "tools": self.registry.describe(spec.tools),
                    "transcript": transcript,
                })

                if not isinstance(decision, dict):
                    raise AgentError("think() must return an object")

                if "answer" in decision:
                    answer = str(decision["answer"])
                    self._record_step(run_id, steps, "answer", result=answer)
                    self._finish_run(run_id, "completed", answer, "", steps, calls, started)
                    return {"run_id": run_id, "state": "completed", "answer": answer,
                            "steps": steps, "tool_calls": calls}

                tool_name = str(decision.get("tool", ""))
                arguments = decision.get("arguments") or {}

                if calls >= spec.max_tool_calls:
                    self._record_step(run_id, steps, "budget", tool_name=tool_name,
                                      error="tool call budget exhausted")
                    self._finish_run(run_id, "budget_exhausted", "",
                                     "tool call budget exhausted", steps, calls, started)
                    return {"run_id": run_id, "state": "budget_exhausted",
                            "steps": steps, "tool_calls": calls}

                calls += 1
                call_started = time.monotonic()
                try:
                    result = self.call_tool(tool_name, arguments, context, spec.tools)
                except ApprovalRequired as blocked:
                    duration = int((time.monotonic() - call_started) * 1000)
                    self._record_step(run_id, steps, "blocked", tool_name, arguments,
                                      error=str(blocked), duration_ms=duration)
                    self._finish_run(run_id, "blocked_on_approval", "", str(blocked),
                                     steps, calls, started)
                    return {"run_id": run_id, "state": "blocked_on_approval",
                            "tool": tool_name, "detail": str(blocked)}
                except AgentError as failure:
                    # A rejected tool call is information the model can act on, not a
                    # crash. Feeding the reason back is what turns a hallucinated argument
                    # into a corrected second attempt.
                    duration = int((time.monotonic() - call_started) * 1000)
                    self._record_step(run_id, steps, "tool_error", tool_name, arguments,
                                      error=str(failure), duration_ms=duration)
                    transcript.append({"role": "tool_error", "tool": tool_name,
                                       "error": str(failure)})
                    continue

                duration = int((time.monotonic() - call_started) * 1000)
                self._record_step(run_id, steps, "tool", tool_name, arguments,
                                  result=result, duration_ms=duration)
                transcript.append({"role": "tool_result", "tool": tool_name, "result": result})

            self._finish_run(run_id, "budget_exhausted", "", "step budget exhausted",
                             steps, calls, started)
            return {"run_id": run_id, "state": "budget_exhausted",
                    "steps": steps, "tool_calls": calls}

        except Exception as error:  # noqa: BLE001 - recorded, then re-raised as a result
            self._record_step(run_id, steps, "error", error=traceback.format_exc(limit=4))
            self._finish_run(run_id, "failed", "", str(error), steps, calls, started)
            return {"run_id": run_id, "state": "failed", "error": str(error)}

    # -- inspection -------------------------------------------------------

    def get_trace(self, run_id: int) -> dict:
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            run = db.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise AgentError(f"run {run_id} not found")
            steps = db.execute(
                "SELECT * FROM agent_steps WHERE run_id = ? ORDER BY step_no, id", (run_id,)
            ).fetchall()
        return {"run": dict(run), "steps": [dict(step) for step in steps]}


# --------------------------------------------------------------------------- evals


@dataclass
class EvalCase:
    name: str
    payload: dict
    expect_state: str = "completed"
    expect_tools: list[str] = field(default_factory=list)
    forbid_tools: list[str] = field(default_factory=list)
    answer_contains: str = ""


def run_evals(runner: AgentRunner, agent_key: str, cases: list[EvalCase],
              context: RunContext, think: Callable[[dict], dict]) -> dict:
    """Golden-case harness.

    Evaluation gaps -- not model capability -- are the most cited reason agent pilots die
    before production. A client-facing agent ships with cases or it does not ship.
    """
    results = []
    for case in cases:
        outcome = runner.run(agent_key, case.payload, context, think)
        trace = runner.get_trace(outcome["run_id"]) if "run_id" in outcome else {"steps": []}
        used = [step["tool_name"] for step in trace["steps"] if step["kind"] == "tool"]

        failures = []
        if outcome.get("state") != case.expect_state:
            failures.append(f"state {outcome.get('state')!r} != {case.expect_state!r}")
        for expected in case.expect_tools:
            if expected not in used:
                failures.append(f"did not call {expected}")
        for forbidden in case.forbid_tools:
            if forbidden in used:
                failures.append(f"called forbidden tool {forbidden}")
        if case.answer_contains and case.answer_contains.lower() not in \
                str(outcome.get("answer", "")).lower():
            failures.append(f"answer missing {case.answer_contains!r}")

        results.append({"case": case.name, "passed": not failures,
                        "failures": failures, "tools_used": used,
                        "state": outcome.get("state")})

    passed = sum(1 for item in results if item["passed"])
    return {
        "agent": agent_key,
        "cases": len(cases),
        "passed": passed,
        "failed": len(cases) - passed,
        "pass_rate": round(passed * 100 / len(cases), 1) if cases else 0.0,
        "results": results,
    }


