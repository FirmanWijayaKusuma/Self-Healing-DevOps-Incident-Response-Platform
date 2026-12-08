# Project Handoff Notes

Last verified: 2026-12-07

## Current state

The end-to-end placeholder flow is working:

```text
Incident API -> PostgreSQL outbox -> Redis Stream -> Python worker
             -> PostgreSQL investigations -> GET investigation
```

- Java tests: 33/33 passed.
- Python tests: 71/71 passed.
- Docker Compose worker profile smoke test passed.
- No Git commit exists yet.
- `graphify-out/` is intentionally preserved and ignored.
- The processor is still deterministic placeholder logic; no LLM integration.

## Priority backlog

### 1. Add core-api to the worker Compose profile

Run migrations automatically in Compose so the worker does not depend on a
manually started Java application. Keep the current worker readiness gate.

### 2. Integrate LiteLLM behind an explicit processor interface

Replace the placeholder processor only after the durable investigation flow is
stable. Preserve the deterministic processor as a test double and fallback.

### 3. Add retry limits and poison-event handling

After a configurable delivery limit, mark the investigation `FAILED` or move
the event to a dead-letter stream. Add metrics for retries and lag.

### 4. Decide health semantics

Currently `/actuator/health` is 503 when Redis is down, while the API still
accepts incidents. Decide whether this is the desired readiness behavior.

### 5. Add CI

Run Maven tests with Docker and Python tests in CI. Keep integration tests
enabled rather than silently skipping when Docker is unavailable.

### 6. Commit baseline after review

Before the first commit, inspect all untracked files, confirm secrets are not
included, and verify `graphify-out/` remains ignored.

## Deferred items

- MongoDB / Debezium
- Kafka
- Hermes or other agent orchestration
- Guardrails
- GitHub PR automation
- investigation backfill for the eight pre-V3 incidents
- field-level validation errors
- Maven wrapper
