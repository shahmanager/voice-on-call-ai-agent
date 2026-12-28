#!/usr/bin/env python3
"""Standalone demo server for the Voice On-Call AI Agent.

WHY THIS FILE EXISTS
--------------------
The README points at `../launch_sprint/service_ops_demo/app.py` to serve the browser screens.
That platform folder is not part of this repository, so the demo could not be run anywhere
except the one machine it was built on. This is a self-contained replacement: it serves `ui/`
and routes `/api/v1/oncall/*` to `src/`, using the standard library only — no FastAPI, no
uvicorn, no pip install.

Run it:
    python3.11 app.py                 # then open http://127.0.0.1:8766/

Everything optional degrades honestly:
  * No LLM key      -> grounded deterministic replies, badged "deterministic" on screen.
  * No SARVAM key   -> text works; the voice buttons report that voice is not configured.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# `platform/` holds the local agent_runtime + ai_gateway; `src/` is the agent itself.
sys.path[:0] = [str(ROOT / "platform"), str(ROOT / "src")]

import agent_toolkit                                                    # noqa: E402
import oncall_engineer                                                  # noqa: E402
import oncall_kb                                                        # noqa: E402
import oncall_reranker                                                  # noqa: E402
import voice_gateway                                                    # noqa: E402
from agent_runtime import ApprovalRequired                              # noqa: E402

DB_PATH = Path(os.environ.get("VANTAGE_DB", ROOT / "demo.db"))
HOST = os.environ.get("ONCALL_HOST", "127.0.0.1")
PORT = int(os.environ.get("VANTAGE_PORT", "8766"))
TENANT = os.environ.get("ONCALL_TENANT", "default")

# Demo credentials. This server binds to loopback and carries demo data; it is a local
# development harness, not a production auth system.
DEMO_USER = os.environ.get("ONCALL_DEMO_USER", "demo")
DEMO_PASS = os.environ.get("ONCALL_DEMO_PASS", "vantage-demo-2026")

# Only these files are servable. An allowlist, because a static handler that will serve any
# path under the repo is a directory-traversal bug waiting to happen.
STATIC = {
    "oncall.html", "oncall.js", "oncall.css",
    "agent_workbench.html", "agent_workbench.js", "agent_workbench.css",
}
CONTENT_TYPES = {".html": "text/html; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8"}

_TOKENS: dict[str, dict] = {}


class HttpError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# ============================================================== route handlers


def _login(body: dict) -> dict:
    if str(body.get("username", "")) != DEMO_USER or str(body.get("password", "")) != DEMO_PASS:
        raise HttpError(401, "INVALID_CREDENTIALS", "Invalid username or password.")
    token = secrets.token_urlsafe(24)
    _TOKENS[token] = {"username": DEMO_USER, "role": "dispatcher"}
    return {"token": token, "user": _TOKENS[token]}


def _status() -> dict:
    oncall_engineer.initialize_oncall_schema(DB_PATH)
    return {
        "provider": oncall_engineer.provider_status(),
        "voice": voice_gateway.provider_status(),
        "knowledge": oncall_kb.knowledge_stats(DB_PATH, tenant_id=TENANT),
        "documents": oncall_kb.list_documents(DB_PATH, tenant_id=TENANT),
    }


def _seed() -> dict:
    return oncall_engineer.seed_demo_knowledge(DB_PATH, tenant_id=TENANT)


def _turn(body: dict) -> dict:
    utterance = str(body.get("utterance", "")).strip()
    if not utterance:
        raise HttpError(400, "EMPTY_UTTERANCE", "Say something for the agent to answer.")
    return oncall_engineer.handle_turn(
        DB_PATH, utterance,
        actor=DEMO_USER, permissions=frozenset({"platform.read"}),
        device_model=str(body.get("device_model", "")),
        device_family=str(body.get("device_family", "")),
        call_id=str(body.get("call_id", "sim")), client=str(body.get("client", "")),
        tenant_id=TENANT,
    )


def _language(raw: str) -> str:
    """Map the screen's toggle to a BCP-47 code. 'auto' means let the STT model decide."""
    value = str(raw or "en-IN").strip()
    return {"auto": "unknown", "en": "en-IN", "hi": "hi-IN", "": "en-IN"}.get(value, value)


