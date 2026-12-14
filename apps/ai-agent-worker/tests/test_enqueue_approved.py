"""`python -m agent_worker.enqueue_approved` against real PostgreSQL (Testcontainers, Flyway V1..V6).

Dry-run writes nothing; --apply writes one remediation.approved outbox row + one audit row per qualifying
proposal and is idempotent. The written row is then published the way core-api's OutboxPublisher does and run
through the real executor consumer, so the Python-written envelope is proven to be the one core-api writes.
"""

from __future__ import annotations

import io
import json
import uuid

import fakeredis
import psycopg
import pytest
from test_persistence import (  # noqa: F401 - module-scoped container fixture
    LATEST_MIGRATION,
    _apply_migrations,
    _docker_available,
    _settings,
    postgres,
)
from test_remediation_execution_persistence import seed_proposal
from test_remediation_executor import STREAM, CountingExecutor

from agent_worker import enqueue_approved
from agent_worker.config import Settings
from agent_worker.enqueue_approved import ENQUEUE_ACTOR, PostgresApprovedProposals, enqueue_event_id
from agent_worker.execution_store import PostgresExecutionRepository
from agent_worker.persistence import build_pool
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
def env(monkeypatch, settings):
    """main() reads POSTGRES_* like the worker."""
    for name, value in {"POSTGRES_HOST": settings.postgres_host, "POSTGRES_PORT": str(settings.postgres_port),
                        "POSTGRES_DB": settings.postgres_db, "POSTGRES_USER": settings.postgres_user,
                        "POSTGRES_PASSWORD": settings.postgres_password}.items():
        monkeypatch.setenv(name, value)


def counts(conninfo) -> tuple[int, int]:
    with psycopg.connect(conninfo) as conn:
        outbox = conn.execute("SELECT count(*) FROM outbox_events").fetchone()[0]
        audit = conn.execute("SELECT count(*) FROM audit_logs").fetchone()[0]
    return outbox, audit


def outbox_rows(conninfo) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute("""SELECT id, aggregate_type, aggregate_id, event_type, payload, published_at, attempts
                               FROM outbox_events ORDER BY occurred_at, id""").fetchall()


@pytest.fixture
def proposals(settings):
    """Two that qualify, and four that do not: executed, already queued, rejected, still proposed."""
    conninfo = settings.postgres_conninfo
    qualifying = [seed_proposal(conninfo, "ROLLBACK_DEPLOYMENT"),
                  seed_proposal(conninfo, "SCALE_UP", {"targetService": "checkout", "replicas": 3})]
    executed = seed_proposal(conninfo, "CLEAR_CACHE")
    queued = seed_proposal(conninfo, "NOTIFY_ONCALL")
    seed_proposal(conninfo, "RESTART_SERVICE", status="REJECTED")
    seed_proposal(conninfo, "NOTIFY_ONCALL", status="PROPOSED")
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("""INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor, result,
                                                            finished_at)
                        VALUES (%s, %s, %s, 'SUCCEEDED', 'simulated-v1', '{}'::jsonb, now())""",
                     (uuid.uuid4(), executed["proposalId"], uuid.uuid4()))
        conn.execute("""INSERT INTO outbox_events (id, aggregate_type, aggregate_id, event_type, payload, occurred_at)
                        VALUES (%s, 'remediation_proposal', %s, 'remediation.approved', '{}'::jsonb, now())""",
                     (uuid.uuid4(), queued["proposalId"]))
    return qualifying


def test_dry_run_lists_qualifying_proposals_and_writes_nothing(settings, env, proposals):
    before = counts(settings.postgres_conninfo)
    out = io.StringIO()

    assert enqueue_approved.main([], out=out) == 0

    text = out.getvalue()
    assert "DRY RUN: nothing is written" in text
    assert "approved proposals without execution and without remediation.approved event: 2" in text
    assert all(p["proposalId"] in text for p in proposals)
    assert counts(settings.postgres_conninfo) == before


