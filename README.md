# Voice On-Call AI Agent

An AI **on-call support engineer** for **Bright Office Products (BOP), Mumbai** — a supplier of
handheld TIJ printers (BENTSAI B10, Logal W108) and their inks/cartridges. A customer calls or
chats; the agent greets them as **"Shubh"**, understands the problem, **grounds every technical
answer in the product manuals**, walks them through the fix, logs orders/tickets, and hands off
to a human when it must. It speaks **English and Hindi**, auto-detecting and following the
language the caller actually uses.

It is **not a voice search box.** It is a persona-driven, grounded, tool-using conversational
agent with hard safety guardrails.

The Gemini 3.1 Live S2S branch handoff starts at
[`docs/S2S_FRIEND_HANDOFF.md`](docs/S2S_FRIEND_HANDOFF.md). It explains what to reuse, what to add,
latency expectations, hybrid text memory, OpenRouter-compatible task delegation, and KB timing.

---

## This is the live home of the voice agent — read this first

The On-Call agent's code, UI, and docs **live here** (moved out of the Vantage platform on
**2026-08-19**). Edit these files to change production behaviour — there is no second copy.

It still runs **inside** the Vantage platform process. The platform at
`../launch_sprint/service_ops_demo/` imports this folder's `src/` by putting it on `sys.path`
(see `app.py`), serves the screen from `ui/`, and routes `/api/v1/oncall/*` to it.

**The one seam that points the other way:** the two modules `agent_runtime.py` and
`ai_gateway.py` are **shared platform infrastructure** — the whole Vantage agent fleet uses them,
so they stay in `../launch_sprint/service_ops_demo/` as the single source of truth. The voice
modules import them as siblings; this folder deliberately does **not** carry a copy (no drift, no
shadowing). Practical consequence:

- Editing the brain, KB, persona, or voice seam → do it **here**.
- Running anything from `src/` standalone (e.g. `voice_pipecat.py` in its own venv) needs the
  platform dir on the path so `agent_runtime` / `ai_gateway` resolve:
  `set PYTHONPATH=..\launch_sprint\service_ops_demo` (Windows) before you run it.
- After changing the brain, re-run the platform test suite from `service_ops_demo/` — that is
  where the tests live.

---

## What's in here

```
voice-on-call-ai-agent/
├── README.md              ← you are here: the map + quickstart
├── requirements.txt       ← the (tiny) dependency surface
├── src/                   ← the voice agent's own code (flat package — modules import each other as siblings)
│   ├── oncall_engineer.py   THE BRAIN. One customer turn = one call to handle_turn(). Retrieve-then-converse.
│   ├── oncall_persona.py    WHO IT IS. "Shubh" identity, speaking rules, 6-phase call flow, guardrails.
│   ├── oncall_kb.py         WHAT IT KNOWS. SQLite FTS5 knowledge base over chunked, cited manual passages.
│   ├── voice_gateway.py     EARS & MOUTH. Sarvam STT / TTS / translate behind one swappable seam.
│   ├── oncall_session.py    PER-CALL STATE. Tenant/call isolation and three-call capacity.
│   ├── reasoner.py          STREAMING LLM. OpenRouter/NVIDIA/Gemini/local behind one contract.
│   ├── vobiz_serializer.py  TELEPHONY MEDIA. Vobiz start/media/play/checkpoint/clear protocol.
│   ├── voice_pipecat.py     THE LIVE CALL. Vobiz ⇄ Pipecat ⇄ grounded brain ⇄ Sarvam.
│   └── agent_toolkit.py     WHAT IT DOES. Client-configurable actions (order/ticket/callback/…)
│   ·                          over one write path used by both the agent and the dashboard.
│   ·  (imports agent_runtime + ai_gateway from the platform — see the seam note above)
├── ui/                    ← browser screens (static, framework-free)
│   ├── oncall.html/js/css        the Call Simulator (talk to the agent)
│   └── agent_workbench.html/js/css   the Agent Workbench (live dashboard + toolkit form)
└── docs/
    ├── ARCHITECTURE.md      the flow, the layers, and a file-by-file tour — read this second.
    ├── INTEGRATION.md       exactly how this plugs into the Vantage platform (routes, module spec).
    ├── LIVE_CALL_RUNBOOK.md Vobiz/Sarvam configuration, cost calibration, and go-live checks.
    ├── SPEC_ONCALL_ENGINEER.md   the agent's design of record (what it must/won't do).
    ├── SPEC_AGENT_TOOLKIT.md     the dashboard + toolkit design of record (customization, write path).
    └── PROGRESS_ONCALL.md        the living roadmap: what's built & demoed vs. built-untested vs. planned.
```

`agent_runtime.py` (the safety-critical tool-calling loop the brain is built on) and
`ai_gateway.py` (the LLM boundary — OpenAI-compatible, degrades deterministically with no key) are
**shared platform infrastructure**, not voice-only. They live in
`../launch_sprint/service_ops_demo/` and the whole Vantage agent fleet uses them; the voice
modules import them from there. See the seam note above.

---

## The 30-second mental model

