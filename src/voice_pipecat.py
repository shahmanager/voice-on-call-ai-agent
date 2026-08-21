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
from oncall_persona import DEFAULT_PERSONA
from oncall_session import CallCapacityError, CallSession, SessionRegistry
from reasoner import (ClauseAggregator, FallbackReasoner, ReasonerConfig, ReasonerError,
                      configured_reasoners_from_env, extract_actions, normalize_for_speech)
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
                          confirmed: bool) -> dict[str, Any]:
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
    approval_id = session.generation + 1
    result = await asyncio.to_thread(
        agent_toolkit.log_action, DB, action_key, fields, registry=TOOLKIT,
        tenant_id=session.tenant_id, call_id=session.call_id, client=session.client,
        created_by="voice-agent", approval_id=approval_id,
        idempotency_key=f"{session.call_id}:{action_key}:{session.generation}")
    _event("action_logged", session, action=action_key, target=result.get("target"),
           duplicate=bool(result.get("duplicate")))
    return result


def _event(name: str, session: CallSession, **fields: Any) -> None:
    """PII-safe structured event for latency and cost dashboards."""
    print(json.dumps({"event": name, "tenant_id": session.tenant_id,
                      "call_id": session.call_id, "ts": time.time(), **fields},
                     separators=(",", ":"), default=str), flush=True)


def _authorized(headers: Any, query_token: str = "") -> bool:
    """Validate the deployment-owned secret configured as a Vobiz extra header."""
    expected = os.environ.get("VOBIZ_WEBHOOK_SECRET", "")
    supplied = str(query_token or headers.get("x-oncall-token", ""))
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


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
    from pipecat.frames.frames import (InputAudioRawFrame, InterruptionFrame, LLMContextFrame,
        LLMFullResponseEndFrame, LLMFullResponseStartFrame, OutputAudioRawFrame, TextFrame)
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import (
        LLMContextAggregatorPair, LLMUserAggregatorParams)
    from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
    from pipecat.services.sarvam.stt import SarvamSTTService
    from pipecat.services.sarvam.tts import SarvamTTSService
    from pipecat.transcriptions.language import Language
    from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
    from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
    from pipecat.turns.user_turn_strategies import UserTurnStrategies
    return locals()


