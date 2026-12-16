"""Remediation executor (Task 005b) without Docker: the simulated executor, its settings, the remediation.approved
contract against core-api's Java record, the consumer's decisions with an in-memory repository (outages,
invalid events, refusals), the multi-thread run of main, and a static check that nothing in the worker package can
reach processes, containers or clusters. Real restarts over HTTP are in test_http_restart.py. PostgreSQL behaviour is in test_remediation_execution_persistence.py.
"""

from __future__ import annotations

import ast
import json
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fakeredis
import pytest
import redis

from agent_worker import main as worker_main
from agent_worker.config import Settings
from agent_worker.execution_store import Claim, ClaimKind, StoredProposal
from agent_worker.executor import (
    SIMULATED_EXECUTOR_VERSION,
    ExecutionFailedError,
    ExecutionRequest,
    SimulatedExecutor,
    build_executor,
)
from agent_worker.models import RemediationApprovedPayload
from agent_worker.persistence import DatabaseUnavailableError
from agent_worker.redis_consumer import DependencyUnavailableError
from agent_worker.remediation import CATALOG
from agent_worker.remediation_executor import ExecutionOutcome, RemediationExecutionConsumer, refusal_reason

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "agent_worker"
JAVA_EVENTS = (Path(__file__).resolve().parents[2] / "core-api" / "src" / "main" / "java" / "com" / "incidentplatform"
               / "core" / "remediation" / "RemediationEvents.java")
STREAM = "remediation.approved"
GROUP = "remediation-executors"
DEAD_LETTER = "remediation.approved.dead-letter"

PROPOSAL_ID = uuid.UUID("0b6c3f9e-7a51-4c1e-9d6f-2f8a1b4c5d01")
INCIDENT_ID = uuid.UUID("0b6c3f9e-7a51-4c1e-9d6f-2f8a1b4c5d02")


def request(action_type: str = "ROLLBACK_DEPLOYMENT", **parameters: Any) -> ExecutionRequest:
    return ExecutionRequest(proposal_id=PROPOSAL_ID, incident_id=INCIDENT_ID, action_type=action_type,
                            parameters={"targetService": "checkout", **parameters},
                            risk_level=CATALOG[action_type].risk.value)


def stored(status: str = "APPROVED", action_type: str = "SCALE_UP", parameters: dict | None = None,
           service_name: str = "checkout", **overrides: Any) -> StoredProposal:
    values = dict(id=PROPOSAL_ID, incident_id=INCIDENT_ID, action_type=action_type,
                  parameters=parameters if parameters is not None else {"targetService": "checkout", "replicas": 3},
                  risk_level=CATALOG[action_type].risk.value if action_type in CATALOG else "LOW", status=status,
                  decided_by="alice", service_name=service_name)
    values.update(overrides)
    return StoredProposal(**values)


def approved_envelope(proposal: StoredProposal | None = None, **payload_overrides: Any) -> dict[str, Any]:
    proposal = proposal or stored()
    return {
        "eventId": str(uuid.uuid4()),
        "eventType": "remediation.approved",
        "occurredAt": "2026-12-11T10:00:00.123456Z",
        "aggregateType": "remediation_proposal",
        "aggregateId": str(proposal.id),
        "payload": {
            "proposalId": str(proposal.id),
            "incidentId": str(proposal.incident_id),
            "actionType": proposal.action_type,
            "parameters": proposal.parameters,
            "riskLevel": proposal.risk_level,
            "approvedBy": proposal.decided_by,
            "approvedAt": "2026-12-11T10:00:00.123456Z",
            **payload_overrides,
        },
    }


def fields_of(envelope: dict[str, Any]) -> dict[str, str]:
    """Stream fields exactly as core-api's OutboxPublisher writes them."""
    return {"eventId": envelope["eventId"], "eventType": envelope["eventType"], "event": json.dumps(envelope)}


# ---- simulated executor --------------------------------------------------------------------------------------


def test_simulated_executor_has_a_deterministic_result_for_every_catalog_action():
    executor = SimulatedExecutor()
    for action_type in CATALOG:
        parameters = {"replicas": 4} if action_type == "SCALE_UP" else {}
        first = executor.execute(request(action_type, **parameters))
        assert first == executor.execute(request(action_type, **parameters))  # deterministic
        assert first["simulated"] is True
        assert first["actionType"] == action_type and first["targetService"] == "checkout"
        json.dumps(first)  # storable as JSONB


