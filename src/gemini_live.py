"""Gemini Live S2S adapter — config, system instruction, and a provider-agnostic controller.

Gemini 3.x Flash Live listens to caller audio and speaks back natively (no separate STT/TTS). This
module is the thin, testable seam around it (docs/S2S_FRIEND_HANDOFF.md):

- `build_system_instruction()` renders the SAME Shubh persona in native-tool mode (no `[[ACTION]]`
  tags; Gemini calls functions itself).
- `GeminiLiveConfig.from_env()` reads the model/voice/mode knobs (GEMINI_LIVE_*).
- `GeminiLiveController` handles the events a Live session emits — function-call proposals, caller
  interruptions, input/output transcripts — against the tenant KB dispatcher and the call
  checkpoint. It is deliberately provider-agnostic so the whole thing is unit-tested offline with a
  fake provider; the real `GeminiLiveLLMService` is imported lazily only when a live call runs.

The controller enforces the two model-independent guarantees the model cannot be trusted with:
a danger phrase in the caller's words forces an unplug-and-escalate response BEFORE the model
replies, and a knowledge miss fails closed (handled in `grounded_tools`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import grounded_tools
from context_checkpoint import CallCheckpoint
from oncall_persona import DEFAULT_PERSONA, Persona

_SAFETY_REPLY = ("Please stop using the printer and unplug it from power right now. Do not touch it "
                 "further — I'll get an engineer to help you safely.")


def build_system_instruction(persona: Persona = DEFAULT_PERSONA, *, device: str = "",
                             caller_name: str = "") -> str:
    """The one S2S system instruction: Shubh, in native-tool mode (handoff §5, no duplicate persona)."""
    return persona.system_prompt(device=device, caller_name=caller_name, native_tools=True)


@dataclass(frozen=True)
class GeminiLiveConfig:
    model: str
    voice: str
    thinking_level: str
    context_compression: bool
    session_resumption: bool
    input_transcription: bool
    output_transcription: bool
    context_mode: str            # native | text_only_strict | text_first_bounded
    api_key: str

    @classmethod
    def from_env(cls) -> "GeminiLiveConfig":
        return cls(
            model=os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview"),
            voice=os.environ.get("GEMINI_LIVE_VOICE", "Charon"),
            thinking_level=os.environ.get("GEMINI_LIVE_THINKING_LEVEL", "minimal"),
            context_compression=os.environ.get("GEMINI_CONTEXT_COMPRESSION", "1") == "1",
            session_resumption=os.environ.get("GEMINI_SESSION_RESUMPTION", "1") == "1",
            input_transcription=os.environ.get("GEMINI_INPUT_TRANSCRIPTION", "1") == "1",
            output_transcription=os.environ.get("GEMINI_OUTPUT_TRANSCRIPTION", "1") == "1",
            context_mode=os.environ.get("ONCALL_CONTEXT_MODE", "native"),
            api_key=os.environ.get("GOOGLE_API_KEY", "").strip(),
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.model)


def build_tools_schema():
    """Convert the allowlisted tool dicts to a pipecat ToolsSchema (lazy import; live path only)."""
    from pipecat.adapters.schemas.function_schema import FunctionSchema
    from pipecat.adapters.schemas.tools_schema import ToolsSchema
    schemas = [
        FunctionSchema(name=t["name"], description=t["description"],
                       properties=t["parameters"]["properties"],
                       required=t["parameters"].get("required", []))
        for t in grounded_tools.TOOL_SCHEMAS
    ]
    return ToolsSchema(standard_tools=schemas)


def build_live_service(config: GeminiLiveConfig, system_instruction: str):
    """Construct the real GeminiLiveLLMService. Imported lazily so the module (and its tests) load
    without `pipecat-ai[google]` / `google-genai` installed."""
    if not config.configured:
        raise RuntimeError("GOOGLE_API_KEY and GEMINI_LIVE_MODEL are required for a live call")
    from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
    return GeminiLiveLLMService(
        api_key=config.api_key,
        model=config.model,
        voice_id=config.voice,
        system_instruction=system_instruction,
        tools=build_tools_schema(),
    )


class GeminiLiveController:
    """Handles Live-session events against the KB dispatcher and the call checkpoint.

    Provider-agnostic: a real Gemini session or a fake test provider both drive these methods.
    """

    def __init__(self, session: Any, dispatcher: grounded_tools.GroundedToolDispatcher,
                 checkpoint: CallCheckpoint, *, persona: Persona = DEFAULT_PERSONA):
        self.session = session
        self.dispatcher = dispatcher
        self.checkpoint = checkpoint
        self.persona = persona
        self._in_buf = ""
        self._out_buf = ""
        self._last_caller = ""

    def system_instruction(self, device: str = "") -> str:
        return build_system_instruction(self.persona, device=device)

    async def handle_function_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run a model-proposed tool through the allowlisted, fail-closed dispatcher and return the
        compact result to hand back to Gemini. Records any cited evidence for the checkpoint."""
        result = await self.dispatcher.dispatch(name, args or {})
        self.checkpoint.note_evidence(result.get("evidence_ids", []) or [])
        return result

    def handle_interruption(self) -> int:
        """Caller barged in: invalidate the current turn's queued audio (returns the new token)."""
        return self.session.interrupt()

    def on_input_transcript(self, text: str, *, final: bool = False) -> str | None:
        """Accumulate the caller transcript. On a final segment, check for a danger phrase and, if
        present, return the deterministic safety reply the transport must speak BEFORE the model —
        the one thing not left to Gemini. Returns None otherwise."""
        self._in_buf += str(text)
        if not final:
            return None
        self._last_caller = self._in_buf.strip()
        self._in_buf = ""
        if grounded_tools.danger_in(self._last_caller):
            self.session.interrupt()
            return _SAFETY_REPLY
        return None

    def on_output_transcript(self, text: str, *, final: bool = False) -> None:
        """Accumulate what Gemini said. On a final segment, close the turn into the checkpoint so a
        fresh-session handover can continue without re-greeting."""
        self._out_buf += str(text)
        if not final:
            return
        agent = self._out_buf.strip()
        self._out_buf = ""
        if self._last_caller or agent:
            self.checkpoint.record_turn(self._last_caller, agent)
        self._last_caller = ""
