"""Remediation executions in PostgreSQL (table `remediation_executions`, Flyway V6 in apps/core-api).

Exactly-once execution per proposal rests on UNIQUE(proposal_id): the RUNNING row is the claim, and it is
committed (with its EXECUTION_STARTED audit row) BEFORE the executor runs. Whatever happens afterwards, a later
delivery finds that row and never runs the action again:

  * SUCCEEDED / FAILED  -> nothing to do (duplicate event);
  * RUNNING             -> the earlier worker died mid-execution: the row becomes FAILED with
                           "interrupted; manual review required" (audit EXECUTION_FAILED), the action is NOT re-run.

A successful RESTART_SERVICE also gets its recovery verification (table `remediation_verifications`, V10) in the
transaction that marks it SUCCEEDED; agent_worker.recovery_verifier closes it later.

Real restarts (executor http-restart-v1) have a cooldown per service, checked here against the stored executions,
so it holds across worker restarts and between workers (an advisory lock per service covers check + claim).

Every decision on a proposal (claim, interrupted, refused) is taken in one transaction that holds the proposal's
row lock (SELECT ... FOR UPDATE), so two transactions never decide on the same proposal at the same time. The
consumer additionally holds a Redis lock per proposal for the whole claim -> execute -> finish sequence, so a
RUNNING row it sees really is an abandoned one.

audit_logs rows use entity_type REMEDIATION_PROPOSAL and the proposal id, so an incident's audit log reads as one
timeline: PROPOSED -> APPROVED -> EXECUTION_STARTED -> EXECUTION_SUCCEEDED / EXECUTION_FAILED.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

import psycopg
from psycopg import errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from agent_worker.persistence import PROPOSAL_ENTITY, DatabaseUnavailableError
from agent_worker.remediation import TARGET_SERVICE

EXECUTOR_ACTOR = "remediation-executor"
INTERRUPTED_ERROR = "interrupted; manual review required"
MAX_ERROR_CHARS = 2_000
RESTART_ACTION = "RESTART_SERVICE"
RESTART_EXECUTOR = "http-restart-v1"  # agent_worker.http_restart: the only executor that really restarts something
# Start of the error of a restart that was requested but not confirmed. The service may have restarted, so such a
# FAILED execution counts for the cooldown; a restart that was never requested does not.
RESTART_UNCONFIRMED_PREFIX = "restart requested, not confirmed:"
DEFAULT_VERIFY_TIMEOUT_S = 300.0
REQUIRED_TABLES = (("remediation_proposals", "V5"), ("audit_logs", "V5"), ("remediation_executions", "V6"),
                   ("alert_receipts", "V9"), ("remediation_verifications", "V10"))


class ExecutionStatus(StrEnum):
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class AuditAction(StrEnum):
    STARTED = "EXECUTION_STARTED"
    SUCCEEDED = "EXECUTION_SUCCEEDED"
    FAILED = "EXECUTION_FAILED"
    REFUSED = "EXECUTION_REFUSED"  # not executed: proposal not APPROVED, invalid, or the event does not match it


@dataclass(frozen=True)
class StoredProposal:
    """A remediation_proposals row plus its incident's serviceName (the catalog's targetService)."""

    id: UUID
    incident_id: UUID
    action_type: str
    parameters: dict[str, Any]
    risk_level: str
    status: str
    decided_by: str | None
    service_name: str


class ClaimKind(StrEnum):
    CLAIMED = "claimed"                  # RUNNING row + EXECUTION_STARTED committed: run the executor now
    ALREADY_FINISHED = "already_finished"  # SUCCEEDED/FAILED row exists: duplicate event, nothing to do
    INTERRUPTED = "interrupted"          # stale RUNNING row closed as FAILED (+ audit); the action is not re-run
    COOLDOWN = "cooldown"                # FAILED row + audit committed: same service really restarted too recently
    REFUSED = "refused"                  # EXECUTION_REFUSED audit committed; dead-letter the event, no execution


@dataclass(frozen=True)
class Claim:
    kind: ClaimKind
    execution_id: UUID | None = None
    proposal: StoredProposal | None = None
    status: str | None = None   # existing execution's status (ALREADY_FINISHED)
    reason: str | None = None   # REFUSED, COOLDOWN


# Returns why the proposal must not be executed for this event, or None when it may.
Validator = Callable[[StoredProposal | None], str | None]


class ExecutionRepository(Protocol):
    def claim(self, proposal_id: UUID, event_id: UUID, executor: str, validate: Validator,
              cooldown_s: float = 0) -> Claim: ...

    def finish(self, execution_id: UUID, proposal: StoredProposal, event_id: UUID, executor: str,
               result: dict[str, Any] | None, error: str | None) -> bool: ...

    def check_ready(self) -> None: ...


_LOCK_PROPOSAL = """
    SELECT p.id, p.incident_id, p.action_type, p.parameters, p.risk_level, p.status, p.decided_by,
           i.service_name
    FROM remediation_proposals p JOIN incidents i ON i.id = p.incident_id
    WHERE p.id = %s
    FOR UPDATE OF p
