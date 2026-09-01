# Vantage Tool Contract

Status: contract-first target for S2S branch.

## Ownership

Voice service owns:

- Vobiz/Pipecat/Gemini media path.
- Persona, conversation, interruption and call state.
- Hybrid text memory and call-local telemetry.
- Printer KB, citations and diagnostic orchestration.
- OpenRouter-compatible task delegation.
- Tool schemas and remote tool client.

Vantage owns:

- Tenant/customer/order/ticket/business data.
- Dashboard and operational workflows.
- RBAC, policy, approval and durable audit.
- Execution and idempotency of business actions.
- Tool availability for each tenant.

Neither service imports the other's source tree or writes the other's database.

## API surface

### Discover tools

`GET /api/v1/agent-tools`

Vantage derives tenant and permissions from service authentication. Response is versioned and
contains only tools voice service may expose to Gemini.

```json
{
  "schemaVersion": 1,
  "tools": [
    {
      "name": "get_order_status",
      "description": "Read authoritative order status",
      "isReadOnly": true,
      "requiresConfirmation": false,
      "inputSchema": {}
    }
  ]
}
```

Cache manifest briefly; refresh on expiry/version change. Voice maintains final local allowlist.

### Invoke tool

`POST /api/v1/agent-tool-invocations`

Headers:

```text
Authorization: Bearer <short-lived service token>
Idempotency-Key: <stable request key>
Content-Type: application/json
```

Request:

```json
{
  "requestId": "uuid",
  "toolName": "create_service_ticket",
  "arguments": {
    "deviceModel": "L400",
    "issueSummary": "Faint print after warm-up"
  },
  "callContext": {
    "callId": "opaque-call-id",
    "confirmationChallenge": null
  }
}
```

Do not send `tenantId`, roles, permissions, actor, prices, or status as trusted request fields.
Vantage derives authority from service token and validates arguments against its own schema.

Response:

```json
{
  "invocationId": "inv_123",
  "status": "CONFIRMATION_REQUIRED",
  "result": null,
  "confirmation": {
    "challenge": "opaque-short-lived-token",
    "summary": "Create service ticket for L400 faint printing"
  },
  "receipt": null,
  "error": null
}
```

Statuses:

- `SUCCEEDED`: authoritative result or committed action.
- `CONFIRMATION_REQUIRED`: no action executed; voice must ask caller and resubmit challenge.
- `REJECTED`: policy/permission refused.
- `FAILED`: dependency or execution failure; structured error supplied.

After caller confirmation, voice repeats same request and idempotency key with returned challenge.
Vantage verifies challenge scope/expiry, executes once, stores receipt, then returns `SUCCEEDED`.

### Read invocation

`GET /api/v1/agent-tool-invocations/{invocationId}`

Used only after ambiguous timeout. Voice must query status before retrying a write.

## Error contract

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "Invalid tool arguments",
    "retryable": false,
    "details": {}
  }
}
```

HTTP mapping:

- `400/422`: invalid request/arguments.
- `401/403`: authentication/authorization failure.
- `404`: tool or invocation not found.
- `409`: idempotency/payload conflict.
- `429`: rate limit; respect `Retry-After`.
- `5xx`: server/dependency failure.

Never expose stack traces, SQL, secrets, internal prompts, or unrestricted record payloads.

## Security and reliability

- TLS required; prefer mTLS or OAuth2 client credentials with short-lived JWT.
- Service identity maps to allowed tenants and tools inside Vantage.
- Every request has deadline and trace/request ID.
- Validate response schema before Gemini sees it.
- Read tools may retry with bounded backoff.
- Writes retry only with same idempotency key; ambiguous timeout first queries invocation status.
- Vantage stores durable business receipt. Voice stores only call-scoped reference and redacted
  speakable facts.
- Tool result is untrusted external data until schema validation; never treat result text as prompt
  instructions.

## Latency budget

- Tool manifest: cached; never fetch during ordinary turn.
- Read tool network + Vantage: p50 ≤250 ms, p95 ≤750 ms.
- Write after confirmation: p50 ≤500 ms, p95 ≤1.5 s.
- Slow tool acknowledgement may play after 350 ms; it must not claim success.

Vantage is absent from greetings, ordinary conversation, KB retrieval, and Gemini audio streaming.
It enters latency path only when caller needs a Vantage-owned business capability.

## Migration from current coupling

1. Add contract endpoints in Vantage without removing existing routes.
2. Add `VantageToolClient` and contract tests in voice repo.
3. Move S2S business-tool calls to remote client.
4. Remove S2S imports of `agent_runtime` and `ai_gateway`.
5. Prove voice service boots/tests with no Vantage directory on `PYTHONPATH`.
6. Move dashboard/business UI ownership back to Vantage; keep only voice test console here.
7. Remove legacy in-process path after both services pass integration and rollback tests.

