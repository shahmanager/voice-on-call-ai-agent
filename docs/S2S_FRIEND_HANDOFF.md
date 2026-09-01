# Gemini 3.1 Live S2S — Friend Handoff

Branch: `codex/s2s-gemini-live`  
Base: `origin/master` at `7eab409`  
Design record: `docs/PRD_GEMINI_LIVE_HYBRID.md`  
Detailed build instructions: `docs/WORKER_GEMINI_LIVE_HYBRID.md`

Phase 1 = production voice support + multimodal KB. Vantage business tools are Phase 2 and
deferred. Do not build `VantageToolClient` before Phase-1 acceptance.

## 1. Final decision

Build one short realtime path:

```text
Caller
  │ PSTN
  ▼
Vobiz DID + bidirectional WebSocket
  │ 16 kHz mono PCM
  ▼
Existing Vobiz/Pipecat transport
  ├── deterministic danger interrupt
  ├── per-call lifecycle and metrics
  ▼
Gemini 3.1 Flash Live
  ├── native listening/VAD
  ├── Indian-English/Hinglish conversation
  ├── native audio generation
  ├── barge-in event
  └── function-call proposals
          │
          ▼
Voice-owned controller boundary
  ├── exact CallSession state
  ├── tenant-scoped KB search
  ├── OpenRouter-compatible diagnostic task
  ├── text checkpoint manager
  └── Phase-2 seam ──HTTP──► Vantage business tools (deferred)
          │
          ▼
Gemini speaks compact approved result
```

Gemini is conversation engine, not database or action authority. Voice service is standalone.
Vantage is an external tool provider, not host process, imported library, or shared database.

## 2. Why direct S2S should be faster

Current cascade critical path:

```text
caller stops
→ VAD/endpointer
→ Saaras STT final
→ text LLM first token
→ clause boundary
→ Bulbul TTS first audio
→ Vobiz playback buffer
```

Gemini Live critical path:

```text
caller stops
→ Gemini endpointer/model first audio
→ Vobiz playback buffer
```

Direct S2S removes two external model handoffs, STT-final wait, text-clause assembly, and separate
TTS startup. Therefore ordinary turns should be faster and interruptions smoother. This is an
engineering expectation, not guarantee.

### Initial latency budget

| Segment | Target p50 | Target p95 |
|---|---:|---:|
| Vobiz inbound transport/jitter | 40–100 ms | 200 ms |
| Gemini end-of-speech + first audio | 350–650 ms | 1,000 ms |
| Outbound conversion/buffering | 40–100 ms | 200 ms |
| **Caller stop → audible response** | **500–800 ms** | **1.2–1.5 s** |
| Confirmed interruption → silence | ≤150 ms | ≤200 ms |

Tool calls add backend duration. Play one short same-voice acknowledgement only when measured wait
crosses roughly 350 ms. Never acknowledge every turn.

Measure timestamps at Vobiz media receipt, Gemini speech-start/end, first output frame, first Vobiz
play message, interruption, clearAudio, tool start/end, and call hangup. Compare same scripted calls
against cascade. India routing and actual Vobiz media region determine real result.

## 3. Hybrid text memory

### Memory layers

1. **Gemini current acoustic context:** current session only; valuable for tone and interruption.
2. **Recent text:** last two caller/agent turns verbatim.
3. **Structured call state:** device, problem, language, completed checks, exact identifiers,
   pending action, unresolved question.
4. **Tool facts:** authoritative results, receipts, evidence IDs.
5. **Bounded summary:** 200–400 tokens for older conversation.

No durable raw audio by default. No emotion database. If storing call recordings for QA/training,
require explicit policy, consent, access control, and retention.

### Two different mechanisms

**Session resumption** reconnects Gemini after provider WebSocket rollover while preserving context.
Use for reliability. It does not reset context cost.

**Fresh-session text checkpoint** starts a new Gemini session with compact text state and no old
audio context. Use for cost control only after A/B testing.

Safe checkpoint sequence:

```text
turn complete
→ no tool running / no queued audio
→ snapshot exact application state
→ summarize older free text through configured OpenRouter-compatible reasoner
→ open fresh Gemini session
→ inject persona + exact state + summary + last two turns
→ wait for setup complete
→ atomically switch inbound audio
→ close old session
```

Initial settings:

- Native Gemini context compression: enabled.
- Native session resumption: enabled.
- Fresh text checkpoint: feature flag off until direct call works.
- First A/B threshold: 8 completed turns or about 18,000 estimated context tokens.
- Enable by default only if long-call cost falls ≥15% without continuity regression.