"""

_EXECUTION_OF = "SELECT id, status, event_id, executor FROM remediation_executions WHERE proposal_id = %s"

_INSERT_RUNNING = """
    INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor)
    VALUES (%s, %s, %s, 'RUNNING', %s)
    ON CONFLICT DO NOTHING
    RETURNING id
"""

_FINISH = """
    UPDATE remediation_executions
    SET status = %s, result = %s, error = %s, finished_at = now(), updated_at = now()
    WHERE id = %s AND status = 'RUNNING'
    RETURNING id
"""

# Seconds since the last real restart of a service: confirmed, possibly in progress, interrupted, or requested
# without confirmation. Restarts that were refused before anything happened are left out.
_SECONDS_SINCE_RESTART = """
    SELECT extract(epoch FROM now() - max(coalesce(e.finished_at, e.started_at)))::float8 AS seconds
    FROM remediation_executions e JOIN remediation_proposals p ON p.id = e.proposal_id
    WHERE e.executor = %(executor)s AND p.parameters ->> %(key)s = %(service)s
      AND (e.status IN ('RUNNING', 'SUCCEEDED') OR e.error = %(interrupted)s
           OR starts_with(e.error, %(unconfirmed)s))
"""

_INSERT_VERIFICATION = """
    INSERT INTO remediation_verifications (id, execution_id, incident_id, status, deadline_at)
    VALUES (%(id)s, %(execution_id)s, %(incident_id)s,
            CASE WHEN EXISTS (SELECT 1 FROM alert_receipts WHERE incident_id = %(incident_id)s)
                 THEN 'PENDING' ELSE 'NOT_APPLICABLE' END,
            now() + make_interval(secs => %(timeout_s)s))
"""

INSERT_AUDIT = """
    INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
    VALUES (%s, %s, %s, %s, %s, %s)
