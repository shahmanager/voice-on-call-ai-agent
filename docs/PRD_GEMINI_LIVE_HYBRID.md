# PRD — Gemini Live Grounded Hybrid Voice Agent

Status: implementation-ready  
Pilot scope: inbound Indian-English/Hinglish printer support calls  
Primary user: customer calling Bright Office Products for printer configuration and diagnosis.
Order status, service tickets and callbacks are Phase-2 journeys.

Phase-1 correction: production-ready voice support and multimodal KB come first. Vantage order,
ticket, callback, and dashboard APIs are Phase 2 and must not block the voice pilot. Phase 1 may
describe escalation but cannot claim a Vantage action succeeded.

## 1. Outcome

A caller dials a Vobiz Indian number and reaches “Shubh,” who sounds conversational, remembers the
call, uses company knowledge and tools, and guides the caller rather than reading search results.
The pilot must test whether Gemini native speech-to-speech supplies materially better timing and
voice behaviour than the existing Saaras → text LLM → Bulbul pipeline.

The voice service owns voice behaviour, call memory, KB, task delegation, and voice traces.
Vantage remains a separate business platform and owns business data/actions. Integration is a
remote authenticated tool API, never Python imports, shared process state, or shared DB writes.
Gemini is a replaceable realtime conversation provider.

## 2. Product principles

1. **Conversation first.** Short spoken turns, one question at a time, natural acknowledgements,
   immediate barge-in, no markdown or citations spoken.
2. **Evidence before technical instruction.** Printer-specific diagnosis must use retrieved manual
   evidence or the diagnostic tool. Missing evidence produces clarification or escalation.
3. **Model proposes; code acts.** No model writes directly to orders, tickets, customer records, or
   callbacks.
4. **History target is text-only.** Current-turn audio is ephemeral. Final input/output
transcripts, structured state, tool receipts and a bounded summary cross turn boundaries. A fresh
Gemini session is required to remove prior raw-audio context; transcription alone does not do it.
5. **One live intelligence path.** A configured OpenRouter-compatible text reasoner appears only
   behind coarse background tasks such as diagnosis or summarization. No realtime model council.
6. **Measure before replacing.** Existing cascade remains available until S2S wins quality, cost,
   and reliability gates.

## 3. User journeys

### 3.1 Printer troubleshooting

1. Shubh greets caller once.
2. Shubh identifies printer model if unknown.
3. Caller describes issue in English, Hindi, or Hinglish.
4. Gemini calls `diagnose_printer` before giving model-specific steps.
5. Diagnostic backend retrieves tenant/device-scoped manual evidence and returns one next step.
6. Shubh explains that step naturally, then waits.
7. Call state records completed check and observation.
8. Agent either continues, explains the human escalation path, or closes. It does not claim a
   ticket was created in Phase 1.

### 3.2 Order status — Phase 2

1. Shubh asks for one missing identifier at a time.
2. Gemini calls `get_order_status`.
3. Application returns authoritative status.
4. Shubh speaks exact status conversationally.
5. No write confirmation required.

### 3.3 Ticket or callback — Phase 2

1. Gemini gathers required fields.
2. Gemini summarizes proposed action.
3. Caller explicitly confirms in a later utterance.
4. Existing approval/idempotency path executes once.
5. Receipt is stored and returned.
6. Shubh states success only after receipt.

### 3.4 Immediate danger

Smoke, sparks, burning smell, electric shock, fire, or injury triggers fixed safe audio/text before
KB retrieval or model inference. Pending TTS/audio is cleared. Model may resume only after the
immediate instruction is delivered.

## 4. System architecture

```text
Vobiz DID
   │ 16 kHz mono PCM + call events
   ▼
VobizFrameSerializer / Pipecat transport
   │
   ├── deterministic danger detector
   ├── call lifecycle + metrics
   ▼
GeminiLiveLLMService
   ├── native VAD / turn-taking
   ├── input and output transcription
   ├── native audio response
   ├── interruption events
   ├── context-window compression
   └── function-call events
            │
            ▼
VoiceToolDispatcher
   ├── search_printer_knowledge  ── voice-owned SQLite FTS5
   ├── diagnose_printer          ── KB + OpenRouter-compatible reasoner
   └── VantageToolClient         ── authenticated HTTP (Phase 2, deferred)
          ├── get_order_status
          ├── create_service_ticket
          └── schedule_callback
            │
            ▼
CallSession + ContextCheckpoint
   ├── exact structured state
   ├── recent transcript
   ├── tool receipts/citations
   └── compact text checkpoint
```

