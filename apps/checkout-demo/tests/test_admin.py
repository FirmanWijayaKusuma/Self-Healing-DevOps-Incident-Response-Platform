"""checkout-demo admin endpoints: token handling, the restart rules and the exit of the process."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from checkout_demo import __main__ as entry
from checkout_demo.admin import EXIT_DELAY_S, MIN_UPTIME_S, RESTART_EXIT_CODE, read_token, token_file_from_env
from checkout_demo.app import create_app

TOKEN = "unit-test-only-not-a-real-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class Harness:
    """The app with a fake uptime clock, a recorded sleep and a recorded exit instead of a real one."""

    def __init__(self, token_file: Path) -> None:
        self.now = 1000.0
        self.events: list[str] = []
        self.client = TestClient(create_app(
            traffic_rps=0, sleep=self.sleep, uptime_clock=lambda: self.now, restart_token_file=token_file,
            request_exit=lambda: self.events.append("exit")))

    async def sleep(self, seconds: float) -> None:
        self.events.append(f"sleep {seconds:g}")


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "restart-token"
    path.write_text(TOKEN + "\n", encoding="ascii")
    return path


@pytest.fixture
def harness(token_file: Path) -> Harness:
    harness = Harness(token_file)
    harness.now += MIN_UPTIME_S
    return harness


def test_boot_id_is_in_healthz_and_admin_info(harness: Harness) -> None:
    health = harness.client.get("/healthz").json()
    info = harness.client.get("/admin/info", headers=AUTH).json()

    assert health["status"] == "ok"
    assert str(uuid.UUID(health["bootId"])) == health["bootId"] == info["bootId"]
    assert health["startedAt"] == info["startedAt"]
    assert datetime.fromisoformat(info["startedAt"]).tzinfo is not None
    assert info["uptimeSeconds"] == 30.0


def test_unhealthy_healthz_still_shows_the_boot_id(harness: Harness) -> None:
    boot_id = harness.client.get("/healthz").json()["bootId"]
    harness.client.post("/chaos/unhealthy", json={"enabled": True})
    response = harness.client.get("/healthz")
    assert response.status_code == 503 and response.json()["bootId"] == boot_id


def test_every_process_gets_its_own_boot_id(token_file: Path) -> None:
    ids = {Harness(token_file).client.get("/healthz").json()["bootId"] for _ in range(3)}
    assert len(ids) == 3


def test_restart_answers_202_and_then_exits(harness: Harness) -> None:
    boot_id = harness.client.get("/healthz").json()["bootId"]

    response = harness.client.post("/admin/restart", headers=AUTH)

    assert response.status_code == 202
    assert response.json() == {"bootId": boot_id, "restarting": True}
    assert harness.events == [f"sleep {EXIT_DELAY_S:g}", "exit"]


def test_second_restart_while_exiting_is_409(harness: Harness) -> None:
    assert harness.client.post("/admin/restart", headers=AUTH).status_code == 202
    assert harness.client.post("/admin/restart", headers=AUTH).status_code == 409
    assert harness.events.count("exit") == 1


@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": ""},
    {"Authorization": "Bearer"},
    {"Authorization": "Bearer "},
    {"Authorization": "Bearer wrong"},
    {"Authorization": f"Bearer {TOKEN}x"},
    {"Authorization": f"Bearer {TOKEN[:-1]}"},
    {"Authorization": f"Basic {TOKEN}"},
    {"Authorization": TOKEN},
    {"Authorization": b"Bearer \xe9\xff"},   # non-ASCII must be a 401, not a TypeError from compare_digest
])
@pytest.mark.parametrize(("method", "path"), [("GET", "/admin/info"), ("POST", "/admin/restart")])
def test_wrong_or_missing_token_is_401(harness: Harness, headers: dict, method: str, path: str) -> None:
    response = harness.client.request(method, path, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "bootId" not in response.json()
    assert harness.events == []


@pytest.mark.parametrize("content", [None, b"", b" \r\n ", "directory", "token".encode("utf-16"), b"a" * 5000],
                         ids=["missing", "empty", "blank", "directory", "utf-16", "too-long"])
def test_without_a_usable_token_file_admin_is_503_and_the_service_runs(tmp_path: Path, content: object) -> None:
    path = tmp_path / "restart-token"
    if content == "directory":
        path.mkdir()   # what Docker Desktop leaves behind when the file did not exist
    elif content is not None:
        path.write_bytes(content)
    harness = Harness(path)
    harness.now += MIN_UPTIME_S

    for headers in ({}, AUTH, {"Authorization": "Bearer "}):
        assert harness.client.get("/admin/info", headers=headers).status_code == 503
        assert harness.client.post("/admin/restart", headers=headers).status_code == 503
    assert harness.client.get("/healthz").status_code == 200
    assert harness.client.post("/checkout").status_code == 200
    assert harness.events == []


def test_a_token_written_later_is_picked_up(tmp_path: Path) -> None:
    path = tmp_path / "restart-token"
    harness = Harness(path)
    assert harness.client.get("/admin/info", headers=AUTH).status_code == 503
    path.write_text(TOKEN, encoding="ascii")
    assert harness.client.get("/admin/info", headers=AUTH).status_code == 200


def test_restart_below_the_minimum_uptime_is_409(token_file: Path) -> None:
    harness = Harness(token_file)
    harness.now += MIN_UPTIME_S - 0.1
    response = harness.client.post("/admin/restart", headers=AUTH)
    assert response.status_code == 409 and "30 seconds" in response.json()["error"]
    assert harness.events == []

    harness.now += 0.1
    assert harness.client.post("/admin/restart", headers=AUTH).status_code == 202


def test_tokens_are_never_logged(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    harness.client.get("/admin/info", headers={"Authorization": "Bearer presented-wrong-value"})
    harness.client.post("/admin/restart", headers=AUTH)
    assert "admin request refused" in caplog.text and "restart requested" in caplog.text
    assert TOKEN not in caplog.text and "presented-wrong-value" not in caplog.text
    assert "bearer" not in caplog.text.lower()


def test_token_file_path_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch, token_file: Path) -> None:
    monkeypatch.delenv("CHECKOUT_DEMO_RESTART_TOKEN_FILE", raising=False)
    assert token_file_from_env() == Path("/run/secrets/checkout-demo-restart-token")
    monkeypatch.setenv("CHECKOUT_DEMO_RESTART_TOKEN_FILE", str(token_file))
    assert read_token(token_file_from_env()) == TOKEN.encode()


@pytest.mark.parametrize(("started", "restart", "expected"), [
    (True, True, RESTART_EXIT_CODE), (True, False, 0), (False, False, 3)])
def test_exit_code_of_the_process(monkeypatch: pytest.MonkeyPatch, started: bool, restart: bool,
                                  expected: int) -> None:
    def run(self: entry.RestartableServer) -> None:
        self.started = started
        if restart:
            self.request_restart()
            assert self.should_exit

    monkeypatch.setattr(entry.RestartableServer, "run", run)
    assert entry.main() == expected


def test_the_app_is_wired_to_the_server_exit(monkeypatch: pytest.MonkeyPatch, token_file: Path) -> None:
    monkeypatch.setenv("CHECKOUT_DEMO_RESTART_TOKEN_FILE", str(token_file))
    monkeypatch.setattr("checkout_demo.admin.MIN_UPTIME_S", 0.0)
    monkeypatch.setattr("checkout_demo.admin.EXIT_DELAY_S", 0.0)
    server = entry.build_server(8090)
    assert TestClient(server.config.app).post("/admin/restart", headers=AUTH).status_code == 202
    assert server.restart_requested and server.should_exit
