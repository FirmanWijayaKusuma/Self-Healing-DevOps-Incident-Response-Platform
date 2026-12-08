from __future__ import annotations

import json
from uuid import UUID

import pytest
from conftest import EVENT_ID, INCIDENT_ID, make_envelope, make_fields

from agent_worker.models import (
    InvalidEventError,
    Severity,
    UnsupportedEventTypeError,
    parse_stream_entry,
    to_incident_created,
)


def test_valid_core_api_entry_is_parsed(envelope):
    parsed = parse_stream_entry(make_fields(envelope))
    event = to_incident_created(parsed)

    assert parsed.event_id == UUID(EVENT_ID)
    assert parsed.event_type == "incident.created"
    assert parsed.occurred_at.isoformat() == "2026-12-07T09:07:11.419269+00:00"
    assert parsed.aggregate_type == "incident"
    assert parsed.aggregate_id == UUID(INCIDENT_ID)
    assert event.payload.incident_id == UUID(INCIDENT_ID)
    assert event.payload.severity is Severity.HIGH
    assert event.payload.raw_payload == {"alertname": "HighErrorRate"}


def test_unknown_envelope_fields_are_ignored(envelope):
    envelope["traceId"] = "abc"
    assert parse_stream_entry(make_fields(envelope)).event_id == UUID(EVENT_ID)


@pytest.mark.parametrize("missing", ["eventId", "eventType", "occurredAt", "aggregateType", "aggregateId", "payload"])
def test_each_envelope_field_is_required(envelope, missing):
    del envelope[missing]
    with pytest.raises(InvalidEventError, match=missing):
        parse_stream_entry({"event": json.dumps(envelope)})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("eventId", "not-a-uuid"),
        ("aggregateId", "42"),
        ("occurredAt", "yesterday"),
        ("occurredAt", "2026-12-07T09:07:11"),  # no timezone
        ("eventType", ""),
        ("payload", ["not", "an", "object"]),
    ],
)
def test_invalid_envelope_values_are_rejected(field, value):
    with pytest.raises(InvalidEventError):
        parse_stream_entry({"event": json.dumps(make_envelope(**{field: value}))})


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"event": "{not json"},
        {"event": "[1, 2]"},
    ],
)
def test_malformed_stream_entry_is_rejected(fields):
    with pytest.raises(InvalidEventError):
        parse_stream_entry(fields)


def test_stream_field_must_match_envelope(envelope):
    fields = make_fields(envelope)
    fields["eventId"] = "00000000-0000-0000-0000-000000000000"
    with pytest.raises(InvalidEventError, match="eventId"):
        parse_stream_entry(fields)


def test_unsupported_event_type_is_a_distinct_error(envelope):
    parsed = parse_stream_entry(make_fields(make_envelope(eventType="incident.resolved")))
    with pytest.raises(UnsupportedEventTypeError, match="incident.resolved"):
        to_incident_created(parsed)


@pytest.mark.parametrize(
    "payload_change",
    [
        {"severity": "APOCALYPTIC"},
        {"incidentId": "11111111-1111-1111-1111-111111111111"},  # differs from aggregateId
        {"serviceName": ""},
        {"rawPayload": "text"},
    ],
)
def test_invalid_incident_payload_is_rejected(envelope, payload_change):
    envelope["payload"] = {**envelope["payload"], **payload_change}
    with pytest.raises(InvalidEventError):
        to_incident_created(parse_stream_entry(make_fields(envelope)))


def test_wrong_aggregate_type_is_rejected(envelope):
    parsed = parse_stream_entry(make_fields(make_envelope(aggregateType="deployment")))
    with pytest.raises(InvalidEventError, match="aggregateType"):
        to_incident_created(parsed)