### Existing components to reuse

- `src/vobiz_serializer.py`: carrier protocol and media frames.
- `src/oncall_session.py`: tenant/call isolation, cancellation generation, pending action.
- `src/oncall_kb.py`: tenant/device-scoped retrieval.
- `src/oncall_engineer.py`: reuse voice safety/grounding/conversation logic only; remove Vantage
  imports and local business-record writers from S2S path.
- `src/agent_toolkit.py`: transitional in-process action code; use schemas as migration input, not
  as S2S execution path.
- `src/oncall_persona.py`: identity and behavioural policy.
- `src/voice_pipecat.py`: application, WebSocket lifecycle, hangup authority and observability seam.
- `src/reasoner.py`: existing OpenAI-compatible boundary reused for delegated diagnostic and
  summarization tasks; OpenRouter remains pilot default.

### New components

- `src/gemini_live.py`: Gemini S2S configuration and event adapter.
- `src/grounded_tools.py`: voice-owned KB/diagnostic tool schemas and dispatcher.
- `src/vantage_tool_client.py`: Phase-2 typed client for Vantage's remote tool API; do not build
  before Phase-1 voice/KB acceptance.
- `src/context_checkpoint.py`: checkpoint schema, trigger policy, fresh-session handover.
- Tests in `tests/test_gemini_live_core.py`; extend integration coverage where existing fixtures fit.

Do not duplicate Vobiz/session code. Do not import or copy Vantage runtime modules.

## 5. Realtime pipeline

### 5.1 Start

1. Authenticate Vobiz WebSocket using existing secret handling.
2. Validate tenant and call IDs; reserve one `CallSession`.
3. Create Gemini session using `gemini-3.1-flash-live-preview` by default.
4. Configure audio response, chosen voice, low/minimal thinking, input/output transcription,
   context compression, session resumption, system instruction, and five tool declarations.
5. Do not play greeting until Vobiz start and Gemini setup are both complete.

### 5.2 Inbound audio

- Forward 20–40 ms PCM chunks; do not accumulate one-second buffers.
- Maintain bounded queues. Reject/drop stale media rather than growing memory.
- Run only the tiny danger detector outside Gemini.
- Gemini native activity detection owns ordinary turn-taking for S2S mode.
- Input transcription updates recent text and structured call state after finalization.

### 5.3 Outbound audio

- Forward Gemini audio as generated; never wait for whole response.
- Convert sample rate only once, at transport boundary, if Vobiz requires it.
- Tag queued audio with the session generation.
- On Gemini `interrupted=true`, increment generation and clear all unsent Vobiz audio immediately.
- Checkpoints mark only audio Vobiz confirms; never infer playback completion from generation.

### 5.4 Tool call

Phase 1 implements steps 1–4 and 9 for voice-owned KB/diagnostic tools. Steps 5–8 are Phase 2.

1. Receive Gemini function call.
2. Map only allowlisted name and typed arguments.
3. Bind call identity inside voice service; never trust these fields from model arguments.
4. Execute voice-owned KB/diagnostic tools locally.
5. Send Vantage-owned tools through `VantageToolClient`; Vantage derives tenant/permissions from
   service identity and validates every argument.
6. For write tool without confirmation, create a pending action and obtain a Vantage confirmation
   challenge; do not execute.
7. After later caller confirmation, submit same challenge and idempotency key to Vantage.
8. Vantage stores business receipt before returning success; voice stores only call-scoped copy.
9. Send compact structured result to Gemini.

Gemini may phrase the result. Exact identifiers, quantities, times, prices, order state, and ticket
numbers must be present in the function response and output transcript QA.

## 6. Tool contracts

Keep schemas small and stable. Tool output never contains prompts, secrets, raw SQL, or excessive
manual text.

### `search_printer_knowledge`

Input: `query`, optional `device_model`, optional `error_code`.  
Output: `found`, up to three short evidence passages, source IDs, suggested clarification.  
Side effect: none.

### `diagnose_printer`

Input: problem, device model, observations, completed checks.  
Implementation: retrieve evidence first, then optional OpenRouter-compatible reasoner over only
that evidence.  
Output: assessment, one next safe step, confidence, citations, escalation flag.  
Side effect: none.  
Rule: unsupported conclusion forbidden; empty retrieval means clarify/escalate.

### `get_order_status` — Phase 2

Input: order ID or verified caller phone.  
Output: authoritative order state and relevant dates.  
Side effect: none.

