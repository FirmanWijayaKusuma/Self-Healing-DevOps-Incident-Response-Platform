# Claude Code Task 001

## Objective

Create the first runnable vertical slice of the Incident Platform:

- Spring Boot application using Maven
- PostgreSQL service in Docker Compose
- Health check endpoint
- `POST /api/v1/incidents`
- `GET /api/v1/incidents/{id}`
- PostgreSQL persistence for incidents
- Basic automated tests

## Constraints

- Use the installed LTS Java version.
- Use Spring Web, Spring Data JPA, PostgreSQL driver, Flyway, and Spring Boot Actuator.
- Use UUID for incident IDs.
- Use environment variables for database configuration.
- Do not add Redis, Kafka, MongoDB, Debezium, LiteLLM, or AI logic yet.
- Do not commit changes.
- Do not delete or overwrite unrelated files.

## Suggested repository layout

```text
apps/core-api/
  pom.xml
  src/main/java/com/incidentplatform/core/
  src/main/resources/application.yml
  src/main/resources/db/migration/
  src/test/java/com/incidentplatform/core/
infra/docker-compose.yml
```

## Acceptance criteria

1. `docker compose -f infra/docker-compose.yml up -d --wait` starts PostgreSQL.
2. The Spring Boot application starts with environment-based database settings.
3. `GET /actuator/health` returns HTTP 200.
4. A valid POST creates an incident and returns HTTP 201 with its UUID.
5. A GET returns the created incident.
6. Unknown incident IDs return HTTP 404 with a simple JSON error response.
7. Tests cover creation, retrieval, validation, and not-found behavior.
8. The README explains how to run the database, application, and tests.

## Required final report

Report:

- files created or modified
- commands executed
- test results
- any blocker or decision that needs Codex review
