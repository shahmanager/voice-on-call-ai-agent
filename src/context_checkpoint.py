"""Versioned call checkpoint + fresh-session text handover (S2S memory policy, handoff §3).

A Gemini Live session retains raw audio, which grows context cost. The strict-text handover starts
a NEW Gemini session carrying only compact TEXT state — persona + exact call state + tool receipts +
a bounded summary + the last few text turns — and no old audio (handoff §3). This module holds that
state and builds the injectable handover payload deterministically, so it is unit-testable offline.

It owns text, not audio: "no durable raw audio by default." Mutable business facts stay in tools/DB,
never in this prose.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CallCheckpoint:
    """Exact, text-only state that survives a fresh-session handover."""

    tenant_id: str
    call_id: str
    device_model: str = ""
    device_family: str = ""
    problem: str = ""
    language: str = "en-IN"
    completed_checks: list[str] = field(default_factory=list)
    pending_action: dict[str, Any] | None = None
    unresolved_question: str = ""
    evidence_ids: list[str] = field(default_factory=list)
    recent_turns: list[tuple[str, str]] = field(default_factory=list)   # (caller, agent), newest last
    summary: str = ""                                                    # bounded older-conversation summary
    version: int = 0

    def record_turn(self, caller_text: str, agent_text: str, *, max_turns: int = 4) -> None:
        """Append one completed exchange, keeping only the last `max_turns` verbatim (layer 2)."""
        self.recent_turns.append((str(caller_text)[:400], str(agent_text)[:400]))
        if len(self.recent_turns) > max_turns:
            self.recent_turns = self.recent_turns[-max_turns:]
        self.version += 1

    def note_evidence(self, ids: list[str]) -> None:
        for cid in ids:
            if cid and cid not in self.evidence_ids:
                self.evidence_ids.append(cid)


def update_summary(previous: str, turns: list[tuple[str, str]], *, max_chars: int = 1200) -> str:
    """Deterministic bounded summary (layer 5). A configured reasoner may replace this later; the
    default is deterministic so a handover never depends on a model being up."""
    lines = [previous.strip()] if previous.strip() else []
    for caller, agent in turns:
        caller, agent = caller.strip(), agent.strip()
        if caller:
            lines.append(f"Caller said: {caller}")
        if agent:
            lines.append(f"You answered: {agent}")
    text = " ".join(lines)
    if len(text) <= max_chars:
        return text
    return "…" + text[-(max_chars - 1):]   # keep the most recent context


def handover_payload(system_instruction: str, checkpoint: CallCheckpoint,
                     *, text_turns: int = 4) -> str:
    """Assemble the text injected into a fresh Gemini session: persona + exact state + receipts +
    summary + the last few turns. No audio. This is what makes the new session continue the call
    without re-greeting or re-asking (handoff §3 safe-handover sequence)."""
    parts = [system_instruction.strip(), "\n# This call so far (continue it — do NOT greet again)"]
    state = []
    if checkpoint.device_model:
        state.append(f"Device: {checkpoint.device_model}")
    if checkpoint.problem:
        state.append(f"Problem: {checkpoint.problem}")
    if checkpoint.language and checkpoint.language != "en-IN":
        state.append(f"Language: {checkpoint.language}")
    if checkpoint.completed_checks:
        state.append("Already tried: " + "; ".join(checkpoint.completed_checks))
    if checkpoint.pending_action:
        state.append(f"Pending: {checkpoint.pending_action}")
    if checkpoint.unresolved_question:
        state.append(f"Open question: {checkpoint.unresolved_question}")
    if state:
        parts.append("\n".join(state))
    if checkpoint.evidence_ids:
        parts.append("Manual evidence already cited: " + ", ".join(checkpoint.evidence_ids[:8]))
    if checkpoint.summary:
        parts.append("Earlier summary: " + checkpoint.summary)
    for caller, agent in checkpoint.recent_turns[-text_turns:]:
        if caller:
            parts.append(f"Caller: {caller}")
        if agent:
            parts.append(f"You: {agent}")
    return "\n\n".join(p for p in parts if p.strip())


def ready_for_handover(*, tool_running: bool, audio_queued: bool,
                       transcripts_final: bool) -> bool:
    """The safe-handover precondition (handoff §3): only swap sessions on a clean turn boundary —
    no tool mid-flight, no queued audio, transcripts captured."""
    return transcripts_final and not tool_running and not audio_queued
