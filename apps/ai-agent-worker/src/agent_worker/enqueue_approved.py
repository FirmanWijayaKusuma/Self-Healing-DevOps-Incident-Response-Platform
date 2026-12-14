"""Queue remediation.approved for APPROVED proposals that have neither an execution nor an outbox event,
e.g. proposals approved before Task 005b, when approving did not write the event yet.

    python -m agent_worker.enqueue_approved            # dry-run (default): list the proposals, write nothing
    python -m agent_worker.enqueue_approved --apply    # write one outbox event + one audit row per proposal

Rules:
  * The event goes through core-api's transactional outbox (table outbox_events), never straight to Redis:
    core-api's OutboxPublisher publishes it to the stream remediation.approved like any other event.
  * The row is the exact envelope core-api writes on approval (RemediationEvents.approved): eventType
    remediation.approved, aggregateType remediation_proposal, payload proposalId, incidentId, actionType,
    parameters, riskLevel, approvedBy, approvedAt (= decided_at).
  * Idempotent: the eventId is UUID5(ENQUEUE_NAMESPACE, proposal_id), stable across runs, and each proposal is
    re-checked under its row lock in its own transaction (still APPROVED, still no execution, still no
    remediation.approved outbox row). Re-running --apply, even concurrently, queues nothing twice.
  * One audit_logs row per queued proposal: action EXECUTION_ENQUEUED, actor "enqueue-approved".
  * Exit code: 0 when nothing failed, 1 otherwise (or when PostgreSQL is unavailable).

Why here and not in core-api: it is a one-off operator command with a dry-run, like agent_worker.backfill, and
it needs no HTTP endpoint (core-api has no authentication yet, so an endpoint that queues executions would be
open to anyone). The cost is a second writer of the envelope format; tests/test_enqueue_approved.py pins it to
core-api's Java record and parses the written row with the executor's own event parser.

Connection settings: the worker's POSTGRES_* environment variables.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TextIO
from uuid import UUID

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from agent_worker.config import Settings
from agent_worker.models import REMEDIATION_AGGREGATE, REMEDIATION_APPROVED
from agent_worker.persistence import PROPOSAL_ENTITY, DatabaseUnavailableError, build_pool

ENQUEUE_ACTOR = "enqueue-approved"
ENQUEUE_AUDIT_ACTION = "EXECUTION_ENQUEUED"
# Fixed forever: changing it would give an already-queued proposal a second eventId.
# Derived once as uuid5(NAMESPACE_URL, "urn:incident-platform:remediation-enqueue-approved").
ENQUEUE_NAMESPACE = UUID("28212172-5faa-584c-8453-3287d0fc53d8")


def enqueue_event_id(proposal_id: UUID) -> UUID:
    return uuid.uuid5(ENQUEUE_NAMESPACE, str(proposal_id))


@dataclass(frozen=True)
class ApprovedProposal:
    id: UUID
    incident_id: UUID
    action_type: str
    parameters: dict[str, Any]
    risk_level: str
    decided_by: str
    decided_at: datetime


_WITHOUT_EVENT = """
    SELECT p.id, p.incident_id, p.action_type, p.parameters, p.risk_level, p.decided_by, p.decided_at
    FROM remediation_proposals p
    WHERE p.status = 'APPROVED'
      AND NOT EXISTS (SELECT 1 FROM remediation_executions e WHERE e.proposal_id = p.id)
      AND NOT EXISTS (SELECT 1 FROM outbox_events o
                      WHERE o.aggregate_id = p.id AND o.event_type = 'remediation.approved')
"""

_LIST = _WITHOUT_EVENT + " ORDER BY p.decided_at, p.id"
_LOCK_ONE = _WITHOUT_EVENT + " AND p.id = %s FOR UPDATE OF p"

_INSERT_OUTBOX = """
    INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type, payload, occurred_at)
    VALUES (%s, %s, %s, %s, %s, %s)
    ON CONFLICT (id) DO NOTHING
    RETURNING id
"""

_INSERT_AUDIT = """
    INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
    VALUES (%s, %s, %s, %s, %s, %s)
"""


def _iso(moment: datetime) -> str:
    """ISO-8601 in UTC with a Z, like core-api's Instant serialization."""
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def envelope_for(proposal: ApprovedProposal, event_id: UUID, occurred_at: datetime) -> dict[str, Any]:
    """The remediation.approved envelope, field for field as core-api's RemediationEvents.approved writes it."""
    return {
        "eventId": str(event_id),
        "eventType": REMEDIATION_APPROVED,
        "occurredAt": _iso(occurred_at),
        "aggregateType": REMEDIATION_AGGREGATE,
        "aggregateId": str(proposal.id),
        "payload": {
            "proposalId": str(proposal.id),
            "incidentId": str(proposal.incident_id),
            "actionType": proposal.action_type,
            "parameters": proposal.parameters,
            "riskLevel": proposal.risk_level,
            "approvedBy": proposal.decided_by,
            "approvedAt": _iso(proposal.decided_at),
        },
    }


