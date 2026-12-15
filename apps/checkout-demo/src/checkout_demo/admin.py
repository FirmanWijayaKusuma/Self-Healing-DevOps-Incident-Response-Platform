"""Admin endpoints: which process is running (``/admin/info``) and a restart (``/admin/restart``).

The restart is the application's own: the process answers 202, shuts down gracefully and exits with
``RESTART_EXIT_CODE``; the container's restart policy starts it again. Nothing here (or in the caller) needs the
Docker socket. The in-memory chaos state is lost with the process, which is what makes the restart a real remedy.

Both endpoints need ``Authorization: Bearer <token>``. The token is read from a file on every request (so a token
written later or rotated is picked up) and is never logged. Without a usable token file they answer 503 and the rest
of the service keeps running.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

log = logging.getLogger("checkout_demo")

DEFAULT_TOKEN_FILE = "/run/secrets/checkout-demo-restart-token"  # noqa: S105 - a path, not a token
MAX_TOKEN_BYTES = 4096
# Refusing a restart this soon after the start keeps a broken caller from looping the service. It also stays above
# the 10 s after which Docker resets its restart back-off, so every accepted restart comes back at once.
MIN_UPTIME_S = 30.0
# The response is sent first; this pause lets it reach the caller before the shutdown begins.
EXIT_DELAY_S = 0.5
# Non-zero, so `restart: on-failure` would work as well as `unless-stopped`, and distinct from a crash (1), from
# uvicorn's startup failure (3) and from `docker stop` (0 or 143) in `docker events` / `docker inspect`.
RESTART_EXIT_CODE = 75


class BootInfo:
    """Identity of this process: a new boot_id means the service really was restarted."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.boot_id = str(uuid.uuid4())
        self.started_at = datetime.now(UTC).isoformat()
        self._clock = clock
        self._started = clock()

    @property
    def uptime_s(self) -> float:
        return max(0.0, self._clock() - self._started)

    def as_json(self) -> dict[str, object]:
        return {"bootId": self.boot_id, "startedAt": self.started_at}


def token_file_from_env() -> Path:
    return Path(os.environ.get("CHECKOUT_DEMO_RESTART_TOKEN_FILE", "").strip() or DEFAULT_TOKEN_FILE)


def read_token(path: Path) -> bytes | None:
    """The token, or None when the file is missing, a directory (Docker Desktop creates one for a missing bind
    mount), unreadable, empty, or not printable ASCII (e.g. saved as UTF-16)."""
    try:
        with path.open("rb") as file:
            token = file.read(MAX_TOKEN_BYTES + 1).strip()
    except OSError:
        return None
    if not token or len(token) > MAX_TOKEN_BYTES or any(not 0x21 <= byte <= 0x7E for byte in token):
        return None
    return token


def _bearer(request: Request) -> bytes:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip().encode("latin-1") if scheme.lower() == "bearer" else b""


def _error(status: int, message: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(status_code=status, content={"error": message}, headers=headers)


def admin_router(
    boot: BootInfo,
    token_file: Path,
    request_exit: Callable[[], None],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> APIRouter:
    """``request_exit`` starts the shutdown of the process; ``__main__`` supplies it, tests pass a fake."""
    router = APIRouter()
    restarting = False

    def refusal(request: Request) -> JSONResponse | None:
        expected = read_token(token_file)
        if expected is None:
            return _error(503, "admin endpoints are disabled: no restart token is configured")
        if not hmac.compare_digest(_bearer(request), expected):
            log.warning("admin request refused: missing or wrong token path=%s", request.url.path)
            return _error(401, "missing or wrong bearer token")
        return None

    async def exit_soon() -> None:
        await sleep(EXIT_DELAY_S)
        request_exit()

    @router.get("/admin/info")
    async def info(request: Request) -> JSONResponse:
        if (refused := refusal(request)) is not None:
            return refused
        return JSONResponse(content={**boot.as_json(), "uptimeSeconds": round(boot.uptime_s, 1)})

    @router.post("/admin/restart")
    async def restart(request: Request) -> JSONResponse:
        nonlocal restarting
        if (refused := refusal(request)) is not None:
            return refused
        if restarting:
            return _error(409, "a restart is already in progress")
        if boot.uptime_s < MIN_UPTIME_S:
            return _error(409, f"uptime is below {MIN_UPTIME_S:g} seconds; restart refused")
        restarting = True
        log.info("restart requested: exiting with code %d, boot_id=%s", RESTART_EXIT_CODE, boot.boot_id)
        # A background task runs after the response has been sent.
        return JSONResponse(status_code=202, content={"bootId": boot.boot_id, "restarting": True},
                            background=BackgroundTask(exit_soon))

    return router
