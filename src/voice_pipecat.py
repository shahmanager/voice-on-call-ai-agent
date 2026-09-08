"""Live Vobiz -> Pipecat -> grounded controller -> Sarvam call service.

Retrieval, safety, memory, and auditing remain in ``oncall_engineer``. The LLM never
chooses whether to search and is never given a side-effect handler from the audio path.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import agent_toolkit
import oncall_engineer
from oncall_persona import AcknowledgementPolicy, DEFAULT_PERSONA, action_confirmation_line
from oncall_session import CallCapacityError, CallSession, SessionRegistry
from reasoner import (FallbackReasoner, ReasonerConfig, ReasonerError, SpokenTurnStream,
                      configured_reasoners_from_env, normalize_for_speech)
from vobiz_serializer import VobizFrameSerializer, VobizProtocol

# FastAPI resolves an endpoint's parameter annotations with get_type_hints against the endpoint's
# MODULE globals. Because this file uses `from __future__ import annotations`, the create_app
# endpoints carry the annotations as the *strings* "WebSocket"/"Request"; a function-local import
# inside create_app is invisible to that resolution, so FastAPI cannot see that `websocket` is a
# WebSocket, silently registers the route, and never invokes the handler (the connection is denied
# before it runs — which also breaks the real Vobiz call, not just a local test). Importing the
# annotated types HERE, at module scope, is what makes those hints resolve. Guarded because
# fastapi is only present in the isolated voice venv.
try:
    from fastapi import Request, WebSocket
except ImportError:  # pragma: no cover - the text brain runs without the voice deps
    Request = WebSocket = None  # type: ignore[assignment,misc]

DB = Path(os.environ.get("VANTAGE_DB", "demo.db"))
MAX_CALLS = int(os.environ.get("ONCALL_MAX_CALLS", "3"))
SESSIONS = SessionRegistry(max_calls=MAX_CALLS)
_TASKS: dict[tuple[str, str], Any] = {}

# The agent's write toolkit — the SAME module the dashboard uses (agent_toolkit / oncall_records),
# so an order logged on a call and one logged on the Workbench are one system. Actions are
# client-configurable; a live deployment builds this from the client manifest.
TOOLKIT = agent_toolkit.ToolkitRegistry()

# --- Live tuning console -------------------------------------------------------------------------
# The browser demo can send per-call overrides (architecture + voice/speech/behaviour params) as
# query params, so the owner can A/B the three architectures and every knob from the link itself
# without restarting the server. Overrides are per-call (parsed into a dict threaded through
# build_task) — never written to os.environ, which would race across concurrent calls. Everything
# is whitelisted and bounded here; an unknown or out-of-range value is dropped and the env/default
# stands. This is a demo affordance behind the browser token; it changes voice/behaviour only,
# never auth or the tool allowlist.

# Gemini Live native-audio voices (S2S paths). Source: Gemini Live API voice list.
GEMINI_VOICES = ["Puck", "Charon", "Kore", "Fenrir", "Aoede", "Leda", "Orus", "Zephyr",
                 "Autonoe", "Umbriel", "Erinome", "Laomedeia", "Schedar", "Achird", "Sadaltager",
                 "Sulafat", "Algieba", "Despina", "Enceladus", "Iapetus", "Algenib", "Rasalgethi",
                 "Achernar", "Alnilam", "Gacrux", "Pulcherrima", "Vindemiatrix", "Sadachbia",
                 "Zubenelgenubi", "Callirrhoe"]
# Sarvam bulbul TTS speakers (cascade path). v3 + v2 names.
SARVAM_VOICES = ["aditya", "dev", "rohan", "amit", "priya", "anushka", "arya", "maya",
                 "abhilash", "hitesh", "karun", "vidya"]
LANGUAGES = ["en-IN", "en-US", "hi-IN", "en-GB"]
THINKING_LEVELS = ["minimal", "moderate", "high"]
# arch -> (voice_mode, context_mode). Three architectures the owner compares.
ARCH_MAP = {
    "cascade": ("cascade", "native"),      # Sarvam STT + text LLM + Sarvam TTS
    "sliding": ("gemini_live", "native"),  # Gemini S2S, one session, sliding-window compression
    "cycle":   ("gemini_live", "cycle"),   # Gemini S2S, text-context session cycling
}


def _clamp_int(v, lo, hi):
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return None


def _clamp_float(v, lo, hi):
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return None


def _parse_overrides(query_params) -> dict[str, Any]:
    """Whitelist + bound the per-call tuning params from the demo page. Unknown/out-of-range → dropped."""
    def g(k):
        v = query_params.get(k)
        return v.strip() if isinstance(v, str) else v

    o: dict[str, Any] = {}
    arch = (g("arch") or "").lower()
    if arch in ARCH_MAP:
        o["arch"] = arch
    if (voice := g("voice")) and voice in GEMINI_VOICES:
        o["voice"] = voice
    if (lang := g("language")) and lang in LANGUAGES:
        o["language"] = lang
    if (tl := g("thinking")) and tl in THINKING_LEVELS:
        o["thinking"] = tl
    if (aff := g("affective")) is not None:
        o["affective"] = str(aff).lower() in ("1", "true", "on", "yes")
    if (ct := _clamp_int(g("cycle_tokens"), 1500, 30000)) is not None:
        o["cycle_tokens"] = ct
    if (comp := _clamp_int(g("compression_trigger"), 2000, 60000)) is not None:
        o["compression_trigger"] = comp
    if (mw := _clamp_int(g("max_words"), 10, 120)) is not None:
        o["max_words"] = mw
    # cascade (Sarvam / VAD) knobs
    if (tv := g("tts_voice")) and tv in SARVAM_VOICES:
        o["tts_voice"] = tv
    if (tm := g("tts_model")) and tm in ("bulbul:v2", "bulbul:v3"):
        o["tts_model"] = tm
    if (tp := _clamp_float(g("tts_pace"), 0.5, 2.0)) is not None:
        o["tts_pace"] = tp
    if (vs := _clamp_float(g("vad_stop"), 0.05, 1.5)) is not None:
        o["vad_stop"] = vs
    if (tt := _clamp_float(g("turn_timeout"), 0.1, 3.0)) is not None:
        o["turn_timeout"] = tt
    return o


def _override_arch(overrides: dict[str, Any]) -> str:
    """The effective architecture: explicit override, else derived from the process env defaults."""
    if overrides.get("arch"):
        return overrides["arch"]
    if os.environ.get("ONCALL_VOICE_MODE", "cascade") == "gemini_live":
        return "cycle" if os.environ.get("ONCALL_CONTEXT_MODE", "native") == "cycle" else "sliding"
    return "cascade"


async def log_call_action(session: CallSession, action_key: str, fields: dict[str, Any], *,
                          confirmed: bool, action_nonce: int | None = None) -> dict[str, Any]:
    """Log an agent action (order/ticket/callback/…) from a live call to the dashboard.

    The single write seam the voice agent uses to *act*, mirroring the dashboard's /action route.
    A side-effect action writes ONLY when the caller has confirmed — that spoken "yes" is the
    approval the toolkit requires, exactly as a dispatcher's click is on the screen. Returns
    ``{"needs_confirmation": True, ...}`` when not yet confirmed, so the controller asks first and
    never logs an order the caller did not agree to. Runs the DB write off the event loop.
    """
    action = TOOLKIT.get(action_key)                      # ToolkitError if the client disabled it
    if action.side_effect and not confirmed:
        return {"needs_confirmation": True, "action": action.key, "label": action.label}
    # A confirmed call action is approved by the caller; the generation token stamps which turn.
    approval_id = max(1, int(action_nonce or session.action_sequence or 1))
    result = await asyncio.to_thread(
        agent_toolkit.log_action, DB, action_key, fields, registry=TOOLKIT,
        tenant_id=session.tenant_id, call_id=session.call_id, client=session.client,
        created_by="voice-agent", approval_id=approval_id,
        idempotency_key=f"{session.call_id}:{action_key}:{approval_id}")
    _event("action_logged", session, action=action_key, target=result.get("target"),
           duplicate=bool(result.get("duplicate")))
    return result


def _event(name: str, session: CallSession, **fields: Any) -> None:
    """PII-safe structured event for latency and cost dashboards."""
    print(json.dumps({"event": name, "tenant_id": session.tenant_id,
                      "call_id": session.call_id, "ts": time.time(), **fields},
                     separators=(",", ":"), default=str), flush=True)


def _authorized(headers: Any, query_token: str = "") -> bool:
    """Accept the carrier header or the explicitly enabled, lower-privilege demo token."""
    carrier_expected = os.environ.get("VOBIZ_WEBHOOK_SECRET", "")
    carrier_supplied = str(headers.get("x-oncall-token", ""))
    if carrier_expected and carrier_supplied and hmac.compare_digest(
            carrier_expected, carrier_supplied):
        return True
    browser_expected = os.environ.get("ONCALL_BROWSER_TOKEN", "")
    browser_enabled = os.environ.get("ONCALL_ENABLE_BROWSER_DEMO", "0") == "1"
    return bool(browser_enabled and browser_expected and query_token and
                hmac.compare_digest(browser_expected, str(query_token)))


def _latest_user_text(context: Any) -> str:
    for message in reversed(context.messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content", "")
            if isinstance(content, str):
                return content.strip()[:1000]
            if isinstance(content, list):
                text = " ".join(str(item.get("text", "")) for item in content
                                if isinstance(item, dict) and item.get("type") in {"text", "input_text"})
                return text.strip()[:1000]
    return ""


def _voice_imports() -> dict[str, Any]:
    """Import the optional Pipecat runtime only inside the isolated voice process."""
    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams
    from pipecat.frames.frames import (InputAudioRawFrame, InterruptionFrame, LLMContextFrame,
        LLMFullResponseEndFrame, LLMFullResponseStartFrame, OutputAudioRawFrame, TextFrame,
        TTSSpeakFrame)
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair, LLMUserAggregatorParams)
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.services.sarvam.stt import SarvamSTTService
    from pipecat.services.sarvam.tts import SarvamTTSService
    from pipecat.services.tts_service import TextAggregationMode
    from pipecat.transcriptions.language import Language
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
    from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
    from pipecat.turns.user_turn_strategies import UserTurnStrategies
    return locals()


def build_gemini_live_task(websocket: Any, session: CallSession, overrides: dict[str, Any] | None = None):
    """Assemble the Gemini Live S2S pipeline: Vobiz audio <-> one Gemini Live model.

    STATUS: assembles against pipecat's GeminiLiveLLMService; the live audio call is what the human
    tests (needs pipecat-ai[google], GOOGLE_API_KEY, a real DID). The decidable logic — tool
    allowlist, fail-closed grounding, danger override, checkpoint — is covered by
    tests/test_gemini_live_core.py with a fake provider. Reuses the Vobiz serializer, session,
    persona, and KB; adds no business-write tools (Phase 1 is read-only, handoff §7).

    `overrides` carries the live-console per-call tuning (arch/voice/language/cycle/compression/…);
    applied on top of the env config via dataclasses.replace so the process defaults still stand
    for a direct (non-console) call.
    """
    import gemini_live
    from dataclasses import replace
    from oncall_persona import DEFAULT_PERSONA
    from context_checkpoint import CallCheckpoint
    from grounded_tools import GroundedToolDispatcher
    p = _voice_imports()
    overrides = overrides or {}

    config = gemini_live.GeminiLiveConfig.from_env()
    # Map the chosen architecture onto the two Gemini knobs, then layer the individual overrides.
    _, ctx_mode = ARCH_MAP.get(_override_arch(overrides), (None, config.context_mode))
    delta: dict[str, Any] = {"context_mode": ctx_mode}
    if "voice" in overrides:
        delta["voice"] = overrides["voice"]
    if "language" in overrides:
        delta["language"] = overrides["language"]
    if "thinking" in overrides:
        delta["thinking_level"] = overrides["thinking"]
    if "cycle_tokens" in overrides:
        delta["cycle_tokens"] = overrides["cycle_tokens"]
    if "compression_trigger" in overrides:
        delta["compression_trigger_tokens"] = overrides["compression_trigger"]
    if "affective" in overrides:
        delta["enable_affective_dialog"] = overrides["affective"]
    config = replace(config, **delta)
    _event("config_applied", session, arch=_override_arch(overrides), voice=config.voice,
           language=config.language, context_mode=config.context_mode,
           cycle_tokens=config.cycle_tokens, compression_trigger=config.compression_trigger_tokens)

    persona = replace(DEFAULT_PERSONA, max_words=overrides["max_words"]) if "max_words" in overrides \
        else DEFAULT_PERSONA
    instruction = gemini_live.build_system_instruction(
        persona, device=session.device_model or session.device_family)
    llm = gemini_live.build_live_service(config, instruction)

    dispatcher = GroundedToolDispatcher(DB, tenant_id=session.tenant_id,
                                        device_family=session.device_family)
    checkpoint = CallCheckpoint(tenant_id=session.tenant_id, call_id=session.call_id)
    controller = gemini_live.GeminiLiveController(session, dispatcher, checkpoint)

    async def _tool(params):
        # A model-proposed call runs through the same fail-closed dispatcher the tests exercise.
        result = await controller.handle_function_call(params.function_name, params.arguments or {})
        await params.result_callback(result)

    for name in ("search_printer_knowledge", "diagnose_printer"):
        llm.register_function(name, _tool)

    serializer = VobizFrameSerializer(VobizProtocol(input_sample_rate=16000, output_sample_rate=24000))
    vad = p["SileroVADAnalyzer"]()
    transport = p["FastAPIWebsocketTransport"](websocket=websocket,
        params=p["FastAPIWebsocketParams"](audio_in_enabled=True, audio_out_enabled=True,
            audio_in_sample_rate=16000, audio_out_sample_rate=24000,
            add_wav_header=False, vad_analyzer=vad, serializer=serializer,
            session_timeout=3900, allowed_origins=[]))
    context = p["LLMContext"](messages=[])
    aggregators = p["LLMContextAggregatorPair"](context)
    pipeline = p["Pipeline"]([transport.input(), aggregators.user(), llm,
                              transport.output(), aggregators.assistant()])
    # Test-only: when ONCALL_USAGE_LOG names a file, capture the real per-turn Gemini Live token
    # breakdown (prompt / completion / cached / audio-in / audio-out) as JSONL so we can measure
    # token consumption and cost, and see whether context compression + tool trimming actually
    # flatten the per-turn prompt curve. Off unless the env var is set, so it never touches a real
    # call. `cache_read_input_tokens` is the one that decides real cost — Live bills re-sent
    # context at the cheaper cached rate, so raw prompt_tokens is only an upper bound.
    observers = []

    # Always-on startup/latency probe: log the wall-clock from pipeline start to the FIRST bot audio
    # frame (the opening greeting), and each subsequent turn's first-audio gap. This turns "there's a
    # 3-4s delay on start" and "it went quiet mid-call" into measured numbers we can attack, instead
    # of guessing. Cheap (a couple of monotonic() reads per turn); never logs audio or PII.
    from pipecat.observers.base_observer import BaseObserver

    class _LatencyObserver(BaseObserver):
        def __init__(self, call_id: str):
            super().__init__()
            self._call_id = call_id
            self._t0 = time.monotonic()      # pipeline assembled ~= caller connected
            self._greeting_logged = False
            self._awaiting_first_audio = True
            self._turn_started: float | None = None

        async def on_push_frame(self, data):
            name = type(data.frame).__name__
            if name in ("TranscriptionFrame",):
                # Caller finished speaking -> start the clock for this turn's first reply audio.
                self._turn_started = time.monotonic()
                self._awaiting_first_audio = True
            elif name == "TTSAudioRawFrame" and self._awaiting_first_audio:
                self._awaiting_first_audio = False
                now = time.monotonic()
                if not self._greeting_logged:
                    self._greeting_logged = True
                    print(json.dumps({"event": "startup_first_audio", "call_id": self._call_id,
                                      "ms": round((now - self._t0) * 1000, 1)}, default=str), flush=True)
                elif self._turn_started is not None:
                    print(json.dumps({"event": "turn_first_audio", "call_id": self._call_id,
                                      "ms": round((now - self._turn_started) * 1000, 1)}, default=str),
                          flush=True)

    observers.append(_LatencyObserver(session.call_id))

    usage_log = os.environ.get("ONCALL_USAGE_LOG")
    if usage_log:
        from pipecat.observers.base_observer import BaseObserver
        from pipecat.frames.frames import MetricsFrame
        from pipecat.metrics.metrics import LLMUsageMetricsData

        class _UsageObserver(BaseObserver):
            def __init__(self, path: str, call_id: str):
                super().__init__()
                self._path, self._call_id, self._seen = path, call_id, set()

            async def on_push_frame(self, data):
                frame = data.frame
                if not isinstance(frame, MetricsFrame):
                    return
                for item in frame.data:
                    if not isinstance(item, LLMUsageMetricsData):
                        continue
                    if id(item) in self._seen:  # same MetricsFrame is pushed to several processors
                        continue
                    self._seen.add(id(item))
                    t = item.value
                    with open(self._path, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "call_id": self._call_id, "ts": time.time(),
                            "prompt_tokens": t.prompt_tokens, "completion_tokens": t.completion_tokens,
                            "total_tokens": t.total_tokens,
                            "cache_read_input_tokens": t.cache_read_input_tokens or 0,
                            "input_audio_tokens": t.input_audio_tokens or 0,
                            "output_audio_tokens": t.output_audio_tokens or 0,
                            "reasoning_tokens": t.reasoning_tokens or 0}) + "\n")

        observers.append(_UsageObserver(usage_log, session.call_id))

    task = p["PipelineTask"](pipeline, params=p["PipelineParams"](
        enable_metrics=True, enable_usage_metrics=True,
        audio_in_sample_rate=16000, audio_out_sample_rate=24000), observers=observers)

    @transport.event_handler("on_client_disconnected")
    async def _on_client_disconnected(_transport, _client):
        # End the pipeline when the caller's WebSocket drops. Without this, runner.run(task) never
        # returns on a browser/phone disconnect (there's no telephony hangup webhook for the demo),
        # so the vobiz_media finally never runs and the capacity slot leaks — the 3/3-then-403 bug.
        # Cancelling here lets runner.run() return, which triggers SESSIONS.close in that finally.
        await task.cancel(reason="client_disconnected")

    return task, p["PipelineRunner"]()


def build_task(websocket: Any, session: CallSession, overrides: dict[str, Any] | None = None):
    """Assemble one fully isolated call pipeline against Pipecat 1.7.x.

    The architecture is chosen per call: 'cascade' (Sarvam STT -> reasoner -> Sarvam TTS, this
    function), 'sliding' or 'cycle' (both the Gemini Live S2S model, differing only in context
    strategy). `overrides` (from the live console) picks the architecture and its knobs; with no
    override the process env decides (ONCALL_VOICE_MODE / ONCALL_CONTEXT_MODE). The cascade stays
    the tested default; the S2S path is lazily built so it never affects cascade imports."""
    overrides = overrides or {}
    if _override_arch(overrides) in ("cycle", "sliding"):
        return build_gemini_live_task(websocket, session, overrides)
    p = _voice_imports()
    FrameProcessor, FrameDirection = p["FrameProcessor"], p["FrameDirection"]
    LLMContextFrame, InterruptionFrame = p["LLMContextFrame"], p["InterruptionFrame"]
    ResponseStart, ResponseEnd, TextFrame, TTSSpeakFrame = (
        p["LLMFullResponseStartFrame"], p["LLMFullResponseEndFrame"], p["TextFrame"],
        p["TTSSpeakFrame"])
    config = ReasonerConfig.from_env()
    reasoner = FallbackReasoner(configured_reasoners_from_env())

    class AudioMeter(FrameProcessor):
        def __init__(self, metric: str, frame_type):
            super().__init__(name=f"{metric}-{session.call_id}")
            self.metric, self.frame_type = metric, frame_type

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, self.frame_type) and frame.sample_rate and frame.num_channels:
                seconds = len(frame.audio) / (2 * frame.sample_rate * frame.num_channels)
                session.metrics[self.metric] = session.metrics.get(self.metric, 0.0) + seconds
                if self.metric == "tts_audio_seconds":
                    turn_started = session.metrics.pop("_turn_started_monotonic", None)
                    if turn_started is not None:
                        latency_ms = (time.monotonic() - turn_started) * 1000
                        session.metrics["last_controller_to_audio_ms"] = latency_ms
                        _event("tts_first_audio", session, latency_ms=round(latency_ms, 2))
            await self.push_frame(frame, direction)

    class GroundedVoiceController(FrameProcessor):
        def __init__(self):
            super().__init__(name=f"grounded-controller-{session.call_id}")
            self._last_utterance = ""
            self._turn_count = 0
            self._active_response: asyncio.Task | None = None
            self._acknowledgements = AcknowledgementPolicy(
                threshold_ms=int(os.environ.get("ONCALL_ACK_THRESHOLD_MS", "350")),
                min_turn_gap=int(os.environ.get("ONCALL_ACK_MIN_TURN_GAP", "3")))

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, InterruptionFrame):
                session.interrupt()
                if self._active_response and not self._active_response.done():
                    self._active_response.cancel()
                _event("barge_in", session)
                await self.push_frame(frame, direction)
                return
            if not isinstance(frame, LLMContextFrame):
                await self.push_frame(frame, direction)
                return
            utterance = _latest_user_text(frame.context)
            if not utterance or utterance == self._last_utterance:
                return
            self._last_utterance = utterance
            self._turn_count += 1
            if self._active_response and not self._active_response.done():
                session.interrupt()
                self._active_response.cancel()
            self._active_response = self.create_task(
                self._handle_utterance(utterance, session.generation),
                name=f"reply-{session.call_id}-{self._turn_count}")

        async def _speak_short(self, text: str) -> None:
            await self.push_frame(ResponseStart())
            await self.push_frame(TextFrame(normalize_for_speech(text) + " "))
            await self.push_frame(ResponseEnd())

        async def _handle_pending_action(self, utterance: str) -> bool:
            if not session.pending_action:
                return False
            status, action = session.resolve_pending_action(utterance)
            if status == "ambiguous":
                reply = "Just to confirm, should I record that for you?"
            elif status == "declined":
                reply = "No problem, I haven't recorded it. What would you like to do next?"
            elif status == "confirmed" and action:
                try:
                    await log_call_action(session, action["key"], action["fields"], confirmed=True,
                                          action_nonce=action.get("nonce"))
                    reply = "Done, I've recorded that for you. Is there anything else?"
                except Exception as exc:  # noqa: BLE001 - preserve the live call
                    _event("action_failed", session, action=action.get("key"),
                           error_type=type(exc).__name__)
                    reply = "I couldn't record that just now. Shall I arrange a callback instead?"
            else:
                return False
            await self._speak_short(reply)
            await asyncio.to_thread(
                oncall_engineer.log_conversation_turn, DB, tenant_id=session.tenant_id,
                call_id=session.call_id, client=session.client, actor=session.actor,
                utterance=utterance, reply=reply, mode=f"action_{status}")
            return True

        async def _handle_utterance(self, utterance: str, generation: int) -> None:
            try:
                await self._run_turn(utterance, generation)
            except asyncio.CancelledError:
                _event("response_cancelled", session)
                raise

        async def _run_turn(self, utterance: str, generation: int) -> None:
            if await self._handle_pending_action(utterance):
                return
            session.observe_caller(utterance)
            started = time.monotonic()
            session.metrics["_turn_started_monotonic"] = started
            prepared = await asyncio.to_thread(
                oncall_engineer.prepare_turn, DB, utterance, actor=session.actor,
                permissions=frozenset({"kb:read"}), device_model=session.device_model,
                device_family=session.device_family, call_id=session.call_id,
                client=session.client, tenant_id=session.tenant_id)
            if prepared.device.get("known"):
                session.device_model = prepared.device.get("display_name", session.device_model)
                session.device_family = prepared.device.get("device_family", session.device_family)
            session.capture_problem(utterance)
            session.phase = "guide" if prepared.retrieval.get("found") else "understand"
            _event("turn_prepared", session,
                   retrieval_ms=round((time.monotonic() - started) * 1000, 2),
                   grounded=bool(prepared.retrieval.get("found")))
            if prepared.immediate_reply:
                spoken = normalize_for_speech(prepared.immediate_reply)
                await self._speak_short(spoken)
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, spoken, mode="safety_rule")
                return
            fallback = normalize_for_speech(oncall_engineer.deterministic_reply(prepared))
            if not reasoner.configured:
                await self._speak_short(fallback)
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, fallback, mode="deterministic")
                return
            system, user = oncall_engineer.streaming_prompt(
                prepared, call_state=session.prompt_context())
            full = []
            spoken_chunks: list[str] = []
            requested: list[dict[str, Any]] = []
            first_token = False
            response_started = False
            stream = SpokenTurnStream()
            iterator = reasoner.stream(system, user, max_tokens=180).__aiter__()
            first_task = asyncio.create_task(anext(iterator), name=f"first-token-{session.call_id}")
            try:
                reasoner_started = time.monotonic()
                done, _ = await asyncio.wait(
                    {first_task}, timeout=self._acknowledgements.threshold_ms / 1000)
                if not done and self._acknowledgements.should_speak(
                    turn=self._turn_count,
                    elapsed_ms=(time.monotonic() - reasoner_started) * 1000,
                    grounded=bool(prepared.retrieval.get("found"))):
                    filler = DEFAULT_PERSONA.thinking_filler(self._turn_count)
                    await self.push_frame(TTSSpeakFrame(filler, append_to_context=False))
                    session.metrics["fillers"] = session.metrics.get("fillers", 0.0) + 1
                try:
                    first_delta = await first_task
                except StopAsyncIteration:
                    first_delta = ""
                deltas = _prepend_async(first_delta, iterator)
                async for delta in deltas:
                    if not session.is_current(generation):
                        return
                    if not first_token:
                        first_token = True
                        session.metrics["llm_turns"] = session.metrics.get("llm_turns", 0.0) + 1
                        _event("reasoner_first_token", session,
                               latency_ms=round((time.monotonic() - started) * 1000, 2),
                               provider=reasoner.active_config.provider,
                               model=reasoner.active_config.model)
                    full.append(delta)
                    for sentence in stream.feed(delta):
                        if not response_started:
                            await self.push_frame(ResponseStart())
                            response_started = True
                        spoken_chunks.append(sentence)
                        await self.push_frame(TextFrame(sentence + " "))
                tail, requested = stream.finish()
                for sentence in tail:
                    if not response_started:
                        await self.push_frame(ResponseStart())
                        response_started = True
                    spoken_chunks.append(sentence)
                    await self.push_frame(TextFrame(sentence + " "))
                for act in requested[:1]:
                    session.propose_action(act["key"], act["fields"])
                    _event("action_proposed", session, action=act["key"])
                if requested:
                    confirmation = action_confirmation_line(" ".join(spoken_chunks))
                    if confirmation:
                        if not response_started:
                            await self.push_frame(ResponseStart())
                            response_started = True
                        spoken_chunks.append(confirmation)
                        await self.push_frame(TextFrame(confirmation + " "))
                provider = reasoner.active_config.provider if reasoner.active_config else config.provider
                reply, mode = " ".join(spoken_chunks).strip() or fallback, f"model:{provider}"
                if not spoken_chunks and session.is_current(generation):
                    await self.push_frame(ResponseStart())
                    response_started = True
                    await self.push_frame(TextFrame(reply + " "))
            except ReasonerError:
                tail, _ = stream.finish()
                for sentence in tail:
                    if not response_started:
                        await self.push_frame(ResponseStart())
                        response_started = True
                    spoken_chunks.append(sentence)
                    await self.push_frame(TextFrame(sentence + " "))
                reply = " ".join(spoken_chunks).strip() or fallback
                mode = "partial" if spoken_chunks else "deterministic_fallback"
                if not spoken_chunks and session.is_current(generation):
                    await self.push_frame(ResponseStart())
                    response_started = True
                    await self.push_frame(TextFrame(reply + " "))
                _event("reasoner_error", session, provider=(
                    reasoner.active_config.provider if reasoner.active_config else config.provider))
            if session.is_current(generation):
                if not response_started:
                    await self.push_frame(ResponseStart())
                await self.push_frame(ResponseEnd())
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, reply, mode=mode)
                if prepared.retrieval.get("found") and not requested:
                    session.remember_instruction(reply)
                _event("turn_complete", session,
                       latency_ms=round((time.monotonic() - started) * 1000, 2), mode=mode)

    async def _prepend_async(first: str, iterator):
        if first:
            yield first
        async for item in iterator:
            yield item

    sarvam_key = os.environ.get("SARVAM_API_KEY", "")
    if not sarvam_key:
        raise RuntimeError("SARVAM_API_KEY is required for a live call")
    serializer = VobizFrameSerializer(VobizProtocol(input_sample_rate=16000, output_sample_rate=24000))
    # Live-console overrides fall back to env, which falls back to the tuned default.
    vad_stop = overrides.get("vad_stop", float(os.environ.get("ONCALL_VAD_STOP_SECS", "0.2")))
    turn_timeout = overrides.get("turn_timeout", float(os.environ.get("ONCALL_TURN_STOP_TIMEOUT", "0.6")))
    vad = p["SileroVADAnalyzer"](sample_rate=16000, params=p["VADParams"](stop_secs=vad_stop))
    strategies = p["UserTurnStrategies"](stop=[p["TurnAnalyzerUserTurnStopStrategy"](
        turn_analyzer=p["LocalSmartTurnAnalyzerV3"]())])
    user_params = p["LLMUserAggregatorParams"](
        vad_analyzer=vad, user_turn_strategies=strategies,
        user_turn_stop_timeout=turn_timeout)
    _event("config_applied", session, arch="cascade",
           tts_model=overrides.get("tts_model", os.environ.get("SARVAM_TTS_MODEL", "bulbul:v3")),
           tts_voice=overrides.get("tts_voice", os.environ.get("SARVAM_TTS_VOICE", "aditya")),
           tts_pace=overrides.get("tts_pace", float(os.environ.get("SARVAM_TTS_PACE", "1.0"))),
           vad_stop=vad_stop, turn_timeout=turn_timeout)
    transport = p["FastAPIWebsocketTransport"](websocket=websocket,
        params=p["FastAPIWebsocketParams"](audio_in_enabled=True, audio_out_enabled=True,
            audio_in_sample_rate=16000, audio_out_sample_rate=24000,
            audio_in_channels=1, audio_out_channels=1, add_wav_header=False,
            serializer=serializer, session_timeout=3900, allowed_origins=[]))
    stt = p["SarvamSTTService"](api_key=sarvam_key, sample_rate=16000, mode="codemix",
        settings=p["SarvamSTTService"].Settings(model="saaras:v3", language=None))
    tts = p["SarvamTTSService"](api_key=sarvam_key, sample_rate=24000,
        # The controller releases complete sentences while generation is still in progress.
        # Sentence aggregation preserves prosody and one response context avoids isolated clips.
        text_aggregation_mode=p["TextAggregationMode"].SENTENCE,
        # NB: do NOT set min_buffer_size — Sarvam's TTS WebSocket rejects it in the config
        # ("Input parameters has to be a valid...") and closes the socket immediately, so no
        # audio is ever produced. Reproduced directly against wss://api.sarvam.ai/text-to-speech/ws:
        # every other field is accepted; min_buffer_size alone triggers the reject.
        settings=p["SarvamTTSService"].Settings(
            # Shubh is male -> a male speaker. bulbul:v3 aditya is the natural default; env swaps
            # it (v3 males: aditya/dev/rohan/amit; v2 males: abhilash/hitesh/karun).
            # pace + preprocessing are tunable: SARVAM_TTS_PACE (0.9 = calmer), and
            # SARVAM_TTS_PREPROCESS=1 turns on Sarvam's text normalization (smoother numbers).
            # max_chunk_length is large so a phrase is synthesized whole -> smoother prosody.
            model=overrides.get("tts_model", os.environ.get("SARVAM_TTS_MODEL", "bulbul:v3")),
            voice=overrides.get("tts_voice", os.environ.get("SARVAM_TTS_VOICE", "aditya")),
            language=p["Language"].EN_IN, max_chunk_length=250,
            pace=overrides.get("tts_pace", float(os.environ.get("SARVAM_TTS_PACE", "1.0"))),
            enable_preprocessing=os.environ.get("SARVAM_TTS_PREPROCESS", "0") == "1"))
    context = p["LLMContext"](messages=[])
    aggregators = p["LLMContextAggregatorPair"](context, user_params=user_params)
    pipeline = p["Pipeline"]([transport.input(),
        AudioMeter("stt_audio_seconds", p["InputAudioRawFrame"]), stt, aggregators.user(),
        GroundedVoiceController(), tts,
        AudioMeter("tts_audio_seconds", p["OutputAudioRawFrame"]),
        transport.output(), aggregators.assistant()])
    task = p["PipelineTask"](pipeline, params=p["PipelineParams"](
        enable_metrics=True, enable_usage_metrics=True,
        audio_in_sample_rate=16000, audio_out_sample_rate=24000))

    @transport.event_handler("on_client_disconnected")
    async def _on_client_disconnected(_transport, _client):
        # End the pipeline when the caller's WebSocket drops. Without this, runner.run(task) never
        # returns on a browser/phone disconnect (there's no telephony hangup webhook for the demo),
        # so the vobiz_media finally never runs and the capacity slot leaks — the 3/3-then-403 bug.
        # Cancelling here lets runner.run() return, which triggers SESSIONS.close in that finally.
        await task.cancel(reason="client_disconnected")

    return task, p["PipelineRunner"]()


_LIVE_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Shubh — tuning console</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body{font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#0e1116;color:#e6edf3;
       margin:0;display:grid;place-items:start center;min-height:100vh;padding:18px 12px 40px}
  .card{background:#161b22;border:1px solid #2a323d;border-radius:16px;padding:22px;width:min(560px,94vw)}
  h1{font-size:19px;margin:0 0 2px} p.sub{color:#93a1b0;margin:0 0 16px;font-size:12px}
  .archs{display:flex;gap:6px;margin-bottom:14px}
  .archs button{flex:1;background:#0e1116;color:#93a1b0;border:1px solid #2a323d;border-radius:9px;
       padding:9px 6px;font:inherit;font-weight:600;font-size:12px;cursor:pointer}
  .archs button.on{background:#1f6feb;color:#fff;border-color:#1f6feb}
  .archs .h{font-size:10px;font-weight:500;opacity:.75;display:block;margin-top:2px}
  .row{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:7px 0;border-top:1px solid #20262e}
  .row label{font-size:13px;color:#c9d3de} .row .hint{font-size:10px;color:#6b7684;display:block}
  .row select,.row input[type=number]{background:#0e1116;color:#e6edf3;border:1px solid #2a323d;border-radius:8px;
       padding:7px 8px;font:inherit;font-size:13px;min-width:130px;text-align:right}
  .row input[type=range]{width:140px}
  .grp{display:none} .grp.on{display:block}
  .val{min-width:34px;display:inline-block;text-align:right;color:#93a1b0;font-size:12px}
  button.big{font:inherit;font-weight:700;border:0;border-radius:10px;padding:14px 20px;cursor:pointer;width:100%;margin-top:14px}
  #call{background:#3fb950;color:#04121f} #hang{background:#f85149;color:#fff;display:none}
  #status{margin-top:14px;color:#93a1b0;font-size:13px;min-height:20px}
  .dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#93a1b0;margin-right:6px}
  .live .dot{background:#3fb950;box-shadow:0 0 0 3px rgba(63,185,80,.2)}
  #cfg{margin-top:10px;font:11px/1.4 ui-monospace,Consolas,monospace;color:#6b7684;word-break:break-all}
  .mic{margin-top:12px}.mic .lab{font-size:11px;color:#93a1b0;margin-bottom:4px}
  .bar{background:#0e1116;border:1px solid #2a323d;border-radius:6px;height:12px;overflow:hidden}
  #mic{height:100%;width:0;background:#3fb950;transition:width .05s}
</style></head><body>
<div class="card">
  <h1>Shubh — tuning console</h1>
  <p class="sub">Bright Office Products · pick an architecture, tune every knob, call, compare.</p>

  <div class="archs" id="archs">
    <button data-arch="cascade">Cascade<span class="h">Sarvam · ~₹1/min</span></button>
    <button data-arch="sliding">Sliding S2S<span class="h">Gemini · smooth · ~₹4</span></button>
    <button data-arch="cycle">Cycle S2S<span class="h">Gemini · cheap · swaps</span></button>
  </div>

  <!-- shared -->
  <div class="row"><label>Language<span class="hint">accent / STT language</span></label>
    <select id="language"></select></div>

  <!-- S2S (sliding + cycle) -->
  <div class="grp g-s2s">
    <div class="row"><label>Voice<span class="hint">Gemini native-audio voice</span></label>
      <select id="voice"></select></div>
    <div class="row"><label>Max words / reply<span class="hint">persona brevity</span></label>
      <input type="number" id="max_words" value="30" min="10" max="120" step="5"></div>
    <div class="row"><label>Affective dialog<span class="hint">experimental · may end call</span></label>
      <input type="checkbox" id="affective"></div>
  </div>
  <div class="grp g-sliding">
    <div class="row"><label>Compression trigger<span class="hint">tokens before window slides</span></label>
      <input type="number" id="compression_trigger" value="8000" min="2000" max="60000" step="500"></div>
  </div>
  <div class="grp g-cycle">
    <div class="row"><label>Cycle tokens<span class="hint">context size that triggers a swap</span></label>
      <input type="number" id="cycle_tokens" value="4000" min="1500" max="30000" step="250"></div>
  </div>

  <!-- cascade -->
  <div class="grp g-cascade">
    <div class="row"><label>TTS model<span class="hint">Sarvam bulbul</span></label>
      <select id="tts_model"><option>bulbul:v3</option><option>bulbul:v2</option></select></div>
    <div class="row"><label>TTS voice<span class="hint">Sarvam speaker</span></label>
      <select id="tts_voice"></select></div>
    <div class="row"><label>Pace <span class="val" id="tts_pace_v">1.0</span><span class="hint">0.5 slow – 2.0 fast</span></label>
      <input type="range" id="tts_pace" value="1.0" min="0.5" max="2.0" step="0.05"></div>
    <div class="row"><label>VAD stop (s) <span class="val" id="vad_stop_v">0.20</span><span class="hint">silence before turn ends</span></label>
      <input type="range" id="vad_stop" value="0.2" min="0.05" max="1.5" step="0.05"></div>
    <div class="row"><label>Turn timeout (s) <span class="val" id="turn_timeout_v">0.60</span><span class="hint">wait for more speech</span></label>
      <input type="range" id="turn_timeout" value="0.6" min="0.1" max="3.0" step="0.1"></div>
  </div>

  <button class="big" id="call">Call Shubh</button>
  <button class="big" id="hang">Hang up</button>
  <div id="status"><span class="dot"></span>Not connected</div>
  <div id="cfg"></div>
  <div class="mic"><div class="lab">your mic</div><div class="bar"><div id="mic"></div></div></div>
</div>
<script>
const TOKEN=__TOKEN__, GVOICES=__GVOICES__, SVOICES=__SVOICES__, LANGS=__LANGS__;
let ws,micCtx,playCtx,proc,stream,inRate=16000,sources=[],playHead=0,ARCH="cascade";
const $=id=>document.getElementById(id), status=t=>$("status").innerHTML='<span class="dot"></span>'+t;
function fill(sel,arr,def){sel.innerHTML="";arr.forEach(v=>{const o=document.createElement("option");o.value=o.textContent=v;if(v===def)o.selected=true;sel.appendChild(o);});}
fill($("voice"),GVOICES,"Charon");fill($("tts_voice"),SVOICES,"aditya");fill($("language"),LANGS,"en-IN");
["tts_pace","vad_stop","turn_timeout"].forEach(id=>{const u=()=>$(id+"_v").textContent=(+$(id).value).toFixed(id==="tts_pace"?2:2);$(id).oninput=u;u();});
function setArch(a){ARCH=a;
  [...document.querySelectorAll("#archs button")].forEach(b=>b.classList.toggle("on",b.dataset.arch===a));
  document.querySelector(".g-s2s").classList.toggle("on",a!=="cascade");
  document.querySelector(".g-sliding").classList.toggle("on",a==="sliding");
  document.querySelector(".g-cycle").classList.toggle("on",a==="cycle");
  document.querySelector(".g-cascade").classList.toggle("on",a==="cascade");
  showCfg();
}
document.querySelectorAll("#archs button").forEach(b=>b.onclick=()=>setArch(b.dataset.arch));
function buildQuery(){
  const p=new URLSearchParams();p.set("arch",ARCH);p.set("language",$("language").value);
  if(ARCH==="cascade"){p.set("tts_model",$("tts_model").value);p.set("tts_voice",$("tts_voice").value);
    p.set("tts_pace",$("tts_pace").value);p.set("vad_stop",$("vad_stop").value);p.set("turn_timeout",$("turn_timeout").value);
  }else{p.set("voice",$("voice").value);p.set("max_words",$("max_words").value);p.set("affective",$("affective").checked?"1":"0");
    if(ARCH==="sliding")p.set("compression_trigger",$("compression_trigger").value);
    if(ARCH==="cycle")p.set("cycle_tokens",$("cycle_tokens").value);}
  return p;
}
function showCfg(){$("cfg").textContent="config → "+decodeURIComponent(buildQuery().toString());}
["language","voice","max_words","affective","compression_trigger","cycle_tokens","tts_model","tts_voice","tts_pace","vad_stop","turn_timeout"]
  .forEach(id=>{const el=$(id);if(el){el.addEventListener("input",showCfg);el.addEventListener("change",showCfg);}});
function b64FromBytes(bytes){let s="";for(let i=0;i<bytes.length;i++)s+=String.fromCharCode(bytes[i]);return btoa(s);}
function bytesFromB64(b){const bin=atob(b),u=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);return u;}
function playPCM(i16){
  const f=new Float32Array(i16.length);for(let i=0;i<i16.length;i++)f[i]=i16[i]/32768;
  const buf=playCtx.createBuffer(1,f.length,24000);buf.getChannelData(0).set(f);
  const src=playCtx.createBufferSource();src.buffer=buf;src.connect(playCtx.destination);
  const t=Math.max(playCtx.currentTime,playHead);src.start(t);playHead=t+buf.duration;sources.push(src);
}
function clearAudio(){sources.forEach(s=>{try{s.stop()}catch(e){}});sources=[];playHead=0;}
async function call(){
  $("call").style.display="none";$("hang").style.display="block";$("call").parentElement.classList.add("live");
  status("Connecting… ("+ARCH+")");
  playCtx=new AudioContext({sampleRate:24000});await playCtx.resume();
  micCtx=new AudioContext();inRate=micCtx.sampleRate;  // native rate; iOS Safari ignores a requested 16000, so downsample ourselves
  stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
  const cid="web-"+Math.random().toString(36).slice(2,8);
  const wsProto=location.protocol==="https:"?"wss":"ws";  // a browser blocks ws:// on an https page
  const q=buildQuery();q.set("token",TOKEN);q.set("tenant_id","bop");q.set("call_id",cid);q.set("client","bop");
  ws=new WebSocket(`${wsProto}://${location.host}/vobiz/media?${q.toString()}`);
  ws.onopen=()=>{
    status("Connected ("+ARCH+") — say hello");
    ws.send(JSON.stringify({event:"start",streamId:"web",start:{mediaFormat:{encoding:"audio/x-l16",sampleRate:16000}}}));
    const srcNode=micCtx.createMediaStreamSource(stream);
    proc=micCtx.createScriptProcessor(2048,1,1);
    srcNode.connect(proc);proc.connect(micCtx.destination);
    proc.onaudioprocess=e=>{
      if(!ws||ws.readyState!==1)return;
      const f=e.inputBuffer.getChannelData(0);
      let sum=0;for(let i=0;i<f.length;i++)sum+=f[i]*f[i];
      $("mic").style.width=Math.min(100,Math.round(Math.sqrt(sum/f.length)*300))+"%";  // mic RMS -> bar
      // Downsample the mic's native rate to the 16000 Hz the pipeline expects.
      const ratio=inRate/16000,outLen=Math.max(1,Math.floor(f.length/ratio)),i16=new Int16Array(outLen);
      for(let j=0;j<outLen;j++){let v=f[Math.floor(j*ratio)]*32768;i16[j]=v<-32768?-32768:v>32767?32767:v;}
      ws.send(JSON.stringify({event:"media",streamId:"web",media:{payload:b64FromBytes(new Uint8Array(i16.buffer))}}));
    };
  };
  ws.onmessage=ev=>{
    const m=JSON.parse(ev.data);
    if(m.event==="playAudio"){const u=bytesFromB64(m.media.payload);playPCM(new Int16Array(u.buffer));status("Shubh is speaking… ("+ARCH+")");}
    else if(m.event==="clearAudio"){clearAudio();}
  };
  ws.onclose=()=>hang();
  ws.onerror=()=>status("Connection error");
}
function hang(){
  try{proc&&proc.disconnect()}catch(e){} try{stream&&stream.getTracks().forEach(t=>t.stop())}catch(e){}
  try{ws&&ws.close()}catch(e){} clearAudio();
  $("hang").style.display="none";$("call").style.display="block";$("call").parentElement.classList.remove("live");
  status("Call ended");
}
$("call").onclick=call;$("hang").onclick=hang;
setArch("cascade");
</script></body></html>"""