class PostgresApprovedProposals:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    @contextmanager
    def _cursor(self) -> Iterator[psycopg.Cursor]:
        """One transaction (commit on success). Connectivity problems and a missing schema become retryable."""
        try:
            with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
                yield cur
        except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
            raise DatabaseUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        except errors.UndefinedTable as exc:
            raise DatabaseUnavailableError(
                f"{exc.diag.message_primary}; core-api must apply the Flyway migrations (V5, V6)") from exc

    def without_event(self) -> list[ApprovedProposal]:
        with self._cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            return [ApprovedProposal(**row) for row in cur.execute(_LIST).fetchall()]

    def enqueue(self, proposal_id: UUID, now: datetime) -> UUID | None:
        """Outbox event + audit row in one transaction. None when the proposal no longer qualifies."""
        with self._cursor() as cur:
            row = cur.execute(_LOCK_ONE, (proposal_id,)).fetchone()
            if row is None:
                return None
            proposal = ApprovedProposal(**row)
            event_id = enqueue_event_id(proposal.id)
            inserted = cur.execute(_INSERT_OUTBOX, (
                event_id, REMEDIATION_AGGREGATE, proposal.id, REMEDIATION_APPROVED,
                Jsonb(envelope_for(proposal, event_id, now)), now)).fetchone()
            if inserted is None:
                return None
            cur.execute(_INSERT_AUDIT, (proposal.incident_id, PROPOSAL_ENTITY, proposal.id, ENQUEUE_AUDIT_ACTION,
                                        ENQUEUE_ACTOR, Jsonb({"eventId": str(event_id),
                                                              "actionType": proposal.action_type,
                                                              "approvedBy": proposal.decided_by})))
            return event_id


@dataclass
class EnqueueSummary:
    candidates: int = 0
    queued: int = 0
    skipped: int = 0   # no longer qualified when its turn came (queued or executed meanwhile)
    failed: int = 0
    failures: list[tuple[UUID, str]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failed == 0


def _print_table(proposals: list[ApprovedProposal], out: TextIO) -> None:
    print(f"{'PROPOSAL_ID':<36}  {'ACTION':<19}  {'RISK':<6}  {'APPROVED_BY':<20}  APPROVED_AT", file=out)
    for p in proposals:
        print(f"{p.id!s:<36}  {p.action_type:<19}  {p.risk_level:<6}  {p.decided_by[:20]:<20}  "
              f"{_iso(p.decided_at)}", file=out)


def dry_run(source: PostgresApprovedProposals, out: TextIO = sys.stdout) -> int:
    proposals = source.without_event()
    print("DRY RUN: nothing is written. Re-run with --apply to queue remediation.approved through the outbox.",
          file=out)
    print(f"approved proposals without execution and without remediation.approved event: {len(proposals)}",
          file=out)
    if proposals:
        _print_table(proposals, out)
    return 0


def apply(source: PostgresApprovedProposals, out: TextIO = sys.stdout,
          clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> EnqueueSummary:
    proposals = source.without_event()
    summary = EnqueueSummary(candidates=len(proposals))
    print(f"APPLY: {len(proposals)} approved proposal(s) to queue", file=out)
    for proposal in proposals:
        try:
            event_id = source.enqueue(proposal.id, clock())  # own transaction per proposal
        except DatabaseUnavailableError as exc:
            summary.failed += 1
            summary.failures.append((proposal.id, str(exc)))
            print(f"FAILED   {proposal.id}  postgresql unavailable, stopping: {exc}", file=out)
            break
        except psycopg.Error as exc:
            summary.failed += 1
            summary.failures.append((proposal.id, f"{type(exc).__name__}: {exc}"))
            print(f"FAILED   {proposal.id}  {type(exc).__name__}: {exc}", file=out)
            continue
        if event_id is None:
            summary.skipped += 1
            print(f"SKIPPED  {proposal.id}  no longer qualifies (queued or executed meanwhile)", file=out)
        else:
            summary.queued += 1
            print(f"QUEUED   {proposal.id}  event_id={event_id}  {proposal.action_type}", file=out)
    print(f"summary: queued={summary.queued} skipped={summary.skipped} failed={summary.failed}", file=out)
    return summary


def main(argv: list[str] | None = None, out: TextIO = sys.stdout) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent_worker.enqueue_approved",
        description="Queue remediation.approved (through core-api's outbox) for APPROVED proposals that have "
                    "neither an execution nor an event. Dry-run by default.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="write the outbox events and audit rows (default: dry-run, read-only)")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    pool = build_pool(settings)
    try:
        source = PostgresApprovedProposals(pool)
        if not args.apply:
            return dry_run(source, out)
        return 0 if apply(source, out).ok else 1
    except DatabaseUnavailableError as exc:
        print(f"error: postgresql unavailable: {exc}", file=sys.stderr)
        return 1
    finally:
        pool.close()


if __name__ == "__main__":
    sys.exit(main())
