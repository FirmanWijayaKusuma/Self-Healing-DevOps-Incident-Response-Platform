# Claude Code Task 003

## Working directory

Work only in:

`C:\\kerjaan\\Self-Healing DevOps & Incident Response Platform`

Read `AGENTS.md`, `CLAUDE.md`, `README.md`, `docs/architecture.md`, and
`work/claude-report.md` before starting.

## Objective

Create the first Python worker slice that consumes `incident.created` events
from Redis Streams. This task is about reliable event consumption only; do not
add real AI or external LLM calls yet.

## Required structure

```text
apps/ai-agent-worker/
├── pyproject.toml
├── README.md
├── src/agent_worker/
│   ├── __init__.py
│   ├── config.py
│   ├── models.py
│   ├── redis_consumer.py
│   ├── processor.py
│   └── main.py
└── tests/
    ├── test_models.py
    ├── test_processor.py
    └── test_redis_consumer.py
```

## Required behavior

1. Connect to Redis using `REDIS_HOST` and `REDIS_PORT` environment variables.
2. Consume from stream `incident.created`.
3. Use consumer group `incident-investigators`.
4. Use a configurable consumer name.
5. Parse and validate the event envelope: `eventId`, `eventType`,
   `occurredAt`, `aggregateType`, `aggregateId`, and `payload`.
6. Reject unsupported event types without crashing the worker.
7. Process a valid event through a deterministic placeholder processor that
   returns a structured investigation result. Do not call an LLM.
8. Make processing idempotent using `eventId`.
9. Acknowledge the Redis message only after successful processing.
10. Leave the message pending when processing fails so it can be retried.
11. Handle Redis connection loss with bounded retry/backoff and clear logs.
12. Support graceful shutdown on SIGINT/SIGTERM.

## Scope boundary

- Do not add LiteLLM, Hermes, Guardrails, OpenAI, Anthropic, or any external
  model call.
- Do not add PostgreSQL persistence for investigations yet.
- Do not modify existing Java source, migrations, or API behavior.
- Do not modify `graphify-out/`.
- Do not commit.

## Docker integration

Add a minimal `apps/ai-agent-worker/Dockerfile` and add an
`ai-agent-worker` service to `infra/docker-compose.yml` only if this can be
done without changing the existing PostgreSQL/Redis behavior. The service may
run the worker in placeholder mode.

## Tests

Tests must cover:

- event envelope validation
- deterministic placeholder processing
- duplicate `eventId` does not process twice
- successful processing acknowledges the message
- failed processing does not acknowledge the message
- unsupported event types are handled safely

Use a fake/in-memory Redis test double or an isolated Redis test container.
Do not require a running production stack for unit tests.

## Documentation

Update `README.md` and `docs/architecture.md` with the Python worker flow,
consumer group name, idempotency rule, and the fact that AI processing is still
a placeholder.

## Validation

Run the existing Java tests and Python tests. Also validate Compose with:

`docker compose -f infra/docker-compose.yml config -q`

Run Java tests from `apps/core-api` with `mvn -B test`, and Python tests from
`apps/ai-agent-worker` with `python -m pytest`.

## Final report

Update `work/claude-report.md` with changed files, commands, test results,
event-consumer decisions, and blockers.
