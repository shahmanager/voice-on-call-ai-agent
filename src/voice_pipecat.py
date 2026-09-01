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


def build_gemini_live_task(websocket: Any, session: CallSession):
    """Assemble the Gemini Live S2S pipeline: Vobiz audio <-> one Gemini Live model.

    STATUS: assembles against pipecat's GeminiLiveLLMService; the live audio call is what the human
    tests (needs pipecat-ai[google], GOOGLE_API_KEY, a real DID). The decidable logic — tool
    allowlist, fail-closed grounding, danger override, checkpoint — is covered by
    tests/test_gemini_live_core.py with a fake provider. Reuses the Vobiz serializer, session,
    persona, and KB; adds no business-write tools (Phase 1 is read-only, handoff §7).
    """
    import gemini_live
    from context_checkpoint import CallCheckpoint
    from grounded_tools import GroundedToolDispatcher
    p = _voice_imports()

    config = gemini_live.GeminiLiveConfig.from_env()
    instruction = gemini_live.build_system_instruction(device=session.device_model or session.device_family)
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
    task = p["PipelineTask"](pipeline, params=p["PipelineParams"](
        enable_metrics=True, enable_usage_metrics=True,
        audio_in_sample_rate=16000, audio_out_sample_rate=24000))
    return task, p["PipelineRunner"]()


def build_task(websocket: Any, session: CallSession):
    """Assemble one fully isolated call pipeline against Pipecat 1.7.x.

    ONCALL_VOICE_MODE selects the voice engine: 'cascade' (default: Sarvam STT -> reasoner ->
    Sarvam TTS, this function) or 'gemini_live' (one Gemini Live S2S model). The cascade stays the
    tested default; the S2S path is opt-in and lazily built so it never affects cascade imports."""
    if os.environ.get("ONCALL_VOICE_MODE", "cascade") == "gemini_live":
        return build_gemini_live_task(websocket, session)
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
    vad = p["SileroVADAnalyzer"](
        sample_rate=16000,
        params=p["VADParams"](stop_secs=float(os.environ.get("ONCALL_VAD_STOP_SECS", "0.2"))))
    strategies = p["UserTurnStrategies"](stop=[p["TurnAnalyzerUserTurnStopStrategy"](
        turn_analyzer=p["LocalSmartTurnAnalyzerV3"]())])
    user_params = p["LLMUserAggregatorParams"](
        vad_analyzer=vad, user_turn_strategies=strategies,
        user_turn_stop_timeout=float(os.environ.get("ONCALL_TURN_STOP_TIMEOUT", "0.6")))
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
            model=os.environ.get("SARVAM_TTS_MODEL", "bulbul:v3"),
            voice=os.environ.get("SARVAM_TTS_VOICE", "aditya"),
            language=p["Language"].EN_IN, max_chunk_length=250,
            pace=float(os.environ.get("SARVAM_TTS_PACE", "1.0")),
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
    return task, p["PipelineRunner"]()


