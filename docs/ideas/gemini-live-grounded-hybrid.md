# Gemini Live Grounded Hybrid

## Problem Statement

How might we give Indian callers a fast, natural, tool-using service engineer on an ordinary phone
call, while keeping answers grounded, actions controlled, and AI cost near INR 1.50 per minute?

## Recommended Direction

Build one narrow hybrid. Gemini 3.1 Flash Live owns hearing, turn-taking, speech, and ordinary
conversation. Existing application code owns safety, call state, KB access, tool execution,
confirmation, and audit. An OpenRouter-compatible text reasoner is invoked only by one coarse
`diagnose_printer` task when a turn needs long manuals or multi-step diagnosis. It is not a second
conversational agent, and its model can change through configuration.

Use Gemini's native context compression immediately. Also implement provider-neutral text
checkpoints behind a feature flag: at a safe turn boundary, compact call state and recent
transcripts into text, warm a fresh Gemini session, then switch. This validates whether replacing
old audio context produces meaningful savings without damaging continuity.

This direction keeps the experience-native S2S path short while retaining the two ideas that earn
their complexity: compact text context and cheap private diagnostic reasoning.

## Directions Considered

1. **Pure Gemini Live:** fastest build, but weak cost control for long calls and no enforced
   grounding boundary.
2. **Full multi-model router:** Gemini + ASR + tool router + diagnostic model + TTS;
   controllable but recreates cascade latency and failure modes.
3. **Grounded hybrid — selected:** Gemini Live plus deterministic tools, text checkpoints, and one
   optional OpenRouter-compatible diagnostic task.
4. **Pure cascade:** strongest text control and provider portability, but weaker conversational
   timing and prosody.
5. **Self-hosted Moshi/PersonaPlex/Qwen-Omni:** valuable ownership research after live-call data;
   not a pilot dependency.

## Key Assumptions to Validate

- [ ] Indian-English/Hinglish callers prefer selected Gemini voice over current Bulbul cascade —
  blind-test at least 20 complete call recordings.
- [ ] Gemini selects required KB/tool calls reliably and does not invent technical steps — run the
  existing deterministic cases plus at least 50 audio cases.
- [ ] Text checkpointing reduces measured cost by at least 15% on 10–20 minute calls without a
  listener-detectable reset — A/B against native context compression.
- [ ] Delegated diagnosis reduces long-context Gemini spend or improves grounded correctness enough
  to justify its added hop — compare against direct Gemini diagnosis in shadow mode.
- [ ] Vobiz media transport plus Gemini produces p50 first audible response at or below 800 ms and
  p95 barge-in silence at or below 200 ms.

## MVP Scope

- Inbound Vobiz call, Gemini native audio, one fixed voice.
- Existing per-call state, deterministic danger response, tenant-scoped KB, and approved actions.
- Five coarse tools: KB search, printer diagnosis, order status, ticket creation, callback request.
- Native context compression and session resumption.
- Optional text-checkpoint rotation at turn boundaries.
- OpenRouter-compatible reasoner only behind `diagnose_printer`; model chosen through config.
- Latency, context, tool, error, and cost telemetry.
- Current Saaras/Bulbul path retained as benchmark and deployment fallback, not run in parallel.

## Not Doing (and Why)

- **Parallel Saaras transcription** — add only if exact-entity tests fail.
- **Text-model delegation on every tool call** — tool JSON cost is small; added realtime hop hurts
  latency.
- **Emotion database or long raw-audio memory** — unreliable inference and unnecessary scope.
- **Mid-turn model failover** — risks duplicate speech and actions; recover at a turn boundary.
- **Custom S2S training** — no validated duplex dataset yet.
- **PersonaPlex, Moshi, Ultravox, Qwen-Omni production work** — benchmark later against real calls.
- **Replacing the working cascade** — keep it until Gemini passes acceptance gates.

## Open Questions

- Does Vobiz accept Gemini's 24 kHz PCM output directly, or must the serializer resample?
- Which Gemini voice wins Indian caller listening tests without sounding theatrical?
- What checkpoint threshold minimizes total cost after transcription and summarization charges?
- Which OpenRouter model gives best diagnostic accuracy/latency/cost on our printer evaluation set?
