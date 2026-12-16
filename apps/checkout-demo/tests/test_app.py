"""checkout-demo: chaos modes, input limits, metrics, reset and the traffic generator."""

from __future__ import annotations

import asyncio
import random
import time

import pytest
from fastapi.testclient import TestClient

from checkout_demo import app as demo
from checkout_demo.app import (
    ERROR_TYPES,
    ChaosState,
    Checkout,
    Metrics,
    TrafficGenerator,
    create_app,
    traffic_rps_from_env,
)

HEALTHY = {"error_rate": 0.0, "error_type": "internal_bug", "latency_ms": 0, "unhealthy": False}
SUCCESS = {"outcome": "success", "error_type": "none"}
INTERNAL_BUG = {"outcome": "error", "error_type": "internal_bug"}   # the default error type


class FakeTime:
    """sleep() advances a fake clock instead of waiting, so latency tests take no time."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


@pytest.fixture
def fake_time() -> FakeTime:
    return FakeTime()


@pytest.fixture
def client(fake_time: FakeTime) -> TestClient:
    app = create_app(traffic_rps=0, rng=random.Random(7), sleep=fake_time.sleep, clock=fake_time.clock)
    with TestClient(app) as test_client:
        yield test_client


def sample(client: TestClient, name: str, labels: dict[str, str] | None = None) -> float:
    value = client.app.state.metrics.registry.get_sample_value(name, labels or {})
    return 0.0 if value is None else value


def test_defaults_are_a_healthy_service(client: TestClient) -> None:
    assert client.get("/chaos").json() == HEALTHY
    assert client.get("/healthz").json()["status"] == "ok"

    response = client.post("/checkout")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert len(response.json()["orderId"]) == 36
    assert sample(client, "checkout_requests_total", SUCCESS) == 1
    assert sample(client, "checkout_requests_total", INTERNAL_BUG) == 0


def test_error_rate_one_fails_every_checkout(client: TestClient) -> None:
    assert client.post("/chaos/errors", json={"rate": 1}).json()["error_rate"] == 1

    responses = [client.post("/checkout") for _ in range(5)]

    assert [r.status_code for r in responses] == [500] * 5
    assert responses[0].json() == {"status": "error", "error": "checkout failed (chaos)"}
    assert sample(client, "checkout_requests_total", INTERNAL_BUG) == 5
    assert sample(client, "checkout_requests_total", SUCCESS) == 0


def test_error_rate_is_a_probability() -> None:
    metrics = Metrics()
    fake = FakeTime()
    checkout = Checkout(ChaosState(error_rate=0.3), metrics, random.Random(42), fake.sleep, fake.clock)

    async def run_many() -> list[bool]:
        return [await checkout.run() for _ in range(2000)]

    failures = asyncio.run(run_many()).count(False)

    assert 500 <= failures <= 700   # 30 % of 2000 = 600
    assert metrics.registry.get_sample_value("checkout_requests_total", INTERNAL_BUG) == failures


@pytest.mark.parametrize("error_type", ERROR_TYPES)
def test_error_type_is_shown_and_labels_only_the_failed_checkouts(client: TestClient, error_type: str) -> None:
    state = client.post("/chaos/errors", json={"rate": 1, "errorType": error_type}).json()
    assert state == client.get("/chaos").json() == {**HEALTHY, "error_rate": 1, "error_type": error_type}

    assert client.post("/checkout").status_code == 500
    client.post("/chaos/errors", json={"rate": 0, "errorType": error_type})
    assert client.post("/checkout").status_code == 200

    counted = {label: sample(client, "checkout_requests_total", {"outcome": "error", "error_type": label})
               for label in ERROR_TYPES}
    assert counted == {label: float(label == error_type) for label in ERROR_TYPES}
    assert sample(client, "checkout_requests_total", SUCCESS) == 1


def test_error_type_defaults_to_internal_bug_on_every_request(client: TestClient) -> None:
    client.post("/chaos/errors", json={"rate": 1, "errorType": "payment_gateway_error"})

    assert client.post("/chaos/errors", json={"rate": 0.5}).json()["error_type"] == "internal_bug"


def test_the_set_of_series_is_fixed(client: TestClient) -> None:
    """No request can add a time series: the label values are the fixed list, whatever was posted."""
    def series() -> set[tuple[str, str]]:
        [family] = [f for f in client.app.state.metrics.registry.collect() if f.name == "checkout_requests"]
        return {(s.labels["outcome"], s.labels["error_type"]) for s in family.samples if s.name.endswith("_total")}

    expected = {("success", "none"), *(("error", error_type) for error_type in ERROR_TYPES)}
    assert series() == expected
    client.post("/chaos/errors", json={"rate": 1, "errorType": 'x"} or vector(1)'})
    client.post("/checkout")
    assert series() == expected


def test_latency_is_slept_and_measured(client: TestClient, fake_time: FakeTime) -> None:
    client.post("/chaos/latency", json={"ms": 1200})

    assert client.post("/checkout").status_code == 200

    assert fake_time.slept == [1.2]
    assert sample(client, "checkout_request_duration_seconds_count") == 1
    assert sample(client, "checkout_request_duration_seconds_sum") == pytest.approx(1.2)
    assert sample(client, "checkout_request_duration_seconds_bucket", {"le": "1.0"}) == 0
    assert sample(client, "checkout_request_duration_seconds_bucket", {"le": "1.5"}) == 1
    assert sample(client, "checkout_chaos_latency_seconds") == pytest.approx(1.2)


def test_unhealthy_makes_healthz_503_but_keeps_serving(client: TestClient) -> None:
    assert client.post("/chaos/unhealthy", json={"enabled": True}).json()["unhealthy"] is True

    assert client.get("/healthz").status_code == 503
    assert client.get("/healthz").json().items() >= {"status": "unhealthy", "reason": "chaos"}.items()
    assert client.post("/checkout").status_code == 200   # only the health check is affected
    assert client.get("/metrics").status_code == 200
    assert sample(client, "checkout_chaos_unhealthy") == 1

    client.post("/chaos/unhealthy", json={"enabled": False})
    assert client.get("/healthz").status_code == 200


def test_reset_restores_every_default(client: TestClient) -> None:
    client.post("/chaos/errors", json={"rate": 0.5, "errorType": "db_timeout"})
    client.post("/chaos/latency", json={"ms": 3000})
    client.post("/chaos/unhealthy", json={"enabled": True})

    assert client.post("/chaos/reset").json() == HEALTHY

    assert client.get("/chaos").json() == HEALTHY
    assert client.get("/healthz").status_code == 200
    assert sample(client, "checkout_chaos_error_rate") == 0
    assert sample(client, "checkout_chaos_latency_seconds") == 0
    assert sample(client, "checkout_chaos_unhealthy") == 0


def test_chaos_state_is_per_process_memory() -> None:
    """A new app (what a container restart gives) starts healthy whatever the previous one was set to."""
    with TestClient(create_app(traffic_rps=0)) as first:
        first.post("/chaos/errors", json={"rate": 1})
        first.post("/chaos/unhealthy", json={"enabled": True})
    with TestClient(create_app(traffic_rps=0)) as restarted:
        assert restarted.get("/chaos").json() == HEALTHY


@pytest.mark.parametrize(("path", "body"), [
    ("/chaos/errors", {"rate": -0.01}),
    ("/chaos/errors", {"rate": 1.01}),
    ("/chaos/errors", {"rate": 2}),
    ("/chaos/errors", {"rate": "0.5"}),
    ("/chaos/errors", {"rate": True}),
    ("/chaos/errors", {"rate": None}),
    ("/chaos/errors", {}),
    ("/chaos/errors", {"rate": 0.5, "extra": 1}),
    ("/chaos/errors", {"rate": 0.5, "errorType": "disk_full"}),
    ("/chaos/errors", {"rate": 0.5, "errorType": "none"}),          # the label of a success, not an error type
    ("/chaos/errors", {"rate": 0.5, "errorType": "DB_TIMEOUT"}),
    ("/chaos/errors", {"rate": 0.5, "errorType": ""}),
    ("/chaos/errors", {"rate": 0.5, "errorType": None}),
    ("/chaos/errors", {"rate": 0.5, "errorType": ["db_timeout"]}),
    ("/chaos/errors", {"rate": 0.5, "error_type": "db_timeout"}),   # only the documented name
    ("/chaos/errors", {"errorType": "db_timeout"}),
    ("/chaos/latency", {"ms": -1}),
    ("/chaos/latency", {"ms": 5001}),
    ("/chaos/latency", {"ms": 100.5}),
    ("/chaos/latency", {"ms": "100"}),
    ("/chaos/latency", {"ms": True}),
    ("/chaos/latency", {}),
    ("/chaos/unhealthy", {"enabled": "yes"}),
    ("/chaos/unhealthy", {"enabled": 1}),
    ("/chaos/unhealthy", {}),
    ("/chaos/errors", [0.5]),
])
def test_out_of_range_or_wrongly_typed_settings_are_400(client: TestClient, path: str, body: object) -> None:
    response = client.post(path, json=body)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid request"
    assert client.get("/chaos").json() == HEALTHY


@pytest.mark.parametrize("raw", [b'{"rate": NaN}', b'{"rate": Infinity}', b"not json", b""])
def test_non_numbers_and_broken_json_are_400(client: TestClient, raw: bytes) -> None:
    response = client.post("/chaos/errors", content=raw, headers={"Content-Type": "application/json"})

    assert response.status_code == 400
    assert client.get("/chaos").json()["error_rate"] == 0.0


def test_error_details_do_not_echo_the_input(client: TestClient) -> None:
    response = client.post("/chaos/latency", json={"ms": "<script>alert(1)</script>"})

    assert response.status_code == 400
    assert "<script>" not in response.text


@pytest.mark.parametrize(("path", "body", "field", "value"), [
    ("/chaos/errors", {"rate": 0}, "error_rate", 0),
    ("/chaos/errors", {"rate": 1}, "error_rate", 1),
    ("/chaos/errors", {"rate": 0.25}, "error_rate", 0.25),
    ("/chaos/latency", {"ms": 0}, "latency_ms", 0),
    ("/chaos/latency", {"ms": 5000}, "latency_ms", 5000),
])
def test_boundary_values_are_accepted(client: TestClient, path: str, body: dict, field: str, value: float) -> None:
    response = client.post(path, json=body)

    assert response.status_code == 200
    assert response.json()[field] == value


def test_metrics_endpoint_exposes_the_series(client: TestClient) -> None:
    client.post("/checkout")

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'checkout_requests_total{error_type="none",outcome="success"} 1.0' in text
    for error_type in ERROR_TYPES:   # exists before the first error
        assert f'checkout_requests_total{{error_type="{error_type}",outcome="error"}} 0.0' in text
    assert "# TYPE checkout_request_duration_seconds histogram" in text
    assert 'checkout_request_duration_seconds_bucket{le="1.0"}' in text


def test_traffic_generator_keeps_the_metrics_moving() -> None:
    app = create_app(traffic_rps=50)
    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        while sample(client, "checkout_requests_total", SUCCESS) < 5:
            assert time.monotonic() < deadline, "the generator produced no traffic"
            time.sleep(0.05)
        client.post("/chaos/errors", json={"rate": 1})
        while sample(client, "checkout_requests_total", INTERNAL_BUG) < 5:
            assert time.monotonic() < deadline, "the generator ignored the chaos error rate"
            time.sleep(0.05)


def test_traffic_generator_bounds_tasks_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo, "MAX_IN_FLIGHT", 3)
    never = asyncio.Event()

    async def blocked_sleep(_: float) -> None:
        await never.wait()

    checkout = Checkout(ChaosState(latency_ms=5000), Metrics(), random.Random(), blocked_sleep, time.perf_counter)
    generator = TrafficGenerator(checkout, rps=1000)

    async def scenario() -> int:
        task = asyncio.create_task(generator.run())
        await asyncio.sleep(0.1)
        in_flight = len(generator.in_flight)
        task.cancel()
        for pending in list(generator.in_flight):
            pending.cancel()
        await asyncio.gather(task, *generator.in_flight, return_exceptions=True)
        return in_flight

    assert asyncio.run(scenario()) == 3


@pytest.mark.parametrize(("raw", "expected"), [("5", 5.0), ("0", 0.0), ("50", 50.0), ("0.5", 0.5)])
def test_traffic_rate_from_env(monkeypatch: pytest.MonkeyPatch, raw: str, expected: float) -> None:
    monkeypatch.setenv("CHECKOUT_DEMO_TRAFFIC_RPS", raw)
    assert traffic_rps_from_env() == expected


@pytest.mark.parametrize("raw", ["-1", "51", "fast", "nan"])
def test_invalid_traffic_rate_stops_startup(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("CHECKOUT_DEMO_TRAFFIC_RPS", raw)
    with pytest.raises(ValueError, match="from 0 to 50"):
        traffic_rps_from_env()
