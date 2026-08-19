"""Per-call state and bounded concurrency for the live voice service."""

from __future__ import annotations

import threading
import time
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
    metrics: dict[str, float] = field(default_factory=dict)
    costs: dict[str, float] = field(default_factory=dict)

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
