"""Worker health: Redis and PostgreSQL are both mandatory (unlike core-api readiness, which ignores Redis)."""

from __future__ import annotations

import time

import fakeredis
import pytest
from conftest import FakeInvestigationRepository

from agent_worker import health
from agent_worker.config import Settings

SETTINGS = Settings()


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def client(server):
    client = fakeredis.FakeRedis(server=server, decode_responses=True)
    client.xgroup_create(SETTINGS.stream_key, SETTINGS.consumer_group, id="0", mkstream=True)
    return client


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def test_healthy_when_redis_and_postgres_are_up(client, repo):
    assert health.check_dependencies(client, repo, SETTINGS) == []


def test_unhealthy_when_redis_is_down(server, client, repo):
    server.connected = False

    problems = health.check_dependencies(client, repo, SETTINGS)

    assert len(problems) == 1
    assert problems[0].startswith("redis: unreachable")


def test_unhealthy_when_postgres_is_down(client, repo):
    repo.unavailable = True

    problems = health.check_dependencies(client, repo, SETTINGS)

    assert len(problems) == 1
    assert problems[0].startswith("postgresql:")


def test_unhealthy_when_both_are_down_reports_both(server, client, repo):
    server.connected = False
    repo.unavailable = True

    problems = health.check_dependencies(client, repo, SETTINGS)

    assert [p.split(":")[0] for p in problems] == ["redis", "postgresql"]


def test_unhealthy_when_investigations_table_is_missing(client, repo):
    repo.ready = False

    assert health.check_dependencies(client, repo, SETTINGS) == [
        "postgresql: table 'investigations' does not exist yet"
    ]


def test_unhealthy_when_consumer_group_is_missing(repo):
    bare = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    bare.xadd(SETTINGS.stream_key, {"k": "v"})

    problems = health.check_dependencies(bare, repo, SETTINGS)

    assert problems == [f"redis: consumer group '{SETTINGS.consumer_group}' missing"]


def test_unhealthy_when_stream_does_not_exist(repo):
    bare = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)

    problems = health.check_dependencies(bare, repo, SETTINGS)

    assert len(problems) == 1 and problems[0].startswith("redis:")


@pytest.mark.parametrize(("problems", "exit_code", "stream"), [([], 0, "out"), (["redis: unreachable (x)"], 1, "err")])
def test_main_exit_code_and_output(monkeypatch, capsys, problems, exit_code, stream):
    monkeypatch.setattr(health, "check", lambda settings: problems)

    assert health.main() == exit_code

    captured = capsys.readouterr()
    assert ("ready" if not problems else problems[0]) in getattr(captured, stream)


def test_main_against_unreachable_redis_and_postgres_exits_1(monkeypatch, capsys):
    """Real clients, nothing listening: the probe must fail fast instead of hanging."""
    monkeypatch.setenv("REDIS_HOST", "127.0.0.1")
    monkeypatch.setenv("REDIS_PORT", "1")
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")
    monkeypatch.setenv("POSTGRES_CONNECT_TIMEOUT_S", "1")

    started = time.monotonic()
    assert health.main() == 1
    # Must answer well inside the Compose healthcheck timeout (10 s); redis-py's default retries took ~27 s.
    assert time.monotonic() - started < 8

    err = capsys.readouterr().err
    assert "redis: unreachable" in err
    assert "postgresql:" in err
