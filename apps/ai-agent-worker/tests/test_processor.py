from __future__ import annotations

from uuid import UUID

import pytest
from conftest import EVENT_ID, INCIDENT_ID, make_envelope, make_fields

from agent_worker.models import parse_stream_entry, to_incident_created
from agent_worker.processor import PROCESSOR_NAME, PlaceholderInvestigationProcessor


def incident_event(**payload_overrides):
    envelope = make_envelope()
    envelope["payload"] = {**envelope["payload"], **payload_overrides}
    return to_incident_created(parse_stream_entry(make_fields(envelope)))


def test_result_is_structured_and_marked_as_placeholder():
    result = PlaceholderInvestigationProcessor().process(incident_event())

    assert result.event_id == UUID(EVENT_ID)
    assert result.incident_id == UUID(INCIDENT_ID)
    assert result.service_name == "checkout"
    assert result.priority == "P2"
    assert result.category == "error-rate"
    assert result.summary == "P2 error-rate incident on 'checkout' from prometheus: 5xx spike"
    assert result.recommended_actions
    assert result.processor == PROCESSOR_NAME
    assert result.ai_generated is False


def test_same_event_always_gives_identical_result():
    processor = PlaceholderInvestigationProcessor()
    event = incident_event()

    first = processor.process(event).model_dump(mode="json")
    assert all(processor.process(event).model_dump(mode="json") == first for _ in range(5))
    assert PlaceholderInvestigationProcessor().process(incident_event()).model_dump(mode="json") == first


@pytest.mark.parametrize(
    ("severity", "priority"),
    [("CRITICAL", "P1"), ("HIGH", "P2"), ("MEDIUM", "P3"), ("LOW", "P4")],
)
def test_priority_follows_severity(severity, priority):
    assert PlaceholderInvestigationProcessor().process(incident_event(severity=severity)).priority == priority


@pytest.mark.parametrize(
    ("title", "alertname", "category"),
    [
        ("Checkout is down", "", "availability"),
        ("5xx spike", "", "error-rate"),
        ("p99 above SLO", "", "latency"),
        ("Queue backlog", "", "capacity"),
        ("Something odd", "HighCpuUsage", "capacity"),
        ("p99 above SLO", "HighErrorRate", "latency"),  # title wins over alertname

        ("Something odd", "", "unclassified"),
    ],
)
def test_category_is_derived_from_title_and_alertname(title, alertname, category):
    event = incident_event(title=title, rawPayload={"alertname": alertname} if alertname else {})
    assert PlaceholderInvestigationProcessor().process(event).category == category
