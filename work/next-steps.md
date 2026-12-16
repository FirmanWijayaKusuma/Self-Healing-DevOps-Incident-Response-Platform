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

### 7. Enrich alert incidents (added 2026-12-14, from the Task 008 smoke test)

**Done in Task 010 (2026-12-15)**, in the worker, not in `rawPayload`: see `docs/architecture.md`, "Metric evidence
(Prometheus)". Still open from this item: a summary of the recent error *messages* (today only the error types).

Enrich alert incidents: attach a Prometheus metrics snapshot (error rate, p95 latency and request rate over the last 5 minutes) and a summary of the service's most recent errors to `rawPayload`, so the AI has material for a root cause. Today an Alertmanager incident carries only labels and annotations: the Task 008 smoke test got confidence 15 % and an empty `rootCause`.

Notes for the design:
- Query Prometheus (`/api/v1/query`) at ingestion time or in the worker, with a short timeout, and never fail
  the alert because the snapshot is missing.
- The values go through the worker's sanitizer like the rest of `rawPayload`; keep the snapshot small and bounded.
- "Recent errors" needs a source the service exposes (e.g. a bounded error summary endpoint or log query), not raw logs.

## Deferred items

- MongoDB / Debezium
- Kafka
- Hermes or other agent orchestration
- Guardrails
- GitHub PR automation
- investigation backfill for the eight pre-V3 incidents
- field-level validation errors
- Maven wrapper
