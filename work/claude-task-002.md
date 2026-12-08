# Claude Code Task 002

## Working directory

Work only in:

`C:\kerjaan\Self-Healing DevOps & Incident Response Platform`

Read `AGENTS.md`, `CLAUDE.md`, `README.md`, `architecture.md`,
`docs/architecture.md`, and `work/claude-report.md` before starting.

## Phase A: documentation cleanup

Use `docs/architecture.md` as the canonical architecture document because it
matches the path referenced by `CLAUDE.md`.

- Update `README.md` to reference `docs/architecture.md`.
- Compare the two architecture files and preserve the complete content in
  `docs/architecture.md`.
- Remove the duplicate root `architecture.md` only after confirming the
  canonical file is complete.
- Do not modify `graphify-out/`.

## Phase B: event flow

Implement the next vertical slice using a transactional outbox:

```text
POST incident -> PostgreSQL incident + outbox row in one transaction
             -> publisher -> Redis Stream incident.created
```

### Required implementation

1. Add Redis to `infra/docker-compose.yml` with a healthcheck and persistent
   local volume.
2. Add the required Redis dependency to `apps/core-api/pom.xml`.
3. Add Flyway migration `V2__create_outbox_events.sql` with an outbox table.
4. When an incident is created, insert its `incident.created` event into the
   outbox in the same database transaction as the incident.
5. Add a publisher component that reads unpublished outbox rows and publishes
   them to Redis Streams.
6. Mark an outbox row published only after Redis acknowledges the publish.
7. Make publishing retry-safe and avoid losing events when Redis is unavailable.
8. Keep event payloads JSON and include at least `eventId`, `eventType`,
   `occurredAt`, `aggregateId`, and `payload`.

### Constraints

- Do not add the Python worker yet.
- Do not add Kafka, MongoDB, Debezium, LiteLLM, or AI logic.
- Do not commit.
- Preserve existing API behavior and existing tests.
- Do not use destructive commands.
- Keep the design simple and document any assumptions.

### Tests and validation

Add tests for:

- incident and outbox row being created together
- event payload shape
- publisher success marking the row published
- publisher failure leaving the row unpublished for retry

Run:

```powershell
docker compose -f infra/docker-compose.yml config -q
cd apps/core-api
mvn -B test
```

Update `README.md` with the new Redis service and event flow.

## Final report

Write the result to `work/claude-report.md`, replacing the previous report
with an updated report containing changed files, commands, test results,
architecture decisions, and blockers.