## 4. OpenRouter-compatible task delegation

Do not add Qwen-specific code. Reuse `src/reasoner.py` and existing provider configuration.

Gemini handles:

- ordinary conversation;
- simple read-only tool selection;
- collecting missing fields;
- speaking results.

Voice application handles:

- schema validation;
- permissions and tenant binding;
- action confirmation/idempotency;
- local KB execution and remote tool dispatch.

Vantage handles:

- customer/order/ticket data;
- RBAC and tenant authorization;
- write approval/challenge validation;
- business action execution;
- durable receipts and dashboard state.

Configured OpenRouter-compatible reasoner handles only expensive hidden tasks:

- multi-step printer diagnosis over retrieved evidence;
- summarizing large service history;
- compressing checkpoint free text;
- reducing large tool results to compact grounded facts.

Delegation flow:

```text
Gemini requests diagnose_printer
→ application retrieves 1–3 relevant passages
→ reasoner receives structured call state + retrieved evidence only
→ reasoner returns typed assessment + one next step + evidence IDs
→ application validates evidence IDs
→ Gemini receives compact result
→ Gemini speaks it naturally
```

Start delegated diagnosis in shadow. Model slug remains environment configuration. Choose model
using our printer evaluation set, not public benchmark rank.

## 5. Files to reuse from master

| Existing file | Reuse | Change policy |
|---|---|---|
| `src/vobiz_serializer.py` | Vobiz start/media/play/checkpoint/clear protocol | Reuse; add only proven sample-rate/event needs |
| `src/voice_pipecat.py` | FastAPI server, WebSocket auth, lifecycle, hangup, pipeline assembly | Add `gemini_live` mode; keep cascade path |
| `src/oncall_session.py` | Per-call state, capacity, cancellation generation, pending actions | Extend additively for transcript/checkpoint metadata |
| `src/oncall_kb.py` | Tenant-scoped SQLite FTS5, ingestion, citations, device registry | Reuse directly |
| `src/oncall_engineer.py` | Safety, grounding patterns, conversation helpers | Reuse voice logic; remove `agent_runtime`/`ai_gateway` and business writes from S2S path |
| `src/oncall_persona.py` | Shubh persona and behaviour | Render one S2S system instruction; no duplicate persona |
| `src/agent_toolkit.py` | Transitional in-process business writes | Do not reuse execution; migrate useful schemas to remote contract |
| `src/reasoner.py` | OpenAI-compatible streaming provider boundary | Reuse for hidden tasks; OpenRouter default |
| `src/voice_gateway.py` | Existing Sarvam turn path | Keep for cascade rollback; not in S2S critical path |
| `tests/test_voice_core.py` | Existing safety/session/protocol regression coverage | Must remain green |

Add:

- `src/gemini_live.py` — narrow Gemini/Pipecat adapter and typed events.
- `src/grounded_tools.py` — allowlisted tool schemas and dispatcher.
- `src/context_checkpoint.py` — versioned checkpoint and warm/swap policy.
- `src/multimodal_ingest.py` — DOCX/layout/image ingestion.
- `src/visual_enrichment.py` — OCR + structured vision descriptions.
- `src/hybrid_retrieval.py` — FTS5/dense fusion and evidence packets.
- `tests/test_gemini_live_core.py` — offline fake-provider tests.

Phase 2 adds `src/vantage_tool_client.py`.

Do not duplicate app server, Vobiz serializer, session registry, persona, or KB. Do not copy
Vantage `agent_runtime.py`/`ai_gateway.py`, business tables, dashboard, or RBAC into voice repo.

## 6. KB: do part now, rest later

Grounded voice quality cannot be validated with dummy knowledge. Ingest a **minimum real corpus now**:

- One or two highest-call-volume printer manuals.
- Error-code table.
- Cartridge/ink compatibility list.
- Approved troubleshooting SOP.
- Escalation rules and service coverage.
- Sanitized sample order/ticket records for tool tests.

Prepare as UTF-8 `.txt` or `.md`, grouped by tenant and device family. Keep originals outside DB and
track source title/version/date. Run 30–50 real support questions and inspect retrieved passages.

Defer:

- Entire company archive.
- OCR pipeline automation.
- Vector DB.
- Training/fine-tuning on manuals.
- Customer-specific PII imports.

