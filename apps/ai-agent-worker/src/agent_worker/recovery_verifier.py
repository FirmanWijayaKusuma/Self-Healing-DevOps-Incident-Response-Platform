"""Recovery verification: after a successful RESTART_SERVICE execution, did the incident's alert resolve?

execution_store.finish() stores one `remediation_verifications` row (Flyway V10) per successful restart, in the
same transaction: PENDING with a deadline when the incident came from an alert, else NOT_APPLICABLE. This loop, the
worker's third thread, closes the PENDING rows every VERIFY_INTERVAL_S:

  * alert_receipts says the alert RESOLVED, not later than the deadline -> RECOVERED     (audit REMEDIATION_VERIFIED)
  * the deadline passed without that                                   -> NOT_RECOVERED (REMEDIATION_NOT_RECOVERED)

All state is in PostgreSQL: a worker that was down simply finds the rows later, and comparing resolved_at with the
deadline (not "now") makes the answer the same as if it had been up. Several workers are safe: rows are claimed
with FOR UPDATE SKIP LOCKED and updated WHERE status = 'PENDING', with the audit row in the same transaction.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from agent_worker.execution_store import INSERT_AUDIT, transaction
from agent_worker.persistence import PROPOSAL_ENTITY, DatabaseUnavailableError

log = logging.getLogger(__name__)

VERIFIER_ACTOR = "remediation-verifier"
VERIFY_INTERVAL_S = 15.0
BATCH_SIZE = 50


class VerificationStatus(StrEnum):
    RECOVERED = "RECOVERED"
    NOT_RECOVERED = "NOT_RECOVERED"


AUDIT_ACTIONS = {
    VerificationStatus.RECOVERED: "REMEDIATION_VERIFIED",
    VerificationStatus.NOT_RECOVERED: "REMEDIATION_NOT_RECOVERED",
}


@dataclass(frozen=True)
class Verified:
    execution_id: UUID
    proposal_id: UUID
    incident_id: UUID
    status: VerificationStatus


_DUE = """
    SELECT v.id, v.execution_id, v.incident_id, v.deadline_at, e.proposal_id, e.finished_at, r.resolved_at
    FROM remediation_verifications v
    JOIN remediation_executions e ON e.id = v.execution_id
    LEFT JOIN alert_receipts r ON r.incident_id = v.incident_id
    WHERE v.status = 'PENDING' AND (r.status = 'RESOLVED' OR v.deadline_at <= now())
    ORDER BY v.deadline_at, v.id
    LIMIT %s
    FOR UPDATE OF v SKIP LOCKED
"""

_CLOSE = """
    UPDATE remediation_verifications
    SET status = %s, details = %s, checked_at = now(), updated_at = now()
    WHERE id = %s AND status = 'PENDING'
    RETURNING id
"""


def decide(finished_at: datetime, deadline_at: datetime,
           resolved_at: datetime | None) -> tuple[VerificationStatus, dict[str, Any]]:
    """Status and details of a due verification (alert resolved, or deadline passed)."""
    details: dict[str, Any] = {}
    if resolved_at is not None:
        details["resolvedAt"] = resolved_at.isoformat()
        # Negative when the alert had already resolved before the restart finished: the recovery is real, but
        # the restart may not be what caused it.
        details["secondsAfterExecution"] = round((resolved_at - finished_at).total_seconds(), 1)
        if resolved_at <= deadline_at:
            return VerificationStatus.RECOVERED, details
    details["reason"] = "the alert did not resolve before the deadline"
    details["deadlineAt"] = deadline_at.isoformat()
    return VerificationStatus.NOT_RECOVERED, details


class VerificationRepository(Protocol):
    def verify_due(self) -> list[Verified]: ...


class PostgresVerificationRepository:
    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def verify_due(self) -> list[Verified]:
        """Closes every due verification that no other worker is closing right now, in one transaction."""
        closed: list[Verified] = []
        with transaction(self._pool) as conn, conn.cursor(row_factory=dict_row) as cur:
            for row in cur.execute(_DUE, (BATCH_SIZE,)).fetchall():
                status, details = decide(row["finished_at"], row["deadline_at"], row["resolved_at"])
                if cur.execute(_CLOSE, (status.value, Jsonb(details), row["id"])).fetchone() is None:
                    continue
                cur.execute(INSERT_AUDIT, (
                    row["incident_id"], PROPOSAL_ENTITY, row["proposal_id"], AUDIT_ACTIONS[status], VERIFIER_ACTOR,
                    Jsonb({"executionId": str(row["execution_id"]), **details})))
                closed.append(Verified(row["execution_id"], row["proposal_id"], row["incident_id"], status))
        return closed


class RecoveryVerifier:
    """Runs verify_due() every `interval_s` until `stop` is set. A PostgreSQL outage is logged and waited out: the
    rows stay PENDING. (The two consumers decide when a long outage ends the worker.)"""

    def __init__(self, repository: VerificationRepository, interval_s: float = VERIFY_INTERVAL_S) -> None:
        self._repository = repository
        self._interval_s = interval_s

    def poll_once(self) -> list[Verified]:
        closed = self._repository.verify_due()
        for item in closed:
            level = logging.INFO if item.status is VerificationStatus.RECOVERED else logging.WARNING
            log.log(level, "remediation verification status=%s proposal_id=%s execution_id=%s incident_id=%s",
                    item.status, item.proposal_id, item.execution_id, item.incident_id)
        return closed

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.poll_once()
            except DatabaseUnavailableError as exc:
                log.warning("recovery verification postponed, postgresql unavailable: %s", exc)
            stop.wait(self._interval_s)
