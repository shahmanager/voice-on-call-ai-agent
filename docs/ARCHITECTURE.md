# Architecture — how the voice agent works

> **Transitional current-state document.** It records the existing cascade and in-process Vantage
> coupling. Target S2S architecture is standalone and uses Vantage only through
> [`VANTAGE_TOOL_CONTRACT.md`](VANTAGE_TOOL_CONTRACT.md). Do not reproduce the `sys.path` imports in
> new code.

Read [`../README.md`](../README.md) first for the what and the quickstart. This document is the
*how*: the request flow, the layers, and a file-by-file tour with the entry points you'll call.

---

## 1. The one principle everything follows

> **The brain is portable and audio-blind. Voice is a swappable seam. Grounding and safety are
> enforced by code, not by the model's goodwill.**

That single idea explains every file boundary below. The model is used for *judgement over facts
we supplied* — never for control flow, never for safety, never as the source of a technical fact.

---

## 2. The flow of one customer turn

Whether the turn arrives as **typed text**, a **recorded audio blob** (turn-based), or a **live
audio stream** (Pipecat), it converges on the same brain:

```
                        ┌─────────────── voice seam (the ONLY audio-aware code) ───────────────┐
 caller speaks ───────► │  voice_gateway.transcribe()   (turn-based, one blob at a time)        │
                        │            OR                                                          │
                        │  voice_pipecat  SarvamSTTService  (streaming, partial transcripts)     │
                        └───────────────────────────────┬───────────────────────────────────────┘
                                                        │ text (+ detected language)
                                                        ▼
   ┌───────────────────────── THE BRAIN — oncall_engineer.handle_turn() ─────────────────────────┐
   │                                                                                              │
   │  1. SAFETY OVERRIDE (deterministic, no model) ── "burning/smoke/spark" → "unplug it now"     │
   │  2. FALLBACK GATE ── greeting / who-are-you / thanks / too-vague  → canned or clarify         │
   │  3. RETRIEVE ── oncall_kb.kb_search(query, device_family)  → cited manual passages (FTS5)     │
   │  4. CONVERSE, GROUNDED ── ai_gateway.chat_text(                                               │
   │        system = oncall_persona.DEFAULT_PERSONA.system_prompt(device),                        │
   │        user   = history + retrieved passages + this utterance)                               │
   │  5. ACT ── record_order / record_agent_action(ticket|escalation)  → dashboard tables         │
   │  6. REMEMBER ── the turn is written to oncall_turns (conversation memory for next turn)       │
   │                                                                                              │
   └───────────────────────────────────────────────┬──────────────────────────────────────────────┘
                                                    │ reply text
                        ┌───────────────────────────▼───────────────────────────┐
 caller hears ◄──────── │  voice_gateway.synthesize()  /  SarvamTTSService        │  (+ translate
                        └─────────────────────────────────────────────────────────┘   back if not English)
```

**Why retrieve-then-converse and not let the model call the KB as a tool?** A weak/free model
kept *skipping* the search and answering from nothing ("I don't have that"). Retrieving first and
handing the passages to the model makes grounding unconditional. The streaming loop
(`voice_pipecat`) now calls the same `prepare_turn` controller before starting its reasoner
stream. No model may skip retrieval. Citations remain in the audit record and are never spoken.

---

## 3. The layers, bottom to top

Files marked *(platform)* live in `../../launch_sprint/service_ops_demo/`, not in this folder —
they are shared infra the whole Vantage fleet uses (see the README seam note). Everything else is
here in `src/`.

| Layer | File | Owns | Key entry points |
|---|---|---|---|
| **Model boundary** | `ai_gateway.py` *(platform)* | Routing to an OpenAI-compatible LLM; **deterministic degrade** with no key. | `chat_text(system, user, tier, max_tokens, fallback)`, `provider_status()` |
| **Safety-critical loop** | `agent_runtime.py` *(platform)* | Typed tools, schema validation, approval gates, traces, evals. The reason this is sellable. | `Tool`, `ToolRegistry`, `AgentRunner`, `RunContext`, `run_evals` |
| **Knowledge** | `oncall_kb.py` | FTS5 KB over chunked, device-scoped, **cited** manual passages; device/consumable registry. | `kb_search(...)`, `ingest_text/file/directory(...)`, `register_device`, `check_compatibility` |
| **Persona** | `oncall_persona.py` | Identity, speaking rules, the 6-phase call flow, guardrails — rendered as the LLM system prompt. | `DEFAULT_PERSONA.system_prompt(device, caller_name)` |
| **The brain** | `oncall_engineer.py` | One customer turn = one `handle_turn`. Retrieve-then-converse, safety, memory, actions, evals. | `handle_turn(...)`, `record_order`, `record_agent_action`, `dashboard`, `seed_demo_knowledge`, `run_oncall_evals` |
| **Voice seam (turn-based)** | `voice_gateway.py` | Sarvam STT / TTS / translate behind one provider boundary (swap for self-hosted later). | `transcribe(audio, language)`, `synthesize(text, language)`, `translate(text, target, source)` |
| **Call state** | `oncall_session.py` | One mutable state object per tenant/call; facts, completed checks, pending confirmation, bounded capacity and cancellation generations. | `CallSession`, `SessionRegistry` |
| **Reasoner** | `reasoner.py` | OpenRouter/NVIDIA/Gemini/local streaming behind one contract; sentence streaming and machine-tag isolation. | `ReasonerConfig`, `OpenAICompatibleReasoner`, `SpokenTurnStream` |
| **Telephony protocol** | `vobiz_serializer.py` | Validated Vobiz L16 start/media/play/checkpoint/clear messages and Pipecat frames. | `VobizProtocol`, `VobizFrameSerializer` |
| **Voice seam (streaming)** | `voice_pipecat.py` | Vobiz WebSocket, Saaras code-mix, Silero/SmartTurn, controller-first streaming, Bulbul and authoritative hangup. | `build_task()`, `create_app()` |