def test_simulated_results_per_action():
    executor = SimulatedExecutor()
    assert executor.execute(request("ROLLBACK_DEPLOYMENT"))["rolledBackTo"] == "previous"
    assert executor.execute(request("SCALE_UP", replicas=7))["scaledTo"] == 7
    assert executor.execute(request("RESTART_SERVICE"))["restarted"] == "checkout"
    assert executor.execute(request("CLEAR_CACHE"))["cacheCleared"] is True
    assert executor.execute(request("NOTIFY_ONCALL"))["notified"] == "oncall"
    assert executor.name == SIMULATED_EXECUTOR_VERSION == "simulated-v1"


def test_simulated_executor_fails_only_the_listed_actions():
    executor = SimulatedExecutor(["CLEAR_CACHE"])
    with pytest.raises(ExecutionFailedError, match="simulated failure for CLEAR_CACHE"):
        executor.execute(request("CLEAR_CACHE"))
    assert executor.execute(request("NOTIFY_ONCALL"))["notified"] == "oncall"


# ---- settings / startup ---------------------------------------------------------------------------------------


def test_executor_settings_defaults():
    settings = Settings.from_env({})
    assert settings.remediation_executor == "simulated"
    assert settings.simulated_executor_fail_actions == ()
    assert (settings.remediation_stream_key, settings.remediation_consumer_group,
            settings.remediation_dead_letter_stream) == (STREAM, GROUP, DEAD_LETTER)
    assert isinstance(build_executor(settings), SimulatedExecutor)


def test_fail_actions_are_parsed_from_a_comma_separated_list():
    settings = Settings.from_env({"SIMULATED_EXECUTOR_FAIL_ACTIONS": " scale_up, ,CLEAR_CACHE,SCALE_UP "})
    assert settings.simulated_executor_fail_actions == ("SCALE_UP", "CLEAR_CACHE")
    with pytest.raises(ExecutionFailedError):
        build_executor(settings).execute(request("SCALE_UP", replicas=2))


def test_fail_actions_outside_the_catalog_are_refused():
    with pytest.raises(ValueError, match="SIMULATED_EXECUTOR_FAIL_ACTIONS has actionType"):
        Settings.from_env({"SIMULATED_EXECUTOR_FAIL_ACTIONS": "DROP_DATABASE"})


@pytest.mark.parametrize("value", ["kubectl", "docker", "real", "ssh"])
def test_unknown_remediation_executor_is_refused(value):
    with pytest.raises(ValueError, match="REMEDIATION_EXECUTOR must be one of"):
        Settings.from_env({"REMEDIATION_EXECUTOR": value})


def test_worker_does_not_start_with_an_unknown_executor(monkeypatch, capsys):
    monkeypatch.setenv("REMEDIATION_EXECUTOR", "kubectl")
    built = []
    monkeypatch.setattr(worker_main, "build_client", lambda settings: built.append("redis"))
    monkeypatch.setattr(worker_main, "build_pool", lambda settings: built.append("postgres"))

    assert worker_main.main() == 2

    err = capsys.readouterr().err
    assert "invalid configuration" in err and "REMEDIATION_EXECUTOR" in err and "kubectl" in err
    assert built == []  # nothing was connected, nothing was consumed


