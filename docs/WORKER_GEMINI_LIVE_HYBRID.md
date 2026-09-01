# Worker Handoff — Wire Gemini Live Grounded Hybrid

## Mission

Implement `docs/PRD_GEMINI_LIVE_HYBRID.md` incrementally. Deliver first real Vobiz → Gemini Live →
Vobiz call, then grounded tools, context cost controls, and optional OpenRouter-compatible task
delegation. Preserve all working cascade behaviour and existing uncommitted changes.

Phase 1 stops at production-ready voice support backed by a project-owner-prepared multimodal KB.
Consume its evidence interface; do not implement document ingestion, OCR/VLM enrichment, indexing,
or KB curation. Vantage tool API/client, orders, tickets, callbacks and dashboard integration are
Phase 2. Keep their interface documented; do not implement them in Phase 1.

Do not redesign the repository. Do not train models. Do not add realtime voice providers beyond
Gemini; existing OpenAI-compatible text providers remain permitted for hidden tasks.

## Required reading before edits

1. `README.md`
2. `docs/ARCHITECTURE.md`
3. `docs/SPEC_ONCALL_ENGINEER.md`
4. `docs/PROGRESS_ONCALL.md`
5. `docs/PRD_GEMINI_LIVE_HYBRID.md`
6. `src/voice_pipecat.py`
7. `src/vobiz_serializer.py`
8. `src/oncall_session.py`
9. `src/oncall_engineer.py`
10. `src/oncall_kb.py`
11. `src/agent_toolkit.py` (legacy coupling; do not reuse its in-process writes)
12. `src/reasoner.py`
13. `docs/VANTAGE_TOOL_CONTRACT.md`
14. `tests/test_voice_core.py`
15. Current `git diff`; assume every existing change belongs to user.

Read current official Gemini Live and installed Pipecat 1.7 documentation before choosing API
names. Do not copy stale preview examples blindly. Prefer Pipecat's supported
`GeminiLiveLLMService`; use raw Google SDK only if a required event cannot pass through Pipecat,
and document that evidence before changing direction.

## Working rules

- Tests first for each behavioural unit.
- One milestone per coherent change; never mix broad refactor with provider wiring.
- Reuse current Vobiz authentication, session registry, voice controller logic, and KB.
- Do not call the in-process Vantage action path. Leave business tools disabled in Phase 1.
- Additive changes only until Gemini wins acceptance tests.
- Keep secrets in environment. Never log audio, API keys, full phone numbers or tool credentials.
- Bind `tenant_id`, `call_id`, actor and permissions from authenticated server state.
- No model-generated SQL, direct Vantage DB writes, Vantage imports, or `PYTHONPATH` coupling.
- No action executes from same utterance that proposed it.
- Do not mark live-call work complete without real DID evidence.

## Step 0 — baseline and compatibility spike

1. Run existing tests from this repo and platform repo.
2. Record failures existing before edits.
3. Inspect installed Pipecat version and confirm:
   - import path for `GeminiLiveLLMService`;
   - supported model/voice/settings types;
   - function callback API;
   - interruption event/frame;
   - input/output sample rates;
   - context compression and session resumption support.
4. Confirm Vobiz expected outbound sample rate. Add exactly one resampler if needed.
5. Write a disposable local integration test using fake audio/events. No carrier required yet.

Stop if Pipecat 1.7 cannot express required Gemini 3.1 settings. First try a minimal Pipecat patch
or version bump in isolated voice venv. Do not introduce a parallel raw WebSocket stack casually.

## Step 1 — configuration

Extend `.env.example` without deleting Sarvam settings:

```dotenv
ONCALL_VOICE_MODE=cascade          # cascade | gemini_live
GOOGLE_API_KEY=
GEMINI_LIVE_MODEL=gemini-3.1-flash-live-preview
GEMINI_LIVE_VOICE=
GEMINI_LIVE_THINKING_LEVEL=minimal
GEMINI_CONTEXT_COMPRESSION=1
GEMINI_CONTEXT_TRIGGER_TOKENS=25000
GEMINI_CONTEXT_TARGET_TOKENS=8000
GEMINI_SESSION_RESUMPTION=1
GEMINI_INPUT_TRANSCRIPTION=1
GEMINI_OUTPUT_TRANSCRIPTION=1
ONCALL_CONTEXT_MODE=native          # native | text_only_strict | text_first_bounded
ONCALL_CONTEXT_TEXT_TURNS=4
ONCALL_CONTEXT_MAX_AUDIO_TURNS=2
ONCALL_TASK_REASONER_PROVIDER=openrouter
ONCALL_TASK_REASONER_MODEL=
```

Rules:

