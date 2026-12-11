"""Remediation proposals and audit_logs against real PostgreSQL (Testcontainers, Flyway V1..V5 from core-api).

Proposals are stored in the investigation's transaction, only when that investigation is created, with one
audit_logs row each. LiteLLM is mocked; no real provider is called.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import fakeredis
import httpx
import psycopg
import pytest
from conftest import make_fields, new_incident_envelope
from test_ai_processor import MASTER_KEY, STREAM, VALID_ANSWER, FakeGateway, consumer_for, ok
from test_persistence import (  # noqa: F401 - module-scoped container fixture
    LATEST_MIGRATION,
    _apply_migrations,
    _docker_available,
    _insert_incident,
    _settings,
    postgres,
)
from test_remediation import item

from agent_worker.ai_usage import BestEffortUsageRecorder, PostgresUsageRepository
from agent_worker.ai_processor import DeepSeekInvestigationProcessor, LiteLlmClient
from agent_worker.persistence import (
    AUDIT_ACTOR,
    DatabaseUnavailableError,
    InvestigationRecord,
    InvestigationStatus,
    PostgresInvestigationRepository,
    ProposalRecord,
    SaveResult,
    UnstorableInvestigationError,
    build_pool,
)
from agent_worker.processor import PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import Outcome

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


def proposal(action_type="RESTART_SERVICE", risk="MEDIUM", **parameters) -> ProposalRecord:
    return ProposalRecord(id=uuid.uuid4(), action_type=action_type, risk_level=risk,
                          parameters={"targetService": "checkout", **parameters},
                          rationale=f"Rationale for {action_type}.")


def record(incident_id, *proposals, event_id=None) -> InvestigationRecord:
    return InvestigationRecord(
        id=uuid.uuid4(), incident_id=incident_id, event_id=event_id or uuid.uuid4(),
        status=InvestigationStatus.COMPLETED,
        summary="Checkout returns 5xx.", root_cause=None, confidence=None, recommended_actions=("Check logs",),
        priority="P2", category="error-rate", processor_version="litellm:deepseek/deepseek-flash",
        proposals=tuple(proposals))


def proposals_of(conninfo, incident_id) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute(
            """SELECT action_type, risk_level, parameters, rationale, status, decided_by, investigation_id,
                      expires_at - created_at
               FROM remediation_proposals WHERE incident_id = %s ORDER BY action_type""",
            (incident_id,)).fetchall()


def audit_of(conninfo, incident_id) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute(
            """SELECT entity_type, entity_id, action, actor, details FROM audit_logs
               WHERE incident_id = %s ORDER BY id""", (incident_id,)).fetchall()


def investigations_of(conninfo, incident_id) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute("SELECT id, status FROM investigations WHERE incident_id = %s",
                            (incident_id,)).fetchall()


def test_proposals_and_audit_rows_are_stored_with_the_investigation(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    scale, notify = proposal("SCALE_UP", replicas=3), proposal("NOTIFY_ONCALL", "LOW")
    stored = record(incident_id, scale, notify)

    assert PostgresInvestigationRepository(pool).save(stored) is SaveResult.CREATED

    assert proposals_of(settings.postgres_conninfo, incident_id) == [
        ("NOTIFY_ONCALL", "LOW", {"targetService": "checkout"}, "Rationale for NOTIFY_ONCALL.", "PROPOSED", None,
         stored.id, timedelta(hours=24)),
        ("SCALE_UP", "MEDIUM", {"targetService": "checkout", "replicas": 3}, "Rationale for SCALE_UP.", "PROPOSED",
         None, stored.id, timedelta(hours=24)),
    ]
    audit = audit_of(settings.postgres_conninfo, incident_id)
    assert [(row[0], row[1], row[2], row[3]) for row in audit] == [
        ("REMEDIATION_PROPOSAL", scale.id, "PROPOSED", AUDIT_ACTOR),
        ("REMEDIATION_PROPOSAL", notify.id, "PROPOSED", AUDIT_ACTOR),
    ]
    assert audit[0][4] == {"actionType": "SCALE_UP", "riskLevel": "MEDIUM",
                           "parameters": {"targetService": "checkout", "replicas": 3},
                           "investigationId": str(stored.id), "eventId": str(stored.event_id),
                           "processorVersion": "litellm:deepseek/deepseek-flash"}


def test_expiry_follows_the_configured_ttl(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)

    PostgresInvestigationRepository(pool, proposal_ttl_hours=6).save(record(incident_id, proposal()))

    [row] = proposals_of(settings.postgres_conninfo, incident_id)
    assert row[7] == timedelta(hours=6)


def test_retried_event_adds_no_proposals_or_audit_rows(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    repository = PostgresInvestigationRepository(pool)
    first = record(incident_id, proposal())
    assert repository.save(first) is SaveResult.CREATED

    # The same event again (a redelivery after a crash between commit and XACK) and a second event of the
    # same incident: the investigation exists, so nothing else is written.
    retry = record(incident_id, proposal(), proposal("CLEAR_CACHE", "LOW"), event_id=first.event_id)
    other_event = record(incident_id, proposal("NOTIFY_ONCALL", "LOW"))
    assert repository.save(retry) is SaveResult.ALREADY_EXISTS
    assert repository.save(other_event) is SaveResult.ALREADY_EXISTS

    assert [row[0] for row in proposals_of(settings.postgres_conninfo, incident_id)] == ["RESTART_SERVICE"]
    assert len(audit_of(settings.postgres_conninfo, incident_id)) == 1
    assert investigations_of(settings.postgres_conninfo, incident_id) == [(first.id, "COMPLETED")]


def test_same_action_twice_in_one_record_is_stored_once(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)

    PostgresInvestigationRepository(pool).save(record(incident_id, proposal(), proposal()))

    assert len(proposals_of(settings.postgres_conninfo, incident_id)) == 1
    assert len(audit_of(settings.postgres_conninfo, incident_id)) == 1


def test_failing_proposal_rolls_back_the_investigation(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    broken = ProposalRecord(id=uuid.uuid4(), action_type="DROP_DATABASE", risk_level="LOW",
                            parameters={"targetService": "checkout"}, rationale="bypasses the catalog")

    with pytest.raises(UnstorableInvestigationError, match="rejected by database"):
        PostgresInvestigationRepository(pool).save(record(incident_id, proposal(), broken))

    assert investigations_of(settings.postgres_conninfo, incident_id) == []
    assert proposals_of(settings.postgres_conninfo, incident_id) == []
    assert audit_of(settings.postgres_conninfo, incident_id) == []


def test_every_catalog_action_is_accepted_by_the_schema(settings, pool):
    from agent_worker.remediation import CATALOG

    incident_id = _insert_incident(settings.postgres_conninfo)
    proposals = [proposal(action, spec.risk.value, **({"replicas": 2} if spec.parameters else {}))
                 for action, spec in CATALOG.items()]

    PostgresInvestigationRepository(pool).save(record(incident_id, *proposals))

    assert sorted(row[0] for row in proposals_of(settings.postgres_conninfo, incident_id)) == sorted(CATALOG)


def test_audit_logs_refuse_update_and_delete(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    PostgresInvestigationRepository(pool).save(record(incident_id, proposal()))

    for statement in ("UPDATE audit_logs SET actor = 'mallory' WHERE incident_id = %s",
                      "DELETE FROM audit_logs WHERE incident_id = %s"):
        with psycopg.connect(settings.postgres_conninfo) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
                conn.execute(statement, (incident_id,))
    assert [row[3] for row in audit_of(settings.postgres_conninfo, incident_id)] == [AUDIT_ACTOR]


def test_check_ready_requires_v5(postgres):  # noqa: F811
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=4)
    pool = build_pool(settings)
    pool.wait(timeout=10)
    try:
        with pytest.raises(DatabaseUnavailableError, match="remediation_proposals"):
            PostgresInvestigationRepository(pool).check_ready()
    finally:
        pool.close()


def _event_for(incident_id):
    envelope = new_incident_envelope()
    envelope["payload"]["incidentId"] = str(incident_id)
    envelope["aggregateId"] = str(incident_id)
    return envelope


def test_end_to_end_ai_proposals_are_stored_and_invalid_ones_dropped(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    answer = {**VALID_ANSWER, "proposedActions": [
        item("SCALE_UP", replicas=4), item("EXECUTE_SHELL"), item("RESTART_SERVICE", targetService="payments")]}
    gateway = FakeGateway(ok(answer))
    client = LiteLlmClient("http://litellm:4000/", MASTER_KEY, 5,
                           transport=httpx.MockTransport(gateway))
    processor = DeepSeekInvestigationProcessor(
        client, "deepseek-flash", usage_recorder=BestEffortUsageRecorder(PostgresUsageRepository(pool)))
    redis_client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    consumer = consumer_for(redis_client, PostgresInvestigationRepository(pool), processor)
    redis_client.xadd(STREAM, make_fields(_event_for(incident_id)))

    assert consumer.poll_once() == [Outcome.PROCESSED]

    [(investigation_id, status)] = investigations_of(settings.postgres_conninfo, incident_id)
    assert status == "COMPLETED"
    rows = proposals_of(settings.postgres_conninfo, incident_id)
    assert [(r[0], r[1], r[2], r[4], r[6]) for r in rows] == [
        ("SCALE_UP", "MEDIUM", {"targetService": "checkout", "replicas": 4}, "PROPOSED", investigation_id)]
    assert [row[2] for row in audit_of(settings.postgres_conninfo, incident_id)] == ["PROPOSED"]
    with psycopg.connect(settings.postgres_conninfo) as conn:
        usage = conn.execute("SELECT outcome FROM ai_usage WHERE incident_id = %s", (incident_id,)).fetchall()
    assert usage == [("SUCCESS",)]  # ai_usage is still recorded alongside


def test_end_to_end_placeholder_stores_no_proposals(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    redis_client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    consumer = consumer_for(redis_client, PostgresInvestigationRepository(pool), PlaceholderInvestigationProcessor())
    redis_client.xadd(STREAM, make_fields(_event_for(incident_id)))

    assert consumer.poll_once() == [Outcome.PROCESSED]

    assert [row[1] for row in investigations_of(settings.postgres_conninfo, incident_id)] == ["COMPLETED"]
    assert proposals_of(settings.postgres_conninfo, incident_id) == []
    assert audit_of(settings.postgres_conninfo, incident_id) == []
