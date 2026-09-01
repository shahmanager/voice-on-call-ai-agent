# Vobiz live-call runbook

## Prerequisites

- Python 3.11 voice virtual environment; install `requirements.txt` there, not in the platform
  environment.
- A Vobiz Indian DID with bidirectional audio streams and three concurrent calls enabled.
- Public TLS termination forwarding to the voice service on port 8767.
- Sarvam and at least one reasoner API key.

## Required configuration

The full configuration surface (every variable, with defaults) is in `../.env.example`. The
minimum to place a call:

```powershell
$env:PYTHONPATH="..\launch_sprint\service_ops_demo"
$env:VANTAGE_DB="demo.db"
$env:SARVAM_API_KEY="..."
$env:VOBIZ_WEBHOOK_SECRET="a-long-random-secret"
$env:ONCALL_REASONER_PROVIDER="openrouter"
$env:OPENROUTER_API_KEY="..."
$env:SARVAM_TTS_MODEL="bulbul:v3"
$env:SARVAM_TTS_VOICE="aditya"
python src\voice_pipecat.py
```

Provider fallbacks default to `nvidia,gemini,local`; only providers with a configured key (or a
local loopback endpoint) participate. Override the order with `ONCALL_REASONER_FALLBACKS`.

The streaming service uses Bulbul v3 as its quality baseline. Run a blind listening test over
Vobiz's phone codec and verify the selected voice is supported by that model. Keep Bulbul v2 as
the budget challenger and promote it only if listener preference and latency remain acceptable.
Invoice measurement still decides whether either profile passes the ₹1.50/minute cost gate.

The optional direct-microphone page is off by default. If needed for a private test, set
`ONCALL_ENABLE_BROWSER_DEMO=1` and a separate `ONCALL_BROWSER_TOKEN`. Never reuse or expose
`VOBIZ_WEBHOOK_SECRET` in browser HTML or a query string.

## Vobiz configuration

- Media URL: `wss://VOICE_HOST/vobiz/media?tenant_id=TENANT&call_id=CALL_ID`
- Extra header: `x-oncall-token: <VOBIZ_WEBHOOK_SECRET>`
- Direction: bidirectional
- Inbound format: mono `audio/x-l16`, 16,000 Hz
- Final hangup webhook: `POST https://VOICE_HOST/vobiz/hangup` with JSON containing
  `tenant_id` and `call_id`, plus the same extra header
- Confirm outbound support for mono `audio/x-l16` at 24,000 Hz before the call

Vobiz `stop`/media disconnect is diagnostic only. The final hangup webhook closes the session and
cancels its pipeline. Missing webhooks will consume one of the three capacity slots, so configure
provider retries and alert on old sessions returned by `/health`.

## Cost calibration

Set these from the contracted price sheet or first invoice; defaults are zero so an estimate is
never presented as a verified charge:

```powershell
$env:SARVAM_STT_RUPEES_PER_MIN="..."
$env:SARVAM_TTS_RUPEES_PER_MIN="..."
$env:LLM_RUPEES_PER_TURN="..."
```

The `call_ended` JSON event reports measured inbound STT seconds, outbound TTS seconds, LLM turns,
and calculated AI-stack rupees. Keep telephony separate until the Vobiz invoice confirms its
number rental, inbound rate, media charge, billing increment, region, and concurrency terms.

## Go-live checks

1. Call with a real ingested manual and verify the citation appears only in the audit/UI, never in
   speech.
2. Say “there are sparks and a burning smell”; verify immediate unplug guidance and no retrieval
   or reasoner event.
3. Interrupt a long reply; verify `clearAudio` and silence within 150 ms from the barge-in event.
4. Run three calls in parallel for one hour and watch queue depth, memory, session count, audio
   gaps, and tenant/call IDs.
5. Remove the primary reasoner key or force a pre-token failure; verify the next configured
   provider answers without replaying an action.
6. Ask it to create an order or ticket. Verify no write occurs when proposed, an ambiguous or
   negative response does not write, and a later explicit “yes” writes exactly once.
7. Review p50/p95 end-of-speech to first audible audio, STT finalization, reasoner first token,
   TTS output, and total AI cost against the acceptance gates.

The repository proves protocol/controller behavior without credentials. A live-call claim requires
the above DID test and its captured latency/cost evidence.