def _tts(body: dict) -> dict:
    text = str(body.get("text", "")).strip()
    if not text:
        raise HttpError(400, "EMPTY_TEXT", "Nothing to speak.")
    language = _language(body.get("language"))
    if language in {"unknown", "en-IN"}:
        language = "en-IN"
    else:
        # The brain answers in English (the manuals are English); translate before speaking.
        text = voice_gateway.translate(text, target_language=language,
                                       source_language="en-IN")["text"]
    spoken = voice_gateway.synthesize(text, language=language)
    return {"spoken_text": text, "audio_b64": spoken["audio_b64"],
            "language": language, "provider": spoken["provider"]}


def _voice_turn(body: dict) -> dict:
    raw = str(body.get("audio_b64", ""))
    if not raw:
        raise HttpError(400, "NO_AUDIO", "No audio was recorded.")
    try:
        audio = base64.b64decode(raw)
    except (ValueError, TypeError):
        raise HttpError(400, "BAD_AUDIO", "The recorded audio could not be decoded.") from None

    requested = _language(body.get("language"))
    heard = voice_gateway.transcribe(audio, language=requested,
                                     content_type=str(body.get("content_type", "audio/wav")))
    transcript = heard["transcript"]
    if not transcript:
        return {"transcript": "", "reply": "I couldn't make that out — could you say it again?",
                "reasoning": {"synthesis_mode": "deterministic"}, "retrieval": {}}

    detected = str(heard.get("language_code") or "en-IN")
    # A Hindi question must reach the English manuals, so translate in before searching.
    query = transcript
    if not detected.startswith("en"):
        query = voice_gateway.translate(transcript, target_language="en-IN",
                                        source_language=detected)["text"]

    result = _turn({**body, "utterance": query})
    reply = result["reply"]

    spoken_text, audio_b64 = reply, None
    try:
        speak_language = detected if not detected.startswith("en") else "en-IN"
        if not speak_language.startswith("en"):
            spoken_text = voice_gateway.translate(reply, target_language=speak_language,
                                                  source_language="en-IN")["text"]
        audio_b64 = voice_gateway.synthesize(spoken_text, language=speak_language)["audio_b64"]
    except voice_gateway.VoiceError:
        pass                       # text still reaches the screen; the demo never goes blank

    return {**result, "transcript": transcript, "detected_language": detected,
            "spoken_text": spoken_text, "audio_b64": audio_b64}


def _dashboard() -> dict:
    return agent_toolkit.workbench(DB_PATH, tenant_id=TENANT)


def _toolkit() -> dict:
    return {"actions": agent_toolkit.ToolkitRegistry().manifest()}


def _action(body: dict) -> dict:
    approval = body.get("approval_id")
    return agent_toolkit.log_action(
        DB_PATH, str(body.get("action", "")), dict(body.get("payload") or {}),
        tenant_id=TENANT, call_id=str(body.get("call_id", "")),
        created_by=DEMO_USER, approval_id=int(approval) if approval is not None else None)


# ============================================================== the server


