"""PostgresInvestigationRepository against real PostgreSQL (Testcontainers).

The schema comes from core-api's Flyway scripts (all of them, V1..V11), applied in order, so this test checks the
worker against the exact table the Java service creates and reads. Skipped when Docker is unavailable.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest

from agent_worker.config import Settings
from agent_worker.persistence import (
    DatabaseUnavailableError,
    InvestigationRecord,
    InvestigationStatus,
    PostgresInvestigationRepository,
    SaveResult,
    UnstorableInvestigationError,
    build_pool,
)
from agent_worker.models import Severity
from agent_worker.processor import PROCESSOR_NAME, InvestigationResult

MIGRATIONS = Path(__file__).resolve().parents[2] / "core-api" / "src" / "main" / "resources" / "db" / "migration"
LATEST_MIGRATION = 11


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _docker_available(), reason="Docker is not available")


@pytest.fixture(scope="module")
def postgres():
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError:  # testcontainers < 4.13
        from testcontainers.postgres import PostgresContainer

    with PostgresContainer("postgres:17-alpine", driver=None) as container:
        yield container


def _settings(container) -> Settings:
    return Settings(
        postgres_host=container.get_container_host_ip(),
        postgres_port=int(container.get_exposed_port(5432)),
        postgres_db=container.dbname,
        postgres_user=container.username,
        postgres_password=container.password,
        postgres_connect_timeout_s=3,
    )


def _apply_migrations(conninfo: str, up_to: int) -> None:
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        for script in sorted(MIGRATIONS.glob("V*__*.sql"), key=lambda p: int(p.name[1:].split("__")[0])):
            if int(script.name[1:].split("__")[0]) <= up_to:
                conn.execute(script.read_text(encoding="utf-8"))


@pytest.fixture
def settings(postgres) -> Settings:
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=LATEST_MIGRATION)
    return settings


@pytest.fixture
def repository(settings):
    pool = build_pool(settings)
    pool.wait(timeout=10)
    yield PostgresInvestigationRepository(pool)
    pool.close()


def _insert_incident(conninfo: str) -> uuid.UUID:
    incident_id = uuid.uuid4()
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(
            """INSERT INTO incidents (id, source, service_name, severity, title, raw_payload, status, created_at)
               VALUES (%s, 'prometheus', 'checkout', 'HIGH', '5xx spike', '{}'::jsonb, 'OPEN', now())""",
            (incident_id,),
        )
    return incident_id


def _record(incident_id: uuid.UUID, event_id: uuid.UUID | None = None) -> InvestigationRecord:
    return InvestigationRecord(
        id=uuid.uuid4(),
        incident_id=incident_id,
        event_id=event_id or uuid.uuid4(),
        status=InvestigationStatus.COMPLETED,
        summary="P2 error-rate incident on 'checkout' from prometheus: 5xx spike",
        root_cause=None,
        confidence=None,
        recommended_actions=("Inspect recent error logs for the service", "Compare error rate with deploys"),
        priority="P2",
        category="error-rate",
        processor_version=PROCESSOR_NAME,
    )


def _rows(conninfo: str, incident_id: uuid.UUID) -> list[tuple]:
    with psycopg.connect(conninfo) as conn:
        return conn.execute(
            """SELECT event_id, status, summary, root_cause, confidence, recommended_actions, priority,
                      category, processor_version, created_at IS NOT NULL, updated_at = created_at
               FROM investigations WHERE incident_id = %s""",
            (incident_id,),
        ).fetchall()


def test_save_creates_row_matching_the_v3_schema(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    record = _record(incident_id)

    assert repository.save(record) is SaveResult.CREATED

    [row] = _rows(settings.postgres_conninfo, incident_id)
    assert row == (
        record.event_id, "COMPLETED", record.summary, None, None, list(record.recommended_actions),
        "P2", "error-rate", PROCESSOR_NAME, True, True,
    )
    assert repository.exists_for_event(record.event_id)
    assert not repository.exists_for_event(uuid.uuid4())


def test_confidence_and_root_cause_round_trip(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    record = _record(incident_id)
    record = InvestigationRecord(**{**record.__dict__, "root_cause": "disk full", "confidence": Decimal("0.875")})

    repository.save(record)

    [row] = _rows(settings.postgres_conninfo, incident_id)
    assert row[3:5] == ("disk full", Decimal("0.875"))


def test_gemini_result_is_stored_with_model_version_root_cause_and_confidence(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    result = InvestigationResult(
        event_id=uuid.uuid4(), incident_id=incident_id, service_name="checkout", severity=Severity.HIGH,
        priority="P1", category="dependency", summary="Checkout 5xx: orders database rejects connections",
        recommended_actions=("Roll back the deployment",), root_cause="connection pool exhausted",
        confidence=0.8567, processor="litellm:gemini/gemini-test-flash", ai_generated=True)

    assert repository.save(InvestigationRecord.completed(result)) is SaveResult.CREATED

    [row] = _rows(settings.postgres_conninfo, incident_id)
    assert row[1:9] == ("COMPLETED", result.summary, "connection pool exhausted", Decimal("0.857"),
                        ["Roll back the deployment"], "P1", "dependency", "litellm:gemini/gemini-test-flash")


def test_duplicate_event_id_does_not_create_a_second_investigation(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    event_id = uuid.uuid4()

    assert repository.save(_record(incident_id, event_id)) is SaveResult.CREATED
    assert repository.save(_record(incident_id, event_id)) is SaveResult.ALREADY_EXISTS
    # Same eventId pointing at another incident is still the same event: no new row.
    other_incident = _insert_incident(settings.postgres_conninfo)
    assert repository.save(_record(other_incident, event_id)) is SaveResult.ALREADY_EXISTS

    assert len(_rows(settings.postgres_conninfo, incident_id)) == 1
    assert _rows(settings.postgres_conninfo, other_incident) == []


def test_second_investigation_for_same_incident_is_not_created(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)

    repository.save(_record(incident_id))
    assert repository.save(_record(incident_id)) is SaveResult.ALREADY_EXISTS
    assert len(_rows(settings.postgres_conninfo, incident_id)) == 1


def test_unknown_incident_is_a_permanent_error(repository):
    with pytest.raises(UnstorableInvestigationError, match="does not exist"):
        repository.save(_record(uuid.uuid4()))


def test_check_ready_passes_on_migrated_schema(repository):
    repository.check_ready()


def test_check_ready_fails_before_v3_is_applied(postgres):
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=2)
    pool = build_pool(settings)
    try:
        repository = PostgresInvestigationRepository(pool)
        with pytest.raises(DatabaseUnavailableError, match="investigations"):
            repository.check_ready()
        with pytest.raises(DatabaseUnavailableError, match="Flyway"):
            repository.exists_for_event(uuid.uuid4())
    finally:
        pool.close()


def test_a_database_without_v11_is_not_ready_and_a_save_is_retryable(postgres):
    settings = _settings(postgres)
    _apply_migrations(settings.postgres_conninfo, up_to=10)
    pool = build_pool(settings)
    try:
        repository = PostgresInvestigationRepository(pool)
        with pytest.raises(DatabaseUnavailableError, match="V11"):
            repository.check_ready()
        with pytest.raises(DatabaseUnavailableError, match="V11"):
            repository.save(_record(_insert_incident(settings.postgres_conninfo)))
    finally:
        pool.close()


EVIDENCE = {"source": "prometheus", "window": {"from": "2026-12-15T09:01:30Z", "to": "2026-12-15T09:16:30Z"},
            "metrics": [{"name": "error_ratio", "unit": "ratio", "now": 0.52, "min": 0.0, "max": 0.52, "last": None}],
            "topErrorTypes": [{"errorType": "db_timeout", "ratePerSecond": 2.31}]}


def _evidence(conninfo: str, incident_id: uuid.UUID) -> tuple:
    with psycopg.connect(conninfo) as conn:
        return conn.execute("SELECT evidence, evidence IS NULL FROM investigations WHERE incident_id = %s",
                            (incident_id,)).fetchone()


def test_evidence_of_an_ai_result_is_stored_as_it_was_sent(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    result = InvestigationResult(
        event_id=uuid.uuid4(), incident_id=incident_id, service_name="checkout-demo", severity=Severity.CRITICAL,
        priority="P1", category="error-rate", summary="s", recommended_actions=("a",), confidence=0.6,
        processor="litellm:deepseek/m", ai_generated=True, evidence=EVIDENCE)

    assert repository.save(InvestigationRecord.completed(result)) is SaveResult.CREATED
    assert _evidence(settings.postgres_conninfo, incident_id) == (EVIDENCE, False)


def test_without_evidence_the_column_is_sql_null(settings, repository):
    completed, failed = (_insert_incident(settings.postgres_conninfo) for _ in range(2))
    repository.save(_record(completed))
    repository.save(InvestigationRecord.failed(incident_id=failed, event_id=uuid.uuid4(), attempts=5, reason="boom",
                                               processor_version=PROCESSOR_NAME))
    for incident_id in (completed, failed):
        assert _evidence(settings.postgres_conninfo, incident_id) == (None, True)


def test_unreachable_database_is_retryable_error():
    settings = Settings(postgres_host="127.0.0.1", postgres_port=1, postgres_connect_timeout_s=1)
    pool = build_pool(settings)
    try:
        with pytest.raises(DatabaseUnavailableError):
            PostgresInvestigationRepository(pool).save(_record(uuid.uuid4()))
    finally:
        pool.close()


def test_failed_record_is_stored_with_status_failed(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    event_id = uuid.uuid4()
    record = InvestigationRecord.failed(incident_id=incident_id, event_id=event_id, attempts=5,
                                        reason="ValueError: boom", processor_version=PROCESSOR_NAME)

    assert repository.save(record) is SaveResult.CREATED

    [row] = _rows(settings.postgres_conninfo, incident_id)
    assert row[:5] == (event_id, "FAILED", "Investigation failed after 5 attempt(s): ValueError: boom", None, None)
    assert row[6:8] == (None, None)   # priority, category


def test_failed_record_never_overwrites_a_completed_investigation(settings, repository):
    incident_id = _insert_incident(settings.postgres_conninfo)
    completed = _record(incident_id)
    repository.save(completed)
    before = _rows(settings.postgres_conninfo, incident_id)

    failed = InvestigationRecord.failed(incident_id=incident_id, event_id=uuid.uuid4(), attempts=5,
                                        reason="ValueError: boom", processor_version=PROCESSOR_NAME)
    assert repository.save(failed) is SaveResult.ALREADY_EXISTS

    assert _rows(settings.postgres_conninfo, incident_id) == before
    assert before[0][1] == "COMPLETED"
