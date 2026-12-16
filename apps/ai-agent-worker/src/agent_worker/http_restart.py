"""Real restart of a service through its own admin endpoint ("http-restart-v1", REMEDIATION_EXECUTOR=hybrid).

The service ends its own process and its container's restart policy starts it again. The worker therefore needs no
Docker socket, no container client and no process execution: it can only ask the services in
REMEDIATION_RESTART_TARGETS to restart, and only with the token those services accept.

    GET  /admin/info     -> bootId of the running process
    POST /admin/restart  -> 202 {bootId, restarting: true}
    GET  /healthz        -> polled until bootId changed and the status is healthy, or the timeout passed

The restart is requested at most once per execution and nothing here retries it: every failure is an
ExecutionFailedError, i.e. a FAILED execution for a human to look at. When the failure leaves open whether the
service restarted (no answer to the POST, no healthy new process in time), the message starts with
RESTART_UNCONFIRMED_PREFIX, which makes the execution count for the cooldown (agent_worker.execution_store).

Only this module, the LiteLLM client and the metrics enricher may use httpx (static test). The token is read from a file
per execution and goes into the Authorization header only: never into results, errors or logs. Errors name the
exception type, not its text, because a client's error text can quote what it was sending.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx

from agent_worker.execution_store import RESTART_ACTION, RESTART_EXECUTOR, RESTART_UNCONFIRMED_PREFIX
from agent_worker.executor import ExecutionFailedError, ExecutionRequest
from agent_worker.remediation import TARGET_SERVICE

log = logging.getLogger(__name__)

REQUEST_TIMEOUT_S = 3.0   # per request; a healthy service answers these endpoints in milliseconds
POLL_INTERVAL_S = 0.5
MAX_TOKEN_BYTES = 4096


def read_token(path: Path) -> str:
    """The restart token. ExecutionFailedError when the file is missing, a directory (Docker Desktop creates one
    for a missing bind mount), unreadable, empty or not printable ASCII (it could not be sent as a header)."""
    try:
        with path.open("rb") as file:
            token = file.read(MAX_TOKEN_BYTES + 1).strip()
    except OSError:
        token = b""
    if not token or len(token) > MAX_TOKEN_BYTES or any(not 0x21 <= byte <= 0x7E for byte in token):
        raise ExecutionFailedError("restart not requested: the restart token file is missing, empty or unusable")
    return token.decode("ascii")


class HttpRestartExecutor:
    name = RESTART_EXECUTOR

    def __init__(self, targets: Mapping[str, str], token_file: Path, timeout_s: float, cooldown_s: float, *,
                 transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._targets = dict(targets)
        self._token_file = token_file
        self._timeout_s = timeout_s
        self.cooldown_s = cooldown_s
        self._transport = transport
        self._clock = clock
        self._sleep = sleep

    def handles(self, action_type: str, parameters: Mapping[str, Any]) -> bool:
        service = parameters.get(TARGET_SERVICE)
        return action_type == RESTART_ACTION and isinstance(service, str) and service in self._targets

    def execute(self, request: ExecutionRequest) -> dict[str, Any]:
        if not self.handles(request.action_type, request.parameters):
            raise ExecutionFailedError("restart not requested: the service is not in REMEDIATION_RESTART_TARGETS")
        service = str(request.parameters[TARGET_SERVICE])
        token = read_token(self._token_file)
        # trust_env=False: no proxy and no .netrc from the environment; the token goes to the target only.
        with httpx.Client(base_url=self._targets[service], timeout=REQUEST_TIMEOUT_S, follow_redirects=False,
                          trust_env=False, transport=self._transport) as client:
            try:
                return self._restart(client, service, {"Authorization": f"Bearer {token}"})
            except ExecutionFailedError:
                raise
            except Exception as exc:  # noqa: BLE001 - no foreign error text may leave this module (see above)
                raise ExecutionFailedError(
                    f"{RESTART_UNCONFIRMED_PREFIX} unexpected {type(exc).__name__}") from None

    def _restart(self, client: httpx.Client, service: str, auth: Mapping[str, str]) -> dict[str, Any]:
        try:
            response = client.get("/admin/info", headers=auth)
        except httpx.HTTPError as exc:
            raise ExecutionFailedError(
                f"restart not requested: {service} is unreachable ({type(exc).__name__})") from None
        self._require(response, 200, service)
        previous = _boot_id(response)
        if previous is None:
            raise ExecutionFailedError(f"restart not requested: {service} did not report a bootId")

        try:
            response = client.post("/admin/restart", headers=auth)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ExecutionFailedError(
                f"restart not requested: {service} is unreachable ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:  # sent, but no answer: the service may be restarting
            raise ExecutionFailedError(f"{RESTART_UNCONFIRMED_PREFIX} {service} did not answer the restart request "
                                       f"({type(exc).__name__})") from None
        self._require(response, 202, service)
        accepted_at = self._clock()
        # The process that accepted is the one to outlive, should it differ from the one asked a moment earlier.
        previous = _boot_id(response) or previous
        log.info("restart accepted service=%s previous_boot_id=%s", service, previous)
        return self._await_new_process(client, service, previous, accepted_at)

    def _await_new_process(self, client: httpx.Client, service: str, previous: str,
                           accepted_at: float) -> dict[str, Any]:
        last_alive = accepted_at  # last sign of the old process: the downtime starts here
        last_seen = "no answer"
        while self._clock() - accepted_at < self._timeout_s:
            self._sleep(POLL_INTERVAL_S)
            try:
                response = client.get("/healthz")
            except httpx.HTTPError:
                last_seen = "no answer"
                continue
            boot_id = _boot_id(response)
            if boot_id == previous:
                last_alive = self._clock()
                last_seen = "the old process still answers"
            elif boot_id is not None and response.status_code == 200:
                return {"restarted": True, "targetService": service, "previousBootId": previous,
                        "newBootId": boot_id, "downtimeMs": round((self._clock() - last_alive) * 1000)}
            else:
                last_seen = f"unhealthy (HTTP {response.status_code})"
        raise ExecutionFailedError(f"{RESTART_UNCONFIRMED_PREFIX} {service} was not healthy with a new bootId "
                                   f"within {self._timeout_s:g} s (last check: {last_seen})")

    @staticmethod
    def _require(response: httpx.Response, expected: int, service: str) -> None:
        status = response.status_code
        if status == expected:
            return
        reason = {
            401: "refused the restart token (HTTP 401)",
            409: "refused the restart: it started too recently or is already restarting (HTTP 409)",
            503: "has no usable restart token configured (HTTP 503)",
        }.get(status, f"answered HTTP {status} instead of {expected}")
        raise ExecutionFailedError(f"restart not performed: {service} {reason}")


def _boot_id(response: httpx.Response) -> str | None:
    """bootId of a JSON object answer, only when it is a UUID (nothing else from the target is stored)."""
    try:
        return str(UUID(response.json()["bootId"]))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
