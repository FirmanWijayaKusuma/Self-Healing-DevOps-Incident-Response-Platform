"""Task 009 against real PostgreSQL (Testcontainers, Flyway V1..V10): the restart cooldown read from
remediation_executions, and the recovery verification from finish() to the verifier's decision and audit row.
No service is restarted: the "real" executor here is a stub that carries the real executor's name.
"""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_persistence import _docker_available, postgres  # noqa: F401 - module-scoped container fixture
from test_remediation_execution_persistence import (  # noqa: F401 - fixtures
    audit,
    client,
    consumer,
    executions,
    pending,
    pool,
    publish,
    seed_proposal,
    settings,
)

from agent_worker.execution_store import (
    INTERRUPTED_ERROR,
    RESTART_EXECUTOR,
    RESTART_UNCONFIRMED_PREFIX,
    ClaimKind,
    PostgresExecutionRepository,
)
from agent_worker.executor import ExecutionFailedError, SimulatedExecutor
from agent_worker.persistence import DatabaseUnavailableError
from agent_worker.recovery_verifier import (
    VERIFIER_ACTOR,
    PostgresVerificationRepository,
    RecoveryVerifier,
    VerificationStatus,
    decide,
)
from agent_worker.remediation_executor import ExecutionOutcome

pytestmark = pytest.mark.skipif(not _docker_available(), reason="Docker is not available")

COOLDOWN_S = 300.0


class StubRestart(SimulatedExecutor):
    """Routes like a real restart executor (name, cooldown) without any HTTP."""

    name = RESTART_EXECUTOR
    cooldown_s = COOLDOWN_S

    def __init__(self, error: str | None = None) -> None:
        super().__init__()
        self.calls = 0
        self.error = error

    def execute(self, request) -> dict[str, Any]:
        self.calls += 1
        if self.error:
            raise ExecutionFailedError(self.error)
        return {"restarted": True, "targetService": request.parameters["targetService"]}


def sql(conninfo: str, statement: str, parameters: tuple = ()) -> None:
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(statement, parameters)


def verification(conninfo: str, proposal_id: str) -> dict[str, Any] | None:
    with psycopg.connect(conninfo) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        return cur.execute("""SELECT v.* FROM remediation_verifications v
                              JOIN remediation_executions e ON e.id = v.execution_id
                              WHERE e.proposal_id = %s""", (proposal_id,)).fetchone()


def add_receipt(conninfo: str, incident_id: str, resolved_at: datetime | None = None) -> None:
    sql(conninfo, """INSERT INTO alert_receipts (id, fingerprint, starts_at, incident_id, alertname, service_name,
                                                 status, resolved_at)
                     VALUES (%s, %s, now() - interval '5 minutes', %s, 'CheckoutDemoHighErrorRate', 'checkout', %s, %s)
                  """, (uuid.uuid4(), uuid.uuid4().hex, incident_id, "RESOLVED" if resolved_at else "FIRING",
                        resolved_at))


def resolve(conninfo: str, incident_id: str, resolved_at: datetime) -> None:
    sql(conninfo, "UPDATE alert_receipts SET status = 'RESOLVED', resolved_at = %s WHERE incident_id = %s",
        (resolved_at, incident_id))


def restart(conninfo, pool, client, *, alert: bool = True, executor=None) -> dict[str, Any]:  # noqa: F811
    """Seeds and executes one RESTART_SERVICE proposal; returns its payload."""
    payload = seed_proposal(conninfo, "RESTART_SERVICE")
    if alert:
        add_receipt(conninfo, payload["incidentId"])
    publish(client, payload)
    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.SUCCEEDED]
    return payload


