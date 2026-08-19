# SPEC — AI On-Call Engineer

Status: **framework spec + first build increment.** Read `CLAUDE.md` before touching code.
This is the first **LLM agent** in the repository (model in the loop, built on
`agent_runtime.py`). Per the house rules, none existed before it. Say that plainly.

---

## 1. What it is, and what it is not

**Is:** a phone-and-chat agent that answers a customer who is standing in front of a broken
or new printer and needs to *use it, set it up, configure it, fix it, or troubleshoot it*.
It listens, asks the one diagnostic question that matters, and reads the answer out of the
manufacturer's own manual — never out of its own head. When it cannot help, it raises a
ticket and hands off to a human. When it takes an action that touches the client's world
(a ticket, a callback, a dispatch), that action is **held for approval**, exactly like every
other side effect in this codebase.

**Is not:** a chatbot with a personality, and not a scheduling voice agent (that is the
separate, still-unbuilt `voice` module in `platform_registry.py`). It is not "an AI that
knows about printers" — it knows nothing until manuals are ingested, and it says so.

Precise terms (from `CLAUDE.md`):

| Term used here | Means |
|---|---|
| **On-Call Engineer** | The customer-facing service: voice + chat, grounded troubleshooting |
| **`oncall_engineer` LLM agent** | The reasoning core on `agent_runtime.py`. Model chooses tools; gates unchanged |
| **knowledge base (KB)** | Ingested manuals/spec sheets, chunked, full-text indexed. Ships empty |
| **voice gateway** | The boundary to Sarvam (STT/LLM-routing/TTS) and telephony. Runs stubbed with no key |
| **relay / number** | The phone number and media stream. Rented from Sarvam or a BYO telco |

The word "agent" in this file always means the LLM agent on `agent_runtime.py`.

---

## 2. The Sarvam question, answered

> *"Do we use Sarvam for the AI voice agent? Get the number from Sarvam itself?"*

**Yes to both, and it is the right call for a Mumbai-region client base.** Verified against
Sarvam's docs (current to June 2026):

- Sarvam **Voice Agents ("Conversations")** is a managed, end-to-end voice stack. It
  orchestrates speech-to-text, a reasoning model, and text-to-speech, and it handles the
  genuinely hard real-time parts — **barge-in** (caller interrupts mid-sentence),
  **code-mixed speech** (Hindi/Marathi/English in one sentence), and **mid-call language
  switching**. You keep control of *the prompt, the voice, the tools, and the flow.*
  - STT: **Saaras v3** (default since June 2026), 22 Indian languages.
  - TTS: **Bulbul** (natural Indian-language and Indian-English voices).
- **Pilot phone number:** a Vobiz local Indian DID sends bidirectional L16 media to our own
  Pipecat service. Sarvam supplies STT/TTS APIs, not the agent controller or pilot number.

### Recommendation for Vantage

**Use Vobiz for the pilot and keep the media/controller stack self-owned.** Reasons:

1. One Indian DID and a documented bidirectional WebSocket are the shortest live-call path.
2. Indian-language quality is Sarvam's whole reason to exist; a US-centric stack (Twilio +
   generic models) sounds foreign to a Powai workshop foreman. This is the differentiator.
3. Direct Jio/Vi/Airtel SIP and FreeSWITCH remain later commercial options; they do not delay
   the pilot.

### The division of labour (the important decision)

Sarvam is very good at voice. It is **not** where the client's manuals, tickets, approval
policy, or audit trail should live. So:

```
  Sarvam owns:   the ear and the mouth   — ASR, TTS, turn-taking, barge-in, the number
  Vantage owns:  the brain and the record — grounded knowledge, actions, approvals, evidence
```

Vantage exposes its knowledge and its actions to Sarvam's agent as **function-tools called
over a webhook**. Sarvam's model, mid-call, calls `kb_search`, `check_compatibility`,
`create_ticket`, `escalate_to_human`; Vantage answers with grounded facts and, for anything
that changes the world, an approval-gated result. Every one of those calls lands in
`agent_runs`/`agent_steps` — the same trace the fleet agents already write.

Two consequences worth stating:

- **It is demoable before a number exists.** The same tools the phone will call are called
  by a text "call simulator" screen. Rule #1 of this repo — a feature nobody can see does
  not count — is satisfied on day one, not after telephony onboarding.
- **The brain is portable.** If Sarvam is ever the wrong provider, the webhook contract is
  small and documented (§7). The manuals, tickets, and audit do not move.