def test_compose_and_env_example_ship_the_simulated_executor():
    infra = Path(__file__).resolve().parents[3] / "infra"
    compose = (infra / "docker-compose.yml").read_text(encoding="utf-8")
    assert "REMEDIATION_EXECUTOR: ${REMEDIATION_EXECUTOR:-simulated}" in compose
    assert "SIMULATED_EXECUTOR_FAIL_ACTIONS: ${SIMULATED_EXECUTOR_FAIL_ACTIONS:-}" in compose
    example = dict(line.split("=", 1) for line in (infra / ".env.example").read_text(encoding="utf-8").splitlines()
                   if "=" in line and not line.lstrip().startswith("#"))
    assert example["REMEDIATION_EXECUTOR"] == "simulated"
    assert example["SIMULATED_EXECUTOR_FAIL_ACTIONS"] == ""
    assert example["REMEDIATION_RESTART_TARGETS"] == ""
    for name, default in (("REMEDIATION_RESTART_TIMEOUT_S", "60"), ("REMEDIATION_RESTART_COOLDOWN_S", "300"),
                          ("REMEDIATION_VERIFY_TIMEOUT_S", "300")):
        assert example[name] == default
        assert f"{name}: ${{{name}:-{default}}}" in compose
    assert "REMEDIATION_RESTART_TARGETS: ${REMEDIATION_RESTART_TARGETS:-}" in compose
    settings = Settings.from_env({name: value for name, value in example.items() if "REMEDIATION" in name
                                  or name.startswith("SIMULATED")})
    assert isinstance(build_executor(settings), SimulatedExecutor)


def test_nothing_in_compose_mounts_the_docker_socket():
    infra = Path(__file__).resolve().parents[3] / "infra"
    compose = (infra / "docker-compose.yml").read_text(encoding="utf-8")
    code = "\n".join(line.split(" #")[0] for line in compose.splitlines() if not line.lstrip().startswith("#"))
    assert "docker.sock" not in code and "docker_engine" not in code and "DOCKER_HOST" not in code
    assert "privileged" not in code and "pid: host" not in code


def test_remediation_streams_must_differ_from_the_incident_streams():
    with pytest.raises(ValueError, match="streams"):
        Settings(remediation_stream_key="incident.created")


# ---- contract with core-api -----------------------------------------------------------------------------------


def test_payload_fields_match_the_java_record():
    source = JAVA_EVENTS.read_text(encoding="utf-8")
    record = re.search(r"record RemediationApprovedPayload\((.*?)\)\s*\{", source, re.S)
    assert record, "RemediationApprovedPayload record not found"
    java_fields = [line.strip().rstrip(",").split()[-1] for line in record.group(1).splitlines() if line.strip()]
    python_fields = [field.alias or name for name, field in RemediationApprovedPayload.model_fields.items()]
    assert java_fields == python_fields
    assert 'REMEDIATION_APPROVED = "remediation.approved"' in source
    assert 'AGGREGATE_TYPE = "remediation_proposal"' in source


# ---- refusal rules ---------------------------------------------------------------------------------------------


def event_for(proposal: StoredProposal, **payload_overrides: Any):
    from agent_worker.models import parse_stream_entry, to_remediation_approved

    return to_remediation_approved(parse_stream_entry(fields_of(approved_envelope(proposal, **payload_overrides))))


def test_an_approved_valid_proposal_may_be_executed():
    assert refusal_reason(stored(), event_for(stored())) is None


@pytest.mark.parametrize(("proposal", "overrides", "reason"), [
    (None, {}, "proposal does not exist"),
    (stored(status="PROPOSED"), {}, "proposal status is PROPOSED, not APPROVED"),
    (stored(status="REJECTED"), {}, "proposal status is REJECTED, not APPROVED"),
    (stored(status="EXPIRED"), {}, "proposal status is EXPIRED, not APPROVED"),
    (stored(), {"parameters": {"targetService": "checkout", "replicas": 9}},
     "event does not match the stored proposal: parameters"),
    (stored(), {"approvedBy": "mallory", "actionType": "CLEAR_CACHE"},
     "event does not match the stored proposal: actionType, approvedBy"),
    (stored(parameters={"targetService": "checkout", "replicas": 50}), {},
     "parameters fail the catalog: parameters.replicas must be between 1 and 10"),
    (stored(service_name="payments"), {},
     "parameters fail the catalog: parameters.targetService must equal the incident's serviceName"),
    (stored(risk_level="LOW"), {}, "riskLevel LOW does not match the catalog (MEDIUM)"),
])
def test_refusal_reasons(proposal, overrides, reason):
    assert refusal_reason(proposal, event_for(proposal or stored(), **overrides)) == reason


# ---- consumer decisions (in-memory repository, fakeredis) ----------------------------------------------------


class CountingExecutor(SimulatedExecutor):
    def __init__(self, fail_actions=()) -> None:
        super().__init__(fail_actions)
        self.calls: list[ExecutionRequest] = []

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        self.calls.append(request)
        return super().execute(request)