def past_execution(conninfo: str, seconds_ago: float, status: str = "SUCCEEDED", error: str | None = None,
                   executor: str = RESTART_EXECUTOR, service: str = "checkout") -> None:
    payload = seed_proposal(conninfo, "RESTART_SERVICE", {"targetService": service})
    moment = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    sql(conninfo, """INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor, result, error,
                                                         started_at, finished_at, created_at)
                     VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (uuid.uuid4(), payload["proposalId"], uuid.uuid4(), status, executor,
         Jsonb({"restarted": True}) if status == "SUCCEEDED" else None, error, moment,
         None if status == "RUNNING" else moment, moment))


# ---- cooldown ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("past", "refused"), [
    ({"seconds_ago": 200}, True),
    ({"seconds_ago": 310}, False),
    ({"seconds_ago": 100, "status": "RUNNING"}, True),
    ({"seconds_ago": 100, "status": "FAILED", "error": f"{RESTART_UNCONFIRMED_PREFIX} timeout"}, True),
    ({"seconds_ago": 100, "status": "FAILED", "error": INTERRUPTED_ERROR}, True),
    # Nothing was restarted in these, so they do not block the next attempt:
    ({"seconds_ago": 100, "status": "FAILED", "error": "restart not performed: checkout refused (HTTP 401)"}, False),
    ({"seconds_ago": 100, "status": "FAILED", "error": "restart cooldown active: checkout was ..."}, False),
    ({"seconds_ago": 100, "executor": "simulated-v1"}, False),
    ({"seconds_ago": 100, "service": "payments"}, False),
])
def test_cooldown_is_decided_from_the_stored_executions(settings, pool, client, past, refused):  # noqa: F811
    past_execution(settings.postgres_conninfo, **past)
    payload = seed_proposal(settings.postgres_conninfo, "RESTART_SERVICE")
    publish(client, payload)
    executor = StubRestart()

    # A new consumer and repository: nothing about the earlier restart is in memory.
    [outcome] = consumer(client, pool, executor).poll_once()

    [row] = executions(settings.postgres_conninfo, payload["proposalId"])
    actions = [action for action, *_ in audit(settings.postgres_conninfo, payload["proposalId"])]
    assert pending(client) == 0
    if refused:
        assert outcome is ExecutionOutcome.COOLDOWN and executor.calls == 0
        assert row["status"] == "FAILED" and row["executor"] == RESTART_EXECUTOR
        assert row["error"].startswith("restart cooldown active: checkout was last restarted ")
        assert "cooldown is 300 s" in row["error"]
        assert actions == ["EXECUTION_FAILED"]
        assert verification(settings.postgres_conninfo, payload["proposalId"]) is None
    else:
        assert outcome is ExecutionOutcome.SUCCEEDED and executor.calls == 1
        assert actions == ["EXECUTION_STARTED", "EXECUTION_SUCCEEDED"]


def test_simulated_restarts_have_no_cooldown(settings, pool, client):  # noqa: F811
    past_execution(settings.postgres_conninfo, seconds_ago=5)
    restart(settings.postgres_conninfo, pool, client)


def test_two_workers_cannot_both_restart_one_service(settings, pool):  # noqa: F811
    """Two approved proposals for one service, claimed at the same moment: the advisory lock lets one through."""
    for _ in range(5):
        sql(settings.postgres_conninfo, "DELETE FROM remediation_executions")
        proposals = [seed_proposal(settings.postgres_conninfo, "RESTART_SERVICE") for _ in range(2)]
        barrier = threading.Barrier(2)
        kinds: list[ClaimKind] = []

        def claim(payload: dict[str, Any], barrier=barrier, kinds=kinds) -> None:
            barrier.wait(5)
            kinds.append(PostgresExecutionRepository(pool).claim(
                uuid.UUID(payload["proposalId"]), uuid.uuid4(), RESTART_EXECUTOR, lambda _: None, COOLDOWN_S).kind)

        threads = [threading.Thread(target=claim, args=(payload,)) for payload in proposals]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(15)
        assert sorted(kinds) == [ClaimKind.CLAIMED, ClaimKind.COOLDOWN]


# ---- verification: created with the execution ----------------------------------------------------------------------


@pytest.mark.parametrize("executor", [SimulatedExecutor, StubRestart])
def test_a_successful_restart_of_an_alert_incident_is_pending(settings, pool, client, executor):  # noqa: F811
    payload = restart(settings.postgres_conninfo, pool, client, executor=executor())
    [execution] = executions(settings.postgres_conninfo, payload["proposalId"])
    row = verification(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "PENDING" and row["checked_at"] is None and row["details"] == {}
    assert row["execution_id"] == execution["id"] and str(row["incident_id"]) == payload["incidentId"]
    assert row["deadline_at"] - execution["finished_at"] == timedelta(seconds=300)


def test_without_an_alert_the_verification_is_not_applicable_for_good(settings, pool, client):  # noqa: F811
    payload = restart(settings.postgres_conninfo, pool, client, alert=False)
    sql(settings.postgres_conninfo, "UPDATE remediation_verifications SET deadline_at = now() - interval '1 hour'")

    assert PostgresVerificationRepository(pool).verify_due() == []

    row = verification(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "NOT_APPLICABLE" and row["checked_at"] is None
    assert len(audit(settings.postgres_conninfo, payload["proposalId"])) == 2  # started, succeeded


def test_other_actions_and_failed_restarts_get_no_verification(settings, pool, client):  # noqa: F811
    other = seed_proposal(settings.postgres_conninfo, "CLEAR_CACHE")
    failed = seed_proposal(settings.postgres_conninfo, "RESTART_SERVICE")
    for payload in (other, failed):
        add_receipt(settings.postgres_conninfo, payload["incidentId"])
        publish(client, payload)
        consumer(client, pool, StubRestart("no") if payload is failed else None).poll_once()
        assert verification(settings.postgres_conninfo, payload["proposalId"]) is None


def test_the_verification_is_part_of_the_success_transaction(settings, pool, client):  # noqa: F811
    """If the verification cannot be stored, the execution is not SUCCEEDED either (and is never run again)."""
    payload = seed_proposal(settings.postgres_conninfo, "RESTART_SERVICE")
    publish(client, payload)
    sql(settings.postgres_conninfo, "ALTER TABLE remediation_verifications RENAME TO hidden")
    executor = StubRestart()
    with pytest.raises(DatabaseUnavailableError, match="V10"):
        consumer(client, pool, executor).poll_once()
    [row] = executions(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "RUNNING"

    sql(settings.postgres_conninfo, "ALTER TABLE hidden RENAME TO remediation_verifications")
    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.INTERRUPTED]
    assert executor.calls == 1


# ---- verification: the verifier --------------------------------------------------------------------------------------


def test_resolved_alert_is_recovered(settings, pool, client):  # noqa: F811
    payload = restart(settings.postgres_conninfo, pool, client)
    verifier = RecoveryVerifier(PostgresVerificationRepository(pool))
    assert verifier.poll_once() == []  # still firing, deadline not reached
    [execution] = executions(settings.postgres_conninfo, payload["proposalId"])
    resolved_at = execution["finished_at"] + timedelta(seconds=95)
    resolve(settings.postgres_conninfo, payload["incidentId"], resolved_at)

    [closed] = verifier.poll_once()

    assert closed.status is VerificationStatus.RECOVERED and str(closed.proposal_id) == payload["proposalId"]
    row = verification(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "RECOVERED" and row["checked_at"] is not None
    assert datetime.fromisoformat(row["details"]["resolvedAt"]) == resolved_at
    assert row["details"]["secondsAfterExecution"] == 95
    action, actor, details, incident = audit(settings.postgres_conninfo, payload["proposalId"])[-1]
    assert (action, actor, str(incident)) == ("REMEDIATION_VERIFIED", VERIFIER_ACTOR, payload["incidentId"])
    assert details["executionId"] == str(execution["id"])
    assert verifier.poll_once() == []  # final


def test_deadline_without_resolution_is_not_recovered(settings, pool, client, caplog):  # noqa: F811
    payload = restart(settings.postgres_conninfo, pool, client)
    sql(settings.postgres_conninfo, "UPDATE remediation_verifications SET deadline_at = now() - interval '1 second'")

    [closed] = RecoveryVerifier(PostgresVerificationRepository(pool)).poll_once()

    assert closed.status is VerificationStatus.NOT_RECOVERED
    row = verification(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "NOT_RECOVERED" and "did not resolve" in row["details"]["reason"]
    assert audit(settings.postgres_conninfo, payload["proposalId"])[-1][:2] == (
        "REMEDIATION_NOT_RECOVERED", VERIFIER_ACTOR)
    assert "status=NOT_RECOVERED" in caplog.text

    resolve(settings.postgres_conninfo, payload["incidentId"], datetime.now(UTC))  # too late: the answer stays
    assert PostgresVerificationRepository(pool).verify_due() == []


def test_decision_does_not_depend_on_when_the_verifier_looks():
    finished = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    deadline = finished + timedelta(minutes=5)
    assert decide(finished, deadline, deadline)[0] is VerificationStatus.RECOVERED
    status, details = decide(finished, deadline, deadline + timedelta(seconds=1))
    assert status is VerificationStatus.NOT_RECOVERED and details["secondsAfterExecution"] == 301
    assert decide(finished, deadline, None)[0] is VerificationStatus.NOT_RECOVERED
    status, details = decide(finished, deadline, finished - timedelta(seconds=30))
    assert status is VerificationStatus.RECOVERED and details["secondsAfterExecution"] == -30


def test_two_workers_verify_each_execution_once(settings, pool, client):  # noqa: F811
    payloads = [restart(settings.postgres_conninfo, pool, client) for _ in range(6)]
    sql(settings.postgres_conninfo, "UPDATE remediation_verifications SET deadline_at = now() - interval '1 second'")
    barrier = threading.Barrier(2)
    closed: list[uuid.UUID] = []

    def verify() -> None:
        repository = PostgresVerificationRepository(pool)
        barrier.wait(5)
        closed.extend(item.proposal_id for item in repository.verify_due())

    threads = [threading.Thread(target=verify) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    closed.extend(item.proposal_id for item in PostgresVerificationRepository(pool).verify_due())

    assert sorted(map(str, closed)) == sorted(payload["proposalId"] for payload in payloads)
    for payload in payloads:
        actions = [action for action, *_ in audit(settings.postgres_conninfo, payload["proposalId"])]
        assert actions.count("REMEDIATION_NOT_RECOVERED") == 1


def test_a_row_locked_by_another_worker_is_skipped_not_waited_for(settings, pool, client):  # noqa: F811
    restart(settings.postgres_conninfo, pool, client)
    sql(settings.postgres_conninfo, "UPDATE remediation_verifications SET deadline_at = now() - interval '1 second'")
    with psycopg.connect(settings.postgres_conninfo) as other:
        other.execute("SELECT id FROM remediation_verifications FOR UPDATE")
        assert PostgresVerificationRepository(pool).verify_due() == []
    assert len(PostgresVerificationRepository(pool).verify_due()) == 1


def test_verifier_loop_survives_an_outage_and_stops_on_request(caplog):
    stop = threading.Event()

    class Flaky:
        calls = 0

        def verify_due(self):
            self.calls += 1
            if self.calls == 1:
                raise DatabaseUnavailableError("OperationalError: connection refused")
            stop.set()
            return []

    repository = Flaky()
    RecoveryVerifier(repository, interval_s=0).run(stop)
    assert repository.calls == 2 and "recovery verification postponed" in caplog.text


@pytest.mark.parametrize("change", [
    "status = 'DONE'", "status = 'RECOVERED'", "checked_at = now()", "details = '[]'::jsonb"])
def test_schema_refuses_inconsistent_verifications(settings, pool, client, change):  # noqa: F811
    restart(settings.postgres_conninfo, pool, client)
    with pytest.raises(psycopg.errors.CheckViolation):
        sql(settings.postgres_conninfo, f"UPDATE remediation_verifications SET {change}")
