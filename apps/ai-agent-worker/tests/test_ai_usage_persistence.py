"""ai_usage against real PostgreSQL (Testcontainers) with core-api's Flyway scripts applied.

Checks the worker's INSERT against the exact V4 table, the schema constraints, and that the worker keeps
working without the table ai_usage. Skipped without Docker (CI fails on skips).
"""

from __future__ import annotations

import json
import logging
import uuid
from decimal import Decimal

import fakeredis
import httpx
import psycopg
import pytest
from conftest import make_fields, new_incident_envelope
from test_ai_processor import MASTER_KEY, STREAM, VALID_ANSWER, FakeGateway, completion, consumer_for, error
from test_persistence import (  # noqa: F401
    LATEST_MIGRATION,
    _apply_migrations,
    _docker_available,
    _insert_incident,
    _settings,
    postgres,
)

from agent_worker.ai_processor import DeepSeekInvestigationProcessor, LiteLlmClient
from agent_worker.ai_usage import (
    NO_USAGE,
    AiUsageRecord,
    BestEffortUsageRecorder,
    PostgresUsageRepository,
    Pricing,
    TokenUsage,
    UsageOutcome,
)
from agent_worker.persistence import InvestigationStatus, PostgresInvestigationRepository, build_pool
from agent_worker.redis_consumer import Outcome

pytestmark = pytest.mark.skipif(not _docker_available(), reason="Docker is not available")

PRICES = Pricing(Decimal("0.28"), Decimal("0.028"), Decimal("0.42"))


@pytest.fixture
def settings(postgres):  # noqa: F811 - module-scoped container from test_persistence
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=LATEST_MIGRATION)
    return settings


@pytest.fixture
def pool(settings):
    pool = build_pool(settings)
    pool.wait(timeout=10)
    yield pool
    pool.close()


def _row(incident_id, outcome=UsageOutcome.SUCCESS, http_status=200, usage=TokenUsage(1200, 300, 1500, 1000),
         pricing=PRICES) -> AiUsageRecord:
    return AiUsageRecord.of(event_id=uuid.uuid4(), incident_id=incident_id, provider="deepseek",
                            model="deepseek-flash", outcome=outcome, http_status=http_status, usage=usage,
                            latency_s=1.234, pricing=pricing)


def _usage_rows(conninfo: str, incident_id) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute(
            """SELECT provider, model, outcome, http_status, prompt_tokens, completion_tokens, total_tokens,
                      cached_prompt_tokens, latency_ms, estimated_cost_usd, created_at IS NOT NULL
               FROM ai_usage WHERE incident_id = %s ORDER BY created_at""",
            (incident_id,),
        ).fetchall()


