"""`python -m agent_worker.backfill` against real PostgreSQL (Testcontainers, core-api's Flyway V1..V3).

Skipped when Docker is unavailable (CI fails on skips, see .github/scripts/check_test_reports.py).
"""

from __future__ import annotations

import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from agent_worker import backfill
from agent_worker.backfill import BACKFILL_NAMESPACE, PostgresIncidentSource, synthetic_event_id
from agent_worker.config import Settings
from agent_worker.persistence import PostgresInvestigationRepository, build_pool
from agent_worker.processor import PROCESSOR_NAME, PlaceholderInvestigationProcessor

MIGRATIONS = Path(__file__).resolve().parents[2] / "core-api" / "src" / "main" / "resources" / "db" / "migration"
T0 = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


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


@pytest.fixture
def settings(postgres, monkeypatch) -> Settings:
    """Fresh, fully migrated schema per test; POSTGRES_* env set for `backfill.main`."""
    env = {
        "POSTGRES_HOST": postgres.get_container_host_ip(),
        "POSTGRES_PORT": str(postgres.get_exposed_port(5432)),
        "POSTGRES_DB": postgres.dbname,
        "POSTGRES_USER": postgres.username,
        "POSTGRES_PASSWORD": postgres.password,
        "POSTGRES_CONNECT_TIMEOUT_S": "3",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    with psycopg.connect(settings.postgres_conninfo, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        for script in sorted(MIGRATIONS.glob("V*__*.sql"), key=lambda p: int(p.name[1:].split("__")[0])):
            conn.execute(script.read_text(encoding="utf-8"))
    return settings


@pytest.fixture
def pool(settings):
    pool = build_pool(settings)
    pool.wait(timeout=10)
    yield pool
    pool.close()


def insert_incident(conninfo: str, *, minutes: int, service: str = "checkout", severity: str = "HIGH",
                    title: str = "5xx spike", raw_payload: dict | None = None) -> uuid.UUID:
    incident_id = uuid.uuid4()
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(
            """INSERT INTO incidents (id, source, service_name, severity, title, raw_payload, status, created_at)
               VALUES (%s, 'prometheus', %s, %s, %s, %s::jsonb, 'OPEN', %s)""",
            (incident_id, service, severity, title, json.dumps(raw_payload or {}), T0 + timedelta(minutes=minutes)),
        )
    return incident_id


def insert_investigation(conninfo: str, incident_id: uuid.UUID, summary: str = "written by the worker") -> uuid.UUID:
    event_id = uuid.uuid4()
    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute(
            """INSERT INTO investigations (id, incident_id, event_id, status, summary, recommended_actions,
                                           priority, category, processor_version)
               VALUES (%s, %s, %s, 'COMPLETED', %s, '["keep me"]'::jsonb, 'P9', 'manual', 'worker-v0')""",
            (uuid.uuid4(), incident_id, event_id, summary),
        )
    return event_id


def investigations(conninfo: str) -> dict[uuid.UUID, tuple]:
    """Full snapshot of `investigations`, keyed by incident_id."""
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute(
            """SELECT incident_id, id, event_id, status, summary, root_cause, confidence, recommended_actions,
                      priority, category, processor_version, created_at, updated_at
               FROM investigations""").fetchall()
    return {row[0]: row[1:] for row in rows}


def run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = backfill.main(list(args), out=out)
    return code, out.getvalue()


# --- synthetic event_id ---------------------------------------------------------------------------

def test_synthetic_event_id_is_stable_uuid5_per_incident():
    incident = uuid.UUID("ba507fb6-d9d7-4322-bcab-ecf46f898333")

    assert BACKFILL_NAMESPACE == uuid.uuid5(uuid.NAMESPACE_URL, "urn:incident-platform:investigation-backfill")
    # Pinned value: must never change, or already-backfilled incidents would get a different event_id.
    assert synthetic_event_id(incident) == uuid.UUID("7aee374f-1fb4-5a07-b61f-556096786ca4")
    assert synthetic_event_id(incident).version == 5
    assert synthetic_event_id(incident) != synthetic_event_id(uuid.uuid4())


# --- dry-run --------------------------------------------------------------------------------------

def test_dry_run_lists_incidents_without_investigation_and_writes_nothing(settings):
    conninfo = settings.postgres_conninfo
    covered = insert_incident(conninfo, minutes=0, service="payments")
    insert_investigation(conninfo, covered)
    first = insert_incident(conninfo, minutes=1, service="checkout", severity="CRITICAL")
    second = insert_incident(conninfo, minutes=2, service="search", severity="LOW")
    before = investigations(conninfo)

    code, output = run()

    assert code == 0
    assert investigations(conninfo) == before
    assert "DRY RUN" in output
    assert "incidents: 3 total, 1 with investigation, 2 without investigation" in output
    lines = output.splitlines()
    first_line = next(line for line in lines if str(first) in line)
    second_line = next(line for line in lines if str(second) in line)
    assert lines.index(first_line) < lines.index(second_line)            # ordered by created_at
    assert first_line.split() == [str(first), "checkout", "CRITICAL", (T0 + timedelta(minutes=1)).isoformat()]
    assert second_line.split() == [str(second), "search", "LOW", (T0 + timedelta(minutes=2)).isoformat()]
    assert str(covered) not in output


def test_dry_run_on_fully_covered_database_reports_zero(settings):
    incident = insert_incident(settings.postgres_conninfo, minutes=0)
    insert_investigation(settings.postgres_conninfo, incident)

    code, output = run()

    assert code == 0
    assert "1 total, 1 with investigation, 0 without investigation" in output
    assert "INCIDENT_ID" not in output


# --- --apply --------------------------------------------------------------------------------------

def test_apply_creates_placeholder_investigations_with_synthetic_event_ids(settings):
    conninfo = settings.postgres_conninfo
    down = insert_incident(conninfo, minutes=0, severity="CRITICAL", title="checkout down")
    slow = insert_incident(conninfo, minutes=1, severity="MEDIUM", title="p99 latency high")

    code, output = run("--apply")

    assert code == 0
    assert "summary: succeeded=2 skipped=0 failed=0" in output
    rows = investigations(conninfo)
    assert set(rows) == {down, slow}
    for incident_id, (priority, category) in {down: ("P1", "availability"), slow: ("P3", "latency")}.items():
        _, event_id, status, summary, root_cause, confidence, actions, row_priority, row_category, version, *_ = \
            rows[incident_id]
        assert event_id == synthetic_event_id(incident_id)
        assert (status, row_priority, row_category, version) == ("COMPLETED", priority, category, PROCESSOR_NAME)
        assert summary.startswith(f"{priority} {category} incident on 'checkout' from prometheus")
        assert (root_cause, confidence) == (None, None)
        assert len(actions) == 2
        assert f"CREATED  {incident_id}  event_id={event_id}" in output


def test_apply_twice_is_idempotent(settings):
    conninfo = settings.postgres_conninfo
    for minutes in range(3):
        insert_incident(conninfo, minutes=minutes)

    first_code, first_output = run("--apply")
    after_first = investigations(conninfo)
    second_code, second_output = run("--apply")

    assert (first_code, second_code) == (0, 0)
    assert "succeeded=3 skipped=0 failed=0" in first_output
    assert "APPLY: 0 incident(s) without investigation" in second_output
    assert "succeeded=0 skipped=0 failed=0" in second_output
    assert investigations(conninfo) == after_first          # same rows, same ids, same timestamps
    _, dry_output = run()
    assert "3 total, 3 with investigation, 0 without investigation" in dry_output


def test_existing_investigation_is_not_overwritten(settings):
    conninfo = settings.postgres_conninfo
    covered = insert_incident(conninfo, minutes=0)
    insert_investigation(conninfo, covered, summary="original result")
    original = investigations(conninfo)[covered]
    uncovered = insert_incident(conninfo, minutes=1)

    code, output = run("--apply")

    assert code == 0
    assert "succeeded=1 skipped=0 failed=0" in output
    rows = investigations(conninfo)
    assert rows[covered] == original
    assert rows[covered][3] == "original result"
    assert str(covered) not in output
    assert rows[uncovered][1] == synthetic_event_id(uncovered)


def test_investigation_created_after_listing_is_skipped_not_overwritten(settings, pool):
    """Race with the worker: the incident gets an investigation between the listing and the insert."""
    conninfo = settings.postgres_conninfo
    raced = insert_incident(conninfo, minutes=0)
    other = insert_incident(conninfo, minutes=1)
    repository = PostgresInvestigationRepository(pool)

    class WorkerWinsRace:
        def save(self, record):
            if record.incident_id == raced:
                insert_investigation(conninfo, raced, summary="worker was first")
            return repository.save(record)

    out = io.StringIO()
    summary = backfill.apply(PostgresIncidentSource(pool), WorkerWinsRace(), PlaceholderInvestigationProcessor(), out)

    assert (summary.succeeded, summary.skipped, summary.failed) == (1, 1, 0)
    assert summary.ok
    rows = investigations(conninfo)
    assert rows[raced][3] == "worker was first"
    assert rows[other][1] == synthetic_event_id(other)
    assert f"SKIPPED  {raced}" in out.getvalue()


@pytest.mark.parametrize("failure", ["processor_raises", "incident_deleted_after_listing"])
def test_one_failing_incident_does_not_stop_or_roll_back_the_others(settings, pool, failure):
    conninfo = settings.postgres_conninfo
    first, broken, last = (insert_incident(conninfo, minutes=m) for m in range(3))
    source = PostgresIncidentSource(pool)
    processor = PlaceholderInvestigationProcessor()

    if failure == "processor_raises":
        class Flaky:
            def process(self, event):
                if event.payload.incident_id == broken:
                    raise RuntimeError("boom")
                return processor.process(event)
        used_processor, used_source = Flaky(), source
    else:
        class DeletesAfterListing:
            def without_investigation(self):
                incidents = source.without_investigation()
                with psycopg.connect(conninfo, autocommit=True) as conn:
                    conn.execute("DELETE FROM incidents WHERE id = %s", (broken,))
                return incidents
        used_processor, used_source = processor, DeletesAfterListing()

    out = io.StringIO()
    summary = backfill.apply(used_source, PostgresInvestigationRepository(pool), used_processor, out)

    assert (summary.succeeded, summary.skipped, summary.failed) == (2, 0, 1)
    assert not summary.ok
    assert [incident for incident, _ in summary.failures] == [broken]
    assert set(investigations(conninfo)) == {first, last}   # committed despite the failure in between
    assert f"FAILED   {broken}" in out.getvalue()
    assert "summary: succeeded=2 skipped=0 failed=1" in out.getvalue()

    if failure == "processor_raises":   # a later run picks up only what is still missing
        retry = backfill.apply(source, PostgresInvestigationRepository(pool), processor, io.StringIO())
        assert (retry.candidates, retry.succeeded) == (1, 1)
        assert set(investigations(conninfo)) == {first, broken, last}


def test_apply_exit_code_is_1_when_an_incident_fails(settings, monkeypatch):
    insert_incident(settings.postgres_conninfo, minutes=0)

    def explode(self, event):
        raise RuntimeError("boom")

    monkeypatch.setattr(PlaceholderInvestigationProcessor, "process", explode)
    code, output = run("--apply")

    assert code == 1
    assert "succeeded=0 skipped=0 failed=1" in output


@pytest.mark.parametrize("args", [(), ("--apply",)])
def test_unreachable_database_exits_1(monkeypatch, capsys, args):
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")
    monkeypatch.setenv("POSTGRES_CONNECT_TIMEOUT_S", "1")

    code, _ = run(*args)

    assert code == 1
    assert "postgresql unavailable" in capsys.readouterr().err


def test_schema_without_v3_is_reported_as_unavailable(settings, capsys):
    with psycopg.connect(settings.postgres_conninfo, autocommit=True) as conn:
        conn.execute("DROP TABLE investigations CASCADE")  # V5 references it

    code, _ = run()

    assert code == 1
    assert "Flyway migration V3" in capsys.readouterr().err
