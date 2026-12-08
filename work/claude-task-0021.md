# Claude Code Task 002.1

## Working directory

Work only in:

`C:\kerjaan\Self-Healing DevOps & Incident Response Platform`

Read `AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/architecture.md`, and
`work/claude-report.md` before editing.

## Objective

Synchronize the architecture documentation with the implementation completed
in Task 002. Do not change application source code.

## Required changes

Update `docs/architecture.md` so it documents the current architecture:

```text
HTTP client
    -> Spring Boot Core API
    -> PostgreSQL transaction
       - incident row
       - outbox_events row
    -> Redis Streams publisher
    -> incident.created stream
```

Document these facts:

- PostgreSQL stores incidents and transactional outbox events.
- An incident creation and its outbox event are written in one transaction.
- The publisher sends events to Redis Stream `incident.created`.
- Delivery is at-least-once and consumers must be idempotent using `eventId`.
- Failed publishes remain unpublished and are retried.
- The Python worker is not implemented yet and is the next planned slice.
- MongoDB, Debezium, Kafka, LiteLLM, Guardrails, and AI logic remain deferred.

Also document the current event envelope fields:

- `eventId`
- `eventType`
- `occurredAt`
- `aggregateType`
- `aggregateId`
- `payload`

Preserve the existing endpoint and initial data sections where still accurate.

## Constraints

- Do not modify Java, SQL, Maven, Docker Compose, or test files.
- Do not touch `graphify-out/`.
- Do not commit.
- Do not delete any file except if a duplicate documentation file is discovered;
  the root `architecture.md` should already be absent.

## Validation

Run:

```powershell
Test-Path docs/architecture.md
Test-Path architecture.md
git status --short --branch
```

## Final report

Update `work/claude-report.md` with a short section describing the documentation
update and validation results.
