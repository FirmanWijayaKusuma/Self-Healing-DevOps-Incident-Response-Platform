"""Backfill investigations for incidents that have none (e.g. created before Flyway V3).

    python -m agent_worker.backfill            # dry-run (default): list incidents, write nothing
    python -m agent_worker.backfill --apply    # create the missing investigations

Rules:
  * Only incidents without an investigation are processed; an existing investigation is never
    overwritten (`INSERT ... ON CONFLICT DO NOTHING` through PostgresInvestigationRepository).
  * The processor is always the deterministic placeholder (`deterministic-placeholder-v1`), never Gemini.
  * The event_id is synthetic and stable: UUID5(BACKFILL_NAMESPACE, incident_id). It never collides
    with real outbox event IDs (random UUID4) and is identical on every run, so re-running is safe.
  * Every incident is saved in its own transaction; one failure does not stop or roll back the others.
  * Exit code: 0 when nothing failed, 1 otherwise (or when PostgreSQL is unavailable).

Connection settings: the worker's POSTGRES_* environment variables.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TextIO
from uuid import UUID

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout

from agent_worker.config import Settings
from agent_worker.models import INCIDENT_CREATED, EventEnvelope, IncidentCreatedEvent, to_incident_created
from agent_worker.persistence import (
    DatabaseUnavailableError,
    InvestigationRecord,
    InvestigationRepository,
    PostgresInvestigationRepository,
    SaveResult,
    build_pool,
)
from agent_worker.processor import PROCESSOR_NAME, InvestigationProcessor, PlaceholderInvestigationProcessor

# Fixed forever: changing it would give already-backfilled incidents a different event_id.
# Derived once as uuid5(NAMESPACE_URL, "urn:incident-platform:investigation-backfill").
BACKFILL_NAMESPACE = UUID("19bbb7b0-6502-59cf-a32c-1aba8d636357")


def synthetic_event_id(incident_id: UUID) -> UUID:
    return uuid.uuid5(BACKFILL_NAMESPACE, str(incident_id))


@dataclass(frozen=True)
class IncidentRow:
    id: UUID
    source: str
    service_name: str
    severity: str
    title: str
    status: str
    raw_payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class Coverage:
    total: int
    with_investigation: int

    @property
    def without_investigation(self) -> int:
        return self.total - self.with_investigation


_WITHOUT_INVESTIGATION = """
    SELECT i.id, i.source, i.service_name, i.severity, i.title, i.status, i.raw_payload, i.created_at
    FROM incidents i
    WHERE NOT EXISTS (SELECT 1 FROM investigations v WHERE v.incident_id = i.id)
    ORDER BY i.created_at, i.id
"""

_COVERAGE = """
    SELECT count(*) AS total, count(v.id) AS with_investigation
    FROM incidents i LEFT JOIN investigations v ON v.incident_id = i.id
