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
    language: str
    thinking_level: str
    context_compression: bool
    compression_trigger_tokens: int | None
    session_resumption: bool
    input_transcription: bool
    output_transcription: bool
    context_mode: str            # native | cycle
    cycle_tokens: int            # cycle mode: recycle the Live session once context crosses this
    enable_affective_dialog: bool  # experimental: let the model adapt tone/expression (may need v1alpha)
    api_key: str

    @classmethod
    def from_env(cls) -> "GeminiLiveConfig":
        # Compression trigger: the accumulated-context size (tokens) at which Gemini Live slides its
        # window down. Default 16000 is a deliberate cap: without ANY trigger the pipecat default is
        # ~80% of the full context window, which never fires inside a 10-minute call, so context
        # grows unbounded until the session dies mid-call ("it just stopped after 1-2 minutes") and
        # every turn re-bills the whole history. 16k keeps ~10-12 turns of live context — plenty,
        # since the manuals are fetched via tool call, not held in context. Set GEMINI_COMPRESSION_
        # TRIGGER=0 to fall back to the 80% default, or a smaller number to cap harder / cheaper.
        raw_trigger = os.environ.get("GEMINI_COMPRESSION_TRIGGER", "16000").strip()
        trigger = int(raw_trigger) if raw_trigger and raw_trigger != "0" else None
        # Cycle threshold: the accumulated-context size (Gemini's reported prompt_token_count) at
        # which the cycle path recycles the Live session (see CyclingGeminiLiveService). 2500 is the
        # best cost/latency point from the offline sweep (kb-pipeline/test_sweep.py: ~Rs 1.48/min, a
        # ~0.7s session-swap only every ~4 turns). Lower = cheaper but swaps more often; 3000 swaps
        # less (smoother) for a little more cost. Only consulted when ONCALL_CONTEXT_MODE=cycle.
        raw_cycle = os.environ.get("ONCALL_CYCLE_TOKENS", "2500").strip()
        cycle_tokens = int(raw_cycle) if raw_cycle else 2500
        return cls(
            model=os.environ.get("GEMINI_LIVE_MODEL", "gemini-3.1-flash-live-preview"),
            voice=os.environ.get("GEMINI_LIVE_VOICE", "Charon"),
            # Indian English by default. The pipecat Settings default is en-US, so a COLD session
            # (the greeting, and every fresh session after a cycle swap) speaks US-accented English
            # and only drifts toward Indian as audio accumulates — heard as the accent "jumping to a
            # western AI voice" on start and on each swap. Pinning en-IN makes the accent consistent
            # from the first word regardless of context state. GEMINI_LIVE_LANGUAGE overrides.
            language=os.environ.get("GEMINI_LIVE_LANGUAGE", "en-IN"),
            thinking_level=os.environ.get("GEMINI_LIVE_THINKING_LEVEL", "minimal"),
            context_compression=os.environ.get("GEMINI_CONTEXT_COMPRESSION", "1") == "1",
            compression_trigger_tokens=trigger,
            session_resumption=os.environ.get("GEMINI_SESSION_RESUMPTION", "1") == "1",
            input_transcription=os.environ.get("GEMINI_INPUT_TRANSCRIPTION", "1") == "1",
            output_transcription=os.environ.get("GEMINI_OUTPUT_TRANSCRIPTION", "1") == "1",
            context_mode=os.environ.get("ONCALL_CONTEXT_MODE", "native"),
            cycle_tokens=cycle_tokens,
            enable_affective_dialog=os.environ.get("GEMINI_AFFECTIVE_DIALOG", "0") == "1",
            api_key=(os.environ.get("GOOGLE_API_KEY", "").strip()
                     or os.environ.get("GEMINI_API_KEY", "").strip()),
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


def _build_cycling_service_class(base):
    """Define CyclingGeminiLiveService as a subclass of the (lazily imported) pipecat base.

    Defined inside a function because the base class lives in `pipecat-ai[google]`, which is only
    installed in the isolated voice venv — importing it at module top would break the offline unit
    tests (and the text brain) that import this module without the voice deps.
    """
    from loguru import logger  # loguru ships with pipecat; lazy so the offline path never needs it

    class CyclingGeminiLiveService(base):
        """Gemini Live with a text-context CYCLE to hold S2S cost at ~Rs 1.5/min instead of ~Rs 4.5.

        The cost problem (measured, real tokens): a native-audio Live session keeps every audio
        token of the whole call in one server-side context and re-bills it, at the $3 audio rate,
        on EVERY turn. Sliding-window compression (the other, default path) bounds that context but
        the bounded window is still AUDIO — so cost is capped, not cut.

        The cycle instead periodically throws the audio away. When Gemini reports the accumulated
        context (`prompt_token_count`) has crossed `cycle_tokens`, we open a FRESH Live session and
        re-seed it from the pipecat LLMContext — which, for a realtime service, holds the call as
        TEXT transcripts (input/output transcription), not audio. So the new session starts a few
        hundred cheap text tokens instead of thousands of dollar-rate audio tokens. Context grows
        again, we cycle again: a sawtooth that keeps the average context small. This is the live
        version of the offline-proven fix (kb-pipeline/test_text_context.py, test_sweep.py).

        Why this and not just a lower compression trigger: compression keeps AUDIO in the window
        (billed at $3), the cycle reseeds as TEXT (billed at $0.75) AND resets the window to near
        zero — so at the same threshold the cycle is materially cheaper. The two are independent
        and can both be on; with cycle_tokens < compression trigger, the cycle fires first.

        Mechanics that make it safe (see pipecat GeminiLiveLLMService):
        - The base `_reconnect()` normally RESUMES via `_session_resumption_handle`, which would
          restore the audio we are trying to shed. We clear the handle first, so `_reconnect` opens
          a genuinely fresh session and `_handle_session_ready` routes to
          `_create_initial_response(for_reconnect=True)` — the text re-seed.
        - On Gemini 3.x that re-seed is silent (trigger_inference=False): no recap, no re-greeting,
          it just primes history and waits for the caller's next turn.
        - We cycle right AFTER `turn_complete` (bot turn already closed) and run it as its own task,
          so it is not cancelling the receive loop it was signalled from. Disconnect precedes
          connect, so we never hold two sessions at once (free-tier 3-session cap stays safe).

        Cost of the cycle: the ~0.7s reconnect drops any caller audio spoken during it. That window
        lands just after Shubh finishes speaking (usually a natural pause) and only every ~4 turns
        at 2500, so it is rarely hit; raising cycle_tokens trades a little cost for fewer swaps.
        """

        def __init__(self, *, cycle_tokens: int, **kwargs):
            super().__init__(**kwargs)
            self._cycle_tokens = cycle_tokens if cycle_tokens and cycle_tokens > 0 else None
            self._cycling = False
            self._cycles = 0

        async def _handle_msg_usage_metadata(self, message):
            # Let the base record the real per-turn usage metrics first (the usage observer and cost
            # analysis depend on them), THEN decide whether this turn tipped us over the threshold.
            await super()._handle_msg_usage_metadata(message)
            if (self._cycle_tokens is None or self._cycling or self._disconnecting
                    or not self._session):
                return
            um = getattr(message, "usage_metadata", None)
            prompt_tokens = (getattr(um, "prompt_token_count", 0) or 0) if um else 0
            if prompt_tokens < self._cycle_tokens:
                return
            # Threshold crossed and the bot turn just completed: recycle on a separate task so we
            # don't cancel the receive loop that is invoking us.
            self._cycling = True
            self.create_task(self._cycle(prompt_tokens))

        async def _cycle(self, prompt_tokens: int):
            import time as _time
            try:
                if self._disconnecting or not self._session:
                    return
                self._cycles += 1
                # Drop the resumption handle so _reconnect() opens a FRESH session (no server-side
                # resume) and re-seeds from the text LLMContext instead of restoring the audio.
                self._session_resumption_handle = None
                started = _time.monotonic()
                await self._reconnect()
                # The swap's wall-clock IS the "call went quiet for a moment" the user hears — caller
                # audio is dropped from _disconnect until _ready_for_realtime_input flips true again.
                # Log it as a hard number so the stutter is measured, not guessed: if it's >~1s we
                # raise ONCALL_CYCLE_TOKENS (fewer swaps) or prewarm; if ~0.7s it's the expected cost.
                swap_ms = (_time.monotonic() - started) * 1000
                logger.info(
                    f"[cycle #{self._cycles}] context {prompt_tokens} >= {self._cycle_tokens} tok; "
                    f"recycled to text-only history in {swap_ms:.0f}ms (audio context dropped)")
            except Exception as e:  # never let a failed cycle kill the call — stay on the old session
                logger.warning(f"[cycle] recycle failed, continuing on existing session: {e}")
            finally:
                self._cycling = False

    return CyclingGeminiLiveService


def build_live_service(config: GeminiLiveConfig, system_instruction: str):
    """Construct the pipecat Gemini Live service. Imported lazily so the module (and its tests) load
    without `pipecat-ai[google]` / `google-genai` installed.

    Two context strategies, selected by config.context_mode:
      - "native" (default): one long-lived session with sliding-window compression. Proven, zero
        stalls; cost ~Rs 4.5/min because the bounded window is still audio.
      - "cycle": CyclingGeminiLiveService — recycles the session to text at config.cycle_tokens so
        audio never accumulates. Target ~Rs 1.5/min. Compression stays configured underneath as a
        backstop (the cycle fires first when cycle_tokens < the compression trigger).
    """
    if not config.configured:
        raise RuntimeError(
            "GOOGLE_API_KEY (or GEMINI_API_KEY) and GEMINI_LIVE_MODEL are required for a live call"
        )
    from pipecat.services.google.gemini_live.llm import (GeminiLiveLLMService,
                                                         ContextWindowCompressionParams)

    # Enable sliding-window context compression. WHY this is not optional: a Gemini Live audio
    # session accumulates the whole call (every audio token, both directions) in one growing
    # context. With compression OFF — the pipecat default — the session simply stops responding
    # once that context nears the model's window. We watched exactly this in a real call: prompt
    # tokens climbed 1952 -> 5620 -> 18052 -> 30757 over ~4 minutes and then Shubh went silent
    # mid-conversation with no error and no disconnect. enabled=True turns on the sliding window,
    # which drops the oldest turns instead of stalling, so the call runs indefinitely.
    #
    # trigger_tokens is the real lever: the pipecat/Google default (None) compresses at ~80% of the
    # full context window, which is tens of thousands of tokens and never fires inside a 10-minute
    # call — so context (and per-turn cost) still climbs the whole time. We cap it explicitly
    # (config default 16000, GEMINI_COMPRESSION_TRIGGER) so the live context plateaus after ~10-12
    # turns and each turn re-bills a bounded prefix. Safe because the manuals live behind a tool
    # call, not in context — a dropped old turn costs nothing the agent can't re-fetch.
    cwc = ContextWindowCompressionParams(enabled=config.context_compression,
                                         trigger_tokens=config.compression_trigger_tokens)
    # language pins the accent (en-IN) so a cold/fresh session doesn't fall back to US delivery.
    # enable_affective_dialog is experimental (tone/expression adaptation) — off by default; some
    # API versions reject it and end the session, which is why it's an opt-in console toggle.
    settings = GeminiLiveLLMService.Settings(
        context_window_compression=cwc, language=config.language,
        enable_affective_dialog=config.enable_affective_dialog)
    common = dict(
        api_key=config.api_key,
        model=config.model,
        voice_id=config.voice,
        system_instruction=system_instruction,
        tools=build_tools_schema(),
        settings=settings,
    )
    if config.context_mode == "cycle":
        cls = _build_cycling_service_class(GeminiLiveLLMService)
        return cls(cycle_tokens=config.cycle_tokens, **common)
    return GeminiLiveLLMService(**common)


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
