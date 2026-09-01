# On-Call Engineer — Roadmap & Progress

The living status file for the AI On-Call Engineer (RALH step 7). Design of record:
`SPEC_ONCALL_ENGINEER.md`. Status legend: ✅ built & demoed · 🟡 built, not run against a real
system · ⬜ planned.

## Personas

- **The caller** — a Mumbai SME's customer at a broken or new printer: shop staff or a workshop
  foreman, non-technical, speaking mixed Hindi/Marathi/English on a noisy line, frustrated.
  Wants the printer working, **one clear step at a time**, not a lecture.
- **The client (SME owner)** — runs a printer/office-equipment service business (₹25–75 Cr).
  Wants to deflect repetitive calls, capture every ticket, and **never lose a customer to a
  hallucinated answer**. Cost-sensitive (low opex), wants to own the system (on-prem).
- **The engineer / dispatcher** — receives escalated calls; needs a clean handoff with context
  and a callback window.

## Requirements & constraints

- **Grounded**: never invent a step, part code, or number; cite the manual. A miss is "not in
  the manuals I have," never a guess.
- **Indic + code-mix** voice, natural, low latency (~0.8 s voice-to-voice target).
- **Self-hosted for production** (₹0/min, data on-prem); **API-testable for demo** (this is how
  we validate before the client buys hardware).