class FakeExecutionRepository:
    """Decides like PostgresExecutionRepository.claim, in memory; `unavailable` makes every call an outage."""

    def __init__(self, proposal: StoredProposal | None = None) -> None:
        self.proposal = proposal
        self.executions: dict[uuid.UUID, dict[str, Any]] = {}  # proposal_id -> row
        self.unavailable = False
        self.audit: list[str] = []
        self.cooldowns: list[float] = []

    def _guard(self) -> None:
        if self.unavailable:
            raise DatabaseUnavailableError("OperationalError: connection refused")

    def claim(self, proposal_id, event_id, executor, validate, cooldown_s=0) -> Claim:
        self._guard()
        self.cooldowns.append(cooldown_s)
        existing = self.executions.get(proposal_id)
        if existing and existing["status"] != "RUNNING":
            return Claim(ClaimKind.ALREADY_FINISHED, existing["id"], self.proposal, status=existing["status"])
        if existing:
            existing.update(status="FAILED", error="interrupted; manual review required")
            self.audit.append("EXECUTION_FAILED")
            return Claim(ClaimKind.INTERRUPTED, existing["id"], self.proposal, status="FAILED")
        reason = validate(self.proposal)
        if reason:
            self.audit.append("EXECUTION_REFUSED")
            return Claim(ClaimKind.REFUSED, proposal=self.proposal, reason=reason)
        execution_id = uuid.uuid4()
        self.executions[proposal_id] = {"id": execution_id, "status": "RUNNING", "event_id": event_id,
                                        "executor": executor}
        self.audit.append("EXECUTION_STARTED")
        return Claim(ClaimKind.CLAIMED, execution_id, self.proposal)

    def finish(self, execution_id, proposal, event_id, executor, result, error) -> bool:
        self._guard()
        row = self.executions[proposal.id]
        row.update(status="FAILED" if error else "SUCCEEDED", result=result, error=error)
        self.audit.append("EXECUTION_FAILED" if error else "EXECUTION_SUCCEEDED")
        return True

    def check_ready(self) -> None:
        self._guard()


@pytest.fixture
def server():
    return fakeredis.FakeServer()


@pytest.fixture
def client(server):
    return fakeredis.FakeRedis(server=server, decode_responses=True)


def make_consumer(client, repository, executor=None, **overrides) -> RemediationExecutionConsumer:
    settings = Settings(consumer_name="executor-1", block_ms=1, claim_min_idle_ms=0, reconnect_max_attempts=2,
                        reconnect_initial_delay_s=0, reconnect_max_delay_s=0, **overrides)
    consumer = RemediationExecutionConsumer(client, settings, executor or CountingExecutor(), repository,
                                            clock=lambda: datetime(2026, 12, 11, tzinfo=UTC))
    consumer.ensure_group()
    return consumer


def publish(client, envelope: dict[str, Any]) -> str:
    return client.xadd(STREAM, fields_of(envelope))


def pending(client) -> int:
    return client.xpending(STREAM, GROUP)["pending"]


def test_consumer_uses_its_own_stream_group_and_dead_letter_stream(client):
    consumer = make_consumer(client, FakeExecutionRepository(stored()))
    assert (consumer.settings.stream_key, consumer.settings.consumer_group,
            consumer.settings.dead_letter_stream) == (STREAM, GROUP, DEAD_LETTER)
    assert {g["name"] for g in client.xinfo_groups(STREAM)} == {GROUP}
    assert not client.exists("incident.created")  # the incident stream is not touched


def test_successful_execution_is_stored_and_acknowledged(client):
    repository, executor = FakeExecutionRepository(stored()), CountingExecutor()
    consumer = make_consumer(client, repository, executor)
    publish(client, approved_envelope())

    assert consumer.poll_once() == [ExecutionOutcome.SUCCEEDED]

    assert len(executor.calls) == 1 and executor.calls[0].parameters["replicas"] == 3
    assert repository.executions[PROPOSAL_ID]["result"]["scaledTo"] == 3
    assert repository.audit == ["EXECUTION_STARTED", "EXECUTION_SUCCEEDED"]
    assert pending(client) == 0
    assert not client.exists(consumer.lock_key(str(PROPOSAL_ID)))


