"""Remediation executors: run one APPROVED remediation action and describe what was done.

REMEDIATION_EXECUTOR selects what may happen:

  * simulated (default): SimulatedExecutor for everything. It touches nothing outside this process and returns a
    deterministic result per actionType, or fails on purpose for the actionTypes listed in
    SIMULATED_EXECUTOR_FAIL_ACTIONS (demo of the FAILED path).
  * hybrid: RESTART_SERVICE of a service in REMEDIATION_RESTART_TARGETS really restarts it, by calling the
    service's own admin endpoint (agent_worker.http_restart). Everything else stays simulated.

There is no subprocess, no Docker or Kubernetes client anywhere in the package, and HTTP only in http_restart and
the LiteLLM client; a static test (tests/test_remediation_executor.py) enforces it.

The consumer (agent_worker.remediation_executor) calls an executor only after it has claimed the proposal in
PostgreSQL, so an executor runs at most once per proposal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

from agent_worker.config import Settings
from agent_worker.remediation import TARGET_SERVICE

if TYPE_CHECKING:
    from agent_worker.http_restart import HttpRestartExecutor

SIMULATED_EXECUTOR_VERSION = "simulated-v1"


class ExecutionFailedError(RuntimeError):
    """The action did not succeed. Recorded as a FAILED execution; never retried (no action runs twice)."""


@dataclass(frozen=True)
class ExecutionRequest:
    """What to execute: an APPROVED proposal, as stored in PostgreSQL (already checked against the catalog)."""

    proposal_id: UUID
    incident_id: UUID
    action_type: str
    parameters: Mapping[str, Any]
    risk_level: str


class RemediationExecutor(Protocol):
    name: str  # stored in remediation_executions.executor, e.g. simulated-v1
    cooldown_s: float  # minimum seconds between two real restarts of one service; 0 = no cooldown

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        """Runs the action and returns a JSON-serializable result object, or raises ExecutionFailedError."""
        ...


class ExecutorRouter(Protocol):
    def select(self, action_type: str, parameters: Mapping[str, Any]) -> RemediationExecutor:
        """The executor for an action. Called before the claim, whose row names the executor that will run."""
        ...


def _target(request: ExecutionRequest) -> str:
    return str(request.parameters[TARGET_SERVICE])


# One deterministic result per catalog action (a test checks that every action has one).
_SIMULATED_RESULTS: Mapping[str, Callable[[ExecutionRequest], dict[str, Any]]] = MappingProxyType({
    "RESTART_SERVICE": lambda r: {"restarted": _target(r)},
    "SCALE_UP": lambda r: {"scaledTo": r.parameters["replicas"]},
    "ROLLBACK_DEPLOYMENT": lambda r: {"rolledBackTo": "previous"},
    "CLEAR_CACHE": lambda r: {"cacheCleared": True},
    "NOTIFY_ONCALL": lambda r: {"notified": "oncall"},
})


class SimulatedExecutor:
    """Pretends to run the action. Same request -> same result; nothing outside this process is touched."""

    name = SIMULATED_EXECUTOR_VERSION
    cooldown_s = 0.0

    def __init__(self, fail_actions: Iterable[str] = ()) -> None:
        self._fail_actions = frozenset(fail_actions)

    def select(self, action_type: str, parameters: Mapping[str, Any]) -> RemediationExecutor:
        return self

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        if request.action_type in self._fail_actions:
            raise ExecutionFailedError(
                f"simulated failure for {request.action_type} (listed in SIMULATED_EXECUTOR_FAIL_ACTIONS)")
        result = _SIMULATED_RESULTS.get(request.action_type)
        if result is None:
            raise ExecutionFailedError(f"no simulated result for actionType {request.action_type}")
        return {"simulated": True, "actionType": request.action_type, "targetService": _target(request),
                **result(request)}


class HybridExecutor:
    """Routes allowlisted restarts to the real executor and everything else to the simulated one."""

    def __init__(self, restart: HttpRestartExecutor, simulated: SimulatedExecutor) -> None:
        self._restart = restart
        self._simulated = simulated

    def select(self, action_type: str, parameters: Mapping[str, Any]) -> RemediationExecutor:
        return self._restart if self._restart.handles(action_type, parameters) else self._simulated


def build_executor(settings: Settings) -> ExecutorRouter:
    """The executor(s) named by REMEDIATION_EXECUTOR. Settings already refused any other value at startup."""
    simulated = SimulatedExecutor(settings.simulated_executor_fail_actions)
    if settings.remediation_executor == "simulated":
        return simulated
    if settings.remediation_executor == "hybrid":
        from agent_worker.http_restart import HttpRestartExecutor

        return HybridExecutor(HttpRestartExecutor(
            dict(settings.remediation_restart_targets), Path(settings.remediation_restart_token_file),
            settings.remediation_restart_timeout_s, settings.remediation_restart_cooldown_s), simulated)
    raise ValueError(f"unknown REMEDIATION_EXECUTOR '{settings.remediation_executor}'")
