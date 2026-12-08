# Claude Code Task 004

## Working directory

Work only in:

`C:\\kerjaan\\Self-Healing DevOps & Incident Response Platform`

Read `AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/architecture.md`, and
`work/claude-report.md` before starting.

## Objective

Persist the Python worker's investigation result durably in PostgreSQL and
expose it through the Core API. Keep the processor deterministic and
placeholder-only; do not add LLM calls yet.

## Required data model

Add Flyway migration `V3__create_investigations.sql` with an `investigations`
table containing at least:

- `id` UUID primary key
- `incident_id` UUID, unique and foreign-keyed to `incidents(id)`
- `event_id` UUID, unique
- `status` with at least `COMPLETED` and `FAILED`
- `summary` text
- `root_cause` text nullable
- `confidence` numeric nullable
- `recommended_actions` JSONB
- `processor_version` varchar
- `created_at` and `updated_at` timestamps

Use constraints and indexes appropriate for the existing PostgreSQL schema.

## Python worker changes

1. Add PostgreSQL connectivity using environment variables consistent with the
   existing Java service: `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`,
   `POSTGRES_USER`, and `POSTGRES_PASSWORD`.
2. Add a repository/service abstraction for saving an investigation.
3. Save the investigation result before acknowledging the Redis message.
4. Use the database unique `event_id` constraint as the durable idempotency
   guard. A duplicate event must not create a second investigation.
5. Keep Redis locking if useful for concurrent duplicate messages, but the
   PostgreSQL constraint is the source of truth.
6. If PostgreSQL persistence fails, do not `XACK`; leave the event retryable.
7. Add PostgreSQL health/readiness handling to the worker.
8. Update the worker Docker Compose service with database environment variables
   and a healthy PostgreSQL dependency.

## Core API changes

Add a read-only endpoint:

```text
GET /api/v1/incidents/{id}/investigation
```

Expected behavior:

- `200` with the investigation result when it exists
- `404` problem detail when the incident has no investigation yet
- preserve all existing endpoints and response behavior

Use a Java entity/repository/service/controller that reads the same
`investigations` table. Do not let the API write investigation records.

## Tests

Add tests for:

- migration/table mapping
- worker saves a completed investigation before ACK
- duplicate `event_id` is idempotent
- database failure leaves Redis message pending
- API returns an investigation
- API returns 404 when investigation does not exist
- all existing Java and Python tests remain passing

Prefer test doubles for Python unit tests and Testcontainers PostgreSQL for
integration coverage where practical.

## Constraints

- Do not add LiteLLM, Hermes, Guardrails, OpenAI, Anthropic, or external model calls.
- Do not add MongoDB, Kafka, Debezium, or GitHub automation.
- Do not modify `graphify-out/`.
- Do not commit.
- Preserve the current Redis consumer-group and outbox behavior.
- Keep the result schema explicit and documented.

## Documentation and validation

Update `README.md` and `docs/architecture.md` with the investigation storage
flow and the new GET endpoint.

Run:

```powershell
docker compose -f infra/docker-compose.yml --profile worker config -q
cd apps/core-api
mvn -B test
cd ../ai-agent-worker
python -m pytest
```

Run a live smoke test with the worker profile if Docker is available: create an
incident, wait for the worker to process `incident.created`, then retrieve the
investigation through the Core API endpoint.

## Final report

Update `work/claude-report.md` with changed files, migrations, test results,
smoke-test results, decisions, and blockers.
