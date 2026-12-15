"""Real restarts (Task 009) without restarting anything: the HttpRestartExecutor against a scripted transport and
against a fake HTTP server on 127.0.0.1, the hybrid routing, the REMEDIATION_RESTART_* settings, and the rule that
the token never leaves the Authorization header. The cooldown is in test_remediation_verification_persistence.py.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest
from conftest import LOCAL_FAKE_SERVERS
from test_remediation_executor import (
    FakeExecutionRepository,
    approved_envelope,
    make_consumer,
    publish,
    request,
    stored,
)

from agent_worker import main as worker_main
from agent_worker.config import Settings, parse_restart_targets
from agent_worker.execution_store import RESTART_UNCONFIRMED_PREFIX
from agent_worker.executor import ExecutionFailedError, HybridExecutor, SimulatedExecutor, build_executor
from agent_worker.http_restart import HttpRestartExecutor, read_token
from agent_worker.remediation import CATALOG
from agent_worker.remediation_executor import ExecutionOutcome

TOKEN = "unit-test-only-not-a-real-token"
OLD, NEW = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))
TARGET = "http://checkout:8090"


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "restart-token"
    path.write_bytes(TOKEN.encode() + b"\r\n")
    return path


class Target:
    """A scripted service: each health answer is a (status, bootId) pair or an exception; the last one repeats."""

    def __init__(self, *health: Any, info: Any = (200, OLD), restart: Any = (202, OLD)) -> None:
        self.health = list(health) or [(200, NEW)]
        self.info, self.restart = info, restart
        self.calls: list[str] = []
        self.auth: list[str | None] = []
        self.now = 0.0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        self.auth.append(request.headers.get("authorization"))
        if request.url.path == "/admin/info":
            answer = self.info
        elif request.url.path == "/admin/restart":
            answer = self.restart
        else:
            answer = self.health.pop(0) if len(self.health) > 1 else self.health[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        status, boot_id = answer
        return httpx.Response(status, json={"bootId": boot_id, "status": "ok" if status == 200 else "unhealthy"})

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def executor(self, token_file: Path, timeout_s: float = 60) -> HttpRestartExecutor:
        return HttpRestartExecutor({"checkout": TARGET}, token_file, timeout_s, 300,
                                   transport=httpx.MockTransport(self), clock=lambda: self.now, sleep=self.sleep)


def failure(target: Target, token_file: Path, **kwargs: Any) -> str:
    with pytest.raises(ExecutionFailedError) as caught:
        target.executor(token_file, **kwargs).execute(request("RESTART_SERVICE"))
    assert caught.value.__cause__ is None
    assert TOKEN not in str(caught.value)
    return str(caught.value)


# ---- the restart ----------------------------------------------------------------------------------------------


def test_restart_waits_for_a_healthy_new_process(token_file):
    target = Target((200, OLD), httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), (503, NEW), (200, NEW))

    result = target.executor(token_file).execute(request("RESTART_SERVICE"))

    # 0.5 s per poll: old process last seen at 0.5 s, healthy new one at 2.5 s.
    assert result == {"restarted": True, "targetService": "checkout", "previousBootId": OLD, "newBootId": NEW,
                      "downtimeMs": 2000}
    assert target.calls == ["GET /admin/info", "POST /admin/restart"] + ["GET /healthz"] * 5
    assert target.auth == [f"Bearer {TOKEN}"] * 2 + [None] * 5  # /healthz never sees the token


def test_the_accepting_process_is_the_one_that_must_go_away(token_file):
    """The service restarted on its own between the two admin calls: its new bootId must not pass as the result."""
    newer = str(uuid.UUID(int=3))
    target = Target((200, NEW), (200, newer), restart=(202, NEW))
    result = target.executor(token_file).execute(request("RESTART_SERVICE"))
    assert (result["previousBootId"], result["newBootId"]) == (NEW, newer)


@pytest.mark.parametrize(("where", "answer", "message"), [
    ("info", (401, OLD), "refused the restart token (HTTP 401)"),
    ("info", (503, OLD), "no usable restart token configured (HTTP 503)"),
    ("info", (404, OLD), "HTTP 404 instead of 200"),
    ("info", (200, "not-a-uuid"), "did not report a bootId"),
    ("info", httpx.Response(200, text="<html>"), "did not report a bootId"),
    ("info", httpx.Response(200, json=[1]), "did not report a bootId"),
    ("info", httpx.ConnectError("x"), "checkout is unreachable (ConnectError)"),
    ("info", httpx.ReadTimeout("x"), "checkout is unreachable (ReadTimeout)"),
    ("restart", (401, OLD), "refused the restart token (HTTP 401)"),
    ("restart", (409, OLD), "started too recently or is already restarting (HTTP 409)"),
    ("restart", httpx.Response(307, headers={"location": "http://elsewhere/steal"}), "HTTP 307 instead of 202"),
    ("restart", httpx.ConnectError("x"), "checkout is unreachable (ConnectError)"),
])
def test_refusals_fail_without_a_retry_and_without_counting_as_a_restart(token_file, where, answer, message):
    target = Target(**{where: answer})

    error = failure(target, token_file)

    assert message in error and not error.startswith(RESTART_UNCONFIRMED_PREFIX)
    assert target.calls == ["GET /admin/info"] + (["POST /admin/restart"] if where == "restart" else [])


@pytest.mark.parametrize("answer", [httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x"), ValueError(TOKEN)])
def test_no_answer_to_the_restart_request_is_unconfirmed_and_not_repeated(token_file, answer):
    target = Target(restart=answer)
    error = failure(target, token_file)
    assert error.startswith(RESTART_UNCONFIRMED_PREFIX) and type(answer).__name__ in error
    assert target.calls.count("POST /admin/restart") == 1


@pytest.mark.parametrize(("health", "last"), [
    ((200, OLD), "the old process still answers"),
    (httpx.ConnectError("x"), "no answer"),
    ((503, NEW), "unhealthy (HTTP 503)"),
    (httpx.Response(200, text="ok"), "unhealthy (HTTP 200)"),  # healthy, but not provably a new process
])
def test_timeout_is_a_failure_with_the_last_observation(token_file, health, last):
    target = Target(health)
    error = failure(target, token_file, timeout_s=5)
    assert error == (f"{RESTART_UNCONFIRMED_PREFIX} checkout was not healthy with a new bootId within 5 s "
                     f"(last check: {last})")
    assert target.now == 5 and target.calls.count("POST /admin/restart") == 1


@pytest.mark.parametrize("content", [None, b"", b"\r\n", "directory", TOKEN.encode("utf-16"), b"two words",
                                     b"a" * 5000],
                         ids=["missing", "empty", "blank", "directory", "utf-16", "space", "too-long"])
def test_unusable_token_file_fails_before_any_request(tmp_path, content):
    path = tmp_path / "restart-token"
    if content == "directory":
        path.mkdir()
    elif content is not None:
        path.write_bytes(content)
    target = Target()
    assert "restart token file is missing, empty or unusable" in failure(target, path)
    assert target.calls == []


def test_token_is_read_per_execution(token_file):
    assert read_token(token_file) == TOKEN
    target = Target()
    executor = target.executor(token_file)
    executor.execute(request("RESTART_SERVICE"))
    token_file.write_text("rotated-test-value", encoding="ascii")
    executor.execute(request("RESTART_SERVICE"))
    assert target.auth[-3] == "Bearer rotated-test-value"


def test_a_service_outside_the_allowlist_is_never_called(token_file):
    target = Target()
    with pytest.raises(ExecutionFailedError, match="not in REMEDIATION_RESTART_TARGETS"):
        target.executor(token_file).execute(request("RESTART_SERVICE", targetService="payments"))
    assert target.calls == []


# ---- routing ---------------------------------------------------------------------------------------------------


def hybrid(target: Target, token_file: Path) -> HybridExecutor:
    return HybridExecutor(target.executor(token_file), SimulatedExecutor())


def test_only_allowlisted_restarts_are_real(token_file):
    router = hybrid(Target(), token_file)
    assert router.select("RESTART_SERVICE", {"targetService": "checkout"}).name == "http-restart-v1"
    for parameters in ({"targetService": "payments"}, {"targetService": "Checkout"}, {"targetService": ["checkout"]},
                       {}):
        assert router.select("RESTART_SERVICE", parameters).name == "simulated-v1"
    for action in set(CATALOG) - {"RESTART_SERVICE"}:
        assert router.select(action, {"targetService": "checkout"}).name == "simulated-v1"


def test_build_executor_per_mode():
    env = {"REMEDIATION_RESTART_TARGETS": "checkout=http://checkout:8090"}
    restart = ("RESTART_SERVICE", {"targetService": "checkout"})
    # The allowlist alone changes nothing: simulated mode stays simulated.
    assert build_executor(Settings.from_env(env)).select(*restart).name == "simulated-v1"

    selected = build_executor(Settings.from_env({**env, "REMEDIATION_EXECUTOR": "hybrid",
                                                 "REMEDIATION_RESTART_COOLDOWN_S": "120"})).select(*restart)
    assert selected.name == "http-restart-v1" and selected.cooldown_s == 120


def run_restart(target: Target, token_file: Path) -> tuple[ExecutionOutcome, dict[str, Any], FakeExecutionRepository]:
    proposal = stored(action_type="RESTART_SERVICE", parameters={"targetService": "checkout"})
    repository = FakeExecutionRepository(proposal)
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    consumer = make_consumer(client, repository, hybrid(target, token_file))
    publish(client, approved_envelope(proposal))
    [outcome] = consumer.poll_once()
    assert consumer.poll_once() == []  # acknowledged: no automatic retry, whatever the outcome
    return outcome, repository.executions[proposal.id], repository


def test_consumer_stores_a_real_restart_under_its_own_executor_name(token_file):
    outcome, row, repository = run_restart(Target(), token_file)
    assert outcome is ExecutionOutcome.SUCCEEDED
    assert row["result"]["newBootId"] == NEW and row["executor"] == "http-restart-v1"
    assert repository.cooldowns == [300]


@pytest.mark.parametrize("target", [
    Target(), Target(info=(401, OLD)), Target(restart=(409, OLD)), Target(restart=httpx.ReadTimeout(TOKEN)),
    Target(restart=RuntimeError(f"Bearer {TOKEN}")), Target(info=httpx.LocalProtocolError(f"Bearer {TOKEN}")),
], ids=["ok", "401", "409", "timeout", "bug", "protocol-error"])
def test_token_never_reaches_result_error_audit_or_logs(token_file, target, caplog):
    caplog.set_level(logging.DEBUG)
    _, row, repository = run_restart(target, token_file)
    assert TOKEN not in json.dumps([row["result"], row["error"], repository.audit])
    assert TOKEN not in caplog.text and "Bearer" not in caplog.text


# ---- settings ----------------------------------------------------------------------------------------------------


def test_restart_settings_defaults_and_values():
    defaults = Settings.from_env({})
    assert (defaults.remediation_restart_targets, defaults.remediation_restart_timeout_s,
            defaults.remediation_restart_cooldown_s, defaults.remediation_verify_timeout_s,
            defaults.remediation_restart_token_file) == (
        (), 60, 300, 300, "/run/secrets/checkout-demo-restart-token")
    settings = Settings.from_env({
        "REMEDIATION_EXECUTOR": " Hybrid ", "REMEDIATION_RESTART_TIMEOUT_S": "90",
        "REMEDIATION_RESTART_TARGETS": " checkout-demo = http://checkout-demo:8090/ , pay.v2=https://pay_2,"})
    assert settings.remediation_restart_targets == (
        ("checkout-demo", "http://checkout-demo:8090"), ("pay.v2", "https://pay_2"))


@pytest.mark.parametrize("raw", [
    "checkout-demo", "=http://checkout-demo", "http://checkout-demo:8090", "bad name=http://a",
    "a=ftp://host", "a=//host", "a=host:8090", "a=", "a=http://", "a=http://:8090",
    "a=http://user:pw@host", "a=http://@host", "a=http://host/admin", "a=http://host?x=1", "a=http://host#f",
    "a=http://host:0", "a=http://host:99999", "a=http://host:abc", "a=http://ho st",
    "a=http://example.com", "a=http://host.docker.internal:2375", "a=http://localhost:8090",
    "a=http://127.0.0.1:8090", "a=http://2130706433", "a=http://0x7f000001", "a=http://[::1]:8090",
    "a=http://169.254.169.254", "a=unix:///var/run/docker.sock", "a=http://host,a=http://other",
])
def test_malformed_restart_targets_stop_the_startup(raw, monkeypatch, capsys):
    with pytest.raises(ValueError, match="REMEDIATION_RESTART_TARGETS"):
        parse_restart_targets(raw)
    monkeypatch.setenv("REMEDIATION_RESTART_TARGETS", raw)  # also in simulated mode: a typo shows up at once
    assert worker_main.main() == 2
    err = capsys.readouterr().err
    assert "invalid configuration" in err and "user:pw" not in err


@pytest.mark.parametrize("name", ["REMEDIATION_RESTART_TIMEOUT_S", "REMEDIATION_RESTART_COOLDOWN_S",
                                  "REMEDIATION_VERIFY_TIMEOUT_S"])
@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "100000"])
def test_durations_out_of_range_are_refused(name, value):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: value})


def test_the_execution_lock_outlives_the_longest_restart():
    simulated = Settings(remediation_restart_timeout_s=600)
    assert simulated.execution_lock_ttl_ms == simulated.lock_ttl_ms == 60_000
    real = Settings(remediation_executor="hybrid", remediation_restart_timeout_s=60)
    assert real.execution_lock_ttl_ms == real.for_remediation_executor().execution_lock_ttl_ms == 90_000


def test_startup_log_says_what_is_real(caplog):
    caplog.set_level(logging.INFO)
    processor, _ = worker_main.build_processor(Settings())
    worker_main.log_startup(Settings(), processor)
    assert "executor=simulated (simulated: no real infrastructure is touched)" in caplog.text
    worker_main.log_startup(Settings(remediation_executor="hybrid"), processor)
    assert "every action is simulated" in caplog.text
    worker_main.log_startup(Settings(remediation_executor="hybrid",
                                     remediation_restart_targets=(("checkout", TARGET),)), processor)
    assert "REAL restarts of checkout via http://checkout:8090" in caplog.text


# ---- integration: a real HTTP server that "restarts" -------------------------------------------------------------


class FakeService:
    """checkout-demo's admin contract on 127.0.0.1. A restart drops connections for a moment, then a new bootId."""

    def __init__(self) -> None:
        self.boot_id = str(uuid.uuid4())
        self.restarts = 0
        self.dropping = 0
        service = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/healthz":
                    if service.dropping > 0:
                        service.dropping -= 1
                        self.close_connection = True  # no answer at all, like a process that is gone
                        return
                    self.answer(200, {"status": "ok", "bootId": service.boot_id})
                else:
                    self.admin(200, {"bootId": service.boot_id})

            def do_POST(self) -> None:
                previous = service.boot_id
                if self.admin(202, {"bootId": previous, "restarting": True}):
                    service.restarts += 1
                    service.dropping = 1
                    service.boot_id = str(uuid.uuid4())

            def admin(self, status: int, body: dict[str, Any]) -> bool:
                allowed = self.headers.get("Authorization") == f"Bearer {TOKEN}"
                self.answer(status if allowed else 401, body if allowed else {"error": "no"})
                return allowed

            def log_message(self, *args: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port


@pytest.fixture
def service() -> Iterator[FakeService]:
    fake = FakeService()
    thread = threading.Thread(target=fake.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    LOCAL_FAKE_SERVERS.add(fake.port)
    yield fake
    LOCAL_FAKE_SERVERS.discard(fake.port)
    fake.server.shutdown()
    fake.server.server_close()
    thread.join(5)


def real_executor(port: int, token_file: Path) -> HttpRestartExecutor:
    sleep: Callable[[float], None] = lambda _: None  # noqa: E731
    return HttpRestartExecutor({"checkout": f"http://127.0.0.1:{port}"}, token_file, 10, 300, sleep=sleep)


def test_restart_over_real_http(service, token_file):
    before = service.boot_id
    result = real_executor(service.port, token_file).execute(request("RESTART_SERVICE"))
    assert result["previousBootId"] == before and result["newBootId"] == service.boot_id != before
    assert result["restarted"] is True and result["downtimeMs"] >= 0
    assert service.restarts == 1


def test_wrong_token_over_real_http_restarts_nothing(service, token_file):
    token_file.write_text("some-other-test-value", encoding="ascii")
    with pytest.raises(ExecutionFailedError, match="HTTP 401"):
        real_executor(service.port, token_file).execute(request("RESTART_SERVICE"))
    assert service.restarts == 0