"""


class PostgresIncidentSource:
    """Read-only queries over incidents. Each runs in a READ ONLY transaction."""

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def _read(self, sql: str) -> list[dict[str, Any]]:
        try:
            with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                return cur.execute(sql).fetchall()
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise DatabaseUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        except errors.UndefinedTable as exc:
            raise DatabaseUnavailableError(
                "table 'investigations' does not exist; core-api must apply Flyway migration V3") from exc

    def coverage(self) -> Coverage:
        [row] = self._read(_COVERAGE)
        return Coverage(total=row["total"], with_investigation=row["with_investigation"])

    def without_investigation(self) -> list[IncidentRow]:
        return [IncidentRow(**row) for row in self._read(_WITHOUT_INVESTIGATION)]


def to_event(incident: IncidentRow) -> IncidentCreatedEvent:
    """Rebuilds the incident.created event core-api would have published, with the synthetic event_id.

    Goes through the same validation as a real stream entry, so the processor input is identical.
    """
    created_at = incident.created_at.isoformat()
    envelope = EventEnvelope.model_validate({
        "eventId": str(synthetic_event_id(incident.id)),
        "eventType": INCIDENT_CREATED,
        "occurredAt": created_at,
        "aggregateType": "incident",
        "aggregateId": str(incident.id),
        "payload": {
            "incidentId": str(incident.id),
            "source": incident.source,
            "serviceName": incident.service_name,
            "severity": incident.severity,
            "title": incident.title,
            "status": incident.status,
            "createdAt": created_at,
            "rawPayload": incident.raw_payload,
        },
    })
    return to_incident_created(envelope)


@dataclass
class BackfillSummary:
    candidates: int = 0
    succeeded: int = 0
    skipped: int = 0     # got an investigation between listing and insert (e.g. from the worker)
    failed: int = 0
    not_attempted: int = 0  # left over after PostgreSQL became unavailable
    failures: list[tuple[UUID, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.not_attempted == 0


def _print_table(incidents: list[IncidentRow], out: TextIO) -> None:
    print(f"{'INCIDENT_ID':<36}  {'SERVICE':<20}  {'SEVERITY':<8}  CREATED_AT", file=out)
    for incident in incidents:
        print(f"{incident.id!s:<36}  {incident.service_name[:20]:<20}  {incident.severity:<8}  "
              f"{incident.created_at.isoformat()}", file=out)


def dry_run(source: PostgresIncidentSource, out: TextIO = sys.stdout) -> int:
    coverage = source.coverage()
    incidents = source.without_investigation()
    print("DRY RUN: nothing is written. Re-run with --apply to create the missing investigations.", file=out)
    print(f"incidents: {coverage.total} total, {coverage.with_investigation} with investigation, "
          f"{len(incidents)} without investigation", file=out)
    if incidents:
        _print_table(incidents, out)
    return 0


def apply(
    source: PostgresIncidentSource,
    repository: InvestigationRepository,
    processor: InvestigationProcessor,
    out: TextIO = sys.stdout,
) -> BackfillSummary:
    incidents = source.without_investigation()
    summary = BackfillSummary(candidates=len(incidents))
    print(f"APPLY: {len(incidents)} incident(s) without investigation, processor {PROCESSOR_NAME}", file=out)

    for position, incident in enumerate(incidents):
        try:
            result = processor.process(to_event(incident))
            saved = repository.save(InvestigationRecord.completed(result))   # own transaction per incident
        except DatabaseUnavailableError as exc:
            summary.failed += 1
            summary.not_attempted = len(incidents) - position - 1
            summary.failures.append((incident.id, str(exc)))
            print(f"FAILED   {incident.id}  postgresql unavailable, stopping: {exc}", file=out)
            break
        except Exception as exc:  # one bad incident must not stop the others
            summary.failed += 1
            summary.failures.append((incident.id, f"{type(exc).__name__}: {exc}"))
            print(f"FAILED   {incident.id}  {type(exc).__name__}: {exc}", file=out)
            continue

        if saved is SaveResult.CREATED:
            summary.succeeded += 1
            print(f"CREATED  {incident.id}  event_id={result.event_id}  {result.priority} {result.category}",
                  file=out)
        else:
            summary.skipped += 1
            print(f"SKIPPED  {incident.id}  already has an investigation (left untouched)", file=out)

    line = f"summary: succeeded={summary.succeeded} skipped={summary.skipped} failed={summary.failed}"
    if summary.not_attempted:
        line += f" not_attempted={summary.not_attempted}"
    print(line, file=out)
    return summary


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent_worker.backfill",
        description="Create placeholder investigations for incidents that have none. Dry-run by default.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="write the missing investigations (default: dry-run, read-only)")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    pool = build_pool(settings)
    try:
        source = PostgresIncidentSource(pool)
        if not args.apply:
            return dry_run(source, out)
        summary = apply(source, PostgresInvestigationRepository(pool), PlaceholderInvestigationProcessor(), out)
        return 0 if summary.ok else 1
    except DatabaseUnavailableError as exc:
        print(f"error: postgresql unavailable: {exc}", file=sys.stderr)
        return 1
    finally:
        pool.close()


if __name__ == "__main__":
    sys.exit(main())
