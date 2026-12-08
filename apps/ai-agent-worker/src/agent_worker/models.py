"""Event contract published by core-api (see docs/architecture.md, "Event contract")."""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

INCIDENT_CREATED = "incident.created"


class InvalidEventError(ValueError):
    """The stream entry can never be processed (malformed or violates the contract). Not retried."""


class UnsupportedEventTypeError(InvalidEventError):
    """The envelope is valid, but this worker has no handler for its event type."""


class _Contract(BaseModel):
    # Unknown fields are ignored so producers can add fields without breaking this consumer.
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)


class EventEnvelope(_Contract):
    event_id: UUID = Field(alias="eventId")
    event_type: str = Field(alias="eventType", min_length=1)
    occurred_at: AwareDatetime = Field(alias="occurredAt")
    aggregate_type: str = Field(alias="aggregateType", min_length=1)
    aggregate_id: UUID = Field(alias="aggregateId")
    payload: dict[str, Any]


class Severity(StrEnum):
    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class IncidentCreatedPayload(_Contract):
    incident_id: UUID = Field(alias="incidentId")
    source: str = Field(min_length=1)
    service_name: str = Field(alias="serviceName", min_length=1)
    severity: Severity
    title: str = Field(min_length=1)
    status: str = Field(min_length=1)
    created_at: AwareDatetime = Field(alias="createdAt")
    raw_payload: dict[str, Any] = Field(alias="rawPayload")


class IncidentCreatedEvent(_Contract):
    envelope: EventEnvelope
    payload: IncidentCreatedPayload


def parse_stream_entry(fields: Mapping[str, str]) -> EventEnvelope:
    """Validates a Redis Stream entry (`eventId`, `eventType`, `event`) and returns its envelope."""
    raw = fields.get("event")
    if raw is None:
        raise InvalidEventError("stream entry has no 'event' field")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidEventError(f"'event' is not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise InvalidEventError("'event' must be a JSON object")
    try:
        envelope = EventEnvelope.model_validate(data)
    except ValidationError as exc:
        raise InvalidEventError(f"invalid event envelope: {_summarize(exc)}") from exc

    # The flat stream fields are routing copies of the envelope; they must agree with it.
    if "eventId" in fields and fields["eventId"] != str(envelope.event_id):
        raise InvalidEventError("stream field 'eventId' does not match envelope eventId")
    if "eventType" in fields and fields["eventType"] != envelope.event_type:
        raise InvalidEventError("stream field 'eventType' does not match envelope eventType")
    return envelope


def to_incident_created(envelope: EventEnvelope) -> IncidentCreatedEvent:
    """Validates the payload of a supported event type."""
    if envelope.event_type != INCIDENT_CREATED:
        raise UnsupportedEventTypeError(f"unsupported event type '{envelope.event_type}'")
    if envelope.aggregate_type != "incident":
        raise InvalidEventError(f"incident.created must have aggregateType 'incident', got "
                                f"'{envelope.aggregate_type}'")
    try:
        payload = IncidentCreatedPayload.model_validate(envelope.payload)
    except ValidationError as exc:
        raise InvalidEventError(f"invalid incident.created payload: {_summarize(exc)}") from exc
    if payload.incident_id != envelope.aggregate_id:
        raise InvalidEventError("payload incidentId does not match envelope aggregateId")
    return IncidentCreatedEvent(envelope=envelope, payload=payload)


def _summarize(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}" for err in exc.errors()
    )