---

## 4. File-by-file tour

### `oncall_engineer.py` — the brain
The heart. `handle_turn(db_path, utterance, *, actor, permissions, device_model, device_family,
call_id, client, ...)` runs the six-step flow above and returns `{reply, mode, grounded, ...}`.
Around it:
- `initialize_oncall_schema` — creates `oncall_actions`, `oncall_turns`, `oncall_orders`.
- `record_order`, `record_agent_action(kind="ticket"|"escalation")` — the **act** step; side
  effects are recorded, and the underlying runtime refuses an unapproved side-effect tool.
- `dashboard`, `list_orders`, `list_actions` — what the UI reads to show the agent *did* something.
- `seed_demo_knowledge` — loads the BENTSAI B10 manual + device registration so the demo answers
  real questions out of the box.
- `run_oncall_evals` — the cases that prove what it *won't* do (a faded-print case routes to
  "clean the nozzles"; "will not switch on" routes to a human engineer; no device model → asks for
  the model number). An agent without evals does not ship.

### `oncall_persona.py` — who it is
`DEFAULT_PERSONA` = "Shubh," a BOP product-support engineer in Mumbai. `system_prompt(device, …)`
renders the whole behavioural policy: AI disclosure, speaking rules (spoken numbers, no markdown,
short turns), the six phases (greet → identify device → understand → ground & guide → confirm/act
→ close), and the guardrails (safety-first, price → sales, never invent a fact). **This is the
harness's behavioural half** — the system prompt is where the "agent, not search" behaviour lives.

### `oncall_kb.py` — what it knows
SQLite **FTS5** (BM25) over passages chunked from manuals. `chunk_text` detects headings
(ALL-CAPS *and* Title-Case — a lesson: a caps-only regex once collapsed a whole manual to one
chunk). `kb_search` returns cited results scoped by `device_family`/`error_code`; a real miss
returns `found=False`, never a padded guess. `ingest_text/file/directory` load new manuals;
`register_device`/`check_compatibility` answer "does cartridge X fit printer Y." Degrades to
token-overlap if FTS5 is unavailable. Stopwords were expanded (full English + domain terms like
"printer") after junk words matched the wrong passages.

### `voice_gateway.py` — ears & mouth (turn-based)
The **only** turn-based code that touches audio. `transcribe` posts a WAV to **Saaras v3**
(`language="unknown"` = auto-detect); `synthesize` gets a WAV back from **Bulbul v2**; `translate`
bridges Hindi↔English so the caller's words reach the English manuals and the answer returns in
their language. Multipart is hand-built on `urllib` — **no `requests` dependency**. All secrets
come from the environment; `provider_status()` reports config without leaking keys.

### `voice_pipecat.py` — the streaming call
The production real-time loop. `build_task()` assembles
`Vobiz L16 → Saaras v3 code-mix → SmartTurn → prepare_turn → streaming reasoner → Bulbul
→ Vobiz L16`. Complete sentences enter TTS while later text is still generating, within one
response context for smooth prosody. A processing acknowledgement is injected only after measured
LLM delay and never on adjacent turns. An interruption cancels the controller task, closes the
reasoner stream, invalidates queued output, and sends Vobiz `clearAudio`. A model action tag only
creates pending state; a separate explicit caller confirmation is required before the validated,
idempotent write path runs. Each WebSocket owns a `CallSession`, and the Vobiz hangup webhook is
authoritative. **Run it in its own venv.** A live DID call still requires
Vobiz and Sarvam credentials.

### `ai_gateway.py` & `agent_runtime.py` — shared infrastructure *(in the platform)*
Not voice-specific, and **not in this folder** — they live in
`../../launch_sprint/service_ops_demo/` and the whole Vantage agent fleet uses them, so they stay
there as the single source of truth. The voice modules import them as siblings (the platform is on
`sys.path`). `ai_gateway.chat_text(...)` is the LLM call the brain uses; with **no key it degrades
deterministically and says so** in the trace — it never fabricates model output. `agent_runtime`
is the typed-tool, schema-validated, approval-gated loop; the streaming loop's tools and the
brain's actions both flow through its safety guarantees.

---

## 5. Data it writes (all in one SQLite file, `VANTAGE_DB`)

| Table | Written by | Read by |
|---|---|---|
| KB passages + FTS index | `oncall_kb.ingest_*` | `kb_search` (every technical turn) |
| device / consumable registry | `oncall_kb.register_device` | `resolve_device`, `check_compatibility` |
| `oncall_turns` | `handle_turn` (every turn) | `_history` — conversation memory for the next turn |
| `oncall_orders` | `record_order` | `dashboard`, `list_orders`, the UI order panel |
| `oncall_actions` | `record_agent_action` | `dashboard`, `list_actions` — proof the agent acted |

---

## 6. The three ways to run it (same brain, different transport)

1. **Text** — `POST /api/v1/oncall/turn` (or call `handle_turn` directly). Zero audio deps.
2. **Turn-based voice** — `POST /api/v1/oncall/voice-turn`: audio blob → `voice_gateway` STT →
   brain → TTS → audio blob. This is what the browser Call Simulator (`ui/`) uses.
3. **Streaming voice** — `python src/voice_pipecat.py`: a live WebSocket call, lowest latency, the
   production target for telephony.

The route wiring for (1) and (2) is documented in [`INTEGRATION.md`](INTEGRATION.md).