def browser_demo_html() -> str | None:
    """Render the live tuning console without ever exposing the carrier webhook secret."""
    if os.environ.get("ONCALL_ENABLE_BROWSER_DEMO", "0") != "1":
        return None
    token = os.environ.get("ONCALL_BROWSER_TOKEN", "")
    if not token:
        return None
    return (_LIVE_HTML
            .replace("__TOKEN__", json.dumps(token))
            .replace("__GVOICES__", json.dumps(GEMINI_VOICES))
            .replace("__SVOICES__", json.dumps(SARVAM_VOICES))
            .replace("__LANGS__", json.dumps(LANGUAGES)))


def create_app():
    try:
        from fastapi import FastAPI, HTTPException, Request, WebSocket
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError('install "pipecat-ai[sarvam,silero,local-smart-turn,websocket]==1.7.0"') from exc
    app = FastAPI(title="On-Call Voice Agent", docs_url=None, redoc_url=None)

    @app.get("/")
    async def index():
        from fastapi.responses import HTMLResponse
        html = browser_demo_html()
        if html is None:
            raise HTTPException(status_code=404, detail="browser demo disabled")
        return HTMLResponse(html)

    @app.get("/health")
    async def health():
        config = ReasonerConfig.from_env()
        available = configured_reasoners_from_env()
        return {"ok": True, "active_calls": SESSIONS.active_count, "capacity": MAX_CALLS,
                "reasoner": config.provider, "reasoner_configured": bool(available),
                "reasoner_fallbacks": [item.provider for item in available[1:]],
                "sarvam_configured": bool(os.environ.get("SARVAM_API_KEY")),
                "webhook_secret_set": bool(os.environ.get("VOBIZ_WEBHOOK_SECRET")),
                "browser_demo_enabled": browser_demo_html() is not None}

    @app.websocket("/vobiz/media")
    async def vobiz_media(websocket: WebSocket):
        if not _authorized(websocket.headers, websocket.query_params.get("token", "")):
            await websocket.close(code=4401)
            return
        tenant_id = websocket.query_params.get("tenant_id", "default")
        call_id = websocket.query_params.get("call_id", "") or uuid.uuid4().hex
        session = CallSession(tenant_id=tenant_id, call_id=call_id,
            client=websocket.query_params.get("client", tenant_id),
            caller_number=websocket.query_params.get("from", ""),
            device_family=websocket.query_params.get("device_family", ""))
        try:
            SESSIONS.open(session)
        except CallCapacityError:
            await websocket.close(code=4429)
            return
        await websocket.accept()
        overrides = _parse_overrides(websocket.query_params)
        _event("call_connected", session, arch=_override_arch(overrides))
        try:
            task, runner = build_task(websocket, session, overrides)
            _TASKS[session.key] = task
            # Speak first: the agent opens the call instead of waiting for the caller — the single
            # biggest "this is a person" signal on pickup. HOW we kick that off differs by engine.
            if _override_arch(overrides) in ("cycle", "sliding"):
                # S2S: queue an LLMRunFrame, NOT a TextFrame. This is load-bearing, not cosmetic.
                # The Gemini Live service ignores a bare TextFrame, so with the old greeting the
                # service never received its initial LLMContextFrame — which meant _create_initial_
                # response never ran and _ready_for_realtime_input stayed False, and in that state
                # GeminiLiveLLMService._send_user_audio SILENTLY DROPS every mic frame. That was the
                # "phone connected, talking, can't hear Shubh, no response" bug: Gemini literally
                # never heard the caller. The LLMRunFrame makes the user aggregator push a context
                # frame, which (a) seeds the system instruction so Gemini speaks its own opening
                # greeting and (b) flips the readiness gate so caller audio actually streams.
                from pipecat.frames.frames import LLMRunFrame
                await task.queue_frames([LLMRunFrame()])
                _event("greeting", session, mode="gemini_live")
            else:
                # Cascade: a time-aware TextFrame greeting flows straight into Sarvam TTS.
                from pipecat.frames.frames import TextFrame
                greeting = DEFAULT_PERSONA.opening_greeting(hour=time.localtime().tm_hour)
                await task.queue_frames([TextFrame(greeting + " ")])
                # Record the greeting as the agent's opening turn so the model sees it already
                # greeted and does NOT greet a second time on the caller's first message.
                await asyncio.to_thread(oncall_engineer.log_opening_line, DB,
                                        tenant_id=session.tenant_id, call_id=session.call_id, text=greeting)
                _event("greeting", session, hour=time.localtime().tm_hour)
            await runner.run(task)
        except Exception as exc:
            _event("call_error", session, error_type=type(exc).__name__)
            raise
        finally:
            _TASKS.pop(session.key, None)
            # Free the capacity slot on ANY disconnect. Previously close() ran only from the
            # /vobiz/hangup webhook, so a browser/phone call that just dropped the WebSocket (the
            # normal case for the demo — no telephony hangup event) leaked its slot forever. Those
            # zombies filled capacity to 3/3 and every new caller got a 403. close() is idempotent
            # (returns None if the webhook already closed it), so double-closing is safe.
            SESSIONS.close(session.tenant_id, session.call_id, reason="ws_disconnect")
            _event("media_disconnected", session)

    @app.post("/vobiz/hangup")
    async def vobiz_hangup(request: Request):
        if not _authorized(request.headers, request.query_params.get("token", "")):
            raise HTTPException(status_code=401, detail="unauthorized")
        body = await request.json()
        tenant_id = str(body.get("tenant_id") or request.query_params.get("tenant_id") or "default")
        call_id = str(body.get("call_id") or body.get("callId") or "")
        if not call_id:
            raise HTTPException(status_code=400, detail="call_id required")
        task = _TASKS.pop((tenant_id, call_id), None)
        if task:
            await task.cancel(reason="vobiz_hangup_webhook")
        closed = SESSIONS.close(tenant_id, call_id, reason="hangup_webhook")
        if closed:
            def rate(name: str) -> float:
                try:
                    return max(0.0, float(os.environ.get(name, "0")))
                except ValueError:
                    return 0.0
            closed.costs = {
                "stt_rupees": closed.metrics.get("stt_audio_seconds", 0.0) / 60 * rate("SARVAM_STT_RUPEES_PER_MIN"),
                "tts_rupees": closed.metrics.get("tts_audio_seconds", 0.0) / 60 * rate("SARVAM_TTS_RUPEES_PER_MIN"),
                "llm_rupees": closed.metrics.get("llm_turns", 0.0) * rate("LLM_RUPEES_PER_TURN"),
            }
            closed.costs["ai_stack_rupees"] = sum(closed.costs.values())
            _event("call_ended", closed, duration_seconds=round(
                (closed.ended_monotonic or time.monotonic()) - closed.started_monotonic, 3),
                usage=closed.metrics, costs=closed.costs)
        return {"ok": True, "closed": bool(closed)}
    return app