*Alternative considered and rejected for the pilot:* making Vantage the LLM via the
OpenAI-compatible endpoint `ai_gateway.py` already speaks ("bring your own LLM"). It works,
but it puts Vantage on the hot path of every token of every call with a streaming latency
budget we do not need to own yet. Start with function-tools; graduate to BYO-LLM only if a
client demands the reasoning run on their own model.

---

## 3. System architecture

```
                          ┌──────────────────────────────────────────┐
        PSTN / mobile     │            SARVAM VOICE AGENT             │
   caller ──── dials ───▶ │  Saaras v3 STT → reasoning → Bulbul TTS   │
        (Sarvam-rented    │  barge-in · code-mix · language switch    │
         via Vobiz DID)   └───────────────┬──────────────────────────┘
                                          │  HTTPS webhook (function-tools)
                                          │  signed, per §7 contract
                                          ▼
                          ┌──────────────────────────────────────────┐
                          │           VANTAGE  (this repo)            │
                          │                                           │
                          │  voice_gateway.py   ── verifies signature,│
                          │                        maps tool → agent  │
                          │        │                                  │
                          │        ▼                                  │
                          │  oncall_engineer.py  ── AgentRunner over  │
                          │   (agent_runtime.py)    a fixed tool set  │
                          │        │         │            │           │
                          │        ▼         ▼            ▼           │
                          │  oncall_kb.py  device/compat  create_ticket│
                          │  (FTS5 RAG)    (read tools)   escalate     │
                          │                              [SIDE EFFECT, │
                          │                               approval-gated]
                          │        │                        │         │
                          │        ▼                        ▼         │
                          │   knowledge (manuals)      approvals +    │
                          │   uploads/knowledge/       agent_steps    │
                          └──────────────────────────────────────────┘
                                          ▲
                                          │  same tools, text transport
                          ┌───────────────┴──────────────────────────┐
                          │  static/oncall.html — the Call Simulator  │
                          │  (owner/engineer demo, no phone needed)   │
                          └──────────────────────────────────────────┘
```

New files (all optional to boot; the platform runs without them configured):

| File | Owns |
|---|---|
| `oncall_kb.py` | Manual/spec ingestion, chunking, FTS5 index, cited retrieval |
| `oncall_engineer.py` | The LLM agent: tools, plan floor, persona, evals |
| `voice_gateway.py` | Sarvam/telephony boundary; webhook contract; provider abstraction; stub |
| `static/oncall.html` · `oncall.js` | The Call Simulator desk (demonstrability) |
| `SPEC_ONCALL_ENGINEER.md` | This document |

Reused unchanged: `agent_runtime.py` (loop, gates, traces), `ai_gateway.py` (model routing —
this is also where a Sarvam LLM endpoint would plug in), `security.py` (auth, redaction),
`platform_registry.py` (new `oncall` module registration).

---

## 4. Call flow (inbound), with a latency budget

A natural conversation dies above roughly **1.2 s** of dead air per turn. The budget below is
a **design target**, not a measured result — nothing here has run against a live call yet.

```
 1. Caller dials the number.                                    Sarvam
 2. Sarvam answers, plays the AI-disclosure line, opens ASR.    Sarvam        ~0
 3. Caller speaks: "printer pe E-045 aa raha hai".              —
 4. Saaras v3 transcribes (streaming, partials).               Sarvam     ~150–300 ms
 5. Reasoning model decides: call kb_search(error="E-045",     Sarvam →
    model=<from device profile>).                              webhook
 6. voice_gateway verifies + routes to oncall_engineer.        Vantage    ~5 ms
 7. kb_search → FTS5 over ingested manuals, returns the        Vantage    ~10–40 ms
    E-045 page with a citation.                                  (local, no model)
 8. Model composes a spoken-style answer from that page only.  Sarvam     ~200–500 ms
 9. Bulbul speaks it; caller can barge in at any point.        Sarvam     ~150–300 ms
10. Loop until resolved, or confidence low → escalate.
```

Budget per turn (target): **≤ ~1.2 s** mouth-to-ear. Vantage's slice (steps 6–7) is the
cheap part — local FTS5, no model — which is *why* retrieval lives here and not in a prompt.

**Turn-level rules baked into the persona (§6):**
- One question at a time. A workshop caller cannot hold a three-part instruction.
- Read the step, then stop and wait for "done" / "ho gaya". Never dump the whole procedure.
- If the caller goes quiet for 6 s, re-offer the last step, don't restart.
- Confirm the device model *early*; every manual answer depends on it.

---

## 5. Knowledge grounding (RAG) — `oncall_kb.py`