_LIVE_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Talk to Shubh</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  body{font:16px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;background:#0e1116;color:#e6edf3;
       margin:0;display:grid;place-items:center;min-height:100vh}
  .card{background:#161b22;border:1px solid #2a323d;border-radius:16px;padding:32px;width:360px;text-align:center}
  h1{font-size:20px;margin:0 0 4px} p.sub{color:#93a1b0;margin:0 0 20px;font-size:13px}
  button{font:inherit;font-weight:600;border:0;border-radius:10px;padding:14px 20px;cursor:pointer;width:100%}
  #call{background:#3fb950;color:#04121f} #hang{background:#f85149;color:#fff;display:none}
  #status{margin-top:16px;color:#93a1b0;font-size:13px;min-height:20px}
  .dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#93a1b0;margin-right:6px}
  .live .dot{background:#3fb950;box-shadow:0 0 0 3px rgba(63,185,80,.2)}
</style></head><body>
<div class="card">
  <h1>Talk to Shubh</h1>
  <p class="sub">Bright Office Products &middot; live support</p>
  <button id="call">Call Shubh</button>
  <button id="hang">Hang up</button>
  <div id="status"><span class="dot"></span>Not connected</div>
  <div style="margin-top:14px"><div style="font-size:11px;color:#93a1b0;text-align:left;margin-bottom:4px">your mic</div>
    <div style="background:#0e1116;border:1px solid #2a323d;border-radius:6px;height:12px;overflow:hidden">
      <div id="mic" style="height:100%;width:0;background:#3fb950;transition:width .05s"></div></div></div>
</div>
<script>
const TOKEN=__TOKEN__;
let ws,micCtx,playCtx,proc,stream,inRate=16000,sources=[],playHead=0;
const $=id=>document.getElementById(id), status=t=>$("status").innerHTML='<span class="dot"></span>'+t;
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
  status("Connecting…");
  playCtx=new AudioContext({sampleRate:24000});await playCtx.resume();
  micCtx=new AudioContext();inRate=micCtx.sampleRate;  // native rate; iOS Safari ignores a requested 16000, so downsample ourselves
  stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true}});
  const cid="web-"+Math.random().toString(36).slice(2,8);
  // wss when the page is HTTPS (e.g. via ngrok on a phone) -- a browser blocks ws:// on https.
  const wsProto=location.protocol==="https:"?"wss":"ws";
  ws=new WebSocket(`${wsProto}://${location.host}/vobiz/media?token=${TOKEN}&tenant_id=bop&call_id=${cid}&device_family=bentsai&client=bop`);
  ws.onopen=()=>{
    status("Connected — say hello");
    ws.send(JSON.stringify({event:"start",streamId:"web",start:{mediaFormat:{encoding:"audio/x-l16",sampleRate:16000}}}));
    const srcNode=micCtx.createMediaStreamSource(stream);
    proc=micCtx.createScriptProcessor(2048,1,1);
    srcNode.connect(proc);proc.connect(micCtx.destination);
    proc.onaudioprocess=e=>{
      if(!ws||ws.readyState!==1)return;
      const f=e.inputBuffer.getChannelData(0);
      let sum=0;for(let i=0;i<f.length;i++)sum+=f[i]*f[i];
      $("mic").style.width=Math.min(100,Math.round(Math.sqrt(sum/f.length)*300))+"%";  // mic RMS -> bar
      // Downsample the mic's native rate to the 16000 Hz the pipeline expects (STT gets garbage
      // otherwise on browsers that ignore the requested AudioContext rate).
      const ratio=inRate/16000,outLen=Math.max(1,Math.floor(f.length/ratio)),i16=new Int16Array(outLen);
      for(let j=0;j<outLen;j++){let v=f[Math.floor(j*ratio)]*32768;i16[j]=v<-32768?-32768:v>32767?32767:v;}
      ws.send(JSON.stringify({event:"media",streamId:"web",media:{payload:b64FromBytes(new Uint8Array(i16.buffer))}}));
    };
  };
  ws.onmessage=ev=>{
    const m=JSON.parse(ev.data);
    if(m.event==="playAudio"){const u=bytesFromB64(m.media.payload);playPCM(new Int16Array(u.buffer));status("Shubh is speaking…");}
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
</script></body></html>"""


def browser_demo_html() -> str | None:
    """Render the optional mic demo without ever exposing the carrier webhook secret."""
    if os.environ.get("ONCALL_ENABLE_BROWSER_DEMO", "0") != "1":
        return None
    token = os.environ.get("ONCALL_BROWSER_TOKEN", "")
    if not token:
        return None
    return _LIVE_HTML.replace("__TOKEN__", json.dumps(token))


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
        _event("call_connected", session)
        try:
            task, runner = build_task(websocket, session)
            _TASKS[session.key] = task
            # Speak first: a time-aware greeting queued before the pipeline runs, so the agent
            # opens the call ("Good morning! You've reached Bright Office Products...") instead of
            # waiting for the caller — the single biggest "this is a person" signal on pickup.
            from pipecat.frames.frames import TextFrame
            greeting = DEFAULT_PERSONA.opening_greeting(hour=time.localtime().tm_hour)
            await task.queue_frames([TextFrame(greeting + " ")])
            # Record the greeting as the agent's opening turn so the model sees it already greeted
            # and does NOT greet a second time on the caller's first message.
            await asyncio.to_thread(oncall_engineer.log_opening_line, DB,
                                    tenant_id=session.tenant_id, call_id=session.call_id, text=greeting)
            _event("greeting", session, hour=time.localtime().tm_hour)
            await runner.run(task)
        except Exception as exc:
            _event("call_error", session, error_type=type(exc).__name__)
            raise
        finally:
            _TASKS.pop(session.key, None)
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
    uvicorn.run(app, host=os.environ.get("ONCALL_HOST", "127.0.0.1"),
                port=int(os.environ.get("ONCALL_PORT", "8767")), log_level="info")
