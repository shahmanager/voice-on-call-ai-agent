# ADR-001: Gemini Live as S2S Conversation Layer

## Status

Accepted for pilot.

## Date

2026-09-01

## Context

Current live path is Vobiz → Saaras STT → text reasoner → Bulbul TTS. It is grounded and
provider-neutral, but every turn pays sequential endpointing, STT finalization, LLM first-token,
clause aggregation, and TTS first-audio latency. Product goal is a human-like Indian-English or
Hinglish phone agent with interruption, tools, KB grounding, and AI cost near INR 1.50/minute.

Gemini 3.1 Flash Live supplies native audio input/output, turn-taking, interruption events,
function calls, context compression, and session resumption. Native audio context improves current
turn nuance but compounds context billing as history grows. Company knowledge and business state
must remain outside provider context.

## Decision

Use Gemini 3.1 Flash Live as replaceable realtime conversation layer:

- Gemini owns hearing, natural response timing, speech, and ordinary conversation.
- Voice service owns deterministic safety, structured call state, KB, task delegation, and tool
  dispatch. Vantage separately owns business authorization, execution, receipts, and audit.
- Vantage is accessed only through an authenticated versioned tool API. No Vantage Python import,
  shared process, `PYTHONPATH` dependency, or direct business-table write is permitted.
- Enable Gemini native context compression and resumption.
- Add feature-flagged fresh-session text checkpoints for cost control. A checkpoint contains exact
  application state, last two text turns, tool facts, and a bounded summary—not old raw audio.
- Reuse existing OpenAI-compatible `reasoner.py` with OpenRouter default for expensive hidden tasks
  such as evidence-grounded diagnosis and checkpoint summarization. Never call it on every turn.
- Keep current Saaras/Bulbul cascade as benchmark and rollback until S2S passes live gates.

## Alternatives Considered

### Keep only STT → LLM → TTS

Best deterministic text control and widest provider choice. Rejected as sole pilot because
sequential stages add latency and weaken native duplex behaviour.

### Pure Gemini with full audio history

Fastest implementation. Rejected because long-call context cost grows, durable state becomes
provider-owned, and grounding/action enforcement remains weak.

### Gemini plus text model on every turn

Could reduce some Gemini reasoning tokens. Rejected because Gemini still pays audio input/output
cost while extra hop adds latency and failure modes. Delegate only expensive evidence-heavy work.

### Self-hosted S2S now

Improves ownership. Rejected for pilot because current open S2S options need Indic adaptation,
GPU operations, tool integration, and real duplex training data not yet available.

## Consequences

- Expected ordinary-turn latency falls because STT finalization and TTS startup leave critical
  path. Tool-heavy turns may remain slower.
- Gemini preview/API changes remain deployment risk; adapter and rollback required.
- Fresh-session text checkpoints may cause continuity loss. Feature stays off until A/B proves at
  least 15% cost reduction without listener regression.
- Real KB subset must be ingested before grounded S2S acceptance testing.
- OpenRouter model choice remains configuration, not architecture.

## References

- [Gemini Live session management](https://ai.google.dev/gemini-api/docs/live-api/session-management)
- [Gemini Live best practices](https://ai.google.dev/gemini-api/docs/live-api/best-practices)
- [Gemini Live pricing](https://ai.google.dev/gemini-api/docs/pricing)
- [OpenRouter tool calling](https://openrouter.ai/docs/guides/features/tool-calling)