def test_executor_crash_is_a_failed_execution_not_a_retry(client):
    class Broken(CountingExecutor):
        def execute(self, request):
            self.calls.append(request)
            raise RuntimeError("bug in executor")

    repository, executor = FakeExecutionRepository(stored()), Broken()
    consumer = make_consumer(client, repository, executor)
    publish(client, approved_envelope())

    assert consumer.poll_once() == [ExecutionOutcome.FAILED]
    assert repository.executions[PROPOSAL_ID]["error"] == "RuntimeError: bug in executor"
    assert pending(client) == 0 and len(executor.calls) == 1


@pytest.mark.parametrize("fields", [
    {"eventId": "x", "eventType": "remediation.approved"},                       # no event field
    {"event": "{not json"},
    {"event": json.dumps({**approved_envelope(), "aggregateType": "incident"})},
    {"event": json.dumps({**approved_envelope(), "payload": {"proposalId": str(PROPOSAL_ID)}})},
    {"event": json.dumps({**approved_envelope(), "aggregateId": str(uuid.uuid4())})},
    {"event": json.dumps({**approved_envelope(), "eventType": "incident.created"})},
])
def test_invalid_events_are_dead_lettered_without_touching_the_database(client, fields):
    repository, executor = FakeExecutionRepository(stored()), CountingExecutor()
    repository.unavailable = True  # proves the database is never consulted
    consumer = make_consumer(client, repository, executor)
    client.xadd(STREAM, fields)

    assert consumer.poll_once() == [ExecutionOutcome.REJECTED]

    assert executor.calls == [] and pending(client) == 0
    [(_, dead)] = client.xrange(DEAD_LETTER)
    assert dead["originalStream"] == STREAM
    assert dead["failureType"] in ("invalid-event", "unsupported-event-type")
    assert json.loads(dead["originalFields"]) == fields


def test_refused_proposal_is_dead_lettered_and_audited_without_execution(client):
    repository, executor = FakeExecutionRepository(stored(status="REJECTED")), CountingExecutor()
    consumer = make_consumer(client, repository, executor)
    publish(client, approved_envelope())

    assert consumer.poll_once() == [ExecutionOutcome.REJECTED]

    assert executor.calls == [] and repository.executions == {} and pending(client) == 0
    assert repository.audit == ["EXECUTION_REFUSED"]
    [(_, dead)] = client.xrange(DEAD_LETTER)
    assert dead["failureType"] == "execution-refused"
    assert dead["failureReason"] == "proposal status is REJECTED, not APPROVED"
    assert dead["proposalId"] == str(PROPOSAL_ID)


def test_postgres_outage_leaves_the_event_pending_and_the_executor_uncalled(client):
    repository, executor = FakeExecutionRepository(stored()), CountingExecutor()
    consumer = make_consumer(client, repository, executor)
    publish(client, approved_envelope())
    repository.unavailable = True

    with pytest.raises(DatabaseUnavailableError):
        consumer.poll_once()

    assert executor.calls == [] and pending(client) == 1
    assert not client.exists(consumer.lock_key(str(PROPOSAL_ID)))  # released: the retry is not blocked

    repository.unavailable = False  # PostgreSQL is back: the reclaimed entry is executed once
    assert consumer.poll_once() == [ExecutionOutcome.SUCCEEDED]
    assert len(executor.calls) == 1 and pending(client) == 0


def test_redis_outage_leaves_the_event_pending_and_the_executor_uncalled(server, client):
    repository, executor = FakeExecutionRepository(stored()), CountingExecutor()
    consumer = make_consumer(client, repository, executor)
    publish(client, approved_envelope())
    server.connected = False

    with pytest.raises(redis.ConnectionError):
        consumer.poll_once()

    assert executor.calls == [] and repository.executions == {}
    server.connected = True
    assert pending(client) == 0  # never delivered: still waiting in the stream
    assert consumer.poll_once() == [ExecutionOutcome.SUCCEEDED]
    assert len(executor.calls) == 1


