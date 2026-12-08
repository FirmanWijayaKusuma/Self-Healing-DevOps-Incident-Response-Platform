# Incident Platform

## Project goal

Build a Self-Healing DevOps & Incident Response Platform.

## Initial technology choices

- Spring Boot + Maven for the core API
- PostgreSQL for relational data
- Python for the AI worker
- Redis Streams as the initial event broker
- Docker Compose for local development

## Collaboration rules

- Codex owns architecture, task breakdown, review, and validation.
- Claude Code owns implementation of the explicitly assigned task.
- Do not edit the same files concurrently.
- Do not delete user files or run destructive commands without confirmation.
- Do not commit unless explicitly requested.
- Keep each change small and testable.
