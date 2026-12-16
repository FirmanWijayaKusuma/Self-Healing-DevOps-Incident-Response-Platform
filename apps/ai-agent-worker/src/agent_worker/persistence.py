"""Durable investigation storage in PostgreSQL (table `investigations`, Flyway V3 and V11 in apps/core-api).

PostgreSQL is the source of truth for idempotency: the UNIQUE(event_id) constraint guarantees that
a duplicate event never creates a second investigation, whatever happens in Redis.

Remediation proposals (table `remediation_proposals`, Flyway V5) and one `audit_logs` row per proposal are
written in the same transaction as their investigation, and only when that investigation was created: a
retried or duplicate event therefore never adds proposals, and a failing proposal insert rolls the
investigation back too (nothing half-stored).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

import psycopg
from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from agent_worker.config import Settings
from agent_worker.models import InvalidEventError
from agent_worker.processor import InvestigationResult
from agent_worker.remediation import ProposedAction

AUDIT_ACTOR = "ai-agent-worker"
PROPOSAL_ENTITY = "REMEDIATION_PROPOSAL"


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
class ProposalRecord:
    """One row of `remediation_proposals` (status PROPOSED; expires_at is set by the repository)."""

    id: UUID
    action_type: str
    risk_level: str
    parameters: dict
    rationale: str

    @classmethod
    def of(cls, proposal: ProposedAction) -> ProposalRecord:
        return cls(id=uuid.uuid4(), action_type=proposal.action_type, risk_level=proposal.risk_level.value,
                   parameters=dict(proposal.parameters), rationale=proposal.rationale)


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
    proposals: tuple[ProposalRecord, ...] = ()
    evidence: dict[str, Any] | None = None  # the metric snapshot the AI received; None -> SQL NULL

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
            proposals=tuple(ProposalRecord.of(proposal) for proposal in result.proposed_actions),
            evidence=result.evidence,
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
         priority, category, processor_version, evidence)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT DO NOTHING
    RETURNING id
"""

_INSERT_PROPOSAL = """
    INSERT INTO remediation_proposals
        (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status, expires_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s, 'PROPOSED', now() + make_interval(hours => %s))
    ON CONFLICT (investigation_id, action_type) DO NOTHING
    RETURNING id
"""

_INSERT_AUDIT = """
    INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
    VALUES (%s, %s, %s, 'PROPOSED', %s, %s)
"""

REQUIRED_TABLES = (("investigations", "V3"), ("remediation_proposals", "V5"), ("audit_logs", "V5"))
_HAS_EVIDENCE = """
    SELECT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = 'investigations' AND column_name = 'evidence')
"""


class PostgresInvestigationRepository:
    def __init__(self, pool: ConnectionPool, proposal_ttl_hours: int = 24) -> None:
        self._pool = pool
        self._proposal_ttl_hours = proposal_ttl_hours

    @contextmanager
    def _connection(self) -> Iterator[psycopg.Connection]:
        """Pool connection; the transaction commits on success. Connectivity problems become retryable."""
        try:
            with self._pool.connection() as conn:
                yield conn
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise DatabaseUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        except (errors.UndefinedTable, errors.UndefinedColumn) as exc:
            raise DatabaseUnavailableError(
                f"{exc.diag.message_primary}; core-api must apply the Flyway migrations (V3, V5, V11)") from exc

    def exists_for_event(self, event_id: UUID) -> bool:
        with self._connection() as conn:
            row = conn.execute("SELECT 1 FROM investigations WHERE event_id = %s", (event_id,)).fetchone()
            return row is not None

    def save(self, record: InvestigationRecord) -> SaveResult:
        params = (
            record.id, record.incident_id, record.event_id, record.status.value, record.summary,
            record.root_cause, record.confidence, Jsonb(list(record.recommended_actions)),
            record.priority, record.category, record.processor_version,
            None if record.evidence is None else Jsonb(record.evidence),
        )
        try:
            with self._connection() as conn:
                inserted = conn.execute(_INSERT, params).fetchone()
                if inserted is not None:
                    self._insert_proposals(conn, record)
        except errors.ForeignKeyViolation as exc:
            raise UnstorableInvestigationError(
                f"incident {record.incident_id} does not exist in PostgreSQL") from exc
        except (errors.IntegrityError, errors.DataError) as exc:
            raise UnstorableInvestigationError(f"investigation rejected by database: {exc}") from exc
        return SaveResult.CREATED if inserted is not None else SaveResult.ALREADY_EXISTS

    def _insert_proposals(self, conn: psycopg.Connection, record: InvestigationRecord) -> None:
        """Same transaction as the investigation. ON CONFLICT: an action is proposed once per investigation."""
        for proposal in record.proposals:
            row = conn.execute(_INSERT_PROPOSAL, (
                proposal.id, record.incident_id, record.id, proposal.action_type, Jsonb(proposal.parameters),
                proposal.risk_level, proposal.rationale, self._proposal_ttl_hours)).fetchone()
            if row is None:
                continue
            details = {"actionType": proposal.action_type, "riskLevel": proposal.risk_level,
                       "parameters": proposal.parameters, "investigationId": str(record.id),
                       "eventId": str(record.event_id), "processorVersion": record.processor_version}
            conn.execute(_INSERT_AUDIT, (record.incident_id, PROPOSAL_ENTITY, proposal.id, AUDIT_ACTOR,
                                         Jsonb(details)))

    def check_ready(self) -> None:
        with self._connection() as conn:
            missing = [(table, version) for table, version in REQUIRED_TABLES
                       if not conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)).fetchone()[0]]
            has_evidence = conn.execute(_HAS_EVIDENCE).fetchone()[0]
        if missing:
            tables = ", ".join(f"'{table}' ({version})" for table, version in missing)
            raise DatabaseUnavailableError(
                f"table(s) {tables} do not exist yet; start core-api once so Flyway applies the migrations")
        if not has_evidence:
            raise DatabaseUnavailableError("column 'investigations.evidence' (V11) does not exist yet; start the current "
                                           "core-api once so Flyway applies the migrations")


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
