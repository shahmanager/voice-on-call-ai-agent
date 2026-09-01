# Gemini 3.1 Live S2S — Friend Handoff

Branch: `codex/s2s-gemini-live`  
Base: `origin/master` at `7eab409`  
Design record: `docs/PRD_GEMINI_LIVE_HYBRID.md`  
Detailed build instructions: `docs/WORKER_GEMINI_LIVE_HYBRID.md`

Phase 1 = production voice support wired to a prepared multimodal KB. The project owner prepares
and publishes the KB separately; the S2S implementer only consumes its stable evidence interface.
Vantage business tools are Phase 2 and deferred. Do not build `VantageToolClient` or the KB
ingestion pipeline before Phase-1 acceptance.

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

**Fresh-session text handover** starts a new Gemini session with compact text state and no old
audio history. This is the only strict text-history design: transcription does not replace the raw
audio retained inside an existing Live session.

Safe handover sequence:

```text
turn complete + final input/output transcripts captured
→ no tool running / no queued audio
→ snapshot exact application state
→ update bounded text summary deterministically or through configured reasoner
→ open fresh Gemini session
→ inject persona + exact state + tool receipts + summary + last two to four text turns
→ wait for setup complete
→ atomically switch inbound audio
→ close old session
```

Initial settings:

- Native Gemini context compression: enabled.
- Native session resumption: enabled.
- Target context mode: `text_only_strict`, rotating to a fresh session after every completed turn.
- First prove one stable direct call with `native`, then enable strict rotation behind the flag.
- Warm/setup the replacement connection while the caller hears the completed response; buffer only
  the minimum inbound audio required during the atomic swap.
- If strict rotation adds more than 150 ms p95 or harms voice/persona continuity, use
  `text_first_bounded`: retain at most two acoustic turns, then rotate. Record this as a measured
  compromise, not as text-only history.
- Session resumption is reliability-only and must never be used for a cost-reset handover.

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
- `tests/test_gemini_live_core.py` — offline fake-provider tests.

Prepared by the project owner; consume but do not implement in this handoff:

- versioned manual artifacts and approved visual records;
- `KnowledgeProvider.search(...)` / `search_printer_knowledge` evidence contract;
- retrieval evaluation results and representative grounded test cases.

Phase 2 adds `src/vantage_tool_client.py`.

Do not duplicate app server, Vobiz serializer, session registry, persona, or KB. Do not copy
Vantage `agent_runtime.py`/`ai_gateway.py`, business tables, dashboard, or RBAC into voice repo.

## 6. KB dependency: prepared by project owner

Grounded voice quality cannot be validated with dummy knowledge. The project owner will prepare a
minimum real corpus containing:

- One or two highest-call-volume printer manuals.
- Error-code table.
- Cartridge/ink compatibility list.
- Approved troubleshooting SOP.
- Escalation rules and service coverage.

The friend/implementer must not parse DOCX, run OCR/VLM enrichment, choose MinerU versus Docling,
build embeddings, or curate answers. Their job is to integrate the prepared evidence contract,
fail closed on a KB miss, and prove that evidence reaches Gemini compactly. Mutable facts remain
DB/tools, not KB prose or model weights.

## 7. Implementation order

### Slice 1 — direct audio

- Add Gemini dependency/config behind `ONCALL_VOICE_MODE=gemini_live`.
- Wire Vobiz PCM → Gemini → Vobiz.
- Handle interruption, close, `GoAway`, resumption.
- Real ten-minute DID call.

Exit: natural two-way call; no production tools.

### Slice 2 — prepared KB integration

- Consume the prepared `KnowledgeProvider`/evidence packet contract.
- Add fake-provider contract tests before the real corpus is available.
- Run the owner-supplied grounded questions, including image-dependent questions.
- Fail closed and ask a clarification/escalate when evidence is absent.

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
- Implement `text_only_strict` fresh-session handover after every completed turn.
- Run 5/10/20/40-minute A/B against native and two-turn bounded modes.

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
ONCALL_CONTEXT_MODE=native          # native | text_only_strict | text_first_bounded
ONCALL_CONTEXT_TEXT_TURNS=4
ONCALL_CONTEXT_MAX_AUDIO_TURNS=2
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
8. Integrate the prepared KB contract; do not build its ingestion pipeline.
9. After the first live S2S call, implement strict fresh-session text handover and benchmark it.
10. Do not implement Vantage API/client during Phase 1.

## 11. External references

- [Gemini Live session management](https://ai.google.dev/gemini-api/docs/live-api/session-management)
- [Gemini Live best practices](https://ai.google.dev/gemini-api/docs/live-api/best-practices)
- [Gemini Live pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [Gemini Live WebSocket API](https://ai.google.dev/api/live)
- [Pipecat Gemini Live](https://docs.pipecat.ai/api-reference/server/services/s2s/gemini-live)
- [OpenRouter tool calling](https://openrouter.ai/docs/guides/features/tool-calling)
