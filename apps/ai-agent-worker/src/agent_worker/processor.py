"""Deterministic placeholder investigation. No LLM or external call: same event in, same result out."""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from agent_worker.models import IncidentCreatedEvent, Severity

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
    processor: str = PROCESSOR_NAME
    ai_generated: bool = False


class InvestigationProcessor(Protocol):
    def process(self, event: IncidentCreatedEvent) -> InvestigationResult: ...


class PlaceholderInvestigationProcessor:
    """Rule-based stand-in until real AI processing exists."""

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
