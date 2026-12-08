# ai-agent-worker

Python worker that consumes `incident.created` events from Redis Streams (consumer group
`incident-investigators`), produces an investigation, and stores it in PostgreSQL
(`investigations`, created by core-api's Flyway migration V3). core-api serves it at
`GET /api/v1/incidents/{id}/investigation`.

> **AI processing is a placeholder.** `PlaceholderInvestigationProcessor` is deterministic and
> rule-based (severity → priority; keywords in the title, then the alert name → category). It makes no
> LLM or external calls. Stored rows have `processor_version = deterministic-placeholder-v1`, and
> `root_cause` / `confidence` are NULL.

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
- **Readiness**: before polling (and after every outage) the worker checks Redis (ping + consumer
  group) and PostgreSQL (connection + table `investigations` exists). Until core-api has applied
  Flyway V3, the worker waits. (In Compose it also starts only after core-api is healthy.)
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

Used as the Compose healthcheck of the `ai-agent-worker` service. Redis and PostgreSQL are both
mandatory: the worker is unhealthy when either is down (unlike core-api readiness, which ignores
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
| `LOCK_TTL_MS` | `60000` (must exceed the longest processing time) |
| `MAX_DELIVERY_ATTEMPTS` | `5` (processing attempts before `FAILED` + dead-letter; outages do not count) |
| `RECONNECT_MAX_ATTEMPTS` | `10` (applies to Redis and PostgreSQL) |
| `RECONNECT_INITIAL_DELAY_S` / `RECONNECT_MAX_DELAY_S` | `1` / `30` |
| `LOG_LEVEL` | `INFO` |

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
- **`--apply`** processes only incidents without an investigation. It uses the same
  `deterministic-placeholder-v1` processor and `PostgresInvestigationRepository.save()` as the worker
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
