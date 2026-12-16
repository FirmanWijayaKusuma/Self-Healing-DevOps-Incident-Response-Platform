"""Metric evidence for the AI investigation: a small snapshot of the service's Prometheus metrics.

    incident (source "alertmanager", service with a template) -> 4 fixed PromQL queries -> summary -> sanitizer -> AI

An alert only says that a threshold was crossed. The snapshot adds how the service behaves (request rate, error ratio,
p95 latency: now, and min / max / last over 15 minutes) and which error types dominate.

Query safety: an incident is untrusted input, so it can choose a template but never write a query.
  * The PromQL comes from TEMPLATES only. A service without a template gets no snapshot and causes no request.
  * The one inserted value is the template's own job name, checked by label_value(); nothing of the event is inserted.
  * Only GET /api/v1/query and /api/v1/query_range; no redirects, no proxy or credentials from the environment, a
    bounded response, and TOTAL_TIMEOUT_S for everything together (name resolution included).

Failures are raised as MetricsUnavailableError. The AI processor logs them and investigates without a snapshot: missing
metrics never delay (beyond that timeout) or fail an investigation. Error messages name the problem, never the content
of a response.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx

from agent_worker.models import IncidentCreatedEvent

ALERTMANAGER_SOURCE = "alertmanager"   # the source core-api gives to incidents from its Alertmanager webhook
TOTAL_TIMEOUT_S = 3.0
WINDOW = timedelta(minutes=15)
STEP_S = 30
MAX_RESPONSE_BYTES = 65_536   # a 15-minute series has 31 points, about 1 KB
TOP_ERROR_TYPES = 3

_LABEL_VALUE = re.compile(r"[a-z0-9-]{1,63}")


class MetricsUnavailableError(RuntimeError):
    """No usable snapshot. The message is safe to log."""


class MetricsEnricher(Protocol):
    def snapshot(self, event: IncidentCreatedEvent) -> dict[str, Any] | None:
        """The metric snapshot for this incident, or None when none applies (other source, no template)."""
        ...


@dataclass(frozen=True)
class MetricTemplate:
    name: str
    unit: str
    promql: str   # one aggregated series; $job is replaced by the service's job name


@dataclass(frozen=True)
class ServiceTemplate:
    job: str
    metrics: tuple[MetricTemplate, ...]
    top_errors: str   # one series per label error_type, errors per second


# The only queries the worker can send. The rate window of 1 minute is the one of the alert rules
# (infra/prometheus/rules/checkout-demo.yml), so the numbers match what fired.
TEMPLATES: Mapping[str, ServiceTemplate] = {
    "checkout-demo": ServiceTemplate(
        job="checkout-demo",
        metrics=(
            MetricTemplate("request_rate", "requests/s",
                           'sum(rate(checkout_requests_total{job="$job"}[1m]))'),
            MetricTemplate("error_ratio", "ratio",
                           'sum(rate(checkout_requests_total{job="$job", outcome="error"}[1m]))'
                           ' / sum(rate(checkout_requests_total{job="$job"}[1m]))'),
            MetricTemplate("p95_latency", "seconds",
                           'histogram_quantile(0.95, sum by (le) '
                           '(rate(checkout_request_duration_seconds_bucket{job="$job"}[1m])))'),
        ),
        top_errors=f'topk({TOP_ERROR_TYPES}, sum by (error_type) '
                   '(rate(checkout_requests_total{job="$job", outcome="error"}[5m])) > 0)',
    ),
}


def label_value(value: str) -> str:
    """`value` if it may stand inside a PromQL label matcher: no quote, brace, backslash or line break can pass."""
    if not _LABEL_VALUE.fullmatch(value):
        raise ValueError("not a valid label value ([a-z0-9-], 1 to 63 characters)")
    return value


def render(promql: str, job: str) -> str:
    return promql.replace("$job", label_value(job))


def template_for(service_name: str) -> ServiceTemplate | None:
    """Exact lookup by service name; the name itself is never used in a query."""
    return TEMPLATES.get(service_name) if _LABEL_VALUE.fullmatch(service_name) else None


class PrometheusMetricsEnricher:
    def __init__(self, base_url: str, *, total_timeout_s: float = TOTAL_TIMEOUT_S,
                 transport: httpx.BaseTransport | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._base_url = base_url
        self._total_timeout_s = total_timeout_s
        self._transport = transport
        self._now = now

    def snapshot(self, event: IncidentCreatedEvent) -> dict[str, Any] | None:
        payload = event.payload
        if payload.source != ALERTMANAGER_SOURCE or (template := template_for(payload.service_name)) is None:
            return None
        # In a thread of its own, because httpx limits each phase of a request but not name resolution or the sum.
        # An abandoned thread ends by itself at its next timeout and its result is dropped.
        outcome: list[dict[str, Any] | Exception] = []

        def collect() -> None:
            try:
                outcome.append(self._collect(template, payload.created_at))
            except Exception as exc:  # noqa: BLE001 - handed to the caller below
                outcome.append(exc)

        thread = threading.Thread(target=collect, name="metrics-snapshot", daemon=True)
        thread.start()
        thread.join(self._total_timeout_s)
        if not outcome:
            raise self._timed_out()
        [result] = outcome
        if isinstance(result, MetricsUnavailableError):
            raise result
        if isinstance(result, Exception):  # e.g. an answer of an unexpected shape
            raise MetricsUnavailableError(f"unusable answer ({type(result).__name__})")
        return result

    def _collect(self, template: ServiceTemplate, incident_created_at: datetime) -> dict[str, Any]:
        deadline = time.monotonic() + self._total_timeout_s
        end = self._now().astimezone(UTC).replace(microsecond=0)
        start = end - WINDOW
        with httpx.Client(base_url=self._base_url, follow_redirects=False, trust_env=False,
                          headers={"Accept-Encoding": "identity"}, transport=self._transport) as client:
            metrics = []
            for metric in template.metrics:
                result = self._get(client, deadline, "/api/v1/query_range", "matrix", {
                    "query": render(metric.promql, template.job), "start": int(start.timestamp()),
                    "end": int(end.timestamp()), "step": STEP_S})
                if len(result) > 1:
                    raise MetricsUnavailableError(f"{metric.name} has more than one series")
                points = result[0]["values"] if result else []
                metrics.append({"name": metric.name, "unit": metric.unit, **_summary(points, end.timestamp())})
            errors = self._get(client, deadline, "/api/v1/query", "vector", {
                "query": render(template.top_errors, template.job), "time": int(end.timestamp())})
        if all(metric["last"] is None for metric in metrics):
            raise MetricsUnavailableError("Prometheus has no data for the service in this window")
        return {
            "source": "prometheus",
            "window": {"from": _instant(start), "to": _instant(end), "stepSeconds": STEP_S,
                       # How old the incident was when the metrics were read: after a long AI outage the service may
                       # look healthy again, and the model must be able to see why.
                       "incidentAgeSeconds": max(0, round((end - incident_created_at).total_seconds()))},
            "metrics": metrics,
            "topErrorTypes": _top_errors(errors),
        }

    def _get(self, client: httpx.Client, deadline: float, path: str, result_type: str,
             params: Mapping[str, str | int]) -> list[Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise self._timed_out()
        body = bytearray()
        try:
            with client.stream("GET", path, params={**params, "timeout": f"{self._total_timeout_s:g}s"},
                               timeout=remaining) as response:
                if response.status_code != 200:  # a redirect is an error too
                    raise MetricsUnavailableError(f"Prometheus answered HTTP {response.status_code}")
                for chunk in response.iter_raw():  # raw: a compressed answer is never unpacked
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise MetricsUnavailableError(f"answer larger than {MAX_RESPONSE_BYTES} bytes")
                    if time.monotonic() > deadline:
                        raise self._timed_out()
        except httpx.TimeoutException:
            raise self._timed_out() from None
        except httpx.HTTPError as exc:
            raise MetricsUnavailableError(f"Prometheus is unreachable ({type(exc).__name__})") from None
        answer = json.loads(bytes(body))
        data = answer["data"]
        if answer["status"] != "success" or data["resultType"] != result_type or not isinstance(data["result"], list):
            raise MetricsUnavailableError("unexpected answer from Prometheus")
        return data["result"]

    def _timed_out(self) -> MetricsUnavailableError:
        return MetricsUnavailableError(f"no complete answer within {self._total_timeout_s:g} s")


def _summary(points: list[Any], end: float) -> dict[str, float | None]:
    """min / max / last of the window, and `now`: the value at its end, None when the series has none there (the
    service is down, or had no traffic for a ratio)."""
    samples = [(float(at), value) for at, raw in points if (value := _number(raw)) is not None]
    values = [value for _, value in samples]
    return {
        "now": samples[-1][1] if samples and samples[-1][0] == end else None,
        "min": min(values, default=None),
        "max": max(values, default=None),
        "last": values[-1] if values else None,
    }


def _number(raw: str) -> float | None:
    """A sample rounded to 4 significant digits; None for NaN (0 / 0: no traffic) and infinities."""
    value = float(raw)
    return float(f"{value:.4g}") if math.isfinite(value) else None


def _top_errors(result: list[Any]) -> list[dict[str, Any]]:
    """Highest rate first. The error type is text from outside: the sanitizer cleans it before it is used."""
    found = [(rate, str(series["metric"]["error_type"])) for series in result
             if (rate := _number(series["value"][1])) is not None and rate > 0]
    found.sort(key=lambda item: (-item[0], item[1]))
    return [{"errorType": name, "ratePerSecond": rate} for rate, name in found[:TOP_ERROR_TYPES]]


def _instant(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")
