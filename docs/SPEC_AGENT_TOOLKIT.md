# Agent Toolkit & Workbench — design of record

The agent must *do*, not just talk: capture orders, raise service tickets, escalate, schedule
callbacks, log complaints — whatever a client needs — and a human must see that work land on a
dashboard. This is the design for that toolkit and its dashboard.

## Personas

- **The dispatcher / owner (BOP).** Watches a live board of what the agent did across calls;
  confirms side-effect actions; needs to add a new kind of record (e.g. a warranty claim) without
  a developer. Will not tolerate an order silently created that the customer never agreed to.
- **The agent (Shubh).** During a call, needs to log an order or raise a ticket and have it appear
  on the same board — only after the caller says yes.

## Requirements & constraints

- **Customizable backend.** What the agent can log is **data, not code** — a client declares its
  action set in the manifest; no schema migration to add a type.
- **Reuse Vantage.** Same SQLite DB, same auth/RBAC gauntlet, same static-desk pattern. No new
  runtime dependency.
- **Approval-gated side effects.** An order/ticket/escalation writes only with an approval — a
  dispatcher's click on the screen, or the caller's spoken "yes" on a call. Enforced by code.
- **Tenant-isolated.** Every record and every count is scoped by `tenant_id`.
- **Demonstrable.** A human reaches the dashboard in a browser and watches the agent's work land.

## The decision: how the agent writes to the dashboard — "via API or direct?"

**Both, by role — but one backend.** `agent_toolkit.py` is the single write path; the store is the
shared SQLite DB.

- **Agent → backend: direct in-process calls** (`agent_toolkit.log_action`). The voice/text agent
  runs on the same box and DB file, so a function call is transactional and adds no latency to the
  call path. A network hop here would be dead air on a live call.
- **Dashboard → backend: the platform HTTP API** (`/api/v1/oncall/action`, `/toolkit`,
  `/dashboard`). The browser reads/writes over HTTP, and that same API is the seam if the
  dashboard (or a CRM) is ever hosted apart from the agent.

Rejected: making the agent call its own dashboard over HTTP (adds latency and a failure mode on
the hot path for no benefit when co-located); a separate agent DB (splits the source of truth the
dashboard needs to read).

## Design

### Action registry (customizable)
`ActionType(key, label, description, fields[], side_effect, target)`, where `target` ∈
`{order, ticket, escalation, record}`. `Field(name, type, required, choices)` with
`type ∈ {text, number, choice}`. `ToolkitRegistry.from_config(client_config)` starts from the
built-in defaults (order, ticket, escalation, callback, complaint) and lets a client **add,
override, or `disabled: true`** any action via `oncall.actions` in its manifest.

### Storage & routing
- Known targets (`order`, `ticket`, `escalation`) route to the already-tested
  `oncall_engineer.record_order` / `record_agent_action` — approval + idempotency unchanged.
- Any other target persists to a generic **`oncall_records`** table (`type`, `payload_json`,
  `status`, `approval_id`, `idempotency_key`, tenant/call) — a new action needs no migration.

### Safety
- Side-effect actions require an `approval_id`; absent it → `ApprovalRequired` (a 403 over HTTP),
  never a silent write.
- `bool` is rejected where a number is expected (subclass-of-int trap — bitten twice in this repo).
- Idempotency key dedupes a retried write (a dropped call that reconnects must not double-log).

### Surfaces
- **API** (Vantage `app.py`): `POST /oncall/action`, `GET /oncall/toolkit`, and the enriched
  `GET /oncall/dashboard` (the `workbench` snapshot: orders + tickets + escalations + records +
  toolkit + tenant-scoped counts).
- **Screen** (`ui/agent_workbench.*`): live board (auto-refresh) + a form rendered from the
  client's toolkit; confirming is the approval. Served from the bundle `ui/` via the platform.
- **Voice** (`voice_pipecat.log_call_action`): the same `log_action` seam; the caller's confirmed
  "yes" is the approval, so the agent asks before it writes.

## Acceptance (met)

- A dispatcher logs an order/ticket on the Workbench and it appears live — **demonstrated in
  browser** (a ticket submitted through the UI showed instantly with the count incrementing).
- A side-effect action without confirmation is refused (**403 over HTTP**, `ApprovalRequired` in
  process).
- A client redefines the action set via config alone (**tested**: added `warranty_claim`, disabled
  `log_complaint`).
- Records and counts are tenant-isolated (**tested**); `bool` rejected for numbers (**tested**);
  retries dedupe (**tested**). 16/16 voice-core tests pass.

## Open / next

- Conversational trigger on the **live voice path**: the model proposes an action → the caller
  confirms → `log_call_action`. The seam and the toolkit are in place and unit-tested; wiring the
  model tool-call waits on the live-audio call (still pending a Vobiz DID).
- A real approvals *record* (currently an authenticated writer's confirm supplies the approval_id,
  matching the existing `/order` route); promote to a referenced approval when the platform's
  approvals subsystem is used here.
