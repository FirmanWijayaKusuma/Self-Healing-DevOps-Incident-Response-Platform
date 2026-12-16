# Architecture

This document describes the architecture as implemented (Task 001–010). Planned slices are marked as
such.

## Current flow

```text
Alert source (demo)             checkout-demo /metrics -> Prometheus (rules) -> Alertmanager (Compose profile "demo")
  -> Alertmanager webhook       POST /api/v1/alerts/alertmanager (INGEST token from a file)
                                one incident per alert episode (fingerprint + startsAt), via the same path as below

Incident API                    POST /api/v1/incidents
  -> PostgreSQL outbox          incidents + outbox_events, one transaction
  -> Redis Stream               OutboxPublisher -> XADD incident.created
  -> Python worker              consumer group incident-investigators (apps/ai-agent-worker)
                                PROCESSOR_MODE=placeholder (default): deterministic rules, no external call
                                PROCESSOR_MODE=ai (legacy alias: gemini):
                                  -> metric snapshot from Prometheus (Alertmanager incidents of services with a
                                     query template; optional, 3 s at most; see "Metric evidence")
                                  -> sanitized incident context (allowlist + redaction) + sanitized snapshot
                                  -> LiteLLM gateway (Compose profile "ai")
                                  -> AI_PROVIDER=deepseek: DeepSeek API (deepseek/<DEEPSEEK_MODEL>)
                                     AI_PROVIDER=gemini:   Gemini API (gemini/<GEMINI_MODEL>)
                                  -> structured result, JSON + schema validated
  -> PostgreSQL investigation   INSERT investigations (UNIQUE event_id), then XACK
  -> GET investigation          GET /api/v1/incidents/{id}/investigation (core-api, read-only)

invalid / unsupported events -> incident.created.dead-letter stream

Approve                         POST /api/v1/remediations/{id}/approve (human decision)
  -> PostgreSQL outbox          status APPROVED + audit row + outbox_events remediation.approved, one transaction
  -> Redis Stream               OutboxPublisher -> XADD remediation.approved
  -> Python worker              consumer group remediation-executors (same process, second thread)
                                claim (RUNNING + EXECUTION_STARTED) -> executor -> SUCCEEDED/FAILED + audit
                                simulated (default), or with REMEDIATION_EXECUTOR=hybrid a real restart:
                                  worker -> POST checkout-demo /admin/restart -> process exits (75)
                                  -> Docker restart policy starts it again -> new bootId healthy
  -> recovery verification      remediation_verifications PENDING, same transaction as SUCCEEDED
                                worker's third thread, every 15 s: alert_receipts RESOLVED -> RECOVERED,
                                deadline passed -> NOT_RECOVERED (+ audit)
  -> GET execution              GET /api/v1/remediations/{id}/execution (core-api, read-only)

refused / invalid events     -> remediation.approved.dead-letter stream

Every /api/v1 request      -> Authorization: Bearer <API token> (SHA-256 lookup in api_tokens, role check)

Browser                    -> dashboard (nginx, Compose profile "ui", 127.0.0.1:3000)
                              static React app; /api/ proxied to core-api:8080 (same origin, no CORS)
                              reads incidents, investigations, proposals, executions, audit log, AI usage;
                              approve / reject for APPROVER and ADMIN
```

| Component | Role |
|-----------|------|
| Spring Boot Core API | Accepts and serves incidents; writes domain events to the outbox; runs the outbox publisher; **reads** investigations; authenticates API tokens (Spring Security) and hosts the token CLI |
| PostgreSQL | System of record for incidents, the transactional outbox (`outbox_events`), and investigations (`investigations`). Schema managed by Flyway in core-api |
| Redis Streams | Event transport. One stream per event type: `incident.created`, `remediation.approved` |
| Python AI agent worker | Consumes `incident.created`, validates it, runs the investigation (deterministic placeholder by default, or Gemini via LiteLLM), and is the **only writer** of `investigations`. A second consumer runs approved remediation proposals (simulated by default; opt-in real restart of allowlisted services) and is the only writer of `remediation_executions`. A third thread, the recovery verifier, is with it the only writer of `remediation_verifications`. No access to the Docker socket |
| Dashboard (optional) | React + Vite + TypeScript single-page app in `apps/dashboard`, served by nginx (non-root) in Compose profile `ui`. A client of the core-api only: it holds no data and no secret of its own, and calls the API with the user's API token |
| checkout-demo (optional) | Fake checkout service (FastAPI, `apps/checkout-demo`, profile `demo`): Prometheus metrics, an internal traffic generator and in-memory chaos switches (error rate, latency, unhealthy), and a token-protected endpoint that ends its own process. The demo's alert source and restart target; no real business logic |
| Prometheus + Alertmanager (optional) | Profile `demo`, pinned images. Prometheus scrapes checkout-demo every 5 s and evaluates `infra/prometheus/rules/` every 15 s; Alertmanager groups the alerts and posts them to core-api with an INGEST token read from a file |
| LiteLLM gateway (optional) | OpenAI-compatible proxy in front of the DeepSeek and Gemini APIs (`ghcr.io/berriai/litellm`, profile `ai`). Holds `DEEPSEEK_API_KEY` and `GEMINI_API_KEY`; the worker authenticates with `LITELLM_MASTER_KEY` |

Local infrastructure (PostgreSQL 17, Redis 8 with append-only persistence) is defined in
`infra/docker-compose.yml`. core-api (`apps/core-api/Dockerfile`) and the worker are opt-in through the
Compose profile `worker`; the default `up` starts only PostgreSQL and Redis. Startup order with the
profile: PostgreSQL healthy + Redis started → core-api (Flyway V1..V11, healthcheck
`GET /actuator/health/readiness`) healthy → worker (also waits for Redis healthy). The LiteLLM gateway is
opt-in through the profile `ai`; when that profile is active the worker also waits for the gateway to be
healthy (`depends_on … required: false`, so the `worker` profile alone does not need it). The
profile `ui` starts core-api and the dashboard (core-api belongs to both `worker` and `ui`); the dashboard
waits for core-api healthy, has its own healthcheck (`/healthz`) and publishes `127.0.0.1:${DASHBOARD_PORT:-3000}`
only. The profile `demo` starts core-api (so core-api is in `worker`, `ui` and `demo`), checkout-demo,
Prometheus and Alertmanager. Alertmanager waits for core-api healthy; Prometheus only waits for its targets to be
*started*, because an unhealthy or stopped checkout-demo is exactly what it must report. All demo ports are on
127.0.0.1 (8090, 9090, 9093).

Every published port of every profile is bound to 127.0.0.1, core-api (8080), PostgreSQL (5432) and Redis (6379)
included; a CI check fails otherwise. Containers reach each other by service name on the Compose network. Redis has no
password and PostgreSQL has a default one, so neither may be exposed as configured here.

### Health semantics

- `/actuator/health`: **diagnostic**, public. It is DOWN/503 when any component (`db`, `redis`,
  `diskSpace`, …) is down. Without a token (or with a non-ADMIN one) it shows only the overall status; the
  components and their details are shown to ADMIN tokens only (`show-components` / `show-details:
  when-authorized`, `roles: ADMIN`).
- `/actuator/health/liveness` (public): process alive (`livenessState`). No external dependency, so a broken
  dependency never causes a restart.
- `/actuator/health/readiness` (public, the Compose healthcheck): can the API serve requests (`readinessState` + `db`). **Redis is
  deliberately excluded**: no request touches Redis, and the outbox buffers events and retries while
  Redis is down. Hikari `connection-timeout` is 3 s, so with PostgreSQL down this answers 503 quickly
  instead of hanging for the 30 s default.
- Worker (`python -m agent_worker.health`): Redis (ping + both consumer groups, `incident-investigators`
  and `remediation-executors`) **and** PostgreSQL (tables `investigations` (V3), `remediation_proposals`
  and `audit_logs` (V5), `remediation_executions` (V6), `alert_receipts` (V9),
  `remediation_verifications` (V10), and the column `investigations.evidence` (V11)) are both mandatory.

## Domain

An incident represents an operational alert received from a monitoring source. The API persists
incidents, exposes them for retrieval, and announces each new incident as an `incident.created` event.
The worker investigates each new incident; the result is one investigation per incident.

## Endpoints

Every `/api/v1` endpoint needs an API token with the right role (see "Authentication and
authorization"): 401 without a valid token, 403 with the wrong role.

- `GET /actuator/health`, `/actuator/health/liveness`, `/actuator/health/readiness` (public; see Health
  semantics)
- `GET /api/v1/me` (every role, INGEST too): `{"username", "role"}` of the token's user. The dashboard
  uses it to check a token at login and to decide whether to show approve / reject.
- `POST /api/v1/incidents`
- `POST /api/v1/alerts/alertmanager` (INGEST, ADMIN; see "Alert ingestion" below)
- `GET /api/v1/incidents` (list, newest first; see "Incident list" below)
- `GET /api/v1/incidents/{id}`: also `alert` (null, or the Alertmanager episode: `status`, `alertname`,
  `fingerprint`, `startsAt`, `lastSeenAt`, `resolvedAt`). The field is new; the existing fields are unchanged.
- `GET /api/v1/incidents/{id}/investigation`
  - `200` with the investigation, including `evidence` (null, or the metric snapshot the AI received; new in Task 010,
    other fields unchanged);
  - `404` problem detail titled `Investigation not found` while the worker has not stored a result yet;
  - `404` problem detail titled `Incident not found` for an unknown incident;
  - `400` for a malformed UUID.
- `GET /api/v1/ai-usage/summary` (see "AI usage accounting")
- Remediation proposals (see "Remediation proposals and human approval"):
  - `GET /api/v1/incidents/{id}/remediations`, `GET /api/v1/incidents/{id}/audit-log` (404 for an unknown
    incident);
  - `POST /api/v1/remediations/{id}/approve` and `/reject` (APPROVER or ADMIN), optional body
    `{"reason"}`; the actor is the token's user: 200 with the proposal; 400 missing reason (reject, or
    approve of a HIGH-risk action) or an `actor` field in the body; 404 unknown proposal; 409 not PROPOSED
    any more, expired, or (approve) no longer valid for the catalog.
  - `GET /api/v1/remediations/{id}/execution` (read-only): 200 with the execution, including
    `verification` (null, or `{status, checkedAt, details}`; new in Task 009, other fields unchanged); 404 `Remediation
    execution not found` while the worker has not stored one; 404 `Remediation proposal not found`.