```
   Caller audio ──► STT ──► ┌──────────────────────────────┐ ──► TTS ──► Caller audio
   (or typed text)          │        THE BRAIN             │
                            │  oncall_engineer.handle_turn │
                            │  • persona = system prompt   │
                            │  • retrieve cited passages   │──► oncall_kb  (FTS5 manuals)
                            │  • converse, grounded        │──► ai_gateway (LLM)
                            │  • safety override (no model)│
                            │  • log order / ticket / esc. │──► dashboard tables
                            └──────────────────────────────┘
```

- **The brain never touches audio.** `voice_gateway` (turn-based) and `voice_pipecat` (streaming)
  are the *only* seams that do — so a self-hosted STT/TTS stack swaps in without touching the brain.
- **Grounding is enforced, not hoped for.** A technical answer must come from a cited manual
  passage; a miss is an honest "not in the manuals I have," never a guess.
- **Safety is model-independent.** "burning / smoke / spark" short-circuits to "unplug it now"
  *before* any model runs — so a rate-limited LLM can never swallow a safety event.

Full detail in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

---

## Quickstart

### 1. The brain + browser demo (no GPU, runs today)

The brain is pure Python stdlib — **no install needed** beyond Python 3.11+. It talks to an LLM
and to Sarvam voice via API keys set in the environment.

```bash
# from the platform dir (which serves the UI and routes the API):
cd ../launch_sprint/service_ops_demo
setx SARVAM_API_KEY "..."         # Saaras STT + Bulbul TTS
setx OPENROUTER_API_KEY "..."     # or point ai_gateway at a local model
$env:VANTAGE_PORT="8766"; .\.venv\Scripts\python.exe app.py
# open http://localhost:8766/static/oncall.html   (login: demo / vantage-demo-2026)
# click "Seed knowledge", then type or hold-to-talk.
# (app.py loads this folder's src/ via sys.path and serves the screen from its ui/.)
```

With **no LLM key**, the brain still answers from canned + grounded fallbacks and *says so* —
it never fakes model output.

### 2. The real-time streaming voice loop (needs audio + its own venv)

`voice_pipecat.py` is the Vobiz streaming service. It pulls a large dependency tree, so run
it in a **separate venv** (see the isolation note in the file header):

```bash
py -3.11 -m venv .venv-voice && .venv-voice\Scripts\activate
pip install -r requirements.txt
set SARVAM_API_KEY=...  &&  set OPENROUTER_API_KEY=...  &&  set VANTAGE_DB=demo.db
set VOBIZ_WEBHOOK_SECRET=...  &&  set ONCALL_REASONER_PROVIDER=openrouter
:: agent_runtime + ai_gateway live in the platform, so put it on the path:
set PYTHONPATH=..\launch_sprint\service_ops_demo
python src/voice_pipecat.py        # ws://host:8767/vobiz/media + POST /vobiz/hangup
```

The direct-microphone page on port 8767 is disabled by default. For a private test only, set
`ONCALL_ENABLE_BROWSER_DEMO=1` and a separate `ONCALL_BROWSER_TOKEN`. The page never receives
`VOBIZ_WEBHOOK_SECRET`; that secret is carrier-only and must arrive in `x-oncall-token`.

Configure the Vobiz stream as mono L16 at sixteen kilohertz, pass `x-oncall-token` as an extra
header, and include `tenant_id` plus `call_id` in the media URL. Outbound audio is mono L16 at
twenty-four kilohertz. The Vobiz hangup webhook is authoritative and must POST the same IDs to
`/vobiz/hangup`. A real DID and provider credentials are still required for the first live call.

---

## Where to start reading, by role

| You are… | Read, in order |
|---|---|
| **New to the agent** | this README → [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) → `src/oncall_engineer.py` |
| **Changing what it says / how it behaves** | `src/oncall_persona.py` → `docs/SPEC_ONCALL_ENGINEER.md` |
| **Adding product knowledge / manuals** | `src/oncall_kb.py` (see `ingest_text`) → the `/ingest` route in `docs/INTEGRATION.md` |
| **Working on latency / real-time voice** | `src/voice_pipecat.py` → `src/voice_gateway.py` |
| **Wiring it into the platform** | [`docs/INTEGRATION.md`](docs/INTEGRATION.md) |
| **Checking what actually works** | [`docs/PROGRESS_ONCALL.md`](docs/PROGRESS_ONCALL.md) |

---

## The rules that shaped this code (do not undo)

From the root `CLAUDE.md` — these already cost real bugs:

- **Say precisely what a thing is.** This is an **LLM agent** (a model in the loop). A *workflow*
  is deterministic Python; a *relay agent* is a networking process. Never call deterministic code
  "an AI agent."
- **Grounding stays honest.** No answer to a technical question without a cited passage. A miss is
  "not in the manuals," never a guess.
- **Safety is deterministic and comes first** — before the model, so a rate-limit can't drop it.
- **Side effects (order / ticket / escalation) are recorded**, and the runtime *refuses* a
  side-effect tool with no approval — not by convention, by code.
- **Demonstrability outranks depth.** A feature nobody can see in the browser does not count as
  built. That is why `ui/` exists alongside every capability.