def test_outage_during_the_run_loop_is_retried_then_given_up(client, caplog):
    repository = FakeExecutionRepository(stored())
    repository.unavailable = True
    consumer = make_consumer(client, repository)

    with pytest.raises(DependencyUnavailableError):
        consumer.run(threading.Event())
    assert "postgresql unavailable (attempt 1/2)" in caplog.text


def test_a_locked_proposal_is_left_pending(client):
    repository, executor = FakeExecutionRepository(stored()), CountingExecutor()
    consumer = make_consumer(client, repository, executor)
    client.set(consumer.lock_key(str(PROPOSAL_ID)), "other-consumer")
    publish(client, approved_envelope())

    assert consumer.poll_once() == [ExecutionOutcome.IN_PROGRESS]
    assert executor.calls == [] and pending(client) == 1


# ---- main: both consumers --------------------------------------------------------------------------------------


class LoopStub:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.stopped = False

    def run(self, stop: threading.Event) -> None:
        if self.error:
            raise self.error
        stop.wait(5)
        self.stopped = True


def test_run_consumers_stops_both_when_one_gives_up():
    healthy, failing = LoopStub(), LoopStub(DependencyUnavailableError("redis down"))
    assert worker_main.run_consumers([healthy, failing], threading.Event()) == 1
    assert healthy.stopped


def test_run_consumers_returns_0_after_a_clean_stop():
    stop = threading.Event()
    loops = [LoopStub(), LoopStub()]
    threading.Timer(0.1, stop.set).start()
    assert worker_main.run_consumers(loops, stop) == 0
    assert all(loop.stopped for loop in loops)


# ---- no real infrastructure -----------------------------------------------------------------------------------

FORBIDDEN_MODULES = {"subprocess", "docker", "kubernetes", "paramiko", "fabric", "ansible", "pexpect", "sh"}
# The only modules that may use httpx: the restart of allowlisted services, the LiteLLM client and the metric snapshot.
HTTPX_MODULES = {"http_restart.py", "ai_processor.py", "metrics_enricher.py"}
# No other HTTP or socket client anywhere. config.py: urllib.parse (parses URLs) and socket.gethostname().
NETWORK_MODULES = {"httpx", "requests", "urllib", "urllib3", "http", "socket", "aiohttp", "websockets"}
NETWORK_EXCEPTIONS = {"config.py": {"urllib", "socket"}}
FORBIDDEN_CALLS = {("os", "system"), ("os", "popen"), ("os", "execv"), ("os", "execvp"), ("os", "spawnl"),
                   ("os", "fork"), ("os", "posix_spawn"), ("os", "kill"), ("asyncio", "create_subprocess_exec"),
                   ("asyncio", "create_subprocess_shell"), ("socket", "socket"), ("socket", "create_connection")}


def imported_roots(tree: ast.AST) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "__import__":
            roots.update(arg.value.split(".")[0] for arg in node.args[:1] if isinstance(arg, ast.Constant))
    return roots


def test_worker_package_never_imports_process_container_or_cluster_clients():
    modules = sorted(PACKAGE.glob("*.py"))
    assert len(modules) > 10
    for module in modules:
        tree = ast.parse(module.read_text(encoding="utf-8"))
        assert not imported_roots(tree) & FORBIDDEN_MODULES, module.name
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert (node.value.id, node.attr) not in FORBIDDEN_CALLS, f"{module.name}: {node.value.id}.{node.attr}"


def test_httpx_is_used_by_three_modules_and_no_other_network_client_by_any():
    users = set()
    for module in sorted(PACKAGE.glob("*.py")):
        roots = imported_roots(ast.parse(module.read_text(encoding="utf-8")))
        if "httpx" in roots:
            users.add(module.name)
        others = roots & NETWORK_MODULES - {"httpx"} - NETWORK_EXCEPTIONS.get(module.name, set())
        assert not others, f"{module.name}: {others}"
    assert users == HTTPX_MODULES
    config = (PACKAGE / "config.py").read_text(encoding="utf-8")
    assert "from urllib.parse import urlsplit" in config and "urllib.request" not in config


def test_static_check_detects_forbidden_imports():
    sample = "import subprocess\nfrom docker import from_env\nimport kubernetes.client\n__import__('sh')\n"
    assert imported_roots(ast.parse(sample)) >= {"subprocess", "docker", "kubernetes", "sh"}
