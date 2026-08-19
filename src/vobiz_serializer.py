"""Vobiz bidirectional audio protocol and optional Pipecat frame adapter."""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any


class VobizProtocolError(ValueError):
    """A Vobiz message violated the negotiated call-media contract."""


class VobizProtocol:
    MAX_MESSAGE_BYTES = 512_000
    MAX_AUDIO_BYTES = 320_000

    def __init__(self, *, input_sample_rate: int = 16000, output_sample_rate: int = 24000):
        self.input_sample_rate = int(input_sample_rate)
        self.output_sample_rate = int(output_sample_rate)
        self.stream_id = ""

    def decode(self, data: str | bytes) -> dict[str, Any]:
        if len(data) > self.MAX_MESSAGE_BYTES:
            raise VobizProtocolError("message exceeds the configured limit")
        try:
            message = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            raise VobizProtocolError("message must be valid JSON") from exc
        if not isinstance(message, dict):
            raise VobizProtocolError("message must be a JSON object")
        event = str(message.get("event", ""))
        if event == "start":
            stream_id = str(message.get("streamId") or (message.get("start") or {}).get("streamId") or "")[:160]
            if not stream_id:
                raise VobizProtocolError("start event requires streamId")
            media_format = (message.get("start") or {}).get("mediaFormat") or {}
            encoding = str(media_format.get("encoding") or media_format.get("contentType") or "audio/x-l16").lower()
            sample_rate = int(media_format.get("sampleRate") or self.input_sample_rate)
            if encoding not in {"audio/x-l16", "l16"} or sample_rate != self.input_sample_rate:
                raise VobizProtocolError("expected mono audio/x-l16 at 16000 Hz")
            self.stream_id = stream_id
            return {"event": "start", "stream_id": stream_id, "raw": message}
        if event == "media":
            self._require_stream(message)
            payload = str((message.get("media") or {}).get("payload") or "")
            try:
                audio = base64.b64decode(payload, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise VobizProtocolError("media payload is not valid base64") from exc
            if not audio or len(audio) > self.MAX_AUDIO_BYTES or len(audio) % 2:
                raise VobizProtocolError("media payload is empty, oversized, or not 16-bit PCM")
            return {"event": "media", "audio": audio}
        if event in {"checkpoint", "stop", "hangup", "error"}:
            if event != "error":
                self._require_stream(message)
            return {"event": event, "raw": message}
        raise VobizProtocolError(f"unsupported Vobiz event: {event or 'missing'}")

    def _require_stream(self, message: dict[str, Any]) -> None:
        incoming = str(message.get("streamId") or "")
        if not self.stream_id:
            raise VobizProtocolError("media received before start")
        if incoming and incoming != self.stream_id:
            raise VobizProtocolError("streamId changed during the call")

    def play_audio(self, audio: bytes, *, sample_rate: int | None = None) -> str:
        if not self.stream_id:
            raise VobizProtocolError("cannot play audio before start")
        rate = int(sample_rate or self.output_sample_rate)
        if rate != self.output_sample_rate:
            raise VobizProtocolError("outbound audio sample rate does not match negotiation")
        return json.dumps({
            "event": "playAudio", "streamId": self.stream_id,
            "media": {"contentType": "audio/x-l16", "sampleRate": rate,
                      "payload": base64.b64encode(audio).decode("ascii")},
        }, separators=(",", ":"))

    def checkpoint(self, name: str) -> str:
        if not self.stream_id:
            raise VobizProtocolError("cannot checkpoint before start")
        return json.dumps({"event": "checkpoint", "streamId": self.stream_id,
                           "name": str(name)[:120]}, separators=(",", ":"))

    def clear_audio(self) -> str:
        if not self.stream_id:
            raise VobizProtocolError("cannot clear audio before start")
        return json.dumps({"event": "clearAudio", "streamId": self.stream_id}, separators=(",", ":"))


try:  # Pipecat remains an optional dependency for the text brain and unit tests.
    from pipecat.frames.frames import (
        AudioRawFrame, Frame, InputAudioRawFrame, InputTransportMessageFrame,
        InterruptionFrame, OutputTransportMessageFrame, OutputTransportMessageUrgentFrame,
    )
    from pipecat.serializers.base_serializer import FrameSerializer

    class VobizFrameSerializer(FrameSerializer):
        def __init__(self, protocol: VobizProtocol | None = None):
            super().__init__()
            self.protocol = protocol or VobizProtocol()

        async def serialize(self, frame: Frame) -> str | bytes | None:
            if isinstance(frame, InterruptionFrame):
                return self.protocol.clear_audio() if self.protocol.stream_id else None
            if isinstance(frame, AudioRawFrame):
                return self.protocol.play_audio(frame.audio, sample_rate=frame.sample_rate)
            if isinstance(frame, (OutputTransportMessageFrame, OutputTransportMessageUrgentFrame)):
                if self.should_ignore_frame(frame):
                    return None
                return json.dumps(frame.message, separators=(",", ":"))
            return None

        async def deserialize(self, data: str | bytes) -> Frame | None:
            event = self.protocol.decode(data)
            if event["event"] == "media":
                return InputAudioRawFrame(
                    audio=event["audio"], sample_rate=self.protocol.input_sample_rate, num_channels=1
                )
            return InputTransportMessageFrame(message=event)
except ImportError:  # pragma: no cover - exercised only in the optional voice venv
    VobizFrameSerializer = None  # type: ignore[assignment]