- Validate enums and numeric bounds at startup.
- Fail closed when `gemini_live` selected without key/model.
- Never silently fall back mid-call because that can change voice and duplicate actions.
- Keep `cascade` default until live acceptance passes; document production flip separately.

## Step 2 — event model and Gemini adapter

Create a small typed event set, for example:

```python
AudioDelta(pcm, sample_rate, generation)
InputTranscript(text, final)
OutputTranscript(text, final)
ToolRequested(provider_call_id, name, arguments)
Interrupted()
TurnComplete()
UsageUpdated(values)
SessionHandleUpdated(handle)
ProviderError(code, message, retryable)
```

Implement `RealtimeVoiceSession` in `src/gemini_live.py`.

Responsibilities:

- Map application settings to Gemini/Pipecat settings.
- Expose provider events without leaking SDK objects.
- Accept 16 kHz mono PCM input.
- Emit audio metadata explicitly.
- Surface function call IDs unchanged.
- Store latest resumption handle only in call-scoped state.
- Bound every internal queue.
- Close tasks and sockets deterministically on hangup.
- Never retry tool responses automatically.

Unit tests use fake Gemini/Pipecat service. No network in unit suite.

## Step 3 — Vobiz pipeline integration

Refactor `build_task()` only enough to select pipeline by `ONCALL_VOICE_MODE`:

```text
cascade:
Vobiz → Silero/SmartTurn → Saaras → controller/text reasoner → Bulbul → Vobiz

gemini_live:
Vobiz → deterministic danger tap → Gemini Live → Vobiz
                                   ↕ tools/state
```

Requirements:

- One `CallSession` per authenticated Vobiz start event.
- No module-global mutable conversation state.
- Preserve authoritative hangup webhook.
- Forward small inbound frames immediately.
- On interruption: `session.interrupt()`, clear provider/client queues, send Vobiz `clearAudio`,
  ignore every stale generation.
- Do not send greeting twice after reconnect/resume.
- Store p50/p95 component timestamps, not one undifferentiated turn duration.

Add integration tests for start, media, output audio, interruption, provider error and hangup.

## Step 4 — deterministic safety tap

Reuse existing safety classifier; do not fork its keyword list.

When danger detected:

1. Interrupt Gemini and clear unsent audio.
2. Send fixed language-appropriate instruction.
3. Record safety event.
4. Prevent ordinary technical tool/action until caller acknowledges immediate safety.

Test English, Hindi/Hinglish, partial transcripts and false positives. If Gemini transcription
final arrives too late for safety target, test a tiny local phrase detector; do not add full ASR
without measured need.

## Step 5 — prepared multimodal KB integration

Do not implement `docs/WORKER_MULTIMODAL_KB.md`; that is an internal project-owner workstream.
Consume the prepared `KnowledgeProvider`/`search_printer_knowledge` contract. Until the corpus is
published, use a fake provider with the same evidence packet schema. Prove timeout, no-evidence,
tenant/model filtering, and compact evidence delivery. Never invent an answer on a KB miss.

## Step 6 — grounded voice-tool dispatcher

Create `src/grounded_tools.py`. Define an allowlist and one dispatcher. Do not place DB writes in
Gemini callbacks.

Dispatcher algorithm:

1. Validate provider call ID, tool name and JSON shape.
2. Replace caller-supplied tenancy/identity fields with trusted call context.
3. Normalize exact entity strings without guessing missing values.
4. Route read tools directly.
5. Expose only voice-owned read tools in Phase 1: KB search and grounded diagnosis.
6. Reject/disable Vantage-owned tool names explicitly; never simulate business success.
7. Return compact JSON with validated evidence plus short `speakable_summary`.

Technical responses must call `search_printer_knowledge` or `diagnose_printer`. System instruction
states this clearly. Audit output transcription against citations in tests. If Gemini repeatedly
bypasses tool use, do not add another conversational model; route substantive printer turns
through a forced diagnostic function or return to cascade for that tenant.

## Step 7 — context state and native session management

Extend `CallSession` carefully or add composition; do not turn it into provider SDK storage.

Track:

- recent finalized input/output transcripts;
- exact device/problem/checks/pending action;
- provider turn count and estimated/actual usage;
- latest resumption handle;
- last tool facts/citations;
- whether greeting already occurred.

Enable Gemini context compression and session resumption. Test `GoAway`, reconnect and stale
handles. Resumption must never repeat a tool response or greeting.

## Step 8 — strict text-history handover

Create `src/context_checkpoint.py` with:

- versioned `CallCheckpoint` dataclass;
- deterministic exact-state serialization;
- bounded recent turns;
- optional free-text summarizer;
- context mode policy (`native`, `text_only_strict`, `text_first_bounded`);
- warm-and-swap coordinator.

Handover sequence:

1. Capture final input/output transcripts and trigger only after `TurnComplete`, no active function
   call, and no pending Vobiz audio.