def test_insert_matches_the_v4_schema(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    PostgresUsageRepository(pool).record(_row(incident_id))

    assert _usage_rows(settings.postgres_conninfo, incident_id) == [
        ("deepseek", "deepseek-flash", "SUCCESS", 200, 1200, 300, 1500, 1000, 1234, Decimal("0.000210"), True)]


def test_nulls_for_unknown_tokens_status_and_cost(settings, pool):
    incident_id = _insert_incident(settings.postgres_conninfo)
    PostgresUsageRepository(pool).record(
        _row(incident_id, UsageOutcome.TIMEOUT, None, NO_USAGE, Pricing()))

    [row] = _usage_rows(settings.postgres_conninfo, incident_id)
    assert row[2:4] == ("TIMEOUT", None)
    assert row[4:8] == (None, None, None, None) and row[9] is None


@pytest.mark.parametrize("bad_sql", [
    "outcome = 'BOGUS'",
    "http_status = 42",
    "prompt_tokens = -1",
    "latency_ms = -5",
    "estimated_cost_usd = -0.1",
])
def test_schema_constraints_reject_impossible_values(settings, pool, bad_sql):
    incident_id = _insert_incident(settings.postgres_conninfo)
    PostgresUsageRepository(pool).record(_row(incident_id))
    with psycopg.connect(settings.postgres_conninfo) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(f"UPDATE ai_usage SET {bad_sql} WHERE incident_id = %s", (incident_id,))


def test_unknown_incident_is_rejected_by_the_foreign_key(pool):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        PostgresUsageRepository(pool).record(_row(uuid.uuid4()))


def test_indexes_exist(settings):
    with psycopg.connect(settings.postgres_conninfo) as conn:
        names = {r[0] for r in conn.execute("SELECT indexname FROM pg_indexes WHERE tablename = 'ai_usage'")}
    assert {"ai_usage_created_at_idx", "ai_usage_incident_id_idx"} <= names


def _deepseek(gateway, recorder) -> DeepSeekInvestigationProcessor:
    http = LiteLlmClient("http://litellm:4000", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return DeepSeekInvestigationProcessor(http, "deepseek-flash", usage_recorder=recorder, pricing=PRICES)


def _ok_with_usage() -> httpx.Response:
    body = completion(json.dumps(VALID_ANSWER))
    body["usage"] = {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500,
                     "prompt_cache_hit_tokens": 1000}
    return httpx.Response(200, json=body)


def test_end_to_end_investigation_and_usage_rows(settings, pool):
    """Real PostgreSQL for both tables, fakeredis for the stream, mocked gateway: a 429 then a success."""
    incident_id = _insert_incident(settings.postgres_conninfo)
    envelope = new_incident_envelope()
    envelope["payload"]["incidentId"] = str(incident_id)
    envelope["aggregateId"] = str(incident_id)
    redis_client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    recorder = BestEffortUsageRecorder(PostgresUsageRepository(pool))
    gateway = FakeGateway(error(429, "rate limited"), _ok_with_usage())
    consumer = consumer_for(redis_client, PostgresInvestigationRepository(pool), _deepseek(gateway, recorder))
    redis_client.xadd(STREAM, make_fields(envelope))

    assert consumer.poll_once() == [Outcome.DEFERRED]
    assert consumer.poll_once() == [Outcome.PROCESSED]

    rows = _usage_rows(settings.postgres_conninfo, incident_id)
    assert [(r[2], r[3], r[6]) for r in rows] == [("HTTP_ERROR", 429, None), ("SUCCESS", 200, 1500)]
    assert recorder.dropped == 0
    with psycopg.connect(settings.postgres_conninfo) as conn:
        status = conn.execute("SELECT status FROM investigations WHERE incident_id = %s", (incident_id,)).fetchone()
    assert status == (InvestigationStatus.COMPLETED.value,)


def test_worker_keeps_working_without_the_usage_table(postgres, caplog):  # noqa: F811
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=LATEST_MIGRATION)
    with psycopg.connect(settings.postgres_conninfo, autocommit=True) as conn:
        conn.execute("DROP TABLE ai_usage")
    pool = build_pool(settings)
    pool.wait(timeout=10)
    try:
        incident_id = _insert_incident(settings.postgres_conninfo)
        envelope = new_incident_envelope()
        envelope["payload"]["incidentId"] = str(incident_id)
        envelope["aggregateId"] = str(incident_id)
        redis_client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
        recorder = BestEffortUsageRecorder(PostgresUsageRepository(pool))
        consumer = consumer_for(redis_client, PostgresInvestigationRepository(pool),
                                _deepseek(FakeGateway(_ok_with_usage()), recorder))
        redis_client.xadd(STREAM, make_fields(envelope))

        with caplog.at_level(logging.WARNING):
            assert consumer.poll_once() == [Outcome.PROCESSED]
        assert recorder.dropped == 1
        assert "ai_usage row not written" in caplog.text and "UndefinedTable" in caplog.text
        with psycopg.connect(settings.postgres_conninfo) as conn:
            status = conn.execute("SELECT status FROM investigations WHERE incident_id = %s",
                                  (incident_id,)).fetchone()
        assert status == ("COMPLETED",)
    finally:
        pool.close()