### `create_service_ticket` — Phase 2

Input: device, issue summary, caller details, requested visit window.  
Output before confirmation: `confirmation_required`.  
Output after confirmation: receipt/ticket ID.  
Side effect: yes; execute exactly once.

### `schedule_callback` — Phase 2

Input: verified phone and requested window.  
Output before confirmation: `confirmation_required`.  
Output after confirmation: receipt.  
Side effect: yes; execute exactly once.

## 7. Context and cost workflow

### Native baseline

Enable Gemini `contextWindowCompression` and `sessionResumption` in native/bounded modes. Google
documents raw audio at approximately 25 tokens/second and compounding context billing. Treat
resumption as reliability: it preserves raw-audio context and does not solve context cost. Strict
text-only history requires a fresh session after each completed turn, seeded only with text state.

### Text checkpoint

Checkpoint contains:

```json
{
  "schema_version": 1,
  "call_id": "...",
  "language": "hi-IN/en-IN",
  "phase": "guide",
  "device": {"model": "L400", "family": "TIJ"},
  "problem": "Faint printing after warm-up",
  "observations": ["No error code"],
  "completed_checks": ["Cartridge replaced"],
  "pending_action": null,
  "recent_turns": [],
  "tool_facts": [],
  "unresolved_question": "Does restart restore print?"
}
```

Rules:

- Exact state comes from application data, not an LLM summary.
- Summarize only free-form conversation.
- Keep last two caller/agent text turns verbatim.
- Preserve every unresolved question, correction, pending action, and tool receipt.
- Never preserve inferred emotion as fact.
- Rotate only between turns with no active tool and no queued outbound audio.
- Warm replacement session and wait for setup completion before atomic swap.
- If warming fails, continue old session; never sacrifice active call for cost optimization.

Initial feature-flag policy:

- `ONCALL_CONTEXT_MODE=native` default only until the first direct S2S call works.
- Target production experiment: `text_only_strict`, fresh-session handover after every completed
  turn with the last two to four text turns plus exact state.
- Measured fallback: `text_first_bounded`, at most two acoustic turns before fresh-session handover.
- Strict mode wins only if p95 handover overhead is ≤150 ms and persona/tool continuity gates pass.

## 8. Human behaviour contract

System instruction must encode:

- Identity: Shubh, AI voice assistant for BOP; disclose clearly when asked or required.
- Indian-English/Hinglish mirroring; no fake slang or exaggerated accent.
- Usually one or two short clauses.
- Ask one question, then wait.
- Never read citations, JSON, tool names, or manual passages.
- Never repeat supplied device/order/contact information.
- Use acknowledgement selectively, not every turn.
- Do not fabricate delays or say “checked” before tool result.
- For physical instructions: one step, wait for observation, then continue.
- Printer-specific instruction requires tool evidence.
- Uncertainty leads to useful clarification or human escalation.
- After interruption, respond to new caller intent; do not resume stale sentence.

Use current persona as source. Do not maintain two divergent persona documents in code.

## 9. Functional requirements

- FR1: support three independent concurrent calls.
- FR2: call state, tools, audio and cancellation isolated by tenant/call.
- FR3: Vobiz hangup webhook remains authoritative.
- FR4: native S2S and current cascade selectable by `ONCALL_VOICE_MODE`.
- FR5: no direct model/database writes and no voice-service writes to Vantage business tables.
- FR6: all technical tool results retain citations in audit but omit them from speech.
- FR7: every action has approval state, idempotency key and stored receipt.
- FR8: input/output transcripts are stored only under configured retention policy.
- FR9: session resumption handles planned Gemini connection rollover.
- FR10: context/checkpoint costs observable per call.
- FR11: voice service boots/tests without Vantage source tree on `PYTHONPATH`.
- FR12: Vantage unavailable affects only its tools; KB conversation remains available.

## 10. Non-functional gates

### Experience

- End-of-speech to first audible agent audio: p50 ≤800 ms, p95 ≤1.3 s.
- Confirmed interruption to silence: p95 ≤200 ms; stretch target 150 ms.
- No output gap above 400 ms after audio starts.
- No repeated known question in scripted evaluation set.
- Blind preference: Gemini S2S wins over cascade in at least 60% of rated calls.

### Intelligence and safety

- Exact names, codes, quantities, numbers and dates ≥97%.
- Unsupported printer-specific instructions: zero in release set.
- Unapproved writes: zero.
- Duplicate writes: zero under retries, reconnects and interruption.
- Every danger case begins fixed safety instruction before model response.

