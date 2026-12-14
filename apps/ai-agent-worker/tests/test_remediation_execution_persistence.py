"""Remediation execution against real PostgreSQL (Testcontainers, Flyway V1..V6 from core-api) and fakeredis.

Each test seeds its own incident, investigation and proposal the way core-api and the worker store them, publishes
a remediation.approved entry the way core-api's OutboxPublisher does, and runs the real consumer with the
simulated executor (wrapped to count calls). No real infrastructure, no LLM.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import fakeredis
import psycopg
import pytest
from psycopg.types.json import Jsonb
from test_persistence import (  # noqa: F401 - module-scoped container fixture
    LATEST_MIGRATION,
    _apply_migrations,
    _docker_available,
    _insert_incident,
    _settings,
    postgres,
)
from test_remediation_executor import DEAD_LETTER, GROUP, STREAM, CountingExecutor

from agent_worker.config import Settings
from agent_worker.execution_store import (
    EXECUTOR_ACTOR,
    INTERRUPTED_ERROR,
    ClaimKind,
    PostgresExecutionRepository,
)
from agent_worker.persistence import DatabaseUnavailableError, build_pool
from agent_worker.remediation_executor import ExecutionOutcome, RemediationExecutionConsumer

pytestmark = pytest.mark.skipif(not _docker_available(), reason="Docker is not available")


@pytest.fixture
def settings(postgres):  # noqa: F811
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=LATEST_MIGRATION)
    return settings


@pytest.fixture
def pool(settings):
    pool = build_pool(settings)
    pool.wait(timeout=10)
    yield pool
    pool.close()


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


def seed_proposal(conninfo: str, action_type: str = "ROLLBACK_DEPLOYMENT", parameters: dict | None = None,
                  risk: str | None = None, status: str = "APPROVED", decided_by: str = "firman",
                  incident_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Incident (serviceName checkout) + investigation + one proposal; APPROVED/REJECTED rows carry a decision."""
    from agent_worker.remediation import CATALOG

    incident_id = incident_id or _insert_incident(conninfo)
    proposal_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    parameters = parameters if parameters is not None else {"targetService": "checkout"}
    risk = risk or CATALOG[action_type].risk.value
    decided = status in ("APPROVED", "REJECTED")
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("""INSERT INTO investigations (id, incident_id, event_id, status, summary, processor_version)
                        VALUES (%s, %s, %s, 'COMPLETED', 'OOMKilled after deploy.', 'litellm:deepseek/deepseek-flash')
                        ON CONFLICT DO NOTHING""", (investigation_id, incident_id, uuid.uuid4()))
        investigation_id = conn.execute("SELECT id FROM investigations WHERE incident_id = %s",
                                        (incident_id,)).fetchone()[0]
        conn.execute("""INSERT INTO remediation_proposals
                            (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale,
                             status, decided_by, decision_reason, decided_at, expires_at)
                        VALUES (%s, %s, %s, %s, %s, %s, 'Errors started with the deploy.', %s, %s, %s,
                                CASE WHEN %s THEN now() END, now() + interval '24 hours')""",
                     (proposal_id, incident_id, investigation_id, action_type, Jsonb(parameters), risk, status,
                      decided_by if decided else None, "Deploy v2.14.0 is the cause." if decided else None,
                      decided))
        decided_at = conn.execute("SELECT decided_at FROM remediation_proposals WHERE id = %s",
                                  (proposal_id,)).fetchone()[0]
    return {"proposalId": str(proposal_id), "incidentId": str(incident_id), "actionType": action_type,
            "parameters": parameters, "riskLevel": risk, "approvedBy": decided_by,
            "approvedAt": (decided_at.isoformat() if decided_at else "2026-12-11T10:00:00+00:00")}


def publish(client, payload: dict[str, Any], event_id: uuid.UUID | None = None) -> str:
    """XADD exactly as core-api's OutboxPublisher: fields eventId, eventType, event (the stored envelope)."""
    event_id = event_id or uuid.uuid4()
    envelope = {"eventId": str(event_id), "eventType": "remediation.approved", "occurredAt": payload["approvedAt"],
                "aggregateType": "remediation_proposal", "aggregateId": payload["proposalId"], "payload": payload}
    return client.xadd(STREAM, {"eventId": str(event_id), "eventType": "remediation.approved",
                                "event": json.dumps(envelope)})


def consumer(client, pool, executor=None) -> RemediationExecutionConsumer:
    settings = Settings(consumer_name="executor-1", block_ms=1, claim_min_idle_ms=0)
    result = RemediationExecutionConsumer(client, settings, executor or CountingExecutor(),
                                          PostgresExecutionRepository(pool))
    result.ensure_group()
    return result


def executions(conninfo, proposal_id) -> list[dict[str, Any]]:
    with psycopg.connect(conninfo) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        return cur.execute("SELECT * FROM remediation_executions WHERE proposal_id = %s", (proposal_id,)).fetchall()


