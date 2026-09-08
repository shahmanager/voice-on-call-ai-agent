# Legacy integration notes — superseded by the standalone service

> Do not use the in-process/PYTHONPATH instructions below for new deployments. The current service
> runs from this repository. Vantage integration is Phase 2 over the authenticated HTTP contract in
> `VANTAGE_TOOL_CONTRACT.md`; this file is retained only to explain the old host integration.

> **Legacy integration map.** This direct module/sys.path integration must not be carried into the
> standalone S2S service. Target integration is the authenticated remote tool contract in
> [`VANTAGE_TOOL_CONTRACT.md`](VANTAGE_TOOL_CONTRACT.md).

The voice agent's code lives **here** (see [`../README.md`](../README.md)), but it runs as a
**module of the Vantage platform** in `../launch_sprint/service_ops_demo/`. This document records
exactly how the code in `src/` connects to that platform, so you can trace a request end-to-end.

Everything below already exists in the live platform — this is a **map of it**, not a to-do list.
The wiring has three parts: `app.py` puts this folder's `src/` on `sys.path` and imports the three
entry modules; it serves the screen from this folder's `ui/`; and `platform_registry` declares the
module. The reverse dependency — the voice modules importing `agent_runtime` / `ai_gateway` back
from the platform — is why the platform dir must be on the path (it always is when `app.py` runs).

---

## 1. The three touch points

The voice agent is self-contained except for three seams into the platform host:

| Seam | Platform file | What it does |
|---|---|---|
| **Module registration** | `platform_registry.py` | Declares the `oncall` module: its config schema, that it **requires a `voice` connector**, and its `api_prefix`. A module can't be enabled without its connector. |
| **Schema init** | `app.py` (startup) | Calls `oncall_engineer.initialize_oncall_schema(db_path)` at boot, alongside every other module's schema init. |
| **HTTP routing** | `app.py` | Maps `/api/v1/oncall/*` requests to the brain, *after* the shared auth → module-gating → RBAC gauntlet. |

Every request still passes the platform's standard gauntlet first
(`enforce_request_auth → module_enabled_for → required_permission`), so the agent inherits
deny-by-default auth for free — there is no "open mode."

---

## 2. The module declaration (`platform_registry.py`)

```python
"oncall": ModuleSpec(
    key="oncall",
    title="AI On-Call Engineer",
    config_schema={"languages": list, "persona": str, "disclose_ai": bool,
                   "number_mode": str, "escalation_number": str},
    required_connectors=frozenset({"voice"}),        # cannot enable without a voice connector
    optional_connectors=frozenset({"storage", "whatsapp"}),
    api_prefix="/api/v1/oncall/",
    note="Grounded printer/cartridge support agent. Voice via Sarvam; brain in Vantage.",
),
```

- `number_mode` is `'sarvam_rented'` or `'byo'`; `escalation_number` is where a human handoff calls
  back.
- Approvable side-effect actions `service_ticket` / `human_handoff` are registered in the
  platform's `APPROVABLE_ACTIONS` — the runtime refuses them without an approval record.

---

## 3. The HTTP surface (`app.py` → `handle_oncall_post` + `do_GET`)

All routes are under `/api/v1/oncall/` and require an authenticated session
(login `demo` / `vantage-demo-2026` in the demo).

### POST

| Route | Body (required · optional) | Calls | Purpose |
|---|---|---|---|
| `/oncall/turn` | `utterance` · `device_model, device_family, call_id` | `oncall_engineer.handle_turn` | **Text turn.** The pure brain. |
| `/oncall/voice-turn` | `audio_b64` · `language, content_type, device_model, device_family, call_id` | `voice_gateway.transcribe` → `handle_turn` → `voice_gateway.synthesize` | **Turn-based voice.** `language:"auto"` → Saaras detects; non-English is translated to English for the manuals and the reply is translated back. Returns `{reply, transcript, spoken_text, detected_language, audio_b64, voice}`. |
| `/oncall/tts` | `text` · `language` | `voice_gateway.synthesize` (+ translate) | Speak an already-typed reply. |
| `/oncall/order` | `product` · `customer_name, quantity, notes, call_id` | `oncall_engineer.record_order` | Log an order/lead to the dashboard. |
| `/oncall/seed` | *(none)* | `oncall_engineer.seed_demo_knowledge` | Load the BENTSAI B10 demo manual + device registration. |
| `/oncall/ingest` | `device_family, doc_title, text` · `kind` | `oncall_kb.ingest_text` | Add a manual/passage to the KB. |

### GET

| Route | Calls | Returns |
|---|---|---|
| `/oncall/status` | `oncall_kb.knowledge_stats`, `list_documents` | KB size + loaded documents |
| `/oncall/turns` | `oncall_engineer.list_actions` | recent turns/actions |
| `/oncall/dashboard` | `oncall_engineer.dashboard` | orders + tickets + escalations the agent produced |

**The auto-language path is the interesting one.** In `/voice-turn`: `language:"auto"` maps to
Saaras `"unknown"`, the detected `language_code` is used for the reply and TTS, and translation
bridges the (English) manuals both ways — so a caller who switches Hindi↔English mid-call is
followed, not forced into one language. The brain itself never sees audio or language plumbing;
`voice_gateway` is the only seam that does.

---

## 4. The UI (`ui/` → served by the platform)

`ui/oncall.{html,js,css}` is the **Call Simulator** desk. In the platform it is served by
`app.py:serve_static` (the filenames are on the static allowlist, with `Cache-Control: no-cache`).
It logs in, sets device fields (e.g. BENTSAI B10 / `bentsai`), shows transcript bubbles, records
mic audio as WAV → base64 → `/voice-turn`, plays the returned Bulbul audio, offers a language
toggle (Auto / English / हिंदी), quick questions, and a **Seed knowledge** button. All speech is
Bulbul TTS — the earlier browser `speechSynthesis` was removed for sounding robotic.

> **Demonstrability rule:** every capability has a screen here. A backend feature with no screen
> does not count as built (root `CLAUDE.md`).

---

## 5. If you fork this out to run standalone

The `src/` modules need Python **3.11+** and no pip installs of their own, but they import
`agent_runtime` / `ai_gateway` from the platform — so either keep the platform dir on the path
(`PYTHONPATH=..\launch_sprint\service_ops_demo`) or, for a true standalone fork, copy those two
stdlib-only modules in and accept that they then diverge from the fleet's copy. To serve the UI
and API without the whole platform you would re-create only the thin routing layer above — the
brain, KB, persona, and voice gateway are already independent. To keep the platform's security
guarantees, keep the auth → module-gate → RBAC gauntlet in front of any route you expose.

For **telephony**, run `voice_pipecat.py` separately. Point the Vobiz bidirectional stream at
`/vobiz/media?tenant_id=...&call_id=...`, configure mono L16 at sixteen kilohertz inbound, and
send the deployment secret as `x-oncall-token`. Configure the final call-status webhook to POST
the same IDs to `/vobiz/hangup`; that webhook is authoritative. Outbound audio is mono L16 at
twenty-four kilohertz. Require TLS in deployment. The pilot has no Plivo, Twilio, Exotel,
FreeSWITCH, or direct-carrier dependency.
