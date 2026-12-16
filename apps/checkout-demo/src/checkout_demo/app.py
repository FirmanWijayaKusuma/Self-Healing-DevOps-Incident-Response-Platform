"""Fake checkout service with Prometheus metrics and chaos switches.

Everything here is a simulation for the alerting demo:

* ``POST /checkout`` and an internal traffic generator (default 5 checkouts per second, no HTTP involved) run the
  same checkout logic, so the metrics keep moving without a separate load generator.
* Chaos switches change how that logic behaves: an error rate (with the kind of error to report), an added latency
  and an "unhealthy" flag for ``/healthz``. They live **only in memory**: restarting the process (or container) restores normal behaviour.
* ``/admin/restart`` (token required, see ``checkout_demo.admin``) ends the process; the container's restart policy
  starts it again.
* Latency is ``asyncio.sleep``: it holds no CPU and no memory. There is no real failure, leak or CPU burn.

All handlers are ``async`` and run on one event loop, so the chaos state needs no lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, get_args

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field

from checkout_demo.admin import BootInfo, admin_router, token_file_from_env

log = logging.getLogger("checkout_demo")

MAX_LATENCY_MS = 5000
DEFAULT_TRAFFIC_RPS = 5.0
MAX_TRAFFIC_RPS = 50.0
# 5 checkouts/s with the maximum latency of 5 s keeps ~25 in flight; above this bound new ones are dropped, so
# the generator can never pile up tasks.
MAX_IN_FLIGHT = 100
DURATION_BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.75, 1.0, 1.5, 2.5, 5.0, 10.0)

# The fixed set of simulated failures. They become the metric label error_type, so a free value is never accepted:
# every new value would be a new time series. Successful checkouts carry NO_ERROR.
ErrorType = Literal["db_timeout", "payment_gateway_error", "inventory_unavailable", "internal_bug"]
ERROR_TYPES: tuple[ErrorType, ...] = get_args(ErrorType)
DEFAULT_ERROR_TYPE: ErrorType = "internal_bug"
NO_ERROR = "none"

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


@dataclass
class ChaosState:
    """Current chaos settings. Defaults are a healthy service."""

    error_rate: float = 0.0
    error_type: ErrorType = DEFAULT_ERROR_TYPE
    latency_ms: int = 0
    unhealthy: bool = False


class ErrorsSetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    rate: float = Field(ge=0.0, le=1.0, allow_inf_nan=False, description="Share of checkouts that fail, 0..1")
    error_type: ErrorType = Field(default=DEFAULT_ERROR_TYPE, alias="errorType",
                                  description="How the failed checkouts are counted (label error_type)")


class LatencySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ms: int = Field(ge=0, le=MAX_LATENCY_MS, description="Added latency per checkout, 0..5000 ms")


class UnhealthySetting(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class Metrics:
    """One registry per app, so tests (and several apps in one process) never share counters."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "checkout_requests", "Checkout attempts by outcome (success or error) and error type (none for a success).",
            ["outcome", "error_type"], registry=self.registry,
        )
        self.duration = Histogram(
            "checkout_request_duration_seconds", "Checkout processing time, including injected latency.",
            buckets=DURATION_BUCKETS, registry=self.registry,
        )
        self.chaos_error_rate = Gauge(
            "checkout_chaos_error_rate", "Configured chaos error rate (0..1).", registry=self.registry)
        self.chaos_latency = Gauge(
            "checkout_chaos_latency_seconds", "Configured chaos latency.", registry=self.registry)
        self.chaos_unhealthy = Gauge(
            "checkout_chaos_unhealthy", "1 while /healthz is forced to 503.", registry=self.registry)
        # Every series exists from the start (value 0), so rate() over an error series works from the first error.
        self.requests.labels(outcome="success", error_type=NO_ERROR)
        for error_type in ERROR_TYPES:
            self.requests.labels(outcome="error", error_type=error_type)

    def show(self, chaos: ChaosState) -> None:
        self.chaos_error_rate.set(chaos.error_rate)
        self.chaos_latency.set(chaos.latency_ms / 1000)
        self.chaos_unhealthy.set(1 if chaos.unhealthy else 0)


class Checkout:
    """The "business" logic shared by POST /checkout and the traffic generator."""

    def __init__(self, chaos: ChaosState, metrics: Metrics, rng: random.Random, sleep: Sleep, clock: Clock) -> None:
        self.chaos = chaos
        self.metrics = metrics
        self.rng = rng
        self.sleep = sleep
        self.clock = clock

    async def run(self) -> bool:
        """One checkout. True on success; the outcome and the duration are recorded either way."""
        started = self.clock()
        if self.chaos.latency_ms > 0:
            await self.sleep(self.chaos.latency_ms / 1000)
        failed = self.rng.random() < self.chaos.error_rate
        self.metrics.duration.observe(max(0.0, self.clock() - started))
        if failed:
            self.metrics.requests.labels(outcome="error", error_type=self.chaos.error_type).inc()
        else:
            self.metrics.requests.labels(outcome="success", error_type=NO_ERROR).inc()
        return not failed