- **Approval-gated** side effects (tickets, escalations) — the runtime refuses without approval.
- **Demoable in the browser** — a feature nobody can see does not count (CLAUDE.md rule #1).
- Dev on a **16 GB laptop + NVIDIA GPU**; prod on an RTX 3060/3090 box. Minimal dependencies.

## Outcome goals (what a person can *do* / *measure*)

1. A human types (later: speaks) a printer problem and gets the **correct cited fix**, or a
   **ticket + callback** — and watches it happen in the browser.
2. **Zero hallucinated part numbers** — eval-enforced.
3. First-call resolution on covered issues; clean, approval-gated escalation on uncovered ones.

## Locked stack (see SPEC for detail)

| Layer | Demo (API, now) | Production (self-hosted) |
|---|---|---|
| LLM | OpenRouter default; NVIDIA/Gemini adapters | local OpenAI-compatible Qwen-class 8B challenger |
| STT | Saaras v3 streaming, explicit `codemix` | local Indic STT after live benchmark parity |
| TTS | Bulbul v3 quality baseline (`aditya` default); v2 budget challenger | CPU Indian-English/Hinglish challenger |
| Orchestration | Pipecat 1.7 + Silero VAD + SmartTurn v3 | same contracts; components localize independently |
| Knowledge | tenant-scoped SQLite FTS5 | measured hybrid retrieval only if needed |
| Telephony | Vobiz local DID + bidirectional L16 WebSocket | direct SIP/FreeSWITCH only after pilot demand |

## Roadmap

| Phase | Deliverable | Status |
|---|---|---|
| **P0** | Roadmap + lock specs (this file + SPEC) | ✅ done |
| **P1** | Brain on a **real LLM** (OpenRouter): grounded, cited, fast, resilient | ✅ done |
| **P2** | **Demoable in browser**: `app.py` oncall routes + `static/oncall.html` Call Simulator | ✅ done |
| **P3** | Owner-built multimodal DOCX KB: MinerU/Docling bake-off + OCR/vision records + evaluated retrieval | ⬜ |
| **P4a** | **Real voice loop via API**: `voice_gateway` (Sarvam STT/TTS) + `/voice-turn` + browser mic → play reply | ✅ done (server-side tested; browser mic wired) |
| **P4b** | Vobiz serializer/server + per-call state + Saaras code-mix + controller-first clause streaming + Bulbul + barge-in | ✅ implemented; live DID call pending credentials |
| **P4c** | Gemini 3.1 Live S2S + hybrid text checkpoints + grounded multimodal evidence | ⬜ planned on `codex/s2s-gemini-live` |
| **P5** | **Production hardening**: evals, load test, failover, deploy runbook | ⬜ |
| **P6** | Remote Vantage business-tool API/client | ⬜ Phase 2; deferred until voice-support pilot passes |

## Current state (built so far)

- ✅ `oncall_kb.py` — FTS5 grounded retrieval + device registry, **tenant-scoped**. Old
  single-tenant DBs migrate to `UNIQUE(tenant_id, model_key)` on schema init (migration tested).
- ✅ `oncall_engineer.py` — the agent on `agent_runtime`, on a real LLM. 3/3 evals pass; the
  streaming decomposition (`prepare_turn`/`streaming_prompt`/`finalize_turn`) feeds the voice loop.
  Side effects (`record_order`, `record_agent_action`) refuse without approval and are idempotent.
- ✅ `app.py` oncall routes wired (tenant + approval threaded), Call Simulator live, served from `ui/`.
- ✅ Live streaming stack: `oncall_session.py` (per-call state, capacity, generation-token barge-in),
  `reasoner.py` (provider-neutral streaming + pre-first-token failover, clause aggregation, speech
  normalization), `vobiz_serializer.py` (L16 protocol + guarded Pipecat frame serializer),
  `voice_pipecat.py` (FastAPI `/vobiz/media` WebSocket service, health, hangup+cost webhook).
- ✅ `tests/test_voice_core.py` — **33/33 pass** (protocol, sessions, sentence streaming,
  cancellation, Hinglish confirmation, tenant isolation, safety, approval, and gateway secrets).
- ✅ Dependencies configured: `pipecat-ai[sarvam,silero,local-smart-turn,websocket]==1.7.0` +
  uvicorn in the venv; `.env.example` documents the full config surface. Voice service **boots**
  (`/health` 200). `torch` is **not** required — silero/SmartTurn run on onnxruntime.
- 🟡 Live Vobiz PSTN call — pending a real DID + `VOBIZ_WEBHOOK_SECRET`/API credentials.

## Log (newest first)

- **Human-conversation and safety correction (2026-08-23).** The live controller now streams
  complete spoken sentences before the model finishes, retains one TTS response context for
  smoother prosody, uses a filler only after actual reasoner delay, and cancels the background
  response plus its HTTP stream on barge-in. Structured call memory now carries the device,
  problem, language, completed checks and pending action into every prompt. Model action tags are
  proposals only: a separate caller yes (including common Hinglish confirmation) is required;
  no/ambiguous responses never write. Hindi TTS words are requested in Devanagari because
  Romanized Hindi degrades pronunciation. The optional browser mic demo now has a separate token
  and can never embed the Vobiz carrier secret. 33/33 voice-core tests and 3/3 brain evals pass;
  real DID latency, listener preference, concurrency and invoice gates remain unproven.

- **Agent Workbench + customizable toolkit (this session).** New `agent_toolkit.py` — a
  client-configurable action registry (order / ticket / escalation / callback / complaint by
  default; add/override/disable via the `oncall.actions` manifest key) over a generic
  `oncall_records` table, so a new action type needs no schema migration. One write path,
  `log_action`, used by **both** the agent (direct, in-process) and the dashboard (HTTP
  `/api/v1/oncall/action`). New screen `ui/agent_workbench.*`: a live board (orders / tickets /
  escalations / records + tenant-scoped counts, auto-refresh) with a form rendered from the
  client's toolkit; confirming there is the approval a side-effect action needs. **Demonstrated in
  browser** — a service ticket submitted through the UI appeared live and the count incremented;
  a ticket without approval was refused (403). Voice equipped via `voice_pipecat.log_call_action`
  (same toolkit; caller's spoken "yes" = approval). Design of record: `SPEC_AGENT_TOOLKIT.md`.
  *Bug found & fixed by running it:* `oncall_engineer.dashboard()` computed its counts without
  `tenant_id`, so every non-default client saw 0 orders/tickets while the lists were correct — a
  tenant-isolation defect; counts are now tenant-scoped. 16/16 voice-core tests pass.
- **Dependencies configured + migration bug fixed (this session).** Installed the `[websocket]`
  extra (fastapi + uvicorn) — the only gap; the voice service now boots and `/health` returns
  200. Verified the full pipecat import graph (25 symbols) and that `torch` is unnecessary
  (silero/SmartTurn use onnxruntime). Fixed the one unrun test: the migration test leaked a raw
  `sqlite3.connect` handle (`with sqlite3.connect() as db` **commits but never closes**), which on
  Windows locked `old.db` and failed `TemporaryDirectory` cleanup with WinError 32 — the migration
  code itself was correct. Now **12/12 voice-core tests pass**, 3/3 brain evals pass, both trees
  compile, and `app.py` integrates the reworked tenant/approval API.
  *Guard/lesson:* `with sqlite3.connect(...)` is not a close — use `closing()` or an explicit
  `.close()` in tests, or the file stays locked on Windows.
- **Vobiz/Pipecat live-call path implemented.** `vobiz_serializer.py` validates start/media and
  emits play/checkpoint/clear messages. `voice_pipecat.py` creates one authenticated session per
  call, caps concurrency at three, configures Saaras `codemix`, Silero and SmartTurn explicitly,
  runs deterministic safety/retrieval before a provider-neutral streaming reasoner, sends clauses
  immediately to a supported Bulbul v2 voice, and treats the hangup webhook as final. Protocol
  and controller tests pass; a Vobiz DID and API keys are required for live PSTN.
- **Integrations: order logging + dashboard (tested).** `record_order` / `record_agent_action`
  write to `oncall_orders` / `oncall_actions`; `POST /api/v1/oncall/order` and
  `GET /api/v1/oncall/dashboard` verified — orders captured with customer + status, dashboard
  returns live counts. This is the CRM/order-to-dashboard hook the voice LLM calls as a function.
- **Grounding decision corrected:** both text and voice use deterministic retrieve-then-converse.
  The LLM never decides whether to search and the voice LLM receives no side-effect tools.
- **Open next:** add the same tool-calling to the *text* path so the browser demo shows the
  agent logging an order conversationally; add a dashboard panel to the desk; run Pipecat on a
  real machine.

- **Persona + conversation policy (co-designing the harness).** New `oncall_persona.py` — a
  structured, swappable `Persona` that renders one system prompt encoding role, AI-identity
  handling, speaking rules (<30 words, spoken numbers, one step at a time, no markdown), the
  6-phase call flow (greet → educate → setup → troubleshoot → escalate → wrap-up), and
  guardrails. Default = **Shubh at Bright Office Products (BOP), Mumbai — BENTSAI B10 / Logal
  W108 TIJ printers**. Demo KB + device swapped from Canon to **BENTSAI B10** to match. Verified:
  greets as BOP, identifies as Shubh, discloses AI honestly, grounds answers, routes pricing to
  a sales callback.
- **Safety guardrail is deterministic and model-independent.** A burning-smell / sparks / smoke
  report fires "stop using it, unplug now, technician callback" *before* the model runs, so it
  is never missed when the free model rate-limits. Verified.
- **Auto language detection + switching.** `/voice-turn` accepts `language:"auto"` → Saaras
  detects the spoken language → the brain answers → reply is translated + spoken back in that
  language. Browser has an Auto-detect / English / हिंदी toggle.
- **Architecture decision:** our pipeline == Sarvam's (STT→LLM→TTS). Adopt their streaming +
  "small-fast-model + tight harness" latency principle (validates small Qwen on the voice path).
  Keep our two edges: strict always-grounded retrieval, and self-hosted ₹0/min. The real gap to
  close for production is **streaming** (Pipecat) — currently turn-based.

- **Fixed the biggest design flaw: it was a search box, not a conversational agent.** The
  "always retrieve → answer-from-manual-or-escalate" pipeline made "hi", "who are you", "what
  can you help with" all hit the manual-miss line. **Rebuilt as converse-and-ground**: new
  `ai_gateway.chat_text` + a persona ("Meera") + call history (`oncall_turns`) — the model runs
  the conversation and uses manual passages ONLY for technical facts (never invents). Verified:
  greets, introduces itself, answers grounded, follows context ("what cartridge does *it* use"),
  closes naturally. Added a canned conversational fallback so greetings stay human even when the
  free model rate-limits, and a `<pad>`-token filter for degenerate small-model output.
- **Real Bulbul voice + Hindi.** Removed the robotic browser speech synth entirely; every reply
  now speaks through **Bulbul** via `/tts`. Added a **language toggle (English / हिंदी)** —
  `voice_gateway.translate` (Sarvam) turns the English answer into Hindi, then Bulbul speaks it.
  Verified EN + HI audio server-side. Browser mic hardened (clear secure-context error).

- **Complete voice loop wired + tested (via API).** New `voice_gateway.py` is the STT/TTS
  provider boundary (Sarvam now, VEXYL later — a base-URL swap). New endpoints:
  `/api/v1/oncall/voice-turn` (audio → Saaras STT → brain → Bulbul TTS → audio) and
  `/api/v1/oncall/tts`. **Verified server-side end-to-end**: fed a WAV in, got the right
  transcript, a grounded cited reply, and spoken reply audio out. Grounding proved robust to an
  STT error ("E-045"→"045" still matched). Browser Call Simulator now records real WAV → sends
  → plays the Bulbul reply (mic path is real Saaras/Bulbul; user tests the mic directly in Chrome).
- **Login fix + cache fix.** The "sign-in not working" was the overlap bug (typing into a hidden
  desk field) plus stale browser cache. Fixed the overlap (`[hidden]`) earlier; added
  `Cache-Control: no-cache` to static files so a deployed fix always reaches the browser.

- **STT + TTS tested via Sarvam API (round-trip, EN + HI).** Bulbul v2 TTS generated audio for
  an E-045 answer (English + Hindi WAVs); Saaras v3 STT transcribed them back accurately. Proves
  the voice-model *layer* works end-to-end via API. NOT yet: the self-hosted VEXYL/AI4Bharat
  versions, and NOT yet wired into a live streaming loop (Pipecat) — the three layers are proven
  individually (STT ✅, brain ✅, TTS ✅) but not stitched into one real-time call.
- **Screen bug fixed** — `display:grid` on the login/desk containers overrode the `hidden`
  attribute, so both views stacked and looked transparent/unreadable. Added
  `[hidden]{display:none!important}` and dropped the shared stylesheet. Verified via computed
  styles: white card, dark text, desk hidden until login.

- **P4a done** — browser voice added to the Call Simulator: a 🎤 mic button (Web Speech
  recognition) and spoken replies (speech synthesis), so you can *talk* to the agent on the
  laptop with no telephony/GPU. Production voice (VEXYL/Pipecat) is P4b, on the box.
- **Resilience proven live** — on a paper-jam turn the free OpenRouter model rate-limited; the
  agent still answered grounded + cited from the manual, badged `deterministic_fallback` (never
  faked as model). A support line survives an LLM outage. `test_app` (13) passes; no regression.

- **P2 done** — Call Simulator live at `/static/oncall.html`, driven by the real OpenRouter
  model. Login → seed manual → ask → grounded cited answer, verified in the browser
  (E-045 and toner both correct, badged grounded+model with citations).
- **P2 learning-loop lessons (both found by running the live server):**
  1. `serve_static` has an explicit **allowlist**; new screen files 404 until added. Added
     `oncall.{html,js,css}`.
  2. The `status` GET reads the oncall tables, but only `turn`/`seed` self-initialise them →
     `DATABASE_ERROR` on a fresh `demo.db`. **Fix:** `initialize_oncall_schema` added to the
     startup `initialize_database` bootstrap, like every other module.

- **P1 done** — `oncall_engineer.handle_turn` now runs on a real OpenRouter model, grounded and
  cited, ~2–5 s/turn, with a deterministic fallback. Verified on E-045, toner, paper-jam,
  unknown-model. 3/3 evals still pass.
- **P1 learning-loop lessons (each found by running it against a real model):**
  1. *Free tool-loop is wrong for voice.* A weak model called `device_profile` and answered
     "I don't have that" without ever calling `kb_search` → confident ungrounded reply.
     **Fix:** refactored to **retrieve-then-generate (RAG)** — always retrieve first
     (deterministic), model only phrases the passage. Grounding is no longer the model's choice.
  2. *Big models are too slow for voice.* Free 120B/550B write-tier rewrite timed out at 2 min.
     **Fix:** synthesis on the fast tier only; a spoken 2-sentence reply needs no 120B model.
  3. *"First step" is wrong for "which part" questions.* Prompt forced a procedural step, so
     "which cartridge" got "open the front cover." **Fix:** prompt answers the *actual*
     question — name the part for a part question, give the first step for a how-to/fault.
- **P0** — roadmap written, stack locked to the demo/prod split above.