"""


@contextmanager
def transaction(pool: ConnectionPool) -> Iterator[psycopg.Connection]:
    """Pool connection; commits on success, rolls back on error. Connectivity problems become retryable."""
    try:
        with pool.connection() as conn:
            yield conn
    except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
        raise DatabaseUnavailableError(f"{type(exc).__name__}: {exc}") from exc
    except errors.UndefinedTable as exc:
        raise DatabaseUnavailableError(
            f"{exc.diag.message_primary}; core-api must apply the Flyway migrations (V5, V6, V9, V10)") from exc


def _cooldown_error(cur: psycopg.Cursor, proposal: StoredProposal, cooldown_s: float) -> str | None:
    service = str(proposal.parameters[TARGET_SERVICE])
    # Held until this claim commits, so two proposals for one service cannot both see "no recent restart".
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"remediation-restart:{service}",))
    # now() is this transaction's start, so a restart claimed while we waited for the lock gives a negative value,
    # which is still inside the cooldown.
    seconds = cur.execute(_SECONDS_SINCE_RESTART, {
        "executor": RESTART_EXECUTOR, "key": TARGET_SERVICE, "service": service,
        "interrupted": INTERRUPTED_ERROR, "unconfirmed": RESTART_UNCONFIRMED_PREFIX}).fetchone()["seconds"]
    if seconds is None or seconds >= cooldown_s:
        return None
    return (f"restart cooldown active: {service} was last restarted {max(seconds, 0):.0f} s ago, "
            f"cooldown is {cooldown_s:g} s; nothing was restarted")


class PostgresExecutionRepository:
    def __init__(self, pool: ConnectionPool, verify_timeout_s: float = DEFAULT_VERIFY_TIMEOUT_S) -> None:
        self._pool = pool
        self._verify_timeout_s = verify_timeout_s

    def _transaction(self) -> AbstractContextManager[psycopg.Connection]:
        return transaction(self._pool)

    def claim(self, proposal_id: UUID, event_id: UUID, executor: str, validate: Validator,
              cooldown_s: float = 0) -> Claim:
        """`cooldown_s` > 0: refuse (a FAILED execution, nothing runs) when the proposal's target service was really
        restarted less than that many seconds ago."""
        with self._transaction() as conn, conn.cursor(row_factory=dict_row) as cur:
            row = cur.execute(_LOCK_PROPOSAL, (proposal_id,)).fetchone()
            proposal = StoredProposal(**row) if row else None

            existing = cur.execute(_EXECUTION_OF, (proposal_id,)).fetchone() if proposal else None
            if existing and existing["status"] != ExecutionStatus.RUNNING:
                return Claim(ClaimKind.ALREADY_FINISHED, existing["id"], proposal, status=existing["status"])
            if existing:
                if not self._close(cur, existing["id"], ExecutionStatus.FAILED, None, INTERRUPTED_ERROR):
                    # finish() of the owning delivery committed in between (it does not take the proposal lock).
                    return Claim(ClaimKind.ALREADY_FINISHED, existing["id"], proposal)
                _audit(cur, proposal, AuditAction.FAILED, {
                    "executionId": str(existing["id"]), "eventId": str(event_id),
                    "claimedByEventId": str(existing["event_id"]), "executor": existing["executor"],
                    "error": INTERRUPTED_ERROR})
                return Claim(ClaimKind.INTERRUPTED, existing["id"], proposal, status=ExecutionStatus.FAILED)

            reason = validate(proposal)
            if reason is None:
                execution_id = uuid.uuid4()
                cooling = _cooldown_error(cur, proposal, cooldown_s) if cooldown_s > 0 else None
                inserted = cur.execute(_INSERT_RUNNING, (execution_id, proposal_id, event_id, executor)).fetchone()
                if inserted and cooling:
                    self._close(cur, execution_id, ExecutionStatus.FAILED, None, cooling)
                    _audit(cur, proposal, AuditAction.FAILED, {
                        "executionId": str(execution_id), "eventId": str(event_id), "executor": executor,
                        "actionType": proposal.action_type, "error": cooling})
                    return Claim(ClaimKind.COOLDOWN, execution_id, proposal, status=ExecutionStatus.FAILED,
                                 reason=cooling)
                if inserted:
                    _audit(cur, proposal, AuditAction.STARTED, {
                        "executionId": str(execution_id), "eventId": str(event_id), "executor": executor,
                        "actionType": proposal.action_type, "parameters": proposal.parameters})
                    return Claim(ClaimKind.CLAIMED, execution_id, proposal)
                # Only UNIQUE(event_id) can conflict here (proposal_id was checked under the row lock).
                reason = "eventId already claimed the execution of another proposal"

            _audit(cur, proposal, AuditAction.REFUSED, {"eventId": str(event_id), "reason": reason},
                   proposal_id=proposal_id)
            return Claim(ClaimKind.REFUSED, proposal=proposal, reason=reason)

    def finish(self, execution_id: UUID, proposal: StoredProposal, event_id: UUID, executor: str,
               result: dict[str, Any] | None, error: str | None) -> bool:
        """RUNNING -> SUCCEEDED (result) or FAILED (error), with its audit row, in one transaction. False when the
        row was no longer RUNNING (closed as interrupted by another delivery); nothing is written then.
        A successful restart gets its recovery verification here too (see the module docstring)."""
        status = ExecutionStatus.FAILED if error is not None else ExecutionStatus.SUCCEEDED
        with self._transaction() as conn, conn.cursor() as cur:
            if not self._close(cur, execution_id, status, result, error):
                return False
            details: dict[str, Any] = {"executionId": str(execution_id), "eventId": str(event_id),
                                       "executor": executor, "actionType": proposal.action_type}
            details.update({"error": _truncate(error)} if error is not None else {"result": result})
            _audit(cur, proposal,
                   AuditAction.FAILED if status is ExecutionStatus.FAILED else AuditAction.SUCCEEDED, details)
            if status is ExecutionStatus.SUCCEEDED and proposal.action_type == RESTART_ACTION:
                cur.execute(_INSERT_VERIFICATION, {
                    "id": uuid.uuid4(), "execution_id": execution_id, "incident_id": proposal.incident_id,
                    "timeout_s": self._verify_timeout_s})
            return True

    @staticmethod
    def _close(cur: psycopg.Cursor, execution_id: UUID, status: ExecutionStatus, result: dict[str, Any] | None,
               error: str | None) -> bool:
        row = cur.execute(_FINISH, (status.value, Jsonb(result) if result is not None else None,
                                    _truncate(error), execution_id)).fetchone()
        return row is not None

    def check_ready(self) -> None:
        with self._transaction() as conn:
            missing = [(table, version) for table, version in REQUIRED_TABLES
                       if not conn.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",)).fetchone()[0]]
        if missing:
            tables = ", ".join(f"'{table}' ({version})" for table, version in missing)
            raise DatabaseUnavailableError(
                f"table(s) {tables} do not exist yet; start core-api once so Flyway applies the migrations")


def _truncate(error: str | None) -> str | None:
    if error is None:
        return None
    return (error.strip() or "unknown error")[:MAX_ERROR_CHARS]


def _audit(cur: psycopg.Cursor, proposal: StoredProposal | None, action: AuditAction, details: dict[str, Any],
           proposal_id: UUID | None = None) -> None:
    # Unknown proposal: no incident to attach to (audit_logs.incident_id is nullable), entity = the event's id.
    cur.execute(INSERT_AUDIT, (proposal.incident_id if proposal else None, PROPOSAL_ENTITY,
                                proposal.id if proposal else proposal_id, action.value, EXECUTOR_ACTOR,
                                Jsonb(details)))