class TrafficGenerator:
    """Starts ``rps`` checkouts per second as tasks, so injected latency does not lower the rate."""

    def __init__(self, checkout: Checkout, rps: float) -> None:
        self.checkout = checkout
        self.interval = 1.0 / rps
        self.in_flight: set[asyncio.Task[bool]] = set()

    async def run(self) -> None:
        while True:
            if len(self.in_flight) < MAX_IN_FLIGHT:
                task = asyncio.create_task(self.checkout.run())
                self.in_flight.add(task)
                task.add_done_callback(self.in_flight.discard)
            await asyncio.sleep(self.interval)


def traffic_rps_from_env() -> float:
    """CHECKOUT_DEMO_TRAFFIC_RPS: 0 turns the generator off; at most 50."""
    raw = os.environ.get("CHECKOUT_DEMO_TRAFFIC_RPS", str(DEFAULT_TRAFFIC_RPS))
    try:
        rps = float(raw)
    except ValueError as exc:
        raise ValueError("CHECKOUT_DEMO_TRAFFIC_RPS must be a number from 0 to 50") from exc
    if not 0 <= rps <= MAX_TRAFFIC_RPS:
        raise ValueError("CHECKOUT_DEMO_TRAFFIC_RPS must be a number from 0 to 50")
    return rps


def _no_restart() -> None:
    log.warning("restart requested, but this app is not run by `python -m checkout_demo`: nothing to exit")


def create_app(
    *,
    traffic_rps: float | None = None,
    rng: random.Random | None = None,
    sleep: Sleep = asyncio.sleep,
    clock: Clock = time.perf_counter,
    uptime_clock: Clock = time.monotonic,
    restart_token_file: Path | None = None,
    request_exit: Callable[[], None] = _no_restart,
) -> FastAPI:
    rps = traffic_rps_from_env() if traffic_rps is None else traffic_rps
    chaos = ChaosState()
    boot = BootInfo(uptime_clock)
    metrics = Metrics()
    metrics.show(chaos)
    checkout = Checkout(chaos, metrics, rng or random.Random(), sleep, clock)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(TrafficGenerator(checkout, rps).run()) if rps > 0 else None
        log.info("checkout-demo started (traffic %s checkouts/s, boot_id=%s); chaos state is in memory only",
                 rps, boot.boot_id)
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="checkout-demo", version="0.1.0", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.chaos = chaos
    app.state.metrics = metrics
    app.include_router(admin_router(boot, restart_token_file or token_file_from_env(), request_exit, sleep))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        # 400 (not FastAPI's 422), and only where and what, never the rejected input itself.
        details = [f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()]
        return JSONResponse(status_code=400, content={"error": "invalid request", "details": details})

    def changed(what: str) -> dict[str, object]:
        metrics.show(chaos)
        log.info("chaos %s: %s", what, asdict(chaos))
        return asdict(chaos)

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        if chaos.unhealthy:
            return JSONResponse(status_code=503, content={"status": "unhealthy", "reason": "chaos", **boot.as_json()})
        return JSONResponse(content={"status": "ok", **boot.as_json()})

    @app.get("/metrics")
    async def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/checkout")
    async def post_checkout() -> JSONResponse:
        if await checkout.run():
            return JSONResponse(content={"status": "ok", "orderId": str(uuid.uuid4())})
        return JSONResponse(status_code=500, content={"status": "error", "error": "checkout failed (chaos)"})

    @app.get("/chaos")
    async def get_chaos() -> dict[str, object]:
        return asdict(chaos)

    @app.post("/chaos/errors")
    async def set_errors(setting: ErrorsSetting) -> dict[str, object]:
        chaos.error_rate, chaos.error_type = setting.rate, setting.error_type
        return changed("errors")

    @app.post("/chaos/latency")
    async def set_latency(setting: LatencySetting) -> dict[str, object]:
        chaos.latency_ms = setting.ms
        return changed("latency")

    @app.post("/chaos/unhealthy")
    async def set_unhealthy(setting: UnhealthySetting) -> dict[str, object]:
        chaos.unhealthy = setting.enabled
        return changed("unhealthy")

    @app.post("/chaos/reset")
    async def reset() -> dict[str, object]:
        defaults = ChaosState()
        chaos.error_rate, chaos.error_type, chaos.latency_ms, chaos.unhealthy = (
            defaults.error_rate, defaults.error_type, defaults.latency_ms, defaults.unhealthy)
        return changed("reset")

    return app