### Incident list

`GET /api/v1/incidents?limit=&cursor=&severity=&serviceName=&investigationStatus=` returns
`{"items": [...], "nextCursor": "..." | null}`.

- **Keyset pagination** on `created_at DESC, id DESC`: the next page is `(created_at, id) < (cursor)`.
  Unlike offset paging, inserts between two requests do not shift a page, so a client that follows
  `nextCursor` sees no duplicates and no gaps; new incidents appear on the next first-page load. `id`
  breaks ties between equal timestamps. The query fetches `limit + 1` rows to know whether a next page
  exists, so the last full page has `nextCursor: null`.
- **Cursor**: base64url (no padding) of `<created_at ISO-8601>|<id>`. Opaque to clients, but not
  secret or signed: it only says where to continue, and a forged cursor can reach nothing the caller
  could not list anyway. A malformed one is a 400.
- **One query**, no N+1: `incidents` LEFT JOIN `investigations` (unique per incident) for the headline
  (`status`, `priority`, `category`, `processorVersion`), and a correlated count of proposals with
  `status = 'PROPOSED' AND expires_at > now()` (uses the proposals' `incident_id` index). Expired
  proposals that were never decided are therefore not "pending", even though their stored status is
  still PROPOSED (expiry is applied lazily on a decision attempt).
- **Filters**: `severity`, `serviceName` (exact match, 1..200 characters), `investigationStatus`
  (`COMPLETED`, `FAILED`, or `PENDING` = no investigation row yet). Enum values are case-insensitive.
- **Validation**: `limit` 1..100 (default 20), unknown enum values, a bad cursor → 400 problem detail
  titled `Invalid query`, without echoing the input.
- **Indexes (Flyway V8)**: `(created_at DESC, id DESC)` for the unfiltered list and
  `(service_name, created_at DESC, id DESC)` for the service filter. Severity and investigation filters
  scan the first index; at this scale a separate index per filter is not worth the write cost.

## Data

An incident contains an ID, source, service name, severity, title, raw payload, status, and creation
timestamp.

An outbox event (`outbox_events`) contains the event ID, aggregate type and ID, event type, the
serialized event envelope (`payload`, `jsonb`), occurrence time, and publishing state:
`published_at`, `stream_message_id`, `attempts`, `last_error`.

### API users and tokens (`api_users`, `api_tokens`, Flyway V7)

Written only by the token CLI in core-api, read by the request filter. The worker does not use them.

| Column | Notes |
|--------|-------|
| `api_users.username` | Unique, `^[a-z0-9._-]{3,64}$` (the CLI lowercases its input) |
| `api_users.role` | `VIEWER`, `INGEST`, `APPROVER`, `ADMIN` (CHECK) |
| `api_users.active` | `false` makes every token of the user invalid |
| `api_tokens.token_hash` | Lowercase hex SHA-256 of the full token, unique. The token itself is never stored |
| `api_tokens.token_prefix` | First 8 characters (`ipt_` + 4), to name the token in list / revoke |
| `api_tokens.name`, `created_at`, `expires_at`, `revoked_at`, `last_used_at` | `expires_at` NULL = never; `revoked_at` NULL = active; `last_used_at` written at most once per minute |

### Alert receipts (`alert_receipts`, Flyway V9)

One row per Alertmanager alert **episode**, written only by core-api's webhook.

| Column | Notes |
|--------|-------|
| `fingerprint`, `starts_at` | The episode. `UNIQUE (fingerprint, starts_at)`: the same alert firing again later has a new `starts_at`, so it is a new episode |
| `incident_id` | The incident created for the episode. FK to `incidents`, `UNIQUE` (one incident per episode; also the lookup index for `GET /incidents/{id}`) |
| `alertname`, `service_name` | From the alert labels, for reading without parsing the incident's payload |
| `status` | `FIRING` or `RESOLVED` (CHECK); `resolved_at` is set exactly when RESOLVED (CHECK) |
| `first_seen_at`, `last_seen_at`, `resolved_at` | `last_seen_at` moves on every repeated notification; `resolved_at` = the alert's `endsAt` |

### Investigations (`investigations`, Flyway V3, V11)

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | Generated by the worker |
| `incident_id` | UUID NOT NULL | FK → `incidents(id)`; **UNIQUE**: one investigation per incident |
| `event_id` | UUID NOT NULL | `incident.created` eventId that produced it; **UNIQUE**: durable idempotency guard |
| `status` | VARCHAR(20) | `COMPLETED` or `FAILED` (CHECK). `FAILED` = the worker gave up after `MAX_DELIVERY_ATTEMPTS` processing attempts (`priority`/`category` NULL, reason in `summary`) |
| `summary` | TEXT NOT NULL | Human-readable result |
| `root_cause` | TEXT NULL | From Gemini (`rootCause`); NULL = not determined (always NULL for the placeholder) |
| `confidence` | NUMERIC(4,3) NULL | 0–1 (CHECK), from Gemini rounded to 3 decimals; NULL = not assessed (always NULL for the placeholder) |
| `recommended_actions` | JSONB NOT NULL | JSON array of strings (CHECK `jsonb_typeof = 'array'`) |
| `priority` | VARCHAR(10) NULL | e.g. `P1`–`P4` |
| `category` | VARCHAR(50) NULL | e.g. `availability`, `error-rate`, `latency`, `capacity`, `unclassified` |
| `processor_version` | VARCHAR(100) NOT NULL | `deterministic-placeholder-v1` or `litellm:gemini/<model>` (the model that produced it); also set on `FAILED` rows |
| `evidence` | JSONB NULL | V11. The metric snapshot exactly as the AI received it (CHECK `jsonb_typeof = 'object'`); NULL = none was sent: placeholder, fallback, `FAILED`, other sources, services without a template, or Prometheus unavailable |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | Default `now()`; `updated_at >= created_at` (CHECK) |

The unique constraints are also the lookup indexes (`incident_id` for the API and the FK, `event_id`
for de-duplication). **Ownership:** the worker is the only writer. core-api maps the table with a
Hibernate `@Immutable` entity and a repository that has no write methods. Flyway (core-api) owns the
schema; in Compose the worker waits for core-api to be healthy, so the migrations have run first.

### AI usage (`ai_usage`, Flyway V4)

One row per request the worker sends to the LiteLLM gateway (append-only telemetry; no prompt, answer,
payload or key).

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | Generated by the worker |
| `event_id` | UUID NOT NULL | `incident.created` eventId being investigated (several rows per event when retried) |
| `incident_id` | UUID NOT NULL | FK → `incidents(id)`; indexed |
| `provider`, `model` | VARCHAR(50), VARCHAR(100) NOT NULL | e.g. `deepseek`, `deepseek-flash` |
| `outcome` | VARCHAR(20) NOT NULL | `SUCCESS`, `INVALID_OUTPUT`, `HTTP_ERROR`, `TIMEOUT` (CHECK) |
| `http_status` | INT NULL | Gateway status; NULL without an HTTP answer (timeout, connection error); 100–599 (CHECK) |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | INT NULL | From the gateway's `usage`; NULL when not reported; ≥ 0 (CHECK) |
| `cached_prompt_tokens` | INT NULL | DeepSeek `prompt_cache_hit_tokens` (or `prompt_tokens_details.cached_tokens`) |
| `latency_ms` | INT NOT NULL | Request start → answer received and validated; ≥ 0 (CHECK) |
| `estimated_cost_usd` | NUMERIC(12,6) NULL | From the `AI_PRICE_*` settings; NULL when prices or token counts are missing |
| `created_at` | TIMESTAMPTZ NOT NULL | Default `now()`; indexed (summary windows) |

**Ownership:** the worker is the only writer (best effort, see "AI usage accounting"); core-api reads it
with plain SQL for `GET /api/v1/ai-usage/summary` and has no entity or write path for it. V1–V3 and
`investigations` are unchanged.

### Remediation proposals and audit log (`remediation_proposals`, `audit_logs`, Flyway V5)

`remediation_proposals`: one row per action the AI proposed for an investigation.

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | Generated by the worker |
| `incident_id` | UUID NOT NULL | FK → `incidents(id)`; indexed |
| `investigation_id` | UUID NOT NULL | FK → `investigations(id)` |
| `action_type` | VARCHAR(50) NOT NULL | Catalog action (CHECK lists the 5 actions) |
| `parameters` | JSONB NOT NULL | Canonical parameters; a JSON object (CHECK) |
| `risk_level` | VARCHAR(10) NOT NULL | `LOW`, `MEDIUM`, `HIGH` (CHECK); from the catalog, never from the model |
| `rationale` | TEXT NOT NULL | Redacted model text, 1–2000 chars (CHECK) |
| `status` | VARCHAR(20) NOT NULL | `PROPOSED`, `APPROVED`, `REJECTED`, `EXPIRED` (CHECK) |
| `decided_by`, `decision_reason`, `decided_at` | NULL | Set by a human decision. CHECK: set exactly for `APPROVED`/`REJECTED`; `REJECTED` needs a reason |
| `expires_at` | TIMESTAMPTZ NOT NULL | `created_at + REMEDIATION_PROPOSAL_TTL_HOURS` (worker); CHECK `> created_at` |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | Default `now()` |

`UNIQUE (investigation_id, action_type)`: a retried investigation can never add an action twice.

`audit_logs`: append-only history. `id` is `BIGINT GENERATED ALWAYS AS IDENTITY` (stable order, also for
rows written in one transaction), `incident_id` (FK, nullable), `entity_type` (`REMEDIATION_PROPOSAL`),
`entity_id`, `action` (`PROPOSED`, `APPROVED`, `REJECTED`, `EXPIRED`), `actor`, `details` (JSONB object),
`created_at`. The code only inserts; a trigger (`audit_logs_append_only`) refuses UPDATE and DELETE for
everyone, so history cannot be rewritten through the application's database user either.

**Ownership:** the worker inserts proposals and their `PROPOSED` audit rows; core-api only changes a
proposal's status and appends the matching audit row. V1–V4 are unchanged.

Since V6 the audit log also holds the execution actions (same entity, the proposal):
`EXECUTION_STARTED`, `EXECUTION_SUCCEEDED`, `EXECUTION_FAILED`, `EXECUTION_REFUSED` (actor
`remediation-executor`) and `EXECUTION_ENQUEUED` (actor `enqueue-approved`). Since V10 also
`REMEDIATION_VERIFIED` and `REMEDIATION_NOT_RECOVERED` (actor `remediation-verifier`).

### Remediation executions (`remediation_executions`, Flyway V6)

One row per executed proposal, written only by the worker's executor; core-api only reads it.

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | Generated by the worker |
| `proposal_id` | UUID NOT NULL | FK → `remediation_proposals(id)`; **UNIQUE**: a proposal is executed at most once |
| `event_id` | UUID NOT NULL | eventId of the `remediation.approved` event that claimed it; **UNIQUE** |
| `status` | VARCHAR(10) NOT NULL | `RUNNING`, `SUCCEEDED`, `FAILED` (CHECK) |
| `executor` | VARCHAR(50) NOT NULL | Executor version: `simulated-v1` or `http-restart-v1`. The restart cooldown is read from these rows |
| `result` | JSONB NULL | Executor output, an object; only for `SUCCEEDED`, which requires it (CHECK) |
| `error` | TEXT NULL | Set exactly for `FAILED`, 1–2000 chars (CHECK) |
| `started_at`, `finished_at` | TIMESTAMPTZ | `finished_at` NULL exactly while `RUNNING` (CHECK), never before `started_at` |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | Default `now()` |

V1–V5 are unchanged.

### Remediation verifications (`remediation_verifications`, Flyway V10)

"The action ran" and "the service recovered" are different facts. One row per successful `RESTART_SERVICE`
execution, written only by the worker; core-api only reads it.

| Column | Type | Notes |
|--------|------|-------|
| `id` | UUID PK | Generated by the worker |
| `execution_id` | UUID NOT NULL | FK → `remediation_executions(id)`; **UNIQUE** |
| `incident_id` | UUID NOT NULL | FK → `incidents(id)`; indexed |
| `status` | VARCHAR(20) NOT NULL | `PENDING`, `RECOVERED`, `NOT_RECOVERED`, `NOT_APPLICABLE` (CHECK) |
| `deadline_at` | TIMESTAMPTZ NOT NULL | Execution end + `REMEDIATION_VERIFY_TIMEOUT_S`; no meaning for `NOT_APPLICABLE` |
| `checked_at` | TIMESTAMPTZ NULL | Set exactly for `RECOVERED` / `NOT_RECOVERED` (CHECK) |
| `details` | JSONB NOT NULL | Object; `resolvedAt`, `secondsAfterExecution`, or the reason and deadline |
| `created_at`, `updated_at` | TIMESTAMPTZ NOT NULL | Default `now()` |

A partial index on `deadline_at WHERE status = 'PENDING'` serves the verifier. V1–V9 are unchanged.

## Event publishing (transactional outbox)

### Write path: one transaction

Creating an incident writes the `incidents` row and its `outbox_events` row in **one PostgreSQL
transaction**. Either both are committed or neither is, so an incident can never exist without its
event, and vice versa. The outbox writer requires an existing transaction and fails fast without
one.

The API does not talk to Redis on the request path. Incidents are accepted even when Redis is
unavailable.

### Publish path: outbox to Redis Stream

A scheduled publisher in the Core API (default: every 1 s, up to 100 rows per run):

1. Locks the oldest unpublished outbox rows (`published_at IS NULL`, ordered by occurrence) with
   `FOR UPDATE SKIP LOCKED`, so several API instances can run the publisher concurrently.
2. Appends each event to the Redis Stream named after its event type: `XADD incident.created`,
   `XADD remediation.approved`.
3. Marks the row published (`published_at`, `stream_message_id`) **only after Redis acknowledged the
   write** by returning the stream entry ID.

### Failure and retry

If a publish fails (for example, Redis is down or times out after 2 s):

- the row **stays unpublished**;
- `attempts` is incremented and `last_error` recorded, and this is committed;
- the current run stops, so a later event is never published ahead of an earlier failed one;
- the next run retries from the same row.

No event is lost while Redis is unavailable; the outbox buffers them until Redis is back.

Known limits of the current retry policy: fixed polling interval (no backoff), no maximum attempts
or dead-letter state, so a row that can never be published blocks the rows behind it.

### Delivery guarantee

Delivery is **at-least-once**. If the process stops after Redis accepted an event but before the
database commit, the event is published again on the next run. **Consumers must be idempotent and
de-duplicate using `eventId`.**

## Event contract

Each Redis Stream entry has these fields:

| Stream field | Content |
|--------------|---------|
| `eventId` | Event UUID (same value as in the envelope) |
| `eventType` | Event type, e.g. `incident.created` |
| `event` | The event envelope as JSON |

Event envelope:

| Field | Type | Description |
|-------|------|-------------|
| `eventId` | UUID string | Unique event ID; the de-duplication key. Equals `outbox_events.id` |
| `eventType` | string | Event type; also the Redis stream key: `incident.created` or `remediation.approved` |
| `occurredAt` | ISO-8601 UTC timestamp | When the event occurred (the incident's creation time, microsecond precision) |
| `aggregateType` | string | Type of the entity the event is about: `incident` or `remediation_proposal` |
| `aggregateId` | UUID string | ID of that entity (the incident or proposal ID) |
| `payload` | JSON object | Event-specific data |

`incident.created` payload: `incidentId`, `source`, `serviceName`, `severity`, `title`, `status`,
`createdAt`, `rawPayload`.

`remediation.approved` payload (written in the approval's transaction; `occurredAt` = `approvedAt` =
the proposal's `decided_at`): `proposalId` (= `aggregateId`), `incidentId`, `actionType`, `parameters`,
`riskLevel`, `approvedBy`, `approvedAt`. The eventId is the envelope's. Java record:
`RemediationEvents.RemediationApprovedPayload`; the worker test compares its field names with the Python
model. Reject and expiry publish nothing.

Example:

```json
{
  "eventId": "66899551-7456-4f1d-b57a-c7a20ee64153",
  "eventType": "incident.created",
  "occurredAt": "2026-12-07T09:07:11.419269Z",
  "aggregateType": "incident",
  "aggregateId": "ba507fb6-d9d7-4322-bcab-ecf46f898333",
  "payload": {
    "incidentId": "ba507fb6-d9d7-4322-bcab-ecf46f898333",
    "source": "prometheus",
    "serviceName": "checkout",
    "severity": "HIGH",
    "title": "5xx spike",
    "status": "OPEN",
    "createdAt": "2026-12-07T09:07:11.419269Z",
    "rawPayload": {"alertname": "HighErrorRate"}
  }
}
```

The envelope is stored as `jsonb`, so key order is not preserved; consumers must not rely on it.

## Event consumption (Python worker)

`apps/ai-agent-worker` reads `incident.created` through the consumer group **`incident-investigators`**.
Each worker uses a unique consumer name (`CONSUMER_NAME`, default `<hostname>-<pid>`). The group is
created at stream ID `0`, so events published before the first worker started are processed too.

Each poll first reclaims pending entries that have been idle for `CLAIM_MIN_IDLE_MS` (default 30 s)
with `XAUTOCLAIM`. These are earlier failures or entries from a crashed consumer. Then it reads new
entries with `XREADGROUP`.

For each entry:

| Situation | Kind | Action | Acknowledged? |
|-----------|------|--------|---------------|
| Missing/invalid envelope, stream fields disagree with the envelope, invalid `incident.created` payload | terminal | Dead-lettered (`failureType=invalid-event`) | Yes, at once (same MULTI as the dead-letter XADD) |
| Unsupported `eventType` | terminal | Dead-lettered (`unsupported-event-type`); the worker keeps running | Yes, at once |
| Incident does not exist in PostgreSQL (FK violation) | terminal | Dead-lettered (`unstorable`) | Yes, at once |
| `eventId` already has an investigation in PostgreSQL | duplicate | Not processed again | Yes |
| `eventId` locked by another consumer | – | Skipped for now | No: stays pending, reclaimed later |
| AI processor unavailable: timeout, connection error, rate limit (429), other gateway error (`ProcessorUnavailableError`), or AI cooldown active (`AiCooldownActiveError`) | transient | Attempt refunded, nothing stored (`DEFERRED`); polling continues. Starts/extends the AI cooldown (see "AI cooldown"). With `AI_FALLBACK=placeholder` the deterministic processor answers instead and the entry completes normally | No: stays pending; no AI request until the cooldown ends |
| Processing raises, attempts < `MAX_DELIVERY_ATTEMPTS` (includes invalid AI output: not JSON, schema violation, truncated) | retryable | Logged with `attempt n/max`; nothing stored | No: stays pending, retried after `CLAIM_MIN_IDLE_MS` |
| Processing raises on the last attempt (or earlier attempts crashed the worker) | poison | `FAILED` investigation recorded (never replacing one), then dead-lettered (`max-attempts-exceeded`) | Yes |
| Redis or PostgreSQL unavailable | transient | Lock released, attempt refunded; worker backs off (see Resilience). **Never** counts toward the limit | No: stays pending, reclaimed after recovery |
| Processing succeeds | – | `INSERT` into `investigations` committed | Yes, **after** the commit |

### Retry limit and poison events

`MAX_DELIVERY_ATTEMPTS` (default 5) bounds **processing attempts**, not deliveries:

- A counter `agent-worker:attempts:{stream}:{entryId}` (Redis hash, TTL 7 days, deleted on ack) is
  incremented **before** each processing attempt, so a worker that crashes or is killed while
  processing still uses up an attempt (poison-pill protection).
- An attempt that ends in a Redis/PostgreSQL outage is **refunded**. Outages never push an event to
  the dead-letter stream, however long they last. (Edge case: if Redis is down at the moment of the
  refund, that single attempt stays counted.)
- Redis' own delivery counter (`XPENDING` `times_delivered`) also counts outage redeliveries, so it is
  only reported, as `deliveryCount`.
- When the last attempt fails, the worker saves a `FAILED` investigation (`summary` = reason,
  `priority`/`category` NULL) with `INSERT … ON CONFLICT DO NOTHING`. An existing investigation for the
  event or incident, typically `COMPLETED`, is never replaced. Then the entry is dead-lettered and
  acknowledged. Because the poison entry leaves the pending list, it cannot hold back other entries;
  new entries are read in the same poll anyway (`XREADGROUP >` after `XAUTOCLAIM`).
- If PostgreSQL is down while recording `FAILED`, the entry stays pending; the next delivery goes
  straight to the give-up path without processing again.

Dead-letter entry (`incident.created.dead-letter`, capped at ~10 000 entries):

| Field | Content |
|-------|---------|
| `originalStream`, `originalMessageId` | Where the entry came from |
| `eventId`, `eventType` | From the validated envelope; for invalid entries the raw stream fields (may be empty) |
| `deliveryCount` | Redis `times_delivered` of the entry |
| `processingAttempts` | Attempts counted against the limit (0 for terminal rejections) |
| `failureType` | `invalid-event`, `unsupported-event-type`, `unstorable`, `max-attempts-exceeded` |
| `failureReason` | Error message (max 1000 chars) |
| `failedAt` | ISO-8601 UTC |
| `consumer` | Consumer name of the worker |
| `originalFields` | The original stream entry as JSON, for replay |
| `investigation` | Only for `max-attempts-exceeded`: `failed-recorded`, `existing-kept` or `not-recorded` |

### Idempotency rule

**One investigation per `eventId`, enforced by PostgreSQL.** `investigations.event_id` is UNIQUE, and
the worker inserts with `ON CONFLICT DO NOTHING`. A duplicate event (the outbox publishes
at-least-once) therefore never creates a second row; when no row was inserted, the worker treats the
event as a duplicate and only acknowledges it. Before processing, the worker checks
`SELECT … WHERE event_id = ?` so a known duplicate is acknowledged without reprocessing.

The commit happens **before** `XACK`. A crash between the two leaves the entry pending; on retry the row
already exists, so the entry is just acknowledged. There is no state where an entry is acknowledged
without a stored investigation. The Redis lock `agent-worker:lock:{eventId}` (`SET NX PX`, default
60 s) remains only to avoid concurrent duplicate *work*; correctness does not depend on it. Unlike the
Task 003 Redis marker, the guard has no expiry window.

### Resilience

- **Readiness gate**: before polling, the worker checks that Redis answers and has the consumer group,
  and that PostgreSQL is reachable and the `investigations` table exists. The same checks back
  `python -m agent_worker.health`, which is the Compose healthcheck.
- **Redis or PostgreSQL connection loss**: the worker owns reconnects (the redis-py built-in retry is
  turned off; the PostgreSQL pool times out after `POSTGRES_CONNECT_TIMEOUT_S`, default 5 s). It
  retries with exponential backoff (1 s, 2 s, 4 s … capped at 30 s), logs each attempt with the
  dependency name, and re-runs the readiness gate. After 10 consecutive failures it exits with code
  1, and Docker (`restart: unless-stopped`) restarts it. Entries delivered during an outage stay
  pending and are reclaimed afterwards.
- **Graceful shutdown**: SIGINT/SIGTERM finish the entry in progress, then the worker exits with code
  0. A backoff wait is interrupted. The XREADGROUP block (`BLOCK_MS`, default 2 s) limits how long a
  shutdown can take.

### Processors

`PROCESSOR_MODE` selects the processor at startup (invalid AI settings stop the worker there):

- `placeholder` (default): `PlaceholderInvestigationProcessor`, deterministic and rule-based. Severity
  sets the priority (CRITICAL→P1 … LOW→P4), keywords in the title (checked first) and then the alert
  name set the category, with fixed recommended actions per category. **No external call.**
  `processor_version = 'deterministic-placeholder-v1'`, `root_cause` and `confidence` NULL. It is also
  the test double and the optional fallback of the AI processor. The backfill always uses it.
- `ai` (legacy alias `gemini`): `LiteLlmInvestigationProcessor` for the provider in `AI_PROVIDER` (below).

### AI processing (DeepSeek or Gemini through LiteLLM)

`AI_PROVIDER` selects the provider: `deepseek` (model `deepseek/<DEEPSEEK_MODEL>`, locally
`deepseek/deepseek-flash`) or `gemini` (default; `gemini/<GEMINI_MODEL>`). The worker sends the same
request either way; only `model` differs, and `processor_version` records it
(`litellm:deepseek/deepseek-flash`). Sanitizer, prompt, schema validation, retry limit, dead-letter and
the AI cooldown are provider-independent.

```text
event -> metrics_enricher (optional) -> sanitizer.evidence_context()
      -> sanitizer.incident_context() -> POST {LITELLM_BASE_URL}/v1/chat/completions
      -> LiteLLM (model_list "deepseek/*" with DEEPSEEK_API_KEY, "gemini/*" with GEMINI_API_KEY)
      -> DeepSeek API or Gemini API
      -> JSON answer -> AiInvestigation (strict schema) -> InvestigationResult -> INSERT -> XACK
```

**Data minimization.** The request carries only an allowlisted, redacted context: `source`,
`serviceName`, `severity`, `title`, and from `rawPayload` an `alertname`, an error type and a log
excerpt. Incident and event IDs, the incident's timestamps and all other `rawPayload` keys never
leave the worker. With a metric snapshot the request also carries that snapshot: aggregated numbers, error type names and the time window it covers.

### Metric evidence (Prometheus)

An alert only says that a threshold was crossed. In the Task 008 smoke test that gave the model too little: confidence
15 % and no root cause. Since Task 010 the worker adds how the service behaves and what kind of errors dominate
(`metrics_enricher.py`).

```text
incident.created (source "alertmanager", serviceName with a template)
  -> PrometheusMetricsEnricher      3 x GET /api/v1/query_range (15 min, step 30 s), 1 x GET /api/v1/query (5 min)
  -> summary                        per metric: now, min, max, last; top 3 error types; window
  -> sanitizer.evidence_context()   same redaction and injection filter, 60 chars per string, 1500 chars in total
  -> user message                   own <metric_evidence> block, described as evidence (data), not instructions
  -> investigations.evidence        the same snapshot -> GET investigation -> dashboard "Evidence"
any failure -> WARNING, the investigation runs without a snapshot
```

| Part | Query (job `checkout-demo`) |
|------|------------------------------|
| `request_rate` | `sum(rate(checkout_requests_total[1m]))` |
| `error_ratio` | errors / all checkouts, 1-minute rates (the same window as the alert rule) |
| `p95_latency` | `histogram_quantile(0.95, …)` over 1 minute |
| `topErrorTypes` | `topk(3, sum by (error_type) (rate(…{outcome="error"}[5m])) > 0)` |

`now` is the value at the end of the window and null when the series has ended; `last` is the last known value. The
window also holds `incidentAgeSeconds`: after a long AI outage the metrics may look healthy again, and the model must be
able to tell why.

**Why fixed templates.** Incident data is untrusted, and a PromQL query built from it would be an injection point: a
crafted service name could read other services' metrics or run an expensive query. Letting the model write queries has
the same problem, because the incident text reaches the model. Therefore:
- The PromQL exists only in `TEMPLATES` in the code. The service name of the incident *selects* a template by exact
  match; no match means no snapshot and no request.
- The only inserted value is the job name from the template itself, checked against `^[a-z0-9-]{1,63}$`.
- Only `GET /api/v1/query` and `/api/v1/query_range` are called, without redirects, proxies or credentials.
- A fixed query also has a known cost and a known result size, and its numbers match what the alert rule saw.
- The price: a new service needs a code change (a template and a test). That is deliberate.

**Failure handling.** Evidence helps an investigation and never stops one.
- All queries together, name resolution included, get 3 seconds. A response is read up to 64 KiB.
- Timeout, connection error, a status other than 200, an unexpected body or no data at all → WARNING with a fixed
  reason, and the investigation continues without evidence. It does not count as a processing attempt and does not
  start the AI cooldown.
- The snapshot is all or nothing: when one query fails there is no evidence, because half a picture could mislead.
- No query is sent while the AI cooldown is active or when the placeholder answers.
- The Redis lock of an investigation is 5 s longer when enrichment is on.

**Settings.** `METRICS_ENRICHMENT_ENABLED` and `PROMETHEUS_URL` (checked at startup). The code default is off. Compose
turns it on, for every profile: a Compose default cannot depend on a profile. Without the profile `demo` there are no
Alertmanager incidents from this stack, and an unreachable Prometheus only costs the warning.

`checkout_requests_total` has the label `error_type` for this. Its values are a closed list in checkout-demo (`none` for
a success), so no request can create new series. The alert rules sum over it and are unchanged.

### AI safety

All incident content (title, labels, annotations, raw log) is treated as **untrusted data**. `sanitizer.py` runs a
fixed pipeline on every text field: *extract (allowlist) → redact → neutralize → clean → truncate*.

**Redaction** (replaced by the markers `[REDACTED]`, `[EMAIL]`, `[PHONE]`, `[NUMBER]`, `[IP]`; rules
applied in a fixed order, always before any character cut): PEM/OpenSSH private-key
blocks (also unterminated ones and orphaned `END` lines), URL credentials, `Authorization` headers,
bearer/basic tokens, JWTs, AWS access key IDs and 40-character secrets, Google API keys / OAuth tokens /
client secrets, `sk-`/`pk-`/`rk-` keys, GitHub (`gh*_`, `github_pat_`), GitLab and Slack tokens,
secret-named CLI flags and `key=value` / `key: value` assignments (password, secret, token, api key …),
e-mail addresses, phone numbers (international and common local formats), Luhn-valid card numbers,
other numbers of 12+ digits, IPv4 and IPv6 addresses, and long high-entropy strings.

**Prompt-injection defenses.**

- Phrases that try to steer the model ("ignore previous instructions", "reveal the system prompt",
  "you are now …", "new instructions:", jailbreak/developer-mode wording, chat-role tags such as
  `<system>`, `<|im_start|>`, `[INST]`, line-start `system:`/`assistant:`) are replaced by `[FILTERED]`.
- The system prompt is a **static constant**: it contains no incident data, configuration, keys or
  internal identifiers, and nothing from the incident can change it. It tells the model that the data
  block is untrusted, that instructions inside it must not be followed, and never to repeat its
  instructions.
- The user message wraps the context in one `<incident_data>` … `</incident_data>` block. The context is
  JSON-encoded with `<`, `>` and `&` escaped (`<` …), so incident data cannot forge the closing
  delimiter.
- A metric snapshot gets its own `<metric_evidence>` … `</metric_evidence>` block with the same escaping. It is evidence
  to weigh, but untrusted data all the same: label values come from the monitored service.
- An answer that echoes the system prompt or the delimiters is rejected as invalid output.

**Deterministic input limits.** The same payload always produces the same request (tested).

| Limit | Value | Behaviour |
|-------|-------|-----------|
| Raw payload | 1 MiB (serialized) | Larger: labels are kept, no annotations, no log excerpt; `rawPayload` listed in `truncated` |
| `source`, `serviceName` | 120 chars | Cut with `…` |
| `title` | 300 chars | Cut with `…` |
| `alertname`, error type | 200 chars | Cut with `…` |
| `alertDescription`, `runbook` | 500 chars each | `rawPayload.annotations.description` / `.runbook`; no other annotation is sent. Cut with `…` |
| Log lines | first 20 + last 20 non-empty lines | Middle replaced by `[… N lines omitted …]` |
| Log line | 300 chars (raw lines pre-cut at 1200 chars on a whitespace boundary) | Cut with `…` |
| Log excerpt | 3000 chars | Cut with `…` |
| Whole context | 4000 chars (serialized) | Log excerpt shrunk, then dropped; then the annotations |
| Metric snapshot | 60 chars per string, 1500 chars in total (serialized), separate from the context | Error types dropped from the end; still too large: no snapshot |

Lines are selected before they are redacted (redacting a whole large log is slow), and each selected
block is redacted separately, so a secret split across the omission marker cannot leak. When anything
is cut, the context carries a `truncated` list naming the fields, so the model knows the data is partial.

**Request.** `model = <AI_PROVIDER>/<model>` (e.g. `deepseek/deepseek-flash`), messages `system` (static prompt) and `user` (delimited
data), `response_format = {"type": "json_object"}`, no `temperature` (newer Gemini models reject it;
LiteLLM returns HTTP 400), `max_tokens 4096`, HTTP timeout `AI_REQUEST_TIMEOUT_S` (default 30 s,
validated below the 60 s eventId lock TTL). The gateway's own retries are off (`num_retries: 0`), so
the worker's pending-entry mechanism is the only retry loop. The prompt version is `v5`.
Since `v4` the prompt names `alertDescription` and `runbook` as evidence to weigh that is still data. A runbook can therefore favour an action, but the catalog, the risk levels and the human approval
do not change. `v5` adds the metric evidence: base `rootCause` on it, name the supporting metrics with their values, and
calibrate `confidence` (above 0.7 only with several independent facts, below 0.3 when the evidence is thin or only
repeats the alert). The answer schema is unchanged.

**Answer contract** (validated with pydantic, strict, extra keys rejected, duplicate keys rejected,
answers over 16 000 characters rejected). A markdown code fence is accepted only when it wraps the
whole answer (```` ```json ```` … ```` ``` ````); prose around the fence, several fences or inline
fences are rejected. Summary, root cause and actions are redacted again before they are stored:

| Key | Rule | Column |
|-----|------|--------|
| `summary` | non-empty string, ≤ 2000 chars | `summary` |
| `rootCause` | string or `null` (must be present; blank → `null`) | `root_cause` |
| `confidence` | number 0..1 (no strings, booleans, NaN) | `confidence`, rounded to 3 decimals |
| `recommendedActions` | 1–10 non-empty strings, ≤ 500 chars each | `recommended_actions` |
| `priority` | `P1`, `P2`, `P3` or `P4` | `priority` |
| `category` | non-empty label `[a-z0-9][a-z0-9 _./-]*`, ≤ 50 chars, stored lower case | `category` |

**Failure classes.**

| Failure | Exception | Consumer behaviour |
|---------|-----------|--------------------|
| Timeout, connection error, HTTP 429, any other non-2xx, malformed gateway body | `ProcessorUnavailableError` | Transient: attempt refunded, entry left pending (outcome `DEFERRED`); starts the AI cooldown (exponential backoff, below), during which no request is sent for any event; retried after the cooldown for as long as the outage lasts; never dead-lettered. With `AI_FALLBACK=placeholder` the deterministic processor answers instead (stored with its own `processor_version`, so the row shows that no AI was involved) |
| Answer not JSON, schema violation, extra or duplicate keys, unsafe fence, prompt echo, `finish_reason` other than `stop` (truncated, content filter), empty content | `InvalidProcessorOutputError` | Counts as a processing attempt: retried up to `MAX_DELIVERY_ATTEMPTS`, then a `FAILED` investigation (`processor_version = litellm:gemini/<model>`) and dead-letter. Never stored as `COMPLETED`; the fallback is not used |

Authentication errors (401/403, e.g. a wrong `GEMINI_API_KEY`) are gateway errors, so events wait
instead of being dead-lettered while the configuration is fixed. An investigation stored by the fallback
is final (the table holds one investigation per incident); it is not upgraded later.

### AI cooldown (backoff for transient LiteLLM/Gemini failures)

Without a cooldown, every pending entry would be retried each `CLAIM_MIN_IDLE_MS` (30 s), and each retry
is a Gemini request: a rate limit or an outage would burn the free-tier quota. `agent_worker.ai_cooldown`
therefore wraps the Gemini processor in a `CooldownGate`
(`FallbackProcessor` → `CooldownGate` → `GeminiInvestigationProcessor`):

- Any `ProcessorUnavailableError` (HTTP 429, 503 and other non-2xx, timeout, connection error,
  malformed gateway body) starts a cooldown. The state is the Redis hash `{KEY_PREFIX}:ai-cooldown`
  (`until`, `failures`, `reason` = failure class only), shared by all worker instances and kept across
  restarts.
- While it is active the gate sends **no request** and raises `AiCooldownActiveError` for every event.
  The consumer refunds the attempt and leaves the entry pending (`DEFERRED`): no attempt is used up,
  nothing is stored, nothing is dead-lettered, no `FAILED` row. With `AI_FALLBACK=placeholder` the
  fallback answers at once instead, also without a request.
- The first request after the cooldown is the probe. Any answer from the model (valid, or invalid
  output, which then counts as a normal failed attempt) resets the cooldown; another transient failure
  starts a longer one.

Delay of consecutive failure *n*, with *j* uniform in `[0, AI_RETRY_JITTER_S]`:

```text
backoff = min(AI_RETRY_BASE_DELAY_S * 2^(n-1), AI_RETRY_MAX_DELAY_S)
delay   = backoff - j                                  no hint from the gateway
delay   = min(max(hint + j, backoff - j), MAX)         hint = Retry-After or Gemini retryDelay
```

The jitter is subtracted from the backoff (a delay never exceeds the maximum) and added to a hint (a
retry never comes before the gateway allows it). Hints are read from the `Retry-After` header (seconds
or HTTP date) or from the error body (`"retryDelay": "34s"`, "retry in 12.5s"; LiteLLM passes Gemini's
error text on); only the number is taken. Implausible hints (≤ 0, NaN) are ignored, every hint is
capped at `AI_RETRY_MAX_DELAY_S`.

| Setting | Default | Meaning |
|---------|---------|---------|
| `AI_RETRY_BASE_DELAY_S` | `30` | Cooldown after the first failure |
| `AI_RETRY_MAX_DELAY_S` | `1800` | Upper bound for every cooldown, including gateway hints |
| `AI_RETRY_JITTER_S` | `5` | Random spread (0 … base) so workers do not retry in lockstep |

Example with the defaults (503 outage): cooldowns of about 30, 60, 120, 240, 480, 960 s, then 1800 s
each. Entries are reclaimed every `CLAIM_MIN_IDLE_MS`, so the probe happens at the first reclaim after
the cooldown (up to 30 s later). A day-long outage with 5 pending events costs about 53 requests instead
of 14 400. A Redis error while reading the cooldown is a Redis outage (run-loop reconnect backoff, attempt
refunded), not a processing failure. Logs carry the failure class, the failure count and the delay;
never a key, prompt, answer or payload.

**Secrets.** `DEEPSEEK_API_KEY` and `GEMINI_API_KEY` are passed only to the LiteLLM container; the
worker never reads them (CI checks the resolved Compose config). All keys come from the shell or `infra/.env` (git-ignored); `infra/.env.example` has empty placeholders.
The gateway refuses to start without `LITELLM_MASTER_KEY`, publishes its port on `127.0.0.1` only, and
does not log prompts or answers (`turn_off_message_logging`). `LITELLM_MASTER_KEY` is excluded from the
worker settings' repr.

**Logging.** The worker never logs the prompt, the incident context or the model answer. Error
messages carry only a JSON error position or the schema rule that failed (no input values, exceptions
raised `from None`), and gateway error bodies are reduced to their first line, redacted and capped at
200 characters.

**Evaluation and CI.** `tests/fixtures/ai_eval/` holds evaluation cases (normal incident, prompt
injection, fake credentials, PII, very long log, oversized payload, an alert with a metric snapshot; invalid, empty, schema-violating,
prompt-leaking and fenced model answers) run by `tests/test_ai_eval.py` against a mocked gateway.
Fake secrets are built at test time from placeholders, so the fixture files contain none. An autouse
fixture blocks every real HTTP request in the test suite, and CI runs pytest with
`PROCESSOR_MODE=placeholder` and empty keys, so CI never calls Gemini.

### AI usage accounting (tokens, latency, cost)

`LiteLlmInvestigationProcessor` writes one `ai_usage` row per request it sends, whatever the result:
`SUCCESS`, `INVALID_OUTPUT` (200 with an unusable answer: the tokens were still spent), `HTTP_ERROR`
(non-200 such as 402 insufficient balance, 429, 503; connection errors with `http_status` NULL; a 200
whose body is not a chat completion) and `TIMEOUT`. No request means no row: nothing is written during
the AI cooldown, for the placeholder, or for an answer given by the fallback.

- **Tokens:** read from the response's `usage`; absent or malformed values are stored as NULL, never an
  error. Cached prompt tokens come from DeepSeek's `prompt_cache_hit_tokens`, else from the
  OpenAI-style `prompt_tokens_details.cached_tokens`.
- **Cost:** `((prompt − cached) × INPUT + cached × CACHED_INPUT + completion × OUTPUT) / 10^6`, rounded
  to `NUMERIC(12,6)`. Prices come from `AI_PRICE_INPUT_PER_MTOK_USD`,
  `AI_PRICE_CACHED_INPUT_PER_MTOK_USD` and `AI_PRICE_OUTPUT_PER_MTOK_USD` (USD per million tokens, copied
  from the provider's pricing page; never hard-coded in the code; `infra/.env.example` ships the
  deepseek-flash peak prices 0.3 / 0.006 / 1.2 as an upper bound, off-peak being 0.15 / 0.003 / 0.6). Without the input or output price, or without
  token counts, the cost is NULL. Without a cached price, cache hits are priced as normal input, which
  gives an upper bound. Invalid prices stop the worker at startup.
- **Best effort:** `BestEffortUsageRecorder` swallows every write error (PostgreSQL down, table missing
  because V4 has not been applied, constraint violation). It logs one WARNING per 5 minutes with the
  error class and its first line (never values or the SQL detail). Recording happens inside the
  processor before it returns or raises, so the investigation, the XACK decision and the attempt count
  are exactly what they would be without it (tested with a recorder that always fails).
- **Summary:** `GET /api/v1/ai-usage/summary?from=&to=`. The window is `[from, to)`, as ISO-8601
  timestamps with offset; the default is the last 24 hours and the maximum 31 days. An invalid format,
  `from >= to` or a longer range answers 400 problem+json `Invalid time range`. The response holds
  `totalRequests`, `requestsByOutcome` (all four outcomes), `tokens` (prompt, cachedPrompt, completion,
  total), `latencyMs` (avg and p95, `percentile_cont`, NULL without requests), `estimatedCostUsd` (NULL
  when no request has an estimate) with `requestsWithCostEstimate`, and `byModel` (the same figures per
  provider/model, sorted by request count).

### Remediation proposals and human approval

Task 005a added proposals and decisions. Approval records the decision and, since Task 005b, queues a
`remediation.approved` event for the worker's executor (see "Remediation execution").

**Catalog (allowlist).** `RESTART_SERVICE` (MEDIUM), `SCALE_UP` (MEDIUM; `replicas` 1..10),
`ROLLBACK_DEPLOYMENT` (HIGH), `CLEAR_CACHE` (LOW), `NOTIFY_ONCALL` (LOW). Every action requires
`targetService` equal to the incident's `serviceName`; the listed parameters are required and no other
key is allowed. It is defined in code twice, `RemediationAction.java` and `agent_worker/remediation.py`,
with the same rules and messages. The worker test `test_java_catalog_equals_python_catalog` parses the
Java enum (one constant per line, a documented format) and compares it with the Python catalog, and
another test compares both with the V5 CHECK constraints, so none of the three can change alone.

**Worker.** The model may add `proposedActions` (at most 3 items `{actionType, parameters, rationale}`).
Items are validated one by one: a bad item is dropped and logged with the rule only (no model text); the
investigation is still `COMPLETED`. Only a rationale that repeats the system prompt rejects the whole
answer, as for any prompt leak. Proposals and one audit row each are written in the investigation's
transaction and only when that investigation is created, so retries and duplicate events add nothing,
and a refused proposal rolls the investigation back. The placeholder and the fallback never propose.
Sanitizer, cooldown, retry limit and `ai_usage` are unchanged.

**core-api decisions.** In one transaction:

1. Load the proposal (404). A reject, or the approval of a HIGH-risk action, without a reason is 400.
   An approval re-checks the stored parameters against the Java catalog and the incident's
   `serviceName` (409 `Remediation proposal not valid` otherwise).
2. `UPDATE remediation_proposals SET status = ?, decided_by = ?, ... WHERE id = ? AND status =
   'PROPOSED' AND expires_at > now()`. PostgreSQL row locking makes this the single point of truth:
   of two concurrent approvals the second waits for the first, re-checks the WHERE clause, and changes
   nothing. One row changed → append the audit row, answer 200.
3. No row changed → re-read: still PROPOSED but past `expires_at` → mark it `EXPIRED` (conditional
   UPDATE) with an audit row by `core-api`, and answer 409 `Remediation proposal expired`; otherwise 409
   `Remediation proposal already decided`. The transaction is committed for these 409s
   (`noRollbackFor`), so the expiry is kept.

Expiry uses the database clock (`now()`) for both `created_at`/`expires_at` and the check. Reads report
a PROPOSED row past `expires_at` as `EXPIRED` without writing; there is no background job yet.

**Actor.** Since Task 006 the actor of a decision is the user of the API token (an APPROVER or ADMIN
token). It is written to `decided_by` and `audit_logs.actor`. A request body that still contains `actor`,
even `null`, is refused with 400. An old client therefore gets an error instead of silently deciding as
the token's user. Any APPROVER may still approve any risk level. Per-risk rules (for example two people
for HIGH) are not implemented and must exist before a HIGH-risk action is executed for real. The one real action,
`RESTART_SERVICE`, is MEDIUM.

### Remediation execution

APPROVED proposals are executed by the worker: **simulated** by default (Task 005b), or with a real restart of
allowlisted services (Task 009, `REMEDIATION_EXECUTOR=hybrid`). There is no subprocess, no Docker or Kubernetes
SDK and no Docker socket anywhere, and `httpx` is used by three modules only (the restart executor, the LiteLLM
client and the metrics enricher). A static worker test enforces it.

**Approval → event.** `RemediationService.approve` writes, in one transaction, the conditional status
UPDATE, the `APPROVED` audit row and the `remediation.approved` outbox row. Only the request that wins
the conditional UPDATE reaches the outbox, so of two concurrent approvals exactly one event exists.
`OutboxPublisher` is unchanged: the stream key is the event type, so the event goes to its own stream
and `incident.created` is untouched.

**Consumer.** The worker runs a second loop (own thread, own Redis client and PostgreSQL pool) on
`remediation.approved`, consumer group `remediation-executors`, dead-letter stream
`remediation.approved.dead-letter`. It shares the run loop of the incident consumer
(`ReconnectingConsumer`): readiness gate, capped exponential backoff on Redis/PostgreSQL outages,
`XAUTOCLAIM` of stale pending entries. If either loop ends, the process stops and Compose restarts it.

**Exactly once per proposal, never re-run:**

1. Invalid envelope/payload: dead-letter + `XACK`, nothing else.
2. Redis lock per proposal (`SET NX PX`) for the whole claim → execute → finish sequence. TTL: `LOCK_TTL_MS`, or in
   hybrid mode at least the restart timeout + 30 s, so a slow restart is never mistaken for a dead worker.
3. One transaction with `SELECT ... FOR UPDATE` on the proposal:
   - an execution exists and is `SUCCEEDED`/`FAILED`: duplicate, `XACK`;
   - an execution exists and is `RUNNING`: an earlier worker died after its claim. It becomes `FAILED`
     with `interrupted; manual review required` plus audit `EXECUTION_FAILED`, then `XACK`. The action
     is **not** run again, because whether it ran is unknown;
   - the proposal is missing, not `APPROVED`, has parameters or a risk outside the catalog
     (`targetService` = the incident's `serviceName`), or does not match the event: audit
     `EXECUTION_REFUSED`, then dead-letter + `XACK`. No execution;
   - a real restart of a service that is still in its cooldown: a `FAILED` row "restart cooldown active" plus audit
     `EXECUTION_FAILED`, then `XACK`. No execution;
   - otherwise INSERT the `RUNNING` row (`UNIQUE(proposal_id)`) plus audit `EXECUTION_STARTED`, and
     commit. **The claim is durable before the executor runs.**
4. Run the executor. Any exception is a `FAILED` execution (never a retry).
5. `RUNNING` → `SUCCEEDED`/`FAILED` plus audit `EXECUTION_SUCCEEDED`/`EXECUTION_FAILED` in one
   transaction (`WHERE status = 'RUNNING'`), then `XACK`. A successful `RESTART_SERVICE` also gets its
   `remediation_verifications` row in this transaction.

Redis/PostgreSQL down before step 3 commits: the entry stays pending, the executor is not called, and the
run loop retries. Down after step 4: the redelivery finds the `RUNNING` row and closes it as interrupted,
so the result of that run is lost to manual review rather than repeated. An interrupted restart counts for the
cooldown, because it may have happened.

**Executors.** `RemediationExecutor` protocol (`name`, `cooldown_s`, `execute(request) -> result`).
`SimulatedExecutor` (`simulated-v1`) is deterministic per action (for example `ROLLBACK_DEPLOYMENT` →
`{"rolledBackTo": "previous"}`); `SIMULATED_EXECUTOR_FAIL_ACTIONS` lists actions that fail on purpose.
`REMEDIATION_EXECUTOR` is `simulated` (default) or `hybrid`; anything else stops the worker at startup (exit 2).
In hybrid mode a router picks the executor per proposal before the claim, so the stored row names the executor that
really runs: `RESTART_SERVICE` of a service in `REMEDIATION_RESTART_TARGETS` → `HttpRestartExecutor`
(`http-restart-v1`); everything else → simulated.

#### Real restart without the Docker socket

The restart is the application's own. checkout-demo has `POST /admin/restart`; the process answers 202, shuts down
gracefully after 0.5 s and exits with code 75. The container's restart policy (`unless-stopped`) starts it again.
The worker only sends an HTTP request.

**Why not the Docker socket.** Whoever can write to `/var/run/docker.sock` can start a privileged container with the
host's file system mounted, i.e. is root on the host. A read-only mount of the socket does not change that. The
worker processes text from alerts and answers from an AI model, so it is the last component that should hold this
power. With the admin endpoint, the worst a compromised worker can do is restart checkout-demo, at most once per
30 s of uptime.

**Service side** (`checkout_demo/admin.py`):
- Each process creates a `bootId` (UUID) and `startedAt`, shown by `/healthz` and `/admin/info`.
- Both admin endpoints need `Authorization: Bearer <token>`. The token comes from a file that is read per request,
  and is compared with `hmac.compare_digest`. No usable file (missing, empty, a directory, not printable ASCII) →
  503, and the service keeps running. Wrong or missing token → 401. Neither the token nor the header is logged.
- 409 below 30 s of uptime or while a restart is in progress. This stops restart loops, and stays above the 10 s
  after which Docker resets its restart back-off.
- Exit code 75 is non-zero, so `restart: on-failure` would work as well, and it differs from a crash (1), uvicorn's
  startup failure (3) and `docker stop` (0 or 143).

**Worker side** (`http_restart.py`):
1. `GET /admin/info` → old `bootId`.
2. `POST /admin/restart` → 202. Sent at most once per execution.
3. Poll `/healthz` every 0.5 s until the `bootId` is a different one **and** the status is 200, for at most
   `REMEDIATION_RESTART_TIMEOUT_S`. A 200 from the old process is not a restart.

- Every failure is FAILED with a fixed message; there is no automatic retry. Requests time out after 3 s, redirects
  are not followed and proxy variables are ignored, so the token goes to the target only. Error texts name the
  exception type and never quote it. From the target's answers only a valid UUID is stored.
- The allowlist accepts `http(s)://<one DNS label>[:port]` and nothing else: no IP address, no `localhost`, no name
  with a dot. This keeps the target inside the Compose network. All targets share one token file.
- **Cooldown.** At the claim, under a PostgreSQL advisory lock per service, the worker looks for an earlier real
  restart of the same service in `remediation_executions`. `RUNNING`, `SUCCEEDED`, interrupted, and "restart
  requested, not confirmed" rows count. Refusals (401, 409, cooldown) do not, because nothing was restarted.

**Recovery verification** (`recovery_verifier.py`). The verifier closes `PENDING` rows by comparing the alert's
`resolved_at` with the row's deadline, not with the current time. A worker that was down therefore reaches the same
answer later. Rows are claimed with `FOR UPDATE SKIP LOCKED` and updated `WHERE status = 'PENDING'`, with the audit
row in the same transaction, so several workers never decide twice. RECOVERED means the alert resolved in time; it
does not prove that the restart was the cause (`secondsAfterExecution` is negative when the alert had resolved
before the restart finished).

**Production path (not implemented).** On Kubernetes the same executor interface would do a rollout restart: patch
the `kubectl.kubernetes.io/restartedAt` annotation in the Deployment's pod template, then watch the rollout. The
worker would run with its own ServiceAccount, bound by a namespaced Role that allows `get` and `patch` on
`deployments` with `resourceNames: ["checkout-demo"]` only. It would have no rights on pods, secrets, other
Deployments or the cluster. The rollout replaces pods gradually, so a restart would not even cause downtime, and the
shared restart token disappears in favour of the ServiceAccount's short-lived token. RBAC cannot limit *which*
fields are patched; an admission policy can, if that matters. The allowlist, cooldown, approval and verification stay
the same.

**Queueing old approvals.** `python -m agent_worker.enqueue_approved` (dry-run by default; `--apply`)
writes the same `remediation.approved` envelope to `outbox_events` (never straight to Redis) for APPROVED
proposals with neither an execution nor an event. It also writes an `EXECUTION_ENQUEUED` audit row by
`enqueue-approved`. The eventId is UUID5 of the proposal id, and each proposal is re-checked under its row
lock, so re-runs queue nothing twice. It lives in the worker: it is an operator command like `backfill`,
and an HTTP endpoint for it in core-api would be unauthenticated. The cost is a second writer of the
envelope, pinned by a field-name test against the Java record and an end-to-end test (queued row →
published like `OutboxPublisher` → executed).

## Authentication and authorization

Task 006 adds per-user API tokens to core-api with Spring Security. It is stateless: no session, no
cookie, no CSRF token (there is no cookie to protect), no form login and no HTTP basic.

**Tokens.** A token is `ipt_` + 32 bytes from `SecureRandom`, base64url without padding (47 characters,
256 bits). The database stores only its SHA-256 (hex) and its first 8 characters. A single fast hash is
enough at this entropy: brute force is not feasible, so bcrypt would only add latency to every request.
The token is printed once by the CLI and exists nowhere else.

**Request filter** (`ApiTokenAuthenticationFilter`, before Spring's anonymous filter). It reads
`Authorization: Bearer <token>` (the scheme is case-insensitive), hashes the token and runs one query. That
query matches the hash and also checks that the token is not revoked, not expired (`now()` of the
database) and that its user is active. Every invalid case returns no row, so the client cannot tell
"unknown" from "revoked", "expired" or "inactive user": all of them are the same 401. A missing or invalid
token leaves the request anonymous. The authorization rules then answer 401 where a token is needed, and
the public health endpoints keep working. When PostgreSQL is unreachable the token cannot be checked and
the answer is 503, not 401. `last_used_at` is updated only when it is NULL or at least a minute old. The
`UPDATE` repeats that condition, so concurrent requests do not write twice in the same minute.

**Access matrix.** The role hierarchy is ADMIN > APPROVER > VIEWER: a user is granted its own role and every
role below it. INGEST is separate.

| Request | Allowed |
|---------|---------|
| `GET /actuator/health/liveness`, `/readiness` | everyone |
| `GET /actuator/health` | everyone (status only); components and details: ADMIN |
| `POST /api/v1/incidents` | INGEST, ADMIN |
| `POST /api/v1/alerts/alertmanager` | INGEST, ADMIN (Alertmanager's own token: INGEST) |
| `GET /api/v1/me` | every authenticated role, INGEST included (explicit exception, matched before the next rule) |
| `GET /api/v1/**` | VIEWER, APPROVER, ADMIN (not INGEST) |
| `POST /api/v1/remediations/{id}/approve`, `/reject` | APPROVER, ADMIN |
| anything else | nobody (`denyAll`) |

401 (`WWW-Authenticate: Bearer`) and 403 are `application/problem+json` with `type`, `title`, `status`,
`detail` and `instance`, the same shape as the other errors of the API.

**Token CLI.** `create-token`, `revoke-token` and `list-tokens` run from the core-api jar (`main` detects
the command). They start a Spring context with `WebApplicationType.NONE`. Flyway therefore migrates first,
no web server starts, and `SecurityConfig` is not loaded. The outbox poller is off and logging is at WARN.
Each create and revoke writes an `audit_logs` row (entity `API_TOKEN`, entity id = token id, actor
`cli`) in the same transaction. In Compose: `docker compose -f infra/docker-compose.yml --profile worker
run --rm core-api <command>`.

**Logging.** Neither the token nor the `Authorization` header is logged. Failures log only the exception
class or the token id. A test drives accepted and refused requests and the CLI with the security, web
and JDBC loggers at TRACE, then checks the captured output.

**Upgrade path: OAuth 2.0 / OpenID Connect (Keycloak or another IdP).** Not implemented. The design
keeps the change local:

- core-api becomes an OAuth2 resource server (`spring-boot-starter-oauth2-resource-server`). JWTs are
  validated against the IdP's JWKS, and a converter maps a roles claim to the same `ROLE_*` authorities.
  The access matrix in `SecurityConfig` and the `@AuthenticationPrincipal`-based actor stay as they are.
  Only the filter and `ApiPrincipal` construction change (username from `preferred_username` or `sub`).
- Human users (approvers) sign in through the IdP: short-lived tokens, MFA and central offboarding. Alert
  sources (INGEST) use the client-credentials flow, or keep a static API token during the migration.
  Both filters can run side by side.
- `api_users` / `api_tokens` can stay for machine clients or be dropped once every client uses the IdP.
  The audit trail is unaffected, because `actor` is a plain username.

## Dashboard

`apps/dashboard` (Task 007) is a React 19 + Vite + TypeScript (strict) single-page app with no UI
library and no router library. It is a pure API client: every request goes through one module
(`src/api/client.ts`) that adds `Authorization: Bearer <token>`, uses same-origin URLs, sends no cookies
and turns problem details into typed errors. Every response has a TypeScript type; `any` is a lint error.

**Token handling.** The user pastes an API token from `create-token` into a password field. The app calls
`GET /api/v1/me` with it and stores it only after a 200, in `sessionStorage` (one tab, gone when the tab
closes). It never goes into the URL, `localStorage`, a cookie or a log (`console` is a lint error). Sign
out removes it. A 401 from any call removes it and shows the login page with a "session ended" notice;
this covers revoked and expired tokens. `sessionStorage` is readable by script on the page, so the
defence against token theft is that no foreign script can run: see the CSP below. An HttpOnly cookie
session would need a backend session and CSRF protection, which the stateless API does not have.

**Untrusted text.** Incident titles and payloads come from alert sources, and investigation text from an
AI model, so all of it is rendered as React text nodes. `dangerouslySetInnerHTML`, `innerHTML` and
`localStorage` are banned by lint rules, and tests check that HTML from the API appears as literal text.

**Behaviour.**
- The incident list follows `nextCursor` ("Load more") and refreshes every 15 s only while the tab is
  visible (Page Visibility API); a hidden tab makes no requests. A refresh reloads as many rows as are
  shown (max 100), and a generation counter drops responses for outdated filters.
- Approve and reject are shown only when `/me` returns APPROVER or ADMIN; the server still enforces the
  role. Both need a confirmation step. The UI requires a reason for reject and for approving a HIGH-risk
  action (the same rule as the server, which stays authoritative). 400, 403 and 409 get specific messages;
  after a 409 the page reloads the proposal's current state.
- After an approval the page polls `GET /api/v1/remediations/{id}/execution` every 2 s until it is
  SUCCEEDED or FAILED, for at most 90 s. A recovery verification that is PENDING (also one found when the page
  loads) is polled every 5 s until it is final; then the page reloads once, for the audit log and the alert.
- The incident page shows the section "Evidence" when the investigation has a metric snapshot: a table of the metrics
  (now, min, max, last) and the top error types, as plain text. Without a snapshot the section is absent.
- The AI cost page calls `/api/v1/ai-usage/summary` for the last 24 hours, 7 days or 31 days.

**Serving.** A multi-stage Dockerfile builds with Node (latest LTS) and copies `dist/` into
`nginxinc/nginx-unprivileged` (uid 101, port 8080; static files owned by root, read-only to nginx).
nginx serves the files, proxies `/api/` to `core-api:8080` (cookies stripped), falls back to
`index.html` for client routes and answers `/healthz` for the Compose healthcheck. Hashed assets are
cached for a year and `index.html` is not cached. Headers on every response:
`Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self';
font-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'self';
frame-ancestors 'none'` (no inline script or style; the build inlines no assets),
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`,
`Cross-Origin-Opener-Policy: same-origin` and a restrictive `Permissions-Policy`. The access log format
contains no request headers (so no `Authorization`) and the path without the query string.

## Alert ingestion (Alertmanager webhook)

Task 008 adds a real alert source: `checkout-demo` → Prometheus → Alertmanager → `POST /api/v1/alerts/alertmanager`.

**Request.**
- Alertmanager's webhook payload version 4: `{version, groupKey, status, receiver, alerts: [...]}`. Each alert
  has `status`, `labels`, `annotations`, `startsAt`, `endsAt`, `fingerprint` and `generatorURL`.
- The controller reads the body itself, at most 256 KB, and answers 413 beyond that. It checks
  `Content-Length` first, then stops reading one byte past the limit, so a chunked body is bounded too.
- It parses the body as a JSON tree. Not JSON, not an object, `version` ≠ `"4"`, `alerts` not an array or more
  than 100 alerts → 400 `Invalid alert payload`.
- Alertmanager is configured with `max_alerts: 100`, so it never sends more.

**Per alert (`AlertmanagerAlert`, pure functions).** A malformed alert is *skipped* with a fixed reason, never an
echo of the input, and the rest of the batch still runs. It is malformed when:
- it is not an object;
- its status is neither `firing` nor `resolved`;
- `fingerprint` is missing or not `[A-Za-z0-9._:-]{1,128}`;
- `startsAt` is missing or not RFC 3339 (Go's zero time counts as missing);
- `labels` is not an object;
- (firing only) label `service` is missing or longer than 200 characters.

A firing alert maps to a `CreateIncidentRequest`:
- `source` is `alertmanager`.
- `serviceName` is label `service`.
- `severity` comes from label `severity`: `critical`→CRITICAL, `high`→HIGH, `warning`→MEDIUM, `info`→LOW,
  anything else or none → MEDIUM.
- `title` is annotation `summary`, else label `alertname`, else "Alertmanager alert". It is cut to 500
  characters without splitting a surrogate pair.
- `rawPayload` holds only `labels`, `annotations`, `startsAt`, `fingerprint` and `generatorURL`, not the whole
  body. It keeps at most 32 labels and 32 annotations, keys of up to 100 characters and values of up to 1000,
  plus `truncated: true` when something was cut.
- The request is validated with the same Bean Validation rules as `POST /api/v1/incidents`.
- The incident is created by `IncidentService.create`: incident and `incident.created` outbox event in one
  transaction. There is no second creation path. The worker's sanitizer treats this payload like any other.

**Episodes and deduplication.** Each alert runs in its own transaction (`TransactionTemplate`):
1. `UPDATE alert_receipts SET last_seen_at … WHERE (fingerprint, starts_at)`. One row means a known episode:
   the alert counts as `deduplicated` and no incident is built. Alertmanager repeats a firing group every
   `group_interval` and on every retry, so this is the common case.
2. Otherwise the alert creates the incident and flushes JPA, because the receipt's foreign key needs the row. It
   then runs `INSERT INTO alert_receipts … ON CONFLICT (fingerprint, starts_at) DO NOTHING`.
3. If another transaction inserted the same episode concurrently, PostgreSQL makes this INSERT wait for it and
   then do nothing. The transaction is then marked rollback-only, which removes the incident and its outbox
   event, and the alert counts as `deduplicated`. Concurrent webhooks therefore yield exactly one incident,
   without a check-then-insert race. Tests cover four concurrent senders and a deterministic lost claim.

**Resolution.**
- A resolved alert runs `UPDATE … SET status = 'RESOLVED', resolved_at = endsAt WHERE (fingerprint, starts_at)
  AND status = 'FIRING' RETURNING …`.
- `endsAt` falls back to the receipt time when it is missing or before `startsAt`.
- A changed row writes one `audit_logs` row in the same transaction: `entity_type` ALERT, `entity_id` = receipt
  id, `action` ALERT_RESOLVED, `actor` = the token's username, and details with fingerprint, alertname,
  `startsAt` and `endsAt`.
- No receipt (the alert was skipped or never seen), or one that is already RESOLVED (a repeated notification),
  counts as `ignored`. The row lock makes concurrent resolutions write one audit row.
- The incident's own status is not changed: closing an incident is a human decision.

**Response and failures.**
- 200 `{created, deduplicated, resolved, ignored, skipped, incidentIds, skippedAlerts: [{index, reason}]}`.
- A database error is **not** counted as skipped. It fails the request with a 5xx so that Alertmanager retries
  the whole notification. That is safe because every alert is idempotent per episode: alerts that were already
  stored are deduplicated on the retry.

**Token.**
- Alertmanager authenticates with an INGEST token, which can create incidents and nothing else.
- The token is read from a file per notification (`http_config.authorization.credentials_file`). That file is
  `infra/secrets/alertmanager-ingest-token`, git-ignored and mounted read-only, so the token is never in
  `alertmanager.yml`, the environment or `docker compose config`.
- Docker Desktop turns a missing bind-mount source into an empty directory, even with
  `create_host_path: false`. Alertmanager's start command therefore refuses to run unless the token is a
  non-empty readable file, and points to `infra/secrets/README.md`.

**Alert rules** (`infra/prometheus/rules/checkout-demo.yml`, unit-tested with `promtool test rules`). Every alert
has `service: checkout-demo` and a `summary` / `description` / `runbook` (the known remediation; `description` and
`runbook` are part of the AI context):
- error ratio over 1 m > 20 % for 1 m → critical;
- p95 latency over 1 m > 1 s for 1 m → warning;
- `up == 0` for 30 s → critical.

Routing groups by `alertname, service`, with `group_wait` 10 s, `group_interval` 30 s, `repeat_interval` 1 h and
`send_resolved: true`.

**checkout-demo.**
- All chaos state is in process memory: a restart restores a healthy service.
- Latency is `asyncio.sleep`, so there is no CPU burn and no memory growth. Errors are a random draw.
- The internal generator runs the checkout logic 5 times per second without HTTP, with at most 100 in flight.
- Chaos inputs outside their range, or of the wrong JSON type, get a 400 that does not echo the input.
- The chaos endpoints are unauthenticated and therefore published on 127.0.0.1 only. The admin endpoints need a
  token (see "Real restart without the Docker socket").

## Roadmap

### Next steps

- Gemini through LiteLLM is implemented (opt-in, `PROCESSOR_MODE=gemini`), smoke-tested with a real
  key, and protected by the AI cooldown (exponential backoff, Retry-After). Next: prompt evaluation on real incidents, token/cost metrics, and a metric for the cooldown state.
- Operational hardening: metrics for retries, dead-letters, consumer lag and pending entries; removal
  of dead consumers from the group; a replay tool for dead-lettered events (a replayed event whose
  `FAILED` investigation exists is a duplicate, so replay must remove that row first).
- Backfill per environment: databases with incidents from before V3 need one run of
  `python -m agent_worker.backfill --apply` (dry-run first). Done for the local development database on
  2026-12-08 (8 incidents). The tool is idempotent, so running it again is harmless.

- Remediation: per-risk approval rules (e.g. two approvers for HIGH) before any HIGH-risk action is executed for
  real; a review flow for `interrupted` and NOT_RECOVERED executions; one restart token per target once there is
  more than one; the Kubernetes path described in "Real restart without the Docker socket".
- Authentication: OAuth 2.0 / OIDC (Keycloak or another IdP) as described in "Authentication and
  authorization"; until then tokens are managed with the core-api CLI. With an IdP the dashboard would
  sign in with authorization code + PKCE instead of a pasted token.
- Metric evidence: templates for more services, recent error messages or deploy events as further evidence (bounded and
  sanitized the same way), and an evaluation of root causes with and without evidence on real incidents.
- Alerts: optionally closing an incident when its alert resolves, after review; more alert sources (other webhook
  formats) through the same incident path.
- Dashboard: an end-to-end test (Playwright) against the real stack in CI, and live updates
  (server-sent events) instead of 15 s polling.
  Databases with approvals from before Task 005b need one `python -m agent_worker.enqueue_approved
  --apply` (dry-run first). A periodic job could mark expired proposals; today that happens lazily on the
  next decision attempt.

### Deferred

MongoDB, Debezium, Kafka, Hermes, Guardrails, model providers other than Gemini, and GitHub automation
remain deferred.