class Handler(BaseHTTPRequestHandler):
    server_version = "OncallDemo/1.0"

    # ---- plumbing ----------------------------------------------------------

    def log_message(self, fmt: str, *args) -> None:
        print(f"  {self.command} {self.path} -> {args[1] if len(args) > 1 else ''}")

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, status: int, code: str, message: str) -> None:
        self._send(status, {"error": {"code": code, "message": message}})

    def _authorise(self) -> None:
        header = self.headers.get("Authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else ""
        if token not in _TOKENS:
            raise HttpError(401, "UNAUTHENTICATED", "Session expired. Sign in again.")

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")) or {}
        except (ValueError, UnicodeDecodeError):
            raise HttpError(400, "BAD_JSON", "The request body was not valid JSON.") from None

    # ---- static ------------------------------------------------------------

    def _static(self, name: str) -> None:
        if name not in STATIC:
            self._fail(404, "NOT_FOUND", f"No static file named {name}.")
            return
        path = ROOT / "ui" / name
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(path.suffix, "text/plain"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")   # a deployed fix must reach the browser
        self.end_headers()
        self.wfile.write(data)

    # ---- routing -----------------------------------------------------------

    def do_GET(self) -> None:                                    # noqa: N802
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html"):
                self.send_response(302)
                self.send_header("Location", "/static/oncall.html")
                self.end_headers()
                return
            if path.startswith("/static/"):
                self._static(path[len("/static/"):])
                return
            if path == "/health":
                self._send(200, {"data": {"status": "ok"}})
                return

            routes = {"/api/v1/oncall/status": _status,
                      "/api/v1/oncall/dashboard": _dashboard,
                      "/api/v1/oncall/toolkit": _toolkit}
            if path in routes:
                self._authorise()
                self._send(200, {"data": routes[path]()})
                return
            self._fail(404, "NOT_FOUND", f"No route {path}.")
        except HttpError as exc:
            self._fail(exc.status, exc.code, exc.message)
        except Exception as exc:                                  # noqa: BLE001
            traceback.print_exc()
            self._fail(500, "SERVER_ERROR", f"{type(exc).__name__}: {exc}")

    def do_POST(self) -> None:                                   # noqa: N802
        path = self.path.split("?")[0]
        try:
            body = self._body()
            if path == "/api/v1/auth/login":
                self._send(200, {"data": _login(body)})
                return

            self._authorise()
            if path == "/api/v1/oncall/seed":
                self._send(200, {"data": _seed()})
            elif path == "/api/v1/oncall/turn":
                self._send(200, {"data": _turn(body)})
            elif path == "/api/v1/oncall/tts":
                self._send(200, {"data": _tts(body)})
            elif path == "/api/v1/oncall/voice-turn":
                self._send(200, {"data": _voice_turn(body)})
            elif path == "/api/v1/oncall/action":
                self._send(200, {"data": _action(body)})
            else:
                self._fail(404, "NOT_FOUND", f"No route {path}.")
        except HttpError as exc:
            self._fail(exc.status, exc.code, exc.message)
        except ApprovalRequired as exc:
            self._fail(403, "APPROVAL_REQUIRED", str(exc))
        except voice_gateway.VoiceUnconfigured:
            self._fail(503, "VOICE_UNCONFIGURED",
                       "Voice is not configured — set SARVAM_API_KEY to enable speech.")
        except voice_gateway.VoiceError as exc:
            self._fail(502, "VOICE_FAILED", str(exc))
        except (agent_toolkit.ToolkitError, oncall_engineer.OncallError) as exc:
            self._fail(400, "INVALID_REQUEST", str(exc))
        except Exception as exc:                                  # noqa: BLE001
            traceback.print_exc()
            self._fail(500, "SERVER_ERROR", f"{type(exc).__name__}: {exc}")


def main() -> None:
    oncall_engineer.initialize_oncall_schema(DB_PATH)
    agent_toolkit.initialize_toolkit_schema(DB_PATH)
    llm = oncall_engineer.provider_status()
    voice = voice_gateway.provider_status()
    stats = oncall_kb.knowledge_stats(DB_PATH, tenant_id=TENANT)
    rerank = oncall_reranker.warmup()        # load the model now, not in a caller's first turn

    print("\n  Voice On-Call AI Agent — standalone demo")
    print(f"  {'-' * 52}")
    print(f"  database   {DB_PATH}")
    print(f"  LLM        {llm['provider']}:{llm['model']}" if llm["configured"]
          else "  LLM        not configured -> deterministic grounded replies")
    print(f"  voice      {'configured' if voice.get('configured') else 'not configured'}"
          f" -> {'speech enabled' if voice.get('configured') else 'text only'}")
    print(f"  reranker   {rerank['backend'] or 'off'} (pool {rerank['candidate_pool']})"
          + (f" — {rerank['error']}" if rerank['error'] else ""))
    print(f"  knowledge  {stats['documents']} document(s), {stats['chunks']} passages"
          f" ({stats['retrieval_mode']})")
    print(f"  {'-' * 52}")
    print(f"  Call Simulator   http://{HOST}:{PORT}/static/oncall.html")
    print(f"  Agent Workbench  http://{HOST}:{PORT}/static/agent_workbench.html")
    print(f"  login            {DEMO_USER} / {DEMO_PASS}")
    print(f"  {'-' * 52}\n")

    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
