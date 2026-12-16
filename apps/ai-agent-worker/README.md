# ai-agent-worker

Python worker with two Redis Streams consumers and a recovery verifier in one process (one thread each):

- `incident.created` (consumer group `incident-investigators`): produces an investigation and stores it in
  PostgreSQL (`investigations`, created by core-api's Flyway migration V3). core-api serves it at
  `GET /api/v1/incidents/{id}/investigation`.
- `remediation.approved` (consumer group `remediation-executors`): runs APPROVED remediation proposals
  (simulated by default, opt-in real restart of allowlisted services) and stores the outcome in
  `remediation_executions` (Flyway V6). See [Remediation execution](#remediation-execution).
- Recovery verifier (PostgreSQL only, every 15 s): decides whether the alert resolved after a restart
  (`remediation_verifications`, Flyway V10).

If any loop ends (a shutdown signal, or a dependency that stays down), the others stop too, and the
container restarts the whole worker.

Two processors, selected with `PROCESSOR_MODE`:

| Mode | Processor | `processor_version` | `root_cause` / `confidence` |
|------|-----------|---------------------|-----------------------------|
| `placeholder` (default) | `PlaceholderInvestigationProcessor`: deterministic rules (severity → priority; keywords in the title, then the alert name → category), no external call. Also the test double and the optional AI fallback | `deterministic-placeholder-v1` | NULL (not assessed) |
| `ai` (legacy alias `gemini`) | `LiteLlmInvestigationProcessor` for `AI_PROVIDER`: `DeepSeekInvestigationProcessor` or `GeminiInvestigationProcessor`. Sanitized context → LiteLLM gateway → provider → validated JSON | `litellm:deepseek/<DEEPSEEK_MODEL>` (e.g. `litellm:deepseek/deepseek-flash`) or `litellm:gemini/<GEMINI_MODEL>` | set by the model |

Both providers share the prompt, sanitizer, schema validation, failure classes, retry limit,
dead-letter and AI cooldown; only the `model` field of the request differs.

## AI processing (Gemini through LiteLLM)

```text
incident.created event
   ├─ metrics_enricher (optional)        snapshot from Prometheus → sanitizer.evidence_context(); a failure = no snapshot
   └─ sanitizer.incident_context()      allowlist + redaction + injection filter + deterministic limits
        └─ POST {LITELLM_BASE_URL}/v1/chat/completions   Bearer LITELLM_MASTER_KEY, model <AI_PROVIDER>/<model>,
             │                                           response_format json_object, timeout AI_REQUEST_TIMEOUT_S
             ├─ 200 + valid JSON matching the schema  → COMPLETED investigation → XACK
             ├─ 200 but invalid JSON / schema / truncated / empty → InvalidProcessorOutputError:
             │     counts as an attempt; retried up to MAX_DELIVERY_ATTEMPTS, then FAILED + dead-letter
             └─ timeout, connection error, 429, 503, other non-2xx → ProcessorUnavailableError:
                   starts the AI cooldown: no request to LiteLLM for ANY event until it ends
                   AI_FALLBACK=none        → entry left pending, attempt refunded, retried after the cooldown
                   AI_FALLBACK=placeholder → the deterministic processor answers (its own processor_version)
```

**Sanitizer** (`agent_worker/sanitizer.py`). Only these fields are sent: `source`, `serviceName`,
`severity`, `title`, and from `rawPayload` an `alertname`, an error type (`errorType`, `exceptionType`, …,
also under `labels` / `error`), the annotations `description` (as `alertDescription`) and `runbook`, and a log excerpt (`logExcerpt`, `log`, `logs`, `stackTrace`, `message`;
see limits below). IDs, timestamps and every other `rawPayload` key stay in the worker.

Pipeline per string: *extract → redact → neutralize → clean → truncate*.

- **Redact**: PEM/OpenSSH private-key blocks (also unterminated, and orphaned `END` lines), URL
  credentials, `Authorization` headers and bearer/basic tokens, JWTs, AWS key IDs and secrets,
  Google API keys / OAuth tokens / client secrets, `sk-`/GitHub/GitLab/Slack tokens, secret-named CLI
  flags and `key=value` / `key: value` pairs (password, secret, token, key, credential, cookie,
  session …), e-mail addresses, phone numbers (international and local formats), Luhn-valid card
  numbers and other long ID numbers, IPv4/IPv6 addresses, and long random-looking strings. Markers:
  `[REDACTED]`, `[EMAIL]`, `[PHONE]`, `[NUMBER]`, `[IP]`.
- **Neutralize**: prompt-injection phrases ("ignore previous instructions", "reveal the system
  prompt", "you are now", "new instructions:", jailbreak/developer mode) and chat-role or delimiter
  tags (`<system>`, `</incident_data>`, `<|…|>`, `[INST]`, line-start `system:`) → `[FILTERED]`.
- **Clean**: control characters → space.
- **Truncate** (deterministic; every cut is visible as `…` or `[… N lines omitted …]`, and the field
  is named in the context's `truncated` list):

| Constant | Value | Applies to |
|----------|-------|------------|
| `MAX_RAW_PAYLOAD_BYTES` | 1 MiB | serialized `rawPayload`; larger → labels only, no log excerpt |
| `MAX_SHORT_TEXT` | 120 | `source`, `serviceName` |
| `MAX_TITLE` | 300 | `title` |
| `MAX_LABEL` | 200 | `alertname`, error type |
| `MAX_ANNOTATION` | 500 | `alertDescription`, `runbook` |
| `LOG_HEAD_LINES` / `LOG_TAIL_LINES` | 20 / 20 | non-empty log lines kept from start / end |
| `MAX_LOG_LINE_CHARS` | 300 | each log line (raw lines pre-cut at 1200 on a whitespace boundary) |
| `MAX_LOG_CHARS` | 3000 | log excerpt |
| `MAX_CONTEXT_CHARS` | 4000 | whole context as compact JSON; the log excerpt is shrunk, then dropped; then the annotations |
| `MAX_EVIDENCE_TEXT` | 60 | each string of the metric snapshot |
| `MAX_EVIDENCE_CHARS` | 1500 | whole metric snapshot as compact JSON; error types are dropped from the end, else there is no snapshot |

Head and tail lines are selected before redaction (fast on large logs) and redacted as separate blocks,
so a secret split by the omission marker cannot leak.

**Metric evidence** (`agent_worker/metrics_enricher.py`). Before the AI request for an incident with source
`alertmanager` and a service in `TEMPLATES` (today `checkout-demo`), the worker reads a snapshot from Prometheus: request
rate, error ratio and p95 latency (`now`, `min`, `max`, `last` over 15 minutes, step 30 s) and the top 3 error types over
5 minutes.

- The PromQL is fixed in the code. The incident's service name only selects a template by exact match; it never becomes
  part of a query.
- Only `GET /api/v1/query` and `/api/v1/query_range`, no redirects, at most 64 KiB per answer, 3 s for everything.
- Any failure is a WARNING (`no metric snapshot, investigating without it …`) and the investigation goes on without it.
  It is not a processing attempt. No query is sent during the AI cooldown or in placeholder mode.
- The sanitized snapshot goes into its own `<metric_evidence>` block, and the same JSON is stored in
  `investigations.evidence` (V11). The fallback's result has none.
- To support another service: add a `ServiceTemplate` and a test. Why fixed templates: `docs/architecture.md`, "Metric
  evidence (Prometheus)".

**Prompt** (`PROMPT_VERSION = "v5"`). The system prompt is a static constant with no incident data,
settings or keys; it declares the data untrusted and tells the model never to repeat its instructions.
The user message puts the context in one `<incident_data>` … `</incident_data>` block, JSON-encoded
with `<`, `>`, `&` escaped, so the data cannot close the block. Since `v5` the prompt explains the metric evidence: base
`rootCause` on it, name the supporting metrics, calibrate `confidence`. The answer schema did not change.

**Answer schema** (`AiInvestigation`, strict, extra and duplicate keys rejected, at most 16 000 characters):

```json
{
  "summary": "string (1-2000 chars)",
  "rootCause": "string or null",
  "confidence": "number 0..1",
  "recommendedActions": ["1-10 non-empty strings"],
  "priority": "P1|P2|P3|P4",
  "category": "label [a-z0-9][a-z0-9 _./-]* (1-50 chars, stored lower case)"
}
```

A markdown code fence is accepted only when it wraps the whole answer; prose around it, several fences
or an inline fence are rejected, as is an answer that echoes the system prompt or the delimiters.
Summary, root cause and actions are redacted again before they are stored. `confidence` is stored with
3 decimals (`NUMERIC(4,3)`). Error messages contain only a JSON position or the failed schema rule,
never the answer; prompts and answers are never logged by the worker.

**AI cooldown** (`agent_worker/ai_cooldown.py`, `CooldownGate` between `FallbackProcessor` and the
Gemini processor). A transient failure (HTTP 429, 503 or other non-2xx, timeout, connection error)
starts a cooldown kept in the Redis hash `{KEY_PREFIX}:ai-cooldown`, shared by all workers. During the
cooldown no request is sent: entries are deferred (attempt refunded, stay pending, never `FAILED` or
dead-lettered), or answered by the placeholder with `AI_FALLBACK=placeholder`. Delay of the *n*-th
consecutive failure: `min(BASE * 2^(n-1), MAX) - jitter`; a `Retry-After` header or Gemini
`retryDelay` is respected as a minimum (`hint + jitter`), capped at `MAX`. The first answer from the
model after the cooldown resets it. Example (defaults, 503 outage): ~30 s, 60 s, 120 s, 240 s, 480 s,
960 s, then 1800 s per probe; entries are retried at the first reclaim (`CLAIM_MIN_IDLE_MS`) after the
cooldown ends. To end a cooldown early (e.g. after fixing a key): `redis-cli DEL agent-worker:ai-cooldown`.

**Usage accounting** (`agent_worker/ai_usage.py`). One `ai_usage` row (Flyway V4) per request sent to
LiteLLM, written by `BestEffortUsageRecorder(PostgresUsageRepository(pool))`:

| Outcome | When | `http_status` | Tokens |
|---------|------|---------------|--------|
| `SUCCESS` | 200 and the answer passed validation | 200 | from `usage` |
| `INVALID_OUTPUT` | 200 but not JSON / schema violation / truncated / empty / prompt echo | 200 | from `usage` (tokens were spent) |
| `HTTP_ERROR` | any non-200 (402, 429, 503, …), connection error, 200 with a non-completion body | status or NULL | NULL |
| `TIMEOUT` | no answer within `AI_REQUEST_TIMEOUT_S` | NULL | NULL |

Tokens come from `usage.prompt_tokens`, `completion_tokens`, `total_tokens`; cached prompt tokens from
DeepSeek's `prompt_cache_hit_tokens`, else `prompt_tokens_details.cached_tokens`. Missing or malformed
counts are stored as NULL, never an error. Latency runs from the request start until the answer has
been received and validated. Cost: `((prompt − cached) × INPUT + cached × CACHED_INPUT + completion ×
OUTPUT) / 1e6`, rounded to 6 decimals; NULL without input and output prices or without token counts; an
empty cached price prices cache hits as normal input. No row during a cooldown or for the placeholder.
A failed write (database down, V4 missing, constraint) logs one WARNING per 5 minutes (error class and
first line only) and changes nothing else.

**Remediation proposals** (`agent_worker/remediation.py`). The answer may contain an optional
`proposedActions` array (prompt `v3`): at most 3 items `{actionType, parameters, rationale}`. core-api lets
a person approve or reject each proposal; only an approved proposal reaches the executor.

- The catalog (allowlist) is `CATALOG`: `RESTART_SERVICE` (MEDIUM), `SCALE_UP` (MEDIUM, `replicas`
  1..10), `ROLLBACK_DEPLOYMENT` (HIGH), `CLEAR_CACHE` (LOW), `NOTIFY_ONCALL` (LOW). Every action needs
  `targetService` equal to the incident's `serviceName`; listed parameters are required, other keys are
  refused. The risk is taken from the catalog, never from the model.
- A bad item (unknown action, invalid parameters, wrong shape, duplicate action, empty or over-long
  rationale, beyond the third) is dropped and logged as `proposed action dropped event_id=… item N:
  <rule>`, never with model text. A non-array `proposedActions` is ignored the same way. The
  investigation stays valid and is stored as `COMPLETED`.
- The rationale is redacted like the other fields. A rationale that repeats the system instructions
  rejects the whole answer (`INVALID_OUTPUT`), like any other prompt leak.
- The placeholder (and the fallback answer) never proposes anything.
- Storage: `PostgresInvestigationRepository.save` inserts the investigation, then its proposals
  (`remediation_proposals`, Flyway V5, `status = PROPOSED`, `expires_at = now() +
  REMEDIATION_PROPOSAL_TTL_HOURS`) and one `audit_logs` row per proposal (`action = PROPOSED`, actor
  `ai-agent-worker`), all in one transaction. Proposals are written only when the investigation row was
  created, so a redelivered event adds nothing; `UNIQUE (investigation_id, action_type)` with `ON
  CONFLICT DO NOTHING` is the second guard. A proposal the database refuses rolls the investigation back
  too (dead-lettered as `unstorable`).
- `RemediationAction.java` in core-api is the same catalog; `tests/test_remediation.py` compares the two
  and the V5 CHECK constraints, so they cannot drift apart silently.

**Secrets.** The worker never sees `GEMINI_API_KEY` or `DEEPSEEK_API_KEY`; only the LiteLLM container
does (`infra/litellm/config.yaml` routes `gemini/*` and `deepseek/*` with `os.environ/...` keys). The worker uses
`LITELLM_MASTER_KEY` (kept out of `Settings`' repr). The prompt and model answers are not logged by the
gateway (`turn_off_message_logging`). The gateway's own retries are off (`num_retries: 0`): the
worker's pending-entry mechanism is the only retry loop.

## Remediation execution

`agent_worker/remediation_executor.py` consumes `remediation.approved`, which core-api writes to its
outbox in the approval's transaction. It uses consumer group `remediation-executors` and dead-letter stream
`remediation.approved.dead-letter`, and shares the run loop of the incident consumer (`ReconnectingConsumer`:
readiness gate, Redis/PostgreSQL backoff, `XAUTOCLAIM` of stale entries).

Per entry:

1. An invalid envelope or payload is dead-lettered and acknowledged; the database is not touched.
2. A Redis lock per proposal (`SET NX PX`) keeps two deliveries of one proposal apart. TTL: `LOCK_TTL_MS`; in
   hybrid mode at least `REMEDIATION_RESTART_TIMEOUT_S` + 30 s.
3. One transaction holds the proposal's row lock (`execution_store.PostgresExecutionRepository.claim`):
   - an execution that is already `SUCCEEDED`/`FAILED`: acknowledged (duplicate);
   - an execution still `RUNNING` (a worker died after its claim): set to `FAILED` with
     `interrupted; manual review required`, audit `EXECUTION_FAILED`, acknowledged. **Never re-run.**
   - proposal missing, not `APPROVED`, parameters failing the catalog, risk not matching the catalog, or
     the event not matching the stored proposal: audit `EXECUTION_REFUSED`, then dead-letter
     (`failureType = execution-refused`, plus `proposalId`). Nothing is executed;
   - a real restart while the service is in its cooldown: `FAILED` "restart cooldown active", audit
     `EXECUTION_FAILED`, acknowledged. Nothing is executed;
   - otherwise the claim: a `RUNNING` row (`UNIQUE(proposal_id)`, `UNIQUE(event_id)`) plus audit
     `EXECUTION_STARTED`, committed **before** the executor runs.
4. The executor runs. Any exception it raises is a `FAILED` execution, never a retry.
5. `SUCCEEDED` (`result`) or `FAILED` (`error`) plus audit `EXECUTION_SUCCEEDED`/`EXECUTION_FAILED`, in
   one transaction; then `XACK`. A successful `RESTART_SERVICE` also gets its `remediation_verifications` row here.

Audit rows use actor `remediation-executor`, entity `REMEDIATION_PROPOSAL` and the proposal id, so the
incident's audit log reads as one timeline. A Redis or PostgreSQL outage before the claim leaves the entry
pending and the executor uncalled. If the outage comes after the executor ran but before step 5 committed,
the redelivery closes the `RUNNING` row as interrupted instead of running the action again.

**Executor** (`agent_worker/executor.py`): the `RemediationExecutor` protocol (`name`,
`execute(request) -> result`) and `SimulatedExecutor` (`simulated-v1`). The simulated executor returns a
deterministic result per action:

| Action | Result (plus `simulated`, `actionType`, `targetService`) |
|--------|------------------------------------------------------------|
| `RESTART_SERVICE` | `{"restarted": "<service>"}` |
| `SCALE_UP` | `{"scaledTo": <replicas>}` |
| `ROLLBACK_DEPLOYMENT` | `{"rolledBackTo": "previous"}` |
| `CLEAR_CACHE` | `{"cacheCleared": true}` |
| `NOTIFY_ONCALL` | `{"notified": "oncall"}` |

It fails on purpose for the actions in `SIMULATED_EXECUTOR_FAIL_ACTIONS`. `REMEDIATION_EXECUTOR` accepts
`simulated` and `hybrid`; any other value stops the worker at startup (exit 2, `agent-worker: invalid
configuration: REMEDIATION_EXECUTOR must be one of ('simulated', 'hybrid') ...`). No module of the package imports
`subprocess`, a Docker or Kubernetes client, or calls `os.system`, and only `http_restart.py`, `ai_processor.py` and
`metrics_enricher.py` use `httpx`; `tests/test_remediation_executor.py` checks this statically.

### Real restart (hybrid)

`HybridExecutor` routes `RESTART_SERVICE` of a service in `REMEDIATION_RESTART_TARGETS` to `HttpRestartExecutor`
(`agent_worker/http_restart.py`, `http-restart-v1`) and everything else to the simulated executor:

1. `GET /admin/info` (old `bootId`), `POST /admin/restart` (202), both with the bearer token from
   `REMEDIATION_RESTART_TOKEN_FILE`; then `GET /healthz` every 0.5 s until a **new** `bootId` answers 200.
2. Result: `{"restarted": true, "targetService", "previousBootId", "newBootId", "downtimeMs"}`.
3. Any failure is `FAILED`, never retried: `restart not requested: ...` (unreachable, no token file), `restart not
   performed: ...` (401, 409, other status) or `restart requested, not confirmed: ...` (no answer, timeout). Only the
   last kind, plus successful, running and interrupted restarts, counts for the cooldown.

The token is never in a result, error, audit row or log. The reasons behind this design (no Docker socket) are in
`docs/architecture.md`, "Real restart without the Docker socket".

### Recovery verification

`agent_worker/recovery_verifier.py` closes `PENDING` rows of `remediation_verifications`. `RECOVERED` (audit
`REMEDIATION_VERIFIED`): the incident's `alert_receipts` row is RESOLVED with `resolved_at` not later than the
deadline. `NOT_RECOVERED` (audit `REMEDIATION_NOT_RECOVERED`): the deadline passed without that. Audit actor:
`remediation-verifier`. Incidents without an alert are `NOT_APPLICABLE` from the start. The state is in PostgreSQL
only, so restarts and several workers are safe. A PostgreSQL outage only postpones the check.

### Queue approved proposals that have no event

Proposals approved before this feature have no `remediation.approved` event. Queue them:

```sh
python -m agent_worker.enqueue_approved            # dry-run (default): list them, read-only transaction
python -m agent_worker.enqueue_approved --apply    # queue them
```

- Candidates: `APPROVED`, without a `remediation_executions` row, and without a `remediation.approved`
  row in `outbox_events`.
- `--apply` writes, per proposal and in its own transaction under the proposal's row lock, the same
  envelope core-api writes on approval to **`outbox_events`** (never straight to Redis; core-api's
  publisher sends it), plus an audit row `EXECUTION_ENQUEUED` by actor `enqueue-approved`.
- The eventId is `uuid5(28212172-5faa-584c-8453-3287d0fc53d8, proposal_id)`: stable, so re-running (even
  concurrently) queues nothing twice. The output ends with `summary: queued=N skipped=N failed=N`.
- Why the worker rather than core-api: it is an operator command with a dry-run, like `backfill`, and it
  needs no HTTP endpoint (core-api has no authentication yet). The envelope format is then written in two
  places; `tests/test_enqueue_approved.py` executes a queued event end to end, and
  `tests/test_remediation_executor.py` compares the payload fields with core-api's Java record.

## How it consumes

```text
incident.created stream
   └─ consumer group incident-investigators
        ├─ XAUTOCLAIM  pending entries idle ≥ CLAIM_MIN_IDLE_MS (retries, crashed consumers)
        └─ XREADGROUP  new entries (">")
             ├─ invalid / unsupported → XADD incident.created.dead-letter + XACK   (terminal, MULTI)
             ├─ investigation for eventId already in PostgreSQL → XACK only       (duplicate)
             ├─ eventId lock held elsewhere → leave pending                       (retried later)
             ├─ HINCRBY attempts (before processing; > max = earlier attempts crashed → give up)
             ├─ processor raises, attempt < MAX_DELIVERY_ATTEMPTS → leave pending (retried later)
             ├─ processor raises on the last attempt → FAILED investigation       (ON CONFLICT DO NOTHING)
             │                                        + dead-letter + XACK
             ├─ AI gateway unavailable (timeout, 429, 5xx) → refund attempt, leave pending (DEFERRED)
             ├─ Redis/PostgreSQL unavailable → refund attempt, leave pending, back off (never dead-lettered)
             ├─ incident row missing (FK violation) → dead-letter + XACK          (terminal)
             └─ success → INSERT investigations ... ON CONFLICT DO NOTHING; COMMIT; then XACK
```

- **Validation**: the stream entry must carry an `event` JSON envelope with `eventId` (UUID),
  `eventType`, `occurredAt` (timezone-aware ISO-8601), `aggregateType`, `aggregateId` (UUID), and
  `payload` (object). The `eventId`/`eventType` stream fields must match the envelope. For
  `incident.created`, the payload is validated too, and `payload.incidentId` must equal `aggregateId`.
- **Idempotency**: PostgreSQL is the source of truth. `investigations.event_id` (and `incident_id`) are
  UNIQUE, and the insert uses `ON CONFLICT DO NOTHING`, so a duplicate event never creates a second
  row; if nothing was inserted, the event is treated as a duplicate and only acknowledged. The commit
  happens before `XACK`; a crash in between leaves the entry pending, and the retry just acknowledges
  it. A short Redis lock (`agent-worker:lock:{eventId}`, `SET NX PX`) only avoids concurrent duplicate
  work.
- **Retry limit / poison events**: processor or data errors are retried until `MAX_DELIVERY_ATTEMPTS`
  processing attempts (counter `agent-worker:attempts:{stream}:{entryId}`, incremented before each
  attempt so crashes count, refunded on Redis/PostgreSQL outages so those never count). Then a `FAILED`
  investigation is recorded (never replacing an existing one) and the entry is dead-lettered with
  `originalStream`, `originalMessageId`, `eventId`, `eventType`, `deliveryCount` (Redis
  `times_delivered`), `processingAttempts`, `failureType`, `failureReason`, `failedAt`, `consumer`,
  `originalFields` and `investigation`, and acknowledged. See `docs/architecture.md`, "Retry limit and
  poison events".
- **Ack only on success**: failed processing or a failed database write is not acknowledged. The entry
  stays in the group's pending list and is reclaimed by `XAUTOCLAIM` after `CLAIM_MIN_IDLE_MS`.
- **Readiness**: before polling (and after every outage) each consumer checks Redis (ping + its consumer
  group) and PostgreSQL (connection + tables: `investigations` (V3, with the column `evidence` of V11), `remediation_proposals` and
  `audit_logs` (V5) for the incident consumer; `remediation_proposals`, `audit_logs` and
  `remediation_executions` (V6), `alert_receipts` (V9) and `remediation_verifications` (V10) for the executor). Until core-api has applied the migrations, the worker waits. (In Compose it also starts only after core-api is healthy.)
- **Connection loss (Redis or PostgreSQL)**: the redis-py built-in retry is turned off (it silently
  retries 10 times in redis-py 8, which hid outages from the logs), and the PostgreSQL pool times out
  after `POSTGRES_CONNECT_TIMEOUT_S`. The worker loop owns reconnects with exponential backoff (1 s,
  2 s, 4 s … capped at 30 s), logged per attempt with the dependency name. After
  `RECONNECT_MAX_ATTEMPTS` consecutive failures the worker exits with code 1, so the supervisor
  (Docker `restart: unless-stopped`) restarts it.
- **Graceful shutdown**: SIGINT/SIGTERM set a stop flag. The entry in progress finishes (and is
  acknowledged or left pending), then the loop exits and the Redis client and PostgreSQL pool are
  closed. A backoff wait is interrupted immediately.

## Health check

```sh
python -m agent_worker.health   # prints "ready" and exits 0, or lists the problems and exits 1
```

Used as the Compose healthcheck of the `ai-agent-worker` service. It checks both consumer groups and the
tables of V3, V5, V6, V9 and V10 and the V11 column. Redis and PostgreSQL are both mandatory: the worker is unhealthy when either is down (unlike core-api readiness, which ignores
Redis). The probe's Redis client has redis-py retries turned off, so an unreachable dependency fails
within a few seconds, inside the healthcheck timeout (10 s).

## Configuration

| Variable | Default |
|----------|---------|
| `REDIS_HOST` / `REDIS_PORT` | `localhost` / `6379` |
| `POSTGRES_HOST` / `POSTGRES_PORT` | `localhost` / `5432` |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `incident_platform` / `incident` / `incident` (same as core-api) |
| `POSTGRES_CONNECT_TIMEOUT_S` | `5` |
| `CONSUMER_NAME` | `<hostname>-<pid>` (must be unique per running worker) |
| `CONSUMER_GROUP` | `incident-investigators` |
| `STREAM_KEY` | `incident.created` |
| `DEAD_LETTER_STREAM` | `incident.created.dead-letter` |
| `BATCH_SIZE` | `10` |
| `BLOCK_MS` | `2000` (XREADGROUP block; also bounds shutdown latency) |
| `CLAIM_MIN_IDLE_MS` | `30000` (delay before a failed or abandoned entry is retried) |
| `LOCK_TTL_MS` | `60000` (must exceed the longest processing time; 5 s are added for investigations when metric evidence is on) |
| `MAX_DELIVERY_ATTEMPTS` | `5` (processing attempts before `FAILED` + dead-letter; outages do not count) |
| `RECONNECT_MAX_ATTEMPTS` | `10` (applies to Redis and PostgreSQL) |
| `RECONNECT_INITIAL_DELAY_S` / `RECONNECT_MAX_DELAY_S` | `1` / `30` |
| `LOG_LEVEL` | `INFO` |
| `PROCESSOR_MODE` | `placeholder` (`placeholder` or `ai`; the legacy `gemini` is accepted, normalized to `ai`, and logged with a hint) |
| `AI_PROVIDER` | `gemini` (`gemini` or `deepseek`) |
| `DEEPSEEK_MODEL` | – (required for `deepseek`; sent as `deepseek/<id>`; a `deepseek/` prefix is accepted) |
| `GEMINI_MODEL` | – (required for `gemini`; model ID, sent as `gemini/<id>`; a `gemini/` prefix is accepted) |
| `LITELLM_BASE_URL` | `http://localhost:4000` (Compose: `http://litellm:4000`) |
| `LITELLM_MASTER_KEY` | – (required for `ai`) |
| `AI_REQUEST_TIMEOUT_S` | `30` (must be below `LOCK_TTL_MS`) |
| `AI_FALLBACK` | `none` (`none` or `placeholder`; only used when the gateway is unavailable, never for invalid answers) |
| `AI_RETRY_BASE_DELAY_S` | `30` (AI cooldown after the first transient failure) |
| `AI_RETRY_MAX_DELAY_S` | `1800` (cap of the doubling cooldown and of `Retry-After` / `retryDelay` hints) |
| `AI_RETRY_JITTER_S` | `5` (0 … base; subtracted from the backoff, added to a hint) |
| `AI_PRICE_INPUT_PER_MTOK_USD` | empty (USD per million input tokens, from the provider's pricing page; empty = no cost estimate) |
| `AI_PRICE_CACHED_INPUT_PER_MTOK_USD` | empty (cache-hit input tokens; empty = priced as normal input) |
| `AI_PRICE_OUTPUT_PER_MTOK_USD` | empty (USD per million output tokens; empty = no cost estimate) |
| `METRICS_ENRICHMENT_ENABLED` | `false` (`true` or `false`; Compose: `true`) |
| `PROMETHEUS_URL` | `http://prometheus:9090` (host-run worker: `http://localhost:9090`; a plain http(s) URL without credentials, path or query) |
| `REMEDIATION_PROPOSAL_TTL_HOURS` | `24` (1..720; a remediation proposal can be approved this long after it is stored) |
| `REMEDIATION_EXECUTOR` | `simulated` (or `hybrid`; anything else stops the worker at startup) |
| `REMEDIATION_RESTART_TARGETS` | empty (allowlist for `hybrid`, e.g. `checkout-demo=http://checkout-demo:8090`; comma-separated; malformed entries stop startup in both modes) |
| `REMEDIATION_RESTART_TOKEN_FILE` | `/run/secrets/checkout-demo-restart-token` (read per restart) |
| `REMEDIATION_RESTART_TIMEOUT_S` | `60` (1..600; until the new process must be healthy) |
| `REMEDIATION_RESTART_COOLDOWN_S` | `300` (1..86400; between two real restarts of one service) |
| `REMEDIATION_VERIFY_TIMEOUT_S` | `300` (1..86400; until the alert must resolve after a successful restart) |
| `SIMULATED_EXECUTOR_FAIL_ACTIONS` | empty (comma-separated actionTypes from the catalog that the simulated executor fails, e.g. `SCALE_UP,CLEAR_CACHE`; unknown actions stop startup) |
| `REMEDIATION_STREAM_KEY` / `REMEDIATION_CONSUMER_GROUP` / `REMEDIATION_DEAD_LETTER_STREAM` | `remediation.approved` / `remediation-executors` / `remediation.approved.dead-letter` |

The code defaults for the three prices are empty; `infra/.env.example` ships the deepseek-flash **peak**
prices 0.3 / 0.006 / 1.2 (an upper bound; off-peak 0.15 / 0.003 / 0.6).

Invalid settings (unknown mode, missing model or key, timeout ≥ lock TTL, unknown `REMEDIATION_EXECUTOR`)
stop the worker at startup: it prints `agent-worker: invalid configuration: ...` and exits with code 2.

The old `REDIS_RECONNECT_*` names are still accepted as fallbacks. `PROCESSED_TTL_SECONDS` was removed
together with the Redis processed marker.

## Run locally

```sh
cd apps/ai-agent-worker
python -m venv .venv
.venv/Scripts/activate            # Windows; use `source .venv/bin/activate` on Linux/macOS
pip install -e ".[dev]"
python -m agent_worker.main       # needs Redis + PostgreSQL, and core-api started once (Flyway V3)
```

Or in Docker (Compose profile `worker` starts PostgreSQL, Redis, core-api and the worker; the default
`up` still starts only PostgreSQL and Redis):

```sh
docker compose -f infra/docker-compose.yml --profile worker up -d --build --wait
```

With an LLM (set `PROCESSOR_MODE=ai`, `AI_PROVIDER`, the provider's `*_MODEL` and `*_API_KEY`, and
`LITELLM_MASTER_KEY` in `infra/.env`, which git ignores, or in the shell):

```sh
docker compose -f infra/docker-compose.yml --profile worker --profile ai up -d --build --wait
```

A worker running on the host reaches that gateway at `LITELLM_BASE_URL=http://localhost:4000`.

Inspect results:

```sh
curl localhost:8080/api/v1/incidents/<incident-id>/investigation
docker compose -f infra/docker-compose.yml exec postgres psql -U incident -d incident_platform \
  -c "SELECT incident_id, event_id, status, priority, category FROM investigations"
docker compose -f infra/docker-compose.yml exec redis redis-cli XINFO GROUPS incident.created
docker compose -f infra/docker-compose.yml exec redis redis-cli XRANGE incident.created.dead-letter - +
```

## Backfill (incidents without an investigation)

Incidents whose `incident.created` event was acknowledged before the `investigations` table existed
(before Flyway V3) never get an investigation from the stream. Create them explicitly:

```sh
python -m agent_worker.backfill            # dry-run (default): count + list, read-only transaction
python -m agent_worker.backfill --apply    # create the missing investigations
```

- **Dry-run** prints how many incidents have no investigation and lists ID, service, severity and
  `created_at`. It writes nothing.
- **`--apply`** processes only incidents without an investigation. It always uses the
  `deterministic-placeholder-v1` processor (never Gemini, whatever `PROCESSOR_MODE` says) and `PostgresInvestigationRepository.save()` as the worker
  (`INSERT ... ON CONFLICT DO NOTHING`), so an existing investigation is never overwritten.
- **Synthetic `event_id`**: `uuid5(19bbb7b0-6502-59cf-a32c-1aba8d636357, incident_id)`. It is stable, so
  re-running creates no duplicates, and it never collides with real outbox event IDs (UUID4).
- Each incident is saved in **its own transaction**; a failing incident is reported and the rest
  continue. Output ends with `summary: succeeded=N skipped=N failed=N` (skipped = got an investigation
  from the worker in the meantime). Exit code 1 if anything failed or PostgreSQL is unavailable.
  Re-running after a failure processes only what is still missing.
- Uses the `POSTGRES_*` settings above. Run it from a checkout (`.venv`) or inside the container:
  `docker compose -f infra/docker-compose.yml --profile worker exec ai-agent-worker python -m agent_worker.backfill`.

## Test

```sh
python -m pytest
```

Consumer tests use `fakeredis` (in-memory streams and consumer groups) and an in-memory investigation
repository with the same uniqueness rules. `tests/test_persistence.py` runs the PostgreSQL repository
against a Testcontainers PostgreSQL 17 with core-api's Flyway scripts applied; `tests/test_backfill.py`
does the same for the backfill command. `tests/test_poison_events.py` covers the retry limit and
poison-event handling. Both are skipped when Docker is not available (CI fails on that).

`tests/test_sanitizer.py` checks that credentials and personal data never reach the LLM context.
`tests/test_ai_processor.py` mocks LiteLLM with `httpx.MockTransport` (no API key, no network): the exact
request body, valid answers stored as `COMPLETED`, invalid answers not acknowledged, timeouts / rate
limits / gateway errors left pending without using up attempts, the placeholder fallback, and the AI
settings validation.

`tests/test_ai_eval.py` runs the evaluation fixtures in `tests/fixtures/ai_eval/*.json`: incidents
(normal, prompt injection, fake credentials, PII, very long log, oversized payload, an alert with a metric snapshot) and model answers
(invalid JSON, empty, schema violation, prompt leak, fenced answer containing a secret). Each fixture
states the expected outcome, what the request must and must not contain, and the stored result. Fake
secrets are written as `{{FAKE_*}}` placeholders and expanded at test time, so the fixture files hold
none. `tests/conftest.py` blocks all real HTTP except to a test's own fake server on 127.0.0.1, so the suite can never call
Gemini.

`tests/test_metrics_enricher.py` runs the enricher against a fake Prometheus on 127.0.0.1: the exact queries, the summary,
injection attempts through the service name, timeouts, error answers, and that a failure never fails an investigation.

`tests/test_remediation.py` covers the catalog, parameter validation, `proposedActions` handling (dropped
items, clean logs, redaction, leaks, placeholder and fallback), the TTL setting, and compares the catalog
with core-api's `RemediationAction.java` and Flyway V5. `tests/test_remediation_persistence.py` stores
proposals in a Testcontainers PostgreSQL with V1..V5: atomic with the investigation, no duplicates on
retry, rollback when a proposal is refused, append-only `audit_logs`, readiness without V5.

`tests/test_remediation_executor.py` covers the simulated executor, its settings (an unknown
`REMEDIATION_EXECUTOR` stops startup), the payload against core-api's Java record, the refusal rules, the
consumer with an in-memory repository (invalid events, refusals, Redis/PostgreSQL outages leave the event
pending and the executor uncalled), the multi-thread run loop, and the static check that no module imports
`subprocess`/Docker/Kubernetes and only three use `httpx`. `tests/test_http_restart.py` covers the real restart against a
scripted transport and a fake server on 127.0.0.1, the routing, the allowlist and the token's secrecy;
`tests/test_remediation_verification_persistence.py` the cooldown and the recovery verification on PostgreSQL. `tests/test_remediation_execution_persistence.py` runs the consumer
against a Testcontainers PostgreSQL with V1..V6: `SUCCEEDED`/`FAILED` with their audit rows, duplicate
events executed once, a stale `RUNNING` row closed as interrupted without re-running, refused proposals
dead-lettered, the claim committed before the executor runs. `tests/test_enqueue_approved.py` checks that
the dry-run writes nothing, that `--apply` is idempotent, and that a queued event is executed end to end.

`tests/test_ai_cooldown.py` drives the cooldown with a fake clock and fixed or seeded jitter: backoff
sequence and cap, jitter bounds, `Retry-After` (seconds and HTTP date) and Gemini `retryDelay`, 429 /
503 / timeout / connection error, no requests during the cooldown (shared across workers), entries
pending with no attempt used, recovery storing investigations and resetting the cooldown, invalid output
still under the normal retry limit, the placeholder fallback, Redis failures as outages, a simulated
day-long outage, and logs free of keys, prompts, answers and payloads.
