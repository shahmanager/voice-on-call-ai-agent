# Voice On-Call AI Agent

A reusable, grounded voice-agent runtime for real phone calls. It is designed to lead a natural
Indian-English/Hinglish conversation, retrieve evidence silently, stream speech early, remember
call state, use approved tools, and escalate honestly instead of behaving like a voice search box.

Branch layout:

- `main`: reusable runtime, demo console, and all three selectable voice architectures.
- `bop`: BOP/Loogal printer profile, source manuals, multimodal-KB pipeline, and client tests;
  always branched from `main`.
- Older `master`, `s2s-gemini-live`, and `codex/*` branches are retained as migration history.

It is **not a voice search box.** It is a persona-driven, grounded, tool-using conversational
agent with hard safety guardrails.

The Gemini 3.1 Live S2S branch handoff starts at
[`docs/S2S_FRIEND_HANDOFF.md`](docs/S2S_FRIEND_HANDOFF.md). It explains what to reuse, what to add,
latency expectations, hybrid text memory, OpenRouter-compatible task delegation, and KB timing.
Multimodal manual ingestion is specified in
[`docs/PRD_MULTIMODAL_KB.md`](docs/PRD_MULTIMODAL_KB.md).

---

## Ownership boundary — read this first

This repository is the standalone voice-agent service. It owns telephony/media, Gemini Live,
persona and conversation behaviour, per-call state, hybrid text memory, the printer KB, the
OpenRouter-compatible task delegator, and clients for external tools.

Vantage is a separate business platform. It owns customer/order/ticket data, dashboards, RBAC,
approvals, durable business actions, and their audit trail. The voice agent may call Vantage over a
versioned authenticated tool API; it must never import Vantage Python modules, depend on Vantage's
`sys.path`, share its process, or write Vantage tables directly.

The small generic `agent_runtime.py` and `ai_gateway.py` helpers are voice-owned copies so a fresh
clone runs by itself. No Vantage app, dashboard, business database, or Python package is copied or
imported. Future business actions use the narrow authenticated HTTP contract in
[`docs/VANTAGE_TOOL_CONTRACT.md`](docs/VANTAGE_TOOL_CONTRACT.md); that Phase-2 integration is
deliberately deferred.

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
│   ├── gemini_live.py       NATIVE S2S. Gemini Live setup, tools, and session cycling.
│   ├── context_checkpoint.py HYBRID MEMORY. Compact text state used when cycling Live sessions.
│   ├── vobiz_serializer.py  TELEPHONY MEDIA. Vobiz start/media/play/checkpoint/clear protocol.
│   ├── voice_pipecat.py     THE LIVE CALL. Selectable cascade, sliding S2S, or cycled S2S.
│   ├── agent_runtime.py     Generic tool validation, approval, tracing, and evaluation runtime.
│   ├── ai_gateway.py        Generic OpenAI-compatible provider gateway used by the cascade.
│   └── agent_toolkit.py     TRANSITIONAL. Replace in-process business writes with remote tool calls.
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

The native S2S path uses `src/reasoner.py` only for optional delegated text work. Vantage
capabilities arrive later as structured remote tool results; ordinary conversation and KB support
do not depend on Vantage availability.

---

## Selectable architectures

| `arch` | Pipeline | Memory strategy |
|---|---|---|
| `cascade` | Sarvam Saaras STT → grounded text reasoner → Sarvam Bulbul TTS | structured text state |
| `sliding` | Gemini Live native audio | one live session with bounded/sliding context |
| `cycle` | Gemini Live native audio | periodic new session seeded by compact text checkpoint |

Set `ONCALL_VOICE_MODE=cascade` for cascade. For S2S, set
`ONCALL_VOICE_MODE=gemini_live` and `ONCALL_CONTEXT_MODE=native` or `cycle`. The private browser
console can choose `arch=cascade|sliding|cycle` per call without changing process-wide state.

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

### 1. Create the isolated voice environment

```powershell
py -3.11 -m venv .venv-voice
.\.venv-voice\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env       # reference only; export values into the process environment
$env:SARVAM_API_KEY="..."         # cascade
$env:OPENROUTER_API_KEY="..."     # cascade reasoner
$env:GEMINI_API_KEY="..."         # sliding/cycle S2S
$env:VOBIZ_WEBHOOK_SECRET="..."
$env:ONCALL_ENABLE_BROWSER_DEMO="1"
$env:ONCALL_BROWSER_TOKEN="use-a-separate-random-token"
python src\voice_pipecat.py
```

Open `http://localhost:8767/?token=...` for the private direct-microphone console, or configure
Vobiz at `wss://HOST/vobiz/media`. The service runs entirely from this checkout; no sibling repo or
custom `PYTHONPATH` is required. With no text-LLM key, the cascade returns grounded deterministic
fallbacks and says so rather than inventing an answer.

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