def test_apply_writes_one_outbox_event_and_audit_row_per_proposal_and_is_idempotent(settings, env, proposals):
    before_outbox, before_audit = counts(settings.postgres_conninfo)
    out = io.StringIO()

    assert enqueue_approved.main(["--apply"], out=out) == 0
    assert "summary: queued=2 skipped=0 failed=0" in out.getvalue()
    assert counts(settings.postgres_conninfo) == (before_outbox + 2, before_audit + 2)

    again = io.StringIO()
    assert enqueue_approved.main(["--apply"], out=again) == 0
    assert "summary: queued=0 skipped=0 failed=0" in again.getvalue()
    assert counts(settings.postgres_conninfo) == (before_outbox + 2, before_audit + 2)

    queued = {str(row[2]): row for row in outbox_rows(settings.postgres_conninfo)
              if row[4].get("eventType") == "remediation.approved"}
    for proposal in proposals:
        event_id, aggregate_type, _, event_type, envelope, published_at, attempts = queued[proposal["proposalId"]]
        assert event_id == enqueue_event_id(uuid.UUID(proposal["proposalId"]))
        assert (aggregate_type, event_type, published_at, attempts) == (
            "remediation_proposal", "remediation.approved", None, 0)
        assert envelope["eventId"] == str(event_id)
        assert envelope["payload"] == {**proposal, "approvedAt": envelope["payload"]["approvedAt"]}
        with psycopg.connect(settings.postgres_conninfo) as conn:
            [(action, actor, details)] = conn.execute(
                "SELECT action, actor, details FROM audit_logs WHERE entity_id = %s",
                (proposal["proposalId"],)).fetchall()
        assert (action, actor, details["eventId"]) == ("EXECUTION_ENQUEUED", ENQUEUE_ACTOR, str(event_id))


def test_a_proposal_that_stopped_qualifying_is_skipped(settings, pool, proposals):
    source = PostgresApprovedProposals(pool)
    candidate = uuid.UUID(proposals[0]["proposalId"])
    assert source.enqueue(candidate, enqueue_approved.datetime.now(enqueue_approved.UTC)) is not None
    # Listed earlier, queued meanwhile (e.g. a concurrent run): the second write does nothing.
    assert source.enqueue(candidate, enqueue_approved.datetime.now(enqueue_approved.UTC)) is None


def test_queued_event_is_published_like_core_api_and_executed(settings, pool, env, proposals):
    assert enqueue_approved.main(["--apply"], out=io.StringIO()) == 0
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    for event_id, _, _, event_type, envelope, _, _ in outbox_rows(settings.postgres_conninfo):
        if event_type == "remediation.approved" and envelope:  # skips the fixture's empty "already queued" row
            # Same fields as core-api's OutboxPublisher.streamFields; the stream key is the event type.
            client.xadd(event_type, {"eventId": str(event_id), "eventType": event_type,
                                     "event": json.dumps(envelope)})
    executor = CountingExecutor()
    consumer = RemediationExecutionConsumer(client, Settings(consumer_name="executor-1", block_ms=1), executor,
                                            PostgresExecutionRepository(pool))
    consumer.ensure_group()

    assert consumer.poll_once() == [ExecutionOutcome.SUCCEEDED, ExecutionOutcome.SUCCEEDED]
    assert sorted(call.action_type for call in executor.calls) == ["ROLLBACK_DEPLOYMENT", "SCALE_UP"]
    assert client.xlen(STREAM) == 2

    out = io.StringIO()
    assert enqueue_approved.main([], out=out) == 0  # executed proposals no longer qualify
    assert "remediation.approved event: 0" in out.getvalue()


def test_unavailable_postgres_exits_1(monkeypatch, capsys):
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")
    monkeypatch.setenv("POSTGRES_CONNECT_TIMEOUT_S", "1")

    assert enqueue_approved.main([]) == 1
    assert "postgresql unavailable" in capsys.readouterr().err