def audit(conninfo, proposal_id) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute("""SELECT action, actor, details, incident_id FROM audit_logs WHERE entity_id = %s
                               ORDER BY id""", (proposal_id,)).fetchall()


def pending(client) -> int:
    return client.xpending(STREAM, GROUP)["pending"]


def test_approved_proposal_is_executed_once_with_started_and_succeeded_audit(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo)
    executor = CountingExecutor()
    event_id = uuid.uuid4()
    publish(client, payload, event_id)

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.SUCCEEDED]

    assert len(executor.calls) == 1
    [row] = executions(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "SUCCEEDED" and row["executor"] == "simulated-v1" and row["error"] is None
    assert row["event_id"] == event_id
    assert row["result"] == {"simulated": True, "actionType": "ROLLBACK_DEPLOYMENT", "targetService": "checkout",
                             "rolledBackTo": "previous"}
    assert row["finished_at"] >= row["started_at"]
    rows = audit(settings.postgres_conninfo, payload["proposalId"])
    assert [(action, actor) for action, actor, _, _ in rows] == [
        ("EXECUTION_STARTED", EXECUTOR_ACTOR), ("EXECUTION_SUCCEEDED", EXECUTOR_ACTOR)]
    assert rows[0][2]["executionId"] == str(row["id"]) and rows[0][2]["eventId"] == str(event_id)
    assert rows[1][2]["result"]["rolledBackTo"] == "previous"
    assert all(incident == uuid.UUID(payload["incidentId"]) for *_, incident in rows)
    assert pending(client) == 0


def test_fail_actions_produce_a_failed_execution_with_failed_audit(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo, "CLEAR_CACHE")
    executor = CountingExecutor(fail_actions=["CLEAR_CACHE"])
    publish(client, payload)

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.FAILED]

    [row] = executions(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "FAILED" and row["result"] is None
    assert row["error"] == "simulated failure for CLEAR_CACHE (listed in SIMULATED_EXECUTOR_FAIL_ACTIONS)"
    assert [a for a, *_ in audit(settings.postgres_conninfo, payload["proposalId"])] == [
        "EXECUTION_STARTED", "EXECUTION_FAILED"]
    assert pending(client) == 0


def test_duplicate_events_never_run_the_executor_twice(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo, "SCALE_UP", {"targetService": "checkout", "replicas": 4})
    executor = CountingExecutor()
    event_id = uuid.uuid4()
    publish(client, payload, event_id)
    publish(client, payload, event_id)   # outbox re-published after a crash: same eventId, new entry
    publish(client, payload)             # a second event for the same proposal

    outcomes = consumer(client, pool, executor).poll_once()

    assert outcomes == [ExecutionOutcome.SUCCEEDED, ExecutionOutcome.DUPLICATE, ExecutionOutcome.DUPLICATE]
    assert len(executor.calls) == 1
    assert len(executions(settings.postgres_conninfo, payload["proposalId"])) == 1
    assert [a for a, *_ in audit(settings.postgres_conninfo, payload["proposalId"])] == [
        "EXECUTION_STARTED", "EXECUTION_SUCCEEDED"]
    assert pending(client) == 0


def test_stale_running_execution_is_closed_as_interrupted_and_not_rerun(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo, "RESTART_SERVICE")
    crashed_event = uuid.uuid4()
    with psycopg.connect(settings.postgres_conninfo, autocommit=True) as conn:  # a worker died after its claim
        conn.execute("""INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor, started_at)
                        VALUES (%s, %s, %s, 'RUNNING', 'simulated-v1', now() - interval '5 minutes')""",
                     (uuid.uuid4(), payload["proposalId"], crashed_event))
    executor = CountingExecutor()
    publish(client, payload, crashed_event)  # the redelivery of the same entry

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.INTERRUPTED]

    assert executor.calls == []
    [row] = executions(settings.postgres_conninfo, payload["proposalId"])
    assert row["status"] == "FAILED" and row["error"] == INTERRUPTED_ERROR == "interrupted; manual review required"
    assert row["finished_at"] is not None
    [(action, actor, details, _)] = audit(settings.postgres_conninfo, payload["proposalId"])
    assert (action, actor) == ("EXECUTION_FAILED", EXECUTOR_ACTOR) and details["error"] == INTERRUPTED_ERROR
    assert pending(client) == 0

    publish(client, payload)  # later events stay duplicates: nothing is ever re-run
    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.DUPLICATE]
    assert executor.calls == []


@pytest.mark.parametrize("status", ["PROPOSED", "REJECTED", "EXPIRED"])
def test_proposal_that_is_not_approved_is_dead_lettered_and_audited(settings, pool, client, status):
    payload = seed_proposal(settings.postgres_conninfo, "NOTIFY_ONCALL", status=status)
    executor = CountingExecutor()
    publish(client, payload)

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.REJECTED]

    assert executor.calls == [] and executions(settings.postgres_conninfo, payload["proposalId"]) == []
    [(action, actor, details, _)] = audit(settings.postgres_conninfo, payload["proposalId"])
    assert (action, actor) == ("EXECUTION_REFUSED", EXECUTOR_ACTOR)
    assert details["reason"] == f"proposal status is {status}, not APPROVED"
    [(_, dead)] = client.xrange(DEAD_LETTER)
    assert dead["failureType"] == "execution-refused" and dead["proposalId"] == payload["proposalId"]
    assert pending(client) == 0