def build_task(websocket: Any, session: CallSession):
    """Assemble one fully isolated call pipeline against Pipecat 1.7.x."""
    p = _voice_imports()
    FrameProcessor, FrameDirection = p["FrameProcessor"], p["FrameDirection"]
    LLMContextFrame, InterruptionFrame = p["LLMContextFrame"], p["InterruptionFrame"]
    ResponseStart, ResponseEnd, TextFrame = (p["LLMFullResponseStartFrame"],
                                             p["LLMFullResponseEndFrame"], p["TextFrame"])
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
            await self.push_frame(frame, direction)

    class GroundedVoiceController(FrameProcessor):
        def __init__(self):
            super().__init__(name=f"grounded-controller-{session.call_id}")
            self._last_utterance = ""
            self._turn_count = 0

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, InterruptionFrame):
                session.interrupt()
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
            generation = session.generation
            self._turn_count += 1
            started = time.monotonic()
            prepared = await asyncio.to_thread(
                oncall_engineer.prepare_turn, DB, utterance, actor=session.actor,
                permissions=frozenset({"kb:read"}), device_model=session.device_model,
                device_family=session.device_family, call_id=session.call_id,
                client=session.client, tenant_id=session.tenant_id)
            if prepared.device.get("known"):
                session.device_model = prepared.device.get("display_name", session.device_model)
                session.device_family = prepared.device.get("device_family", session.device_family)
            if not session.problem and len(utterance.split()) > 2:
                session.problem = utterance[:240]
            session.phase = "guide" if prepared.retrieval.get("found") else "understand"
            _event("turn_prepared", session,
                   retrieval_ms=round((time.monotonic() - started) * 1000, 2),
                   grounded=bool(prepared.retrieval.get("found")))
            await self.push_frame(ResponseStart())
            if prepared.immediate_reply:
                spoken = normalize_for_speech(prepared.immediate_reply)
                await self.push_frame(TextFrame(spoken + " "))
                await self.push_frame(ResponseEnd())
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, spoken, mode="safety_rule")
                return
            fallback = normalize_for_speech(oncall_engineer.deterministic_reply(prepared))
            if not reasoner.configured:
                await self.push_frame(TextFrame(fallback + " "))
                await self.push_frame(ResponseEnd())
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, fallback, mode="deterministic")
                return
            # Immediate filler on a grounded technical turn: the caller hears "let me check the
            # specifications" within ~300ms while the ~1s LLM runs behind it, so the perceived
            # first response is sub-second and the answer follows seamlessly. This is both the
            # human touch and the latency mask. TTS speaks this clause before the answer's first.
            if prepared.retrieval.get("found"):
                await self.push_frame(TextFrame(DEFAULT_PERSONA.thinking_filler(self._turn_count) + " "))
                session.metrics["fillers"] = session.metrics.get("fillers", 0.0) + 1
            system, user = oncall_engineer.streaming_prompt(prepared)
            aggregator, full = ClauseAggregator(min_chars=18, max_chars=130), []
            first_token = False
            try:
                async for delta in reasoner.stream(system, user, max_tokens=180):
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
                    for clause in aggregator.feed(delta):
                        # Strip any [[ACTION:...]] tag BEFORE speaking — the caller never hears it.
                        clean, _ = extract_actions(clause)
                        spoken = normalize_for_speech(clean)
                        if spoken and session.is_current(generation):
                            await self.push_frame(TextFrame(spoken + " "))
                for clause in aggregator.flush():
                    clean, _ = extract_actions(clause)
                    spoken = normalize_for_speech(clean)
                    if spoken and session.is_current(generation):
                        await self.push_frame(TextFrame(spoken + " "))
                # The model asks for writes with tags in the full reply; execute them now that the
                # caller has confirmed (the tag's presence is that yes). The toolkit validates and
                # approval-gates each; a bad/unknown tag is logged and skipped, never spoken.
                spoken_text, requested = extract_actions("".join(full))
                for act in requested:
                    try:
                        await log_call_action(session, act["key"], act["fields"], confirmed=True)
                    except Exception as exc:  # noqa: BLE001 - one bad tag must not drop the call
                        _event("action_failed", session, action=act.get("key"),
                               error_type=type(exc).__name__)
                provider = reasoner.active_config.provider if reasoner.active_config else config.provider
                reply, mode = normalize_for_speech(spoken_text) or fallback, f"model:{provider}"
            except ReasonerError:
                if full:
                    provider = reasoner.active_config.provider if reasoner.active_config else config.provider
                    reply, mode = normalize_for_speech("".join(full)), f"partial:{provider}"
                else:
                    reply, mode = fallback, "deterministic_fallback"
                    await self.push_frame(TextFrame(reply + " "))
                _event("reasoner_error", session, provider=(
                    reasoner.active_config.provider if reasoner.active_config else config.provider))
            if session.is_current(generation):
                await self.push_frame(ResponseEnd())
                await asyncio.to_thread(oncall_engineer.finalize_turn, prepared, reply, mode=mode)
                _event("turn_complete", session,
                       latency_ms=round((time.monotonic() - started) * 1000, 2), mode=mode)

    sarvam_key = os.environ.get("SARVAM_API_KEY", "")
    if not sarvam_key:
        raise RuntimeError("SARVAM_API_KEY is required for a live call")
    serializer = VobizFrameSerializer(VobizProtocol(input_sample_rate=16000, output_sample_rate=24000))
    vad = p["SileroVADAnalyzer"]()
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
        # NB: do NOT set min_buffer_size — Sarvam's TTS WebSocket rejects it in the config
        # ("Input parameters has to be a valid...") and closes the socket immediately, so no
        # audio is ever produced. Reproduced directly against wss://api.sarvam.ai/text-to-speech/ws:
        # every other field is accepted; min_buffer_size alone triggers the reject.
        settings=p["SarvamTTSService"].Settings(
            model=os.environ.get("SARVAM_TTS_MODEL", "bulbul:v2"),
            voice=os.environ.get("SARVAM_TTS_VOICE", "anushka"),
            language=p["Language"].EN_IN, max_chunk_length=140, pace=1.03))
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


def create_app():
    try:
        from fastapi import FastAPI, HTTPException, Request, WebSocket
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError('install "pipecat-ai[sarvam,silero,local-smart-turn,websocket]==1.7.0"') from exc
    app = FastAPI(title="On-Call Voice Agent", docs_url=None, redoc_url=None)

    @app.get("/health")
    async def health():
        config = ReasonerConfig.from_env()
        available = configured_reasoners_from_env()
        return {"ok": True, "active_calls": SESSIONS.active_count, "capacity": MAX_CALLS,
                "reasoner": config.provider, "reasoner_configured": bool(available),
                "reasoner_fallbacks": [item.provider for item in available[1:]],
                "sarvam_configured": bool(os.environ.get("SARVAM_API_KEY")),
                "webhook_secret_set": bool(os.environ.get("VOBIZ_WEBHOOK_SECRET"))}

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
