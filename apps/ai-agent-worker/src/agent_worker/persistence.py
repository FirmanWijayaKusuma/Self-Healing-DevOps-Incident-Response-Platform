"""Durable investigation storage in PostgreSQL (table `investigations`, Flyway V3 in apps/core-api).

PostgreSQL is the source of truth for idempotency: the UNIQUE(event_id) constraint guarantees that
a duplicate event never creates a second investigation, whatever happens in Redis.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Protocol
from uuid import UUID

import psycopg
from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from agent_worker.config import Settings
from agent_worker.models import InvalidEventError
from agent_worker.processor import InvestigationResult


class DatabaseUnavailableError(RuntimeError):
    """PostgreSQL cannot be used right now (down, timeout, schema not migrated). Retryable."""


class UnstorableInvestigationError(InvalidEventError):
    """The database permanently refuses this investigation (e.g. its incident does not exist). Not retried."""


class InvestigationStatus(StrEnum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class SaveResult(StrEnum):
    CREATED = "created"
    ALREADY_EXISTS = "already_exists"  # the event (or the incident) already has an investigation


@dataclass(frozen=True)
class InvestigationRecord:
    """One row of `investigations`. Field names follow the column names."""

    id: UUID
    incident_id: UUID
    event_id: UUID
    status: InvestigationStatus
    summary: str
    root_cause: str | None
    confidence: Decimal | None
    recommended_actions: tuple[str, ...]
    priority: str | None
    category: str | None
    processor_version: str

    @classmethod
    def completed(cls, result: InvestigationResult) -> InvestigationRecord:
        # The placeholder does not assess a root cause or a confidence: both stay NULL ("not assessed").
        # The AI processor sets both; confidence is stored with 3 decimals (NUMERIC(4,3)).
        confidence = None
        if result.confidence is not None:
            confidence = Decimal(str(result.confidence)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return cls(
            id=uuid.uuid4(),
            incident_id=result.incident_id,
            event_id=result.event_id,
            status=InvestigationStatus.COMPLETED,
            summary=result.summary,
            root_cause=result.root_cause,
            confidence=confidence,
            recommended_actions=result.recommended_actions,
            priority=result.priority,
            category=result.category,
            processor_version=result.processor,
        )

    @classmethod
    def failed(cls, *, incident_id: UUID, event_id: UUID, attempts: int, reason: str,
               processor_version: str) -> InvestigationRecord:
        """Terminal failure after the retry budget. Saved with ON CONFLICT DO NOTHING like any record,
        so it can never replace an existing (e.g. COMPLETED) investigation."""
        return cls(
            id=uuid.uuid4(),
            incident_id=incident_id,
            event_id=event_id,
            status=InvestigationStatus.FAILED,
            summary=f"Investigation failed after {attempts} attempt(s): {reason[:500]}",
            root_cause=None,
            confidence=None,
            recommended_actions=("Inspect the dead-lettered event and the worker logs",
                                 "Triage the incident manually"),
            priority=None,
            category=None,
            processor_version=processor_version,
        )


class InvestigationRepository(Protocol):
    def exists_for_event(self, event_id: UUID) -> bool: ...

    def save(self, record: InvestigationRecord) -> SaveResult: ...

    def check_ready(self) -> None:
        """Raises DatabaseUnavailableError unless the database is reachable and migrated."""
        ...


_INSERT = """
    INSERT INTO investigations
        (id, incident_id, event_id, status, summary, root_cause, confidence, recommended_actions,
         priority, category, processor_version)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT DO NOTHING
    RETURNING id
"""


class PostgresInvestigationRepository:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection]:
        """Pool connection; the transaction commits on success. Connectivity problems become retryable."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise DatabaseUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        except errors.UndefinedTable as exc:
            raise DatabaseUnavailableError(
                "table 'investigations' does not exist; core-api must apply Flyway migration V3") from exc

    def exists_for_event(self, event_id: UUID) -> bool:
        with self._connection() as conn:
            row = conn.execute("SELECT 1 FROM investigations WHERE event_id = %s", (event_id,)).fetchone()
            return row is not None

    def save(self, record: InvestigationRecord) -> SaveResult:
        params = (
            record.id, record.incident_id, record.event_id, record.status.value, record.summary,
            record.root_cause, record.confidence, Jsonb(list(record.recommended_actions)),
            record.priority, record.category, record.processor_version,
        )
        try:
            with self._connection() as conn:
                inserted = conn.execute(_INSERT, params).fetchone()
        except errors.ForeignKeyViolation as exc:
            raise UnstorableInvestigationError(
                f"incident {record.incident_id} does not exist in PostgreSQL") from exc
        except (errors.IntegrityError, errors.DataError) as exc:
            raise UnstorableInvestigationError(f"investigation rejected by database: {exc}") from exc
        return SaveResult.CREATED if inserted is not None else SaveResult.ALREADY_EXISTS

    def check_ready(self) -> None:
        with self._connection() as conn:
            row = conn.execute("SELECT to_regclass('public.investigations') IS NOT NULL").fetchone()
        if not row or not row[0]:
            raise DatabaseUnavailableError(
                "table 'investigations' does not exist yet; start core-api once so Flyway applies V3")


def build_pool(settings: Settings) -> ConnectionPool:
    """Small pool; opened without waiting so an unavailable database does not block startup."""
    pool = ConnectionPool(
        settings.postgres_conninfo,
        min_size=1,
        max_size=2,
        open=False,
        timeout=settings.postgres_connect_timeout_s,
        check=ConnectionPool.check_connection,
        name="ai-agent-worker",
    )
    pool.open(wait=False)
    return pool
