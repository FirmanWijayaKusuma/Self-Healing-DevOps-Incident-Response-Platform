"""Investigation processors and the result they produce.

`PlaceholderInvestigationProcessor` is deterministic: no LLM or external call, same event in, same result
out. It is the default processor, the test double, and the optional fallback of the AI processor
(see `agent_worker.ai_processor`).
"""

from __future__ import annotations

from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from agent_worker.models import IncidentCreatedEvent, Severity
from agent_worker.remediation import ProposedAction

PROCESSOR_NAME = "deterministic-placeholder-v1"

_PRIORITY = {
    Severity.CRITICAL: "P1",
    Severity.HIGH: "P2",
    Severity.MEDIUM: "P3",
    Severity.LOW: "P4",
}

# First matching keyword decides the category; the title is checked before the alertname.
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("availability", ("down", "unavailable", "outage", "unreachable")),
    ("error-rate", ("5xx", "error", "exception", "fail")),
    ("latency", ("latency", "slow", "timeout", "p99", "p95")),
    ("capacity", ("cpu", "memory", "disk", "oom", "saturation", "backlog", "queue")),
)

_ACTIONS = {
    "availability": ("Check service health endpoints and recent deployments",
                     "Verify upstream dependencies are reachable"),
    "error-rate": ("Inspect recent error logs for the service",
                   "Compare error rate with the last deployment time"),
    "latency": ("Review latency dashboards and slow traces",
                "Check database and downstream call durations"),
    "capacity": ("Review resource utilization and saturation metrics",
                 "Consider scaling the service or draining the backlog"),
    "unclassified": ("Review the raw alert payload", "Assign an owner for manual triage"),
}


class ProcessorUnavailableError(RuntimeError):
    """A dependency of the processor (e.g. the LiteLLM gateway or Gemini) is unavailable: timeout,
    rate limit, gateway or connection error. Transient: the entry stays pending and the attempt does not
    count towards MAX_DELIVERY_ATTEMPTS, like a Redis or PostgreSQL outage.

    `retry_after_s`: how long the dependency asked us to wait (HTTP Retry-After, Gemini retryDelay), if it
    said so; used as the minimum of the AI cooldown (see agent_worker.ai_cooldown).
    `http_status`: the gateway's HTTP status, None without an HTTP answer. `timed_out`: no answer in time.
    Both are only used for usage accounting (agent_worker.ai_usage)."""

    def __init__(self, message: str, retry_after_s: float | None = None, *, http_status: int | None = None,
                 timed_out: bool = False) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
        self.http_status = http_status
        self.timed_out = timed_out


class AiCooldownActiveError(ProcessorUnavailableError):
    """The AI cooldown is active: no request was sent. Transient like any ProcessorUnavailableError."""

    def __init__(self, remaining_s: float) -> None:
        super().__init__(f"AI cooldown active, {remaining_s:.0f}s remaining (no request sent)")
        self.remaining_s = remaining_s


class InvalidProcessorOutputError(RuntimeError):
    """The processor produced an unusable result (e.g. the model's JSON is invalid or breaks the schema).
    Counts as a processing attempt: retried up to MAX_DELIVERY_ATTEMPTS, then dead-lettered."""


class InvestigationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: UUID
    incident_id: UUID
    service_name: str
    severity: Severity
    priority: str
    category: str
    summary: str
    recommended_actions: tuple[str, ...]
    root_cause: str | None = None   # None = not assessed (the placeholder never assesses it)
    confidence: float | None = None  # 0..1; None = not assessed
    processor: str = PROCESSOR_NAME
    ai_generated: bool = False
    # Validated remediation proposals (catalog in agent_worker.remediation). Only the AI processor fills
    # this; the placeholder never proposes actions.
    proposed_actions: tuple[ProposedAction, ...] = ()
    # The metric snapshot exactly as the AI received it (agent_worker.metrics_enricher); None when none was sent, and
    # always None for the placeholder.
    evidence: dict[str, Any] | None = None


class InvestigationProcessor(Protocol):
    # Stored as processor_version, also on FAILED investigations.
    name: str

    def process(self, event: IncidentCreatedEvent) -> InvestigationResult: ...


class PlaceholderInvestigationProcessor:
    """Rule-based processor: PROCESSOR_MODE=placeholder, test double, and optional AI fallback."""

    name = PROCESSOR_NAME

    def process(self, event: IncidentCreatedEvent) -> InvestigationResult:
        payload = event.payload
        category = _categorize(payload.title, str(payload.raw_payload.get("alertname", "")))
        priority = _PRIORITY[payload.severity]
        return InvestigationResult(
            event_id=event.envelope.event_id,
            incident_id=payload.incident_id,
            service_name=payload.service_name,
            severity=payload.severity,
            priority=priority,
            category=category,
            summary=(f"{priority} {category} incident on '{payload.service_name}' from {payload.source}: "
                     f"{payload.title}"),
            recommended_actions=_ACTIONS[category],
        )


def _categorize(*texts: str) -> str:
    """Texts are checked in priority order: the human-written title wins over the alert name."""
    for text in texts:
        lowered = text.lower()
        for category, keywords in _CATEGORY_KEYWORDS:
            if any(keyword in lowered for keyword in keywords):
                return category
    return "unclassified"