def test_parameters_failing_the_catalog_are_dead_lettered_without_execution(settings, pool, client):
    # Stored with replicas 0 (core-api would refuse to approve it; seeded straight into the table here).
    payload = seed_proposal(settings.postgres_conninfo, "SCALE_UP", {"targetService": "checkout", "replicas": 0})
    executor = CountingExecutor()
    publish(client, payload)

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.REJECTED]

    assert executor.calls == [] and executions(settings.postgres_conninfo, payload["proposalId"]) == []
    [(action, _, details, _)] = audit(settings.postgres_conninfo, payload["proposalId"])
    assert action == "EXECUTION_REFUSED"
    assert details["reason"] == "parameters fail the catalog: parameters.replicas must be between 1 and 10"
    assert client.xlen(DEAD_LETTER) == 1


def test_event_that_does_not_match_the_stored_proposal_is_refused(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo, "SCALE_UP", {"targetService": "checkout", "replicas": 2})
    executor = CountingExecutor()
    publish(client, {**payload, "parameters": {"targetService": "checkout", "replicas": 10}})

    assert consumer(client, pool, executor).poll_once() == [ExecutionOutcome.REJECTED]

    assert executor.calls == []
    [(_, _, details, _)] = audit(settings.postgres_conninfo, payload["proposalId"])
    assert details["reason"] == "event does not match the stored proposal: parameters"


def test_unknown_proposal_is_refused_with_an_audit_row_without_incident(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo)
    unknown = {**payload, "proposalId": str(uuid.uuid4())}
    publish(client, unknown)

    assert consumer(client, pool).poll_once() == [ExecutionOutcome.REJECTED]

    [(action, _, details, incident)] = audit(settings.postgres_conninfo, unknown["proposalId"])
    assert (action, details["reason"], incident) == ("EXECUTION_REFUSED", "proposal does not exist", None)


def test_unavailable_postgres_leaves_the_event_pending_and_the_executor_uncalled(settings, client):
    down = Settings(postgres_host=settings.postgres_host, postgres_port=1, postgres_db=settings.postgres_db,
                    postgres_user=settings.postgres_user, postgres_password=settings.postgres_password,
                    postgres_connect_timeout_s=1)
    pool = build_pool(down)
    try:
        payload = seed_proposal(settings.postgres_conninfo)
        executor = CountingExecutor()
        publish(client, payload)

        with pytest.raises(DatabaseUnavailableError):
            consumer(client, pool, executor).poll_once()

        assert executor.calls == [] and pending(client) == 1
        assert executions(settings.postgres_conninfo, payload["proposalId"]) == []
    finally:
        pool.close()


def test_claim_is_committed_before_the_executor_runs(settings, pool, client):
    payload = seed_proposal(settings.postgres_conninfo, "NOTIFY_ONCALL")
    seen: list[tuple] = []

    class Inspecting(CountingExecutor):
        def execute(self, request):
            # Another connection must already see the RUNNING row and the EXECUTION_STARTED audit row.
            seen.append((executions(settings.postgres_conninfo, payload["proposalId"])[0]["status"],
                         [a for a, *_ in audit(settings.postgres_conninfo, payload["proposalId"])]))
            return super().execute(request)

    publish(client, payload)
    assert consumer(client, pool, Inspecting()).poll_once() == [ExecutionOutcome.SUCCEEDED]
    assert seen == [("RUNNING", ["EXECUTION_STARTED"])]


def test_repository_claim_refuses_an_event_id_already_used_by_another_proposal(settings, pool):
    first = seed_proposal(settings.postgres_conninfo, "CLEAR_CACHE")
    second = seed_proposal(settings.postgres_conninfo, "NOTIFY_ONCALL")
    repository = PostgresExecutionRepository(pool)
    event_id = uuid.uuid4()

    assert repository.claim(uuid.UUID(first["proposalId"]), event_id, "simulated-v1",
                            lambda p: None).kind is ClaimKind.CLAIMED
    refused = repository.claim(uuid.UUID(second["proposalId"]), event_id, "simulated-v1", lambda p: None)

    assert refused.kind is ClaimKind.REFUSED
    assert refused.reason == "eventId already claimed the execution of another proposal"


def test_readiness_requires_the_v6_table(settings, pool):
    PostgresExecutionRepository(pool).check_ready()
    _apply_migrations(settings.postgres_conninfo, up_to=5)

    with pytest.raises(DatabaseUnavailableError, match="'remediation_executions' \\(V6\\)"):
        PostgresExecutionRepository(pool).check_ready()