2. Freeze exact structured snapshot and tool receipts.
3. Update bounded free-text summary; on failure use exact state and recent text only.
4. Start replacement Gemini session with same voice/tools/persona.
5. Inject checkpoint plus “continue; never greet again.”
6. Wait for setup acknowledgement.
7. Atomically redirect inbound audio.
8. Close old session.
9. Record continuity and cost event.

Never use the resumption handle for a cost-reset checkpoint: resumption restores old context. Use a
fresh session. Native resumption remains for connection rollover.

Tests must prove pending actions, confirmations, completed checks and exact identifiers survive;
old audio context does not. Target strict rotation after every turn. Benchmark `native`, strict and
two-turn bounded modes; bounded mode is permitted only when strict mode adds more than 150 ms p95
or fails persona/tool continuity.

## Step 9 — OpenRouter-compatible diagnostic task

Do not add another text model to ordinary conversation or basic tool selection. Reuse
`src/reasoner.py`; select provider/model through configuration.

Implement diagnostic backend using existing `reasoner.py` provider contract:

1. Retrieve KB evidence first.
2. If no evidence, return clarification/escalation without model call.
3. Send configured reasoner: problem, structured observations, completed checks, and compact
   evidence.
4. Require structured result: assessment, one next step, confidence, evidence IDs, escalate.
5. Validate evidence IDs and reject claims not supported by retrieved passages.
6. Return short `speakable_summary` to Gemini.

Start shadow-only. Store comparison, latency and estimated cost. Enable caller-facing delegation
only if evaluation proves value. OpenRouter is pilot default; provider/model must remain
OpenAI-compatible and configurable. Do not hardcode one model slug.

## Step 10 — prompts

Derive system instruction from `oncall_persona.DEFAULT_PERSONA`; avoid copy-pasted second persona.
Add S2S-specific appendix covering brevity, turn-taking, tool rules, grounding and interruption.

Keep prompt below measured token budget. Include 10–15 high-value examples, not 50 duplicated
conversations. Examples must cover Hinglish, clarification, unsuccessful check, interruption,
image-derived UI guidance, KB miss and honest escalation. Vantage tool examples belong to Phase 2.

## Step 11 — tests

Required unit tests:

- Config validation and missing-secret failure.
- Event conversion and bounded queues.
- Audio sample-rate handling.
- Interruption invalidates stale audio/tool output.
- Tool schema rejection and trusted-context binding.
- Read-only execution.
- KB miss cannot produce technical instruction.
- Image-dependent question retrieves reviewed visual evidence.
- Disabled Vantage tools cannot claim success.
- Checkpoint round-trip preserves exact state.
- Fresh checkpoint session never greets again.
- Resumption never repeats function response.
- Cross-call state isolation.

Required integration/soak tests:

- Fake Vobiz ↔ fake Gemini full call.
- Real Gemini browser/microphone test.
- Real Vobiz DID ten-minute call.
- Three concurrent calls.
- 60-minute synthetic media soak.
- Forced Gemini disconnect and `GoAway`.
- 5/10/20/40-minute cost A/B: native compression vs text checkpoint.

Keep existing legacy write-path regression tests green, but do not add Vantage calls to Phase-1
integration tests.

## Step 12 — observability

Emit structured events keyed by hashed/opaque tenant and call IDs:

- Vobiz start/hangup.
- Gemini setup/first input/first audio/turn complete/interrupted/error/GoAway.
- Voice-owned tool requested/validated/completed.
- Context compressed/checkpoint started/swapped/failed.
- Delegated diagnosis started/completed/rejected, including provider/model.
- Usage and calculated INR cost by provider/category.

Never log raw audio. Redact phone, order, ticket and customer identifiers.

## Step 13 — documentation and completion report

Update README, architecture, runbook and progress only after behaviour exists. Label accurately:

- built and unit-tested;
- provider-tested;
- real-DID-tested;
- production-ready.

Final report must include:

- files changed;
- tests and exact results;
- live call evidence;
- latency percentiles;
- measured cost/minute;
- known failures;
- rollback command/config;
- items intentionally deferred.

## Definition of done

Work complete only when:

1. Existing cascade tests still pass.
2. Real Vobiz/Gemini call works both directions.
3. Caller can interrupt agent without stale audio continuing.
4. Grounded printer case finishes successfully.
5. Multimodal KB retrieval and exactness gates pass.
6. Vantage-owned tools remain disabled and never simulate success.
7. Voice service has no new Vantage import/process/DB dependency.
8. Native compression/resumption work.
9. Strict text-history A/B produces a measured result; any bounded-audio fallback is documented.
10. Delegated task reasoner remains shadow or is enabled based on evidence, not assumption.
11. Three-call isolation and cost telemetry pass.