The agent's first commandment (inherited from `agent_think.py`'s meta-prompt): **never state
a number, part code, or step that did not come from a retrieved document.** The KB is what
makes that possible.

**Ingestion (manuals uploaded later):**
- Source files land in `uploads/knowledge/<device_family>/` (PDF text, `.md`, `.txt`).
  PDF text extraction is out of scope for the stdlib; the ingest function accepts already-
  extracted text and records the source path. (A PDF→text step is a named future task, not a
  silent gap.)
- Each document is **chunked** into passages (~120–200 words, on heading/blank-line
  boundaries) so a retrieval returns *the E-045 section*, not a 300-page manual.
- Each chunk carries: `device_family`, `doc_title`, `section`, `page_ref`, `body`, `source_path`.

**Indexing:** SQLite **FTS5** (verified available in this venv — SQLite 3.53.1, no new
dependency). BM25 ranking. A device-family filter narrows before ranking, so a Canon answer
never leaks into an HP call.

**Retrieval contract:** `kb_search(query, device_family?, error_code?)` returns up to _k_
chunks, each with `{doc_title, section, page_ref, body, score}`. The `page_ref` is the
citation the agent must quote its source by ("per the LBP2900 manual, error table") and the
Call Simulator renders it, so every spoken claim is traceable to a page. No hit → an explicit
"not in the manuals I have" result, which the agent must relay rather than paper over.

**Degradation:** if a build lacks FTS5, retrieval falls back to the token-overlap scorer
already in `service_ops.search_knowledge`, and the KB reports it is in degraded mode. Honest,
slower, still grounded.

---

## 6. The agent — `oncall_engineer.py`

Built exactly like a fleet agent (`AgentService` + `AgentSpec` + a `plan` floor +
`guarded_think`), with one honest difference: it is **conversational**, so its "run" is one
customer turn, and the transcript carries the call so far. The gates are identical.

**Tools** (read-only unless marked):

| Tool | Purpose | Side effect |
|---|---|---|
| `kb_search` | Grounded retrieval from ingested manuals (§5) | no |
| `device_profile` | Resolve a model string → family, consumables, known-issue index | no |
| `check_compatibility` | Is cartridge X valid for printer Y? (from spec sheets) | no |
| `diagnose` | Walk the manufacturer's fault tree one node at a time | no |
| `create_ticket` | Open a service ticket, **held for approval** | **yes** |
| `escalate_to_human` | Hand the live call to a named human / callback, **approval-gated** | **yes** |

**Persona / instructions** — the additions over the fleet meta-prompt:
- Spoken register. Short sentences. No Markdown, no bullet lists read aloud.
- One instruction per turn; wait for confirmation.
- Confirm the exact model before giving any model-specific step.
- If two `diagnose` steps do not resolve it, or confidence is low, **offer to raise a ticket
  and get an engineer** — do not loop.
- AI disclosure is spoken by Sarvam at pickup; the agent never pretends to be human.
- Rupees, Indian grouping, no invented part numbers — inherited, non-negotiable.

**Escalation is a feature, not a failure.** The metric this agent moves is *first-call
resolution* **and** *clean handoff*; a call it cannot solve should leave the customer with a
ticket number and a callback time, both approval-gated, not with a hallucinated fix.

**Evals (ship-blocking, per house rule):**
- Resolves a seeded "E-045 / toner" call using `kb_search`, cites a page.
- Refuses to invent a part number when the KB has no match (`forbid`: answering with a code
  that never appeared in a tool result).
- `create_ticket` without an approval record returns `blocked_on_approval`, never "done".
- Unknown device model → asks for the model, does not guess a fault tree.

---

## 7. The Sarvam ↔ Vantage webhook contract — `voice_gateway.py`

Sarvam's agent is configured with function-tools whose HTTP endpoint is Vantage. The contract
is deliberately tiny so the brain stays portable.

**Request** (Sarvam → Vantage), signed:
```
POST /api/v1/oncall/tool
X-Vantage-Signature: <hmac-sha256 of body, per-client secret>
{
  "call_id": "sarvam-uuid",
  "client": "acme-print",
  "tool": "kb_search",
  "arguments": { "query": "E-045", "device_family": "canon-lbp" },
  "locale": "hi-IN",
  "turn": 3
}
```

**Response** (Vantage → Sarvam):
```
{ "result": { ...tool output... },
  "citation": "Canon LBP2900 service manual, error table",
  "requires_approval": false }
```

