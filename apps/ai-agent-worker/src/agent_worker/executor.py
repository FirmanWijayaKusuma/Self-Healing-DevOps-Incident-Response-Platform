"""Remediation executors: run one APPROVED remediation action and describe what was done.

Only the simulated executor exists. It never touches real infrastructure: no subprocess, no Docker or Kubernetes
client, no HTTP call. It returns a deterministic result per actionType, or fails on purpose for the actionTypes
listed in SIMULATED_EXECUTOR_FAIL_ACTIONS (demo of the FAILED path). A static test
(tests/test_remediation_executor.py) keeps process, container and HTTP clients out of the whole package.

The consumer (agent_worker.remediation_executor) calls an executor only after it has claimed the proposal in
PostgreSQL, so an executor runs at most once per proposal.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol
from uuid import UUID

from agent_worker.config import Settings
from agent_worker.remediation import TARGET_SERVICE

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

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        """Runs the action and returns a JSON-serializable result object, or raises ExecutionFailedError."""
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

    def __init__(self, fail_actions: Iterable[str] = ()) -> None:
        self._fail_actions = frozenset(fail_actions)

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        if request.action_type in self._fail_actions:
            raise ExecutionFailedError(
                f"simulated failure for {request.action_type} (listed in SIMULATED_EXECUTOR_FAIL_ACTIONS)")
        result = _SIMULATED_RESULTS.get(request.action_type)
        if result is None:
            raise ExecutionFailedError(f"no simulated result for actionType {request.action_type}")
        return {"simulated": True, "actionType": request.action_type, "targetService": _target(request),
                **result(request)}


def build_executor(settings: Settings) -> RemediationExecutor:
    """The executor named by REMEDIATION_EXECUTOR. Settings already refused any other value at startup."""
    if settings.remediation_executor != "simulated":
        raise ValueError(f"unknown REMEDIATION_EXECUTOR '{settings.remediation_executor}'")
    return SimulatedExecutor(settings.simulated_executor_fail_actions)
