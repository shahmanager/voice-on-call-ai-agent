"""Per-call state and bounded concurrency for the live voice service."""

from __future__ import annotations

import threading
import time
import re
from dataclasses import dataclass, field
from typing import Any


class CallCapacityError(RuntimeError):
    """The configured live-call capacity has been reached."""


def _bounded(value: str, limit: int = 160) -> str:
    return str(value or "").strip()[:limit]


@dataclass(slots=True)
class CallSession:
    """All mutable state owned by exactly one tenant/call pair."""

    tenant_id: str
    call_id: str
    client: str = ""
    actor: str = "voice-agent"
    caller_number: str = ""
    device_model: str = ""
    device_family: str = ""
    problem: str = ""
    language: str = "en-IN"
    phase: str = "greet"
    pending_action: dict[str, Any] | None = None
    completed_checks: list[str] = field(default_factory=list)
    started_monotonic: float = field(default_factory=time.monotonic)
    ended_monotonic: float | None = None
    ended_reason: str = ""
    generation: int = 0
    action_sequence: int = 0
    metrics: dict[str, float] = field(default_factory=dict)
    costs: dict[str, float] = field(default_factory=dict)
    last_instruction: str = ""

    def __post_init__(self) -> None:
        self.tenant_id = _bounded(self.tenant_id, 80)
        self.call_id = _bounded(self.call_id, 120)
        if not self.tenant_id or not self.call_id:
            raise ValueError("tenant_id and call_id are required")
        self.client = _bounded(self.client, 80)
        self.actor = _bounded(self.actor, 80) or "voice-agent"
        self.caller_number = _bounded(self.caller_number, 40)

    @property
    def key(self) -> tuple[str, str]:
        return self.tenant_id, self.call_id

    def interrupt(self) -> int:
        """Invalidate every queued/generating artifact from the current turn."""
        self.generation += 1
        return self.generation

    def is_current(self, token: int) -> bool:
        return self.ended_monotonic is None and token == self.generation

    def propose_action(self, key: str, fields: dict[str, Any]) -> None:
        """Remember a model proposal; proposing is never permission to execute it."""
        self.action_sequence += 1
        self.pending_action = {
            "key": _bounded(key, 80),
            "fields": {str(k)[:80]: _bounded(str(v), 240) for k, v in fields.items()},
            "proposed_generation": self.generation,
            "nonce": self.action_sequence,
        }

    def resolve_pending_action(self, utterance: str) -> tuple[str, dict[str, Any] | None]:
        """Resolve a proposal only from a later, explicit caller response."""
        if not self.pending_action:
            return "none", None
        lowered = str(utterance).lower()
        words = set(re.findall(r"[a-z']+", lowered))
        if "maybe" in words or "not sure" in lowered:
            return "ambiguous", None
        negative = bool(words & {"no", "nope", "cancel", "don't", "dont", "stop", "later",
                                 "nahi", "nahin", "mat", "rehne"})
        affirmative = bool(words & {"yes", "yeah", "yep", "sure", "confirm", "haan", "han",
                                    "karo"}) or any(phrase in lowered for phrase in (
                                        "do it", "go ahead", "please do", "kar do", "proceed"))
        if negative:
            action = self.pending_action
            self.pending_action = None
            return "declined", action
        if affirmative:
            action = self.pending_action
            self.pending_action = None
            return "confirmed", action
        return "ambiguous", None

    def remember_instruction(self, text: str) -> None:
        self.last_instruction = _bounded(text, 240)

    def observe_caller(self, utterance: str) -> None:
        """Update durable conversational facts without asking the model to remember them."""
        lowered = str(utterance).lower()
        completed = any(term in lowered for term in ("done", "did it", "tried", "cleaned", "checked"))
        if completed and self.last_instruction and self.last_instruction not in self.completed_checks:
            self.completed_checks.append(self.last_instruction)
            self.completed_checks[:] = self.completed_checks[-8:]
        if re.search(r"[\u0900-\u097f]", str(utterance)):
            self.language = "hi-IN/en-IN"

    def capture_problem(self, utterance: str) -> bool:
        """Capture an actual support intent, never ordinary phone-call small talk."""
        if self.problem:
            return False
        value = _bounded(utterance, 240)
        lowered = value.lower()
        support_cues = (
            "printer", "cartridge", "ink", "nozzle", "device", "machine", "error", "code",
            "not working", "won't", "wont", "issue", "problem", "setup", "configure",
            "install", "order", "ticket", "callback", "price", "paper", "print",
        )
        if not any(cue in lowered for cue in support_cues):
            return False
        self.problem = value
        return True

    def prompt_context(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "device_model": self.device_model,
            "device_family": self.device_family,
            "problem": self.problem,
            "language": self.language,
            "completed_checks": list(self.completed_checks),
            "pending_action": ({"key": self.pending_action.get("key"),
                                "fields": dict(self.pending_action.get("fields", {}))}
                               if self.pending_action else None),
        }

    def close(self, reason: str) -> None:
        if self.ended_monotonic is None:
            self.interrupt()
            self.ended_monotonic = time.monotonic()
            self.ended_reason = _bounded(reason, 80)


class SessionRegistry:
    """Thread-safe registry enforcing the pilot's three-call capacity."""

    def __init__(self, max_calls: int = 3):
        if not 1 <= int(max_calls) <= 100:
            raise ValueError("max_calls must be between 1 and 100")
        self._max_calls = int(max_calls)
        self._sessions: dict[tuple[str, str], CallSession] = {}
        self._lock = threading.RLock()

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def open(self, session: CallSession) -> CallSession:
        with self._lock:
            existing = self._sessions.get(session.key)
            if existing:
                return existing
            if len(self._sessions) >= self._max_calls:
                raise CallCapacityError(f"live call capacity is {self._max_calls}")
            self._sessions[session.key] = session
            return session

    def get(self, tenant_id: str, call_id: str) -> CallSession | None:
        with self._lock:
            return self._sessions.get((_bounded(tenant_id, 80), _bounded(call_id, 120)))

    def close(self, tenant_id: str, call_id: str, *, reason: str) -> CallSession | None:
        with self._lock:
            session = self._sessions.pop((_bounded(tenant_id, 80), _bounded(call_id, 120)), None)
        if session:
            session.close(reason)
        return session

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"tenant_id": s.tenant_id, "call_id": s.call_id, "phase": s.phase,
                 "language": s.language, "age_seconds": round(time.monotonic() - s.started_monotonic, 3)}
                for s in self._sessions.values()
            ]