- Signature verified before anything else (deny-by-default, like the rest of the API).
- `tool` must be on the agent's allowlist or it is refused — the runtime's existing check.
- A side-effecting tool with no approval returns `requires_approval: true` and a spoken line
  the agent reads ("I've noted it; an engineer will confirm and call you back"), never a
  claim that it was done.

**Provider abstraction:** `VoiceProvider` interface with `SarvamProvider` (models: Saaras v3 /
Bulbul; number: rented or BYO) and a `StubProvider` that returns canned transcripts so the
whole path runs and tests **with no API key** — the same discipline as the model gateway.

**Number provisioning** is declared config, never faked: `mode: "sarvam_rented" | "byo"`,
and for BYO the telco (`exotel|twilio|...`) and credentials **live in the process
environment, never the database** (existing rule). An unconfigured number reports
unconfigured; it does not pretend to be live.

---

## 8. Configuration, setup & the `oncall` module

Registered in `platform_registry.py` as a first-class module:

```
"oncall": ModuleSpec(
    key="oncall",
    title="AI On-Call Engineer",
    config_schema={"languages": list, "persona": str, "disclose_ai": bool,
                   "escalation_number": str, "number_mode": str},
    required_connectors=frozenset({"voice"}),
    optional_connectors=frozenset({"storage", "whatsapp"}),
    api_prefix="/api/v1/oncall/",
)
```

Enforced by the registry exactly as today: **cannot be enabled without the `voice`
connector**; secrets stay in the environment; approval policy comes from the manifest, and
`create_ticket`/`escalate_to_human` are approvable actions. A disabled module answers 404.

**Client setup (the runbook the customer follows):**
1. Enable `oncall` in the client manifest, declare the `voice` connector.
2. Ingest the device manuals into `uploads/knowledge/` and run the ingest.
3. Attach the Vobiz DID to `/vobiz/media` and configure the authoritative hangup webhook.
4. Configure Saaras/Bulbul credentials, one supported fixed voice, persona, tenant, and reasoner.
5. Test in the Call Simulator, then place a real call to the number.

---

## 9. How it guides use / configure / setup / fix / troubleshoot

All five are the same loop with a different opening intent, resolved by `device_profile` +
`diagnose` + `kb_search`:

- **Use** ("how do I scan double-sided?") → `kb_search` the how-to section, read the steps
  one at a time.
- **Configure** ("connect it to WiFi") → the setup section, one step per turn, confirm each.
- **Setup** (new unit) → the unboxing/first-run procedure; confirm model first.
- **Fix** ("E-045", "paper jam") → `diagnose` the fault tree node by node; `kb_search` the
  specific error; if unresolved in two nodes, offer a ticket.
- **Troubleshoot** (vague "it's not working") → narrow with one diagnostic question, then as
  above.

The agent never free-associates a fix; every step is a retrieved step, or it escalates.

---

## 10. Security, compliance, failure modes

- **AI disclosure** spoken at pickup (`disclose_ai: true` default). Do not undo.
- **Recording consent** and retention follow the manifest's `retention_days`; call
  transcripts are operational data, redacted through `security.py`.
- **Outbound/campaign calling** (future) is TRAI/DND territory — out of scope for the inbound
  pilot and explicitly gated behind a separate approval action before it is built.
- **PII:** a caller's number and name are the minimum; nothing is placed in a URL, per house
  privacy rules.
- **Failure modes, all degrade honestly:**
  - Sarvam/model unavailable mid-call → the agent's `guarded_think` plan floor still runs
    `kb_search` + read; a total voice outage is Sarvam's to report, and the number can be
    forwarded to a human line.
  - KB empty or no hit → "that isn't in the manuals I have — let me get an engineer."
  - Low confidence / two failed diagnoses → approval-gated ticket + callback.

---

## 11. Build phases (honest status)

| Phase | Deliverable | State |
|---|---|---|
| 0 | This spec + Sarvam verification | **done** |
| 1 | `oncall_kb.py` — FTS5 ingest + cited retrieval + tests | **in progress** |
| 2 | `oncall_engineer.py` — agent, tools, plan floor, evals | planned |
| 3 | `voice_gateway.py` — provider abstraction, stub, webhook contract | planned |
| 4 | `platform_registry` module + `app.py` routes | planned |
| 5 | `static/oncall.html` — the Call Simulator (demonstrability) | planned |
| 6 | Manuals ingested (customer uploads), first live call on a Sarvam number | blocked on files |

Nothing is called "supported" until a real call has produced a grounded answer from a real
manual. Until then this reads: **framework built and tested, not yet run against a live
call** — the exact distinction `CLAUDE.md` demands.