### Reliability

- Three concurrent 60-minute synthetic calls without cross-call leakage or unbounded queues.
- Gemini connection rollover resumes without repeated greeting/action.
- Gemini hard failure produces short recoverable message or callback route; never duplicate action.

### Cost

- Record actual Gemini input audio, output audio, text/transcription, cached/context and delegated
  reasoner usage.
- AI-stack target ≤INR 1.35/min p95; telephony recorded separately.
- Text checkpoint feature ships only from measured savings, not projected pricing.

## 11. Roadmap

### Milestone 0 — freeze baseline

- Preserve and run current voice-core tests.
- Capture five cascade recordings and latency/cost baseline.
- Document current uncommitted changes; do not overwrite them.

Exit: reproducible baseline and clean test evidence.

### Milestone 1 — direct Gemini call

- Add dependency extra and configuration.
- Build Gemini service adapter inside existing Pipecat/Vobiz application.
- Pass audio both directions, handle interruption, hangup and one voice.
- No production tools yet; use safe echo/conversation test tenant.

Exit: ten-minute real DID call with stable bidirectional audio and interruption.

### Milestone 2 — prepared multimodal KB integration

- Project owner implements `docs/PRD_MULTIMODAL_KB.md` and publishes approved evidence packets.
- S2S implementer consumes the provider contract and must not build ingestion or curate the corpus.
- Consume the owner-prepared retrieval index, evidence schema and gold evaluation results.

Exit: image-dependent and text-dependent questions return correct grounded evidence.

### Milestone 3 — grounded voice and state

- Register voice-owned KB and diagnostic tools through one dispatcher.
- Bind calls to `CallSession`.
- Store transcripts and citations.
- Enforce danger route before Gemini.

Exit: one real troubleshooting call across text and image-derived evidence; no unsupported steps.

### Milestone 4 — context cost control

- Enable native compression/resumption.
- Add usage telemetry.
- Implement strict per-turn fresh-session text handover behind the context-mode flag.
- A/B long calls; use the two-turn bounded mode only if strict mode misses the latency/continuity gate.

Exit: measured cost curve and continuity result for 5-, 10-, 20-, 40-minute calls.

### Milestone 5 — OpenRouter-compatible task reasoner

- Wrap existing reasoner as `diagnose_printer` backend; keep model configurable.
- Retrieve first; send compact evidence only.
- Run delegated output in shadow against direct Gemini before enabling caller-facing output.
- Delegate only when selected model wins accuracy or cost after added latency.

Exit: release set passes and p95 added diagnosis latency remains acceptable with acknowledgement.

### Milestone 6 — voice-support pilot

- Three-call concurrency soak.
- Blind listening test.
- Review provider invoice against telemetry.
- Roll out to limited DID hours with human escalation.

Exit: acceptance gates met and rollback exercised.

### Phase 2 — Vantage tools

- Implement `docs/VANTAGE_TOOL_CONTRACT.md` only after voice-support pilot passes.
- Add order lookup, confirmed tickets/callbacks, and dashboard integration over remote API.
- Never reintroduce imports, shared process state, or direct Vantage DB writes.

## 12. Provider-neutral boundary

Do not invent a universal realtime protocol. Keep narrow application-facing operations:

```python
class RealtimeVoiceSession(Protocol):
    async def start(self, call: CallSession) -> None: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None: ...
    async def interrupt(self) -> None: ...
    async def close(self, reason: str) -> None: ...
    def events(self) -> AsyncIterator[RealtimeEvent]: ...
```

Only implement Gemini. Interface exists to keep Vobiz and controller independent, not to promise
drop-in behavioural parity across S2S vendors.

## 13. Rollback

- `ONCALL_VOICE_MODE=cascade` restores current Saaras/Bulbul path.
- No schema migration may make cascade unreadable.
- New tables/columns must be additive.
- A failed checkpoint continues current Gemini session.
- A failed delegated diagnosis returns grounded clarification/escalation, not another model chain.

## 14. Source references

- [Gemini Live session management](https://ai.google.dev/gemini-api/docs/live-api/session-management)
- [Gemini Live best practices](https://ai.google.dev/gemini-api/docs/live-api/best-practices)
- [Gemini Live WebSocket API](https://ai.google.dev/api/live)
- [Pipecat Gemini Live service](https://docs.pipecat.ai/api-reference/server/services/s2s/gemini-live)