try:
    app = create_app()
except RuntimeError:
    app = None


if __name__ == "__main__":
    import uvicorn
    if app is None:
        raise SystemExit("voice dependencies are not installed")
    # Optional TLS for LAN phone testing: getUserMedia needs a secure context, so a phone on the
    # same Wi-Fi can only use the mic over HTTPS. Gated on env so production/localhost is unaffected.
    ssl_cert = os.environ.get("ONCALL_SSL_CERT") or None
    ssl_key = os.environ.get("ONCALL_SSL_KEY") or None
    # Warm the heavy voice runtime at boot so the FIRST caller doesn't pay it as startup latency:
    # the pipecat submodule imports (~2.5s cold) and the Silero VAD ONNX model load. The server
    # isn't serving yet, so a ~2-3s slower boot is free; every call after is faster. Best-effort —
    # a warm failure must never stop the server (the real call re-imports/re-loads anyway).
    try:
        _p = _voice_imports()
        _p["SileroVADAnalyzer"]()          # load + discard: pulls the ONNX weights into the process
        print(json.dumps({"event": "voice_runtime_warmed"}), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"event": "voice_warm_failed", "error_type": type(exc).__name__}), flush=True)
    uvicorn.run(app, host=os.environ.get("ONCALL_HOST", "127.0.0.1"),
                port=int(os.environ.get("ONCALL_PORT", "8767")), log_level="info",
                ssl_certfile=ssl_cert, ssl_keyfile=ssl_key)