FTS5 already exists. Add hybrid/vector retrieval only when logged misses show lexical retrieval is
the cause. Mutable facts remain DB/tools, not KB prose or model weights.

## 7. Implementation order

### Slice 1 — direct audio

- Add Gemini dependency/config behind `ONCALL_VOICE_MODE=gemini_live`.
- Wire Vobiz PCM → Gemini → Vobiz.
- Handle interruption, close, `GoAway`, resumption.
- Real ten-minute DID call.

Exit: natural two-way call; no production tools.

### Slice 2 — multimodal KB

- Implement `docs/PRD_MULTIMODAL_KB.md`.
- Ingest real manuals and extracted visual assets.
- Build gold questions, including image-dependent questions.
- Prove hybrid retrieval before connecting answers to voice.

Exit: retrieval evidence is correct and traceable to section/page/image.

### Slice 3 — grounded voice

- Add `GroundedToolDispatcher`.
- Reuse KB and call state.
- Prove configuration and diagnosis calls using text and visual-derived evidence.

Exit: zero unsupported instructions in release set.

### Slice 4 — memory and cost

- Enable native compression/resumption.
- Store transcripts and exact call state.
- Add cost/usage telemetry.
- Implement feature-flagged text checkpoint.
- Run 5/10/20/40-minute A/B.

Exit: measured threshold and continuity verdict.

### Slice 5 — delegated tasks

- Add OpenRouter-compatible diagnosis/summarization through `reasoner.py`.
- Shadow first.
- Enable only if cost or accuracy wins after added latency.

Exit: model choice documented with evaluation results.

### Slice 6 — pilot hardening

- Three concurrent calls.
- 60-minute soak.
- Blind listening test against cascade.
- Invoice reconciliation and rollback drill.

### Phase 2 — Vantage tools

- Implement remote contract after support pilot.
- Add order/ticket/callback workflows without changing voice/KB ownership.

## 8. Environment additions

```dotenv
ONCALL_VOICE_MODE=cascade
GOOGLE_API_KEY=
GEMINI_LIVE_MODEL=gemini-3.1-flash-live-preview
GEMINI_LIVE_VOICE=
GEMINI_LIVE_THINKING_LEVEL=minimal
GEMINI_CONTEXT_COMPRESSION=1
GEMINI_SESSION_RESUMPTION=1
GEMINI_INPUT_TRANSCRIPTION=1
GEMINI_OUTPUT_TRANSCRIPTION=1
ONCALL_TEXT_CHECKPOINTS=0
ONCALL_CHECKPOINT_TURNS=8
ONCALL_CHECKPOINT_ESTIMATED_TOKENS=18000
ONCALL_TASK_REASONER_PROVIDER=openrouter
ONCALL_TASK_REASONER_MODEL=
```

Keep cascade default until live gates pass. Never silently switch voice provider mid-turn.

## 9. Acceptance gates

- Caller stop → first audible response: p50 ≤800 ms, p95 ≤1.5 s.
- Interruption → silence: p95 ≤200 ms.
- Exact codes/numbers/entities ≥97%.
- Unsupported printer instructions: zero in release set.
- Unapproved or duplicate actions: zero.
- No repeated greeting/question after resumption or text checkpoint.
- Three independent concurrent calls without leakage.
- Gemini S2S preferred over cascade by ≥60% of blind listeners.
- AI cost measured from usage and invoice; target ≤INR 1.35/min before telephony.

## 10. First actions for implementer

1. Read PRD and worker handoff.
2. Run existing tests and save baseline.
3. Confirm current Pipecat Gemini Live API against pinned version.
4. Confirm Vobiz outbound PCM/sample-rate contract.
5. Build fake-provider audio/event tests.
6. Implement Slice 1 only.
7. Obtain real Vobiz DID and Gemini key.
8. Build multimodal KB while transport work proceeds.
9. Do not begin checkpoint/delegation work before first live S2S call.
10. Do not implement Vantage API/client during Phase 1.

## 11. External references

- [Gemini Live session management](https://ai.google.dev/gemini-api/docs/live-api/session-management)
- [Gemini Live best practices](https://ai.google.dev/gemini-api/docs/live-api/best-practices)
- [Gemini Live pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [Gemini Live WebSocket API](https://ai.google.dev/api/live)
- [Pipecat Gemini Live](https://docs.pipecat.ai/api-reference/server/services/s2s/gemini-live)
- [OpenRouter tool calling](https://openrouter.ai/docs/guides/features/tool-calling)
