from __future__ import annotations

import json
import uuid
from typing import Any

import pytest

# Shape copied from a real entry published by core-api (see docs/architecture.md, "Event contract").
INCIDENT_ID = "ba507fb6-d9d7-4322-bcab-ecf46f898333"
EVENT_ID = "66899551-7456-4f1d-b57a-c7a20ee64153"


def make_envelope(**overrides: Any) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "eventId": EVENT_ID,
        "eventType": "incident.created",
        "occurredAt": "2026-12-07T09:07:11.419269Z",
        "aggregateType": "incident",
        "aggregateId": INCIDENT_ID,
        "payload": {
            "incidentId": INCIDENT_ID,
            "source": "prometheus",
            "serviceName": "checkout",
            "severity": "HIGH",
            "title": "5xx spike",
            "status": "OPEN",
            "createdAt": "2026-12-07T09:07:11.419269Z",
            "rawPayload": {"alertname": "HighErrorRate"},
        },
    }
    envelope.update(overrides)
    return envelope


def make_fields(envelope: dict[str, Any] | None = None) -> dict[str, str]:
    """Stream entry fields exactly as core-api writes them: eventId, eventType, event (JSON)."""
    envelope = make_envelope() if envelope is None else envelope
    return {
        "eventId": str(envelope.get("eventId")),
        "eventType": str(envelope.get("eventType")),
        "event": json.dumps(envelope),
    }


def new_incident_envelope(**payload_overrides: Any) -> dict[str, Any]:
    incident_id = str(uuid.uuid4())
    envelope = make_envelope(eventId=str(uuid.uuid4()), aggregateId=incident_id)
    envelope["payload"] = {**envelope["payload"], "incidentId": incident_id, **payload_overrides}
    return envelope


class RealNetworkCallError(AssertionError):
    """A test tried to reach a real LiteLLM gateway / Gemini, or a real service."""


# Ports on 127.0.0.1 of fake servers that a test started itself (test_http_restart.py, test_metrics_enricher.py); the
# only real HTTP allowed.
LOCAL_FAKE_SERVERS: set[int] = set()


@pytest.fixture(autouse=True)
def _no_real_llm_calls(monkeypatch):
    """Every test: real HTTP through httpx is refused (LiteLLM must be mocked with httpx.MockTransport).
    Guarantees that neither CI nor a local run with GEMINI_API_KEY set can call Gemini."""
    import httpx

    send = httpx.HTTPTransport.handle_request

    def refuse(self, request):
        if request.url.host == "127.0.0.1" and request.url.port in LOCAL_FAKE_SERVERS:
            return send(self, request)
        raise RealNetworkCallError(f"real HTTP call attempted in a test: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)


@pytest.fixture
def envelope() -> dict[str, Any]:
    return make_envelope()


class FakeInvestigationRepository:
    """In-memory stand-in for PostgresInvestigationRepository with the same uniqueness rules
    (UNIQUE event_id, UNIQUE incident_id) and switchable failure modes."""

    def __init__(self) -> None:
        self.rows: dict[uuid.UUID, Any] = {}  # event_id -> InvestigationRecord
        self.unavailable = False               # every call raises DatabaseUnavailableError
        self.ready = True                      # check_ready() result (False = table missing)
        self.missing_incidents: set[uuid.UUID] = set()  # save() raises a foreign-key error
        self.on_save = None                    # hook(record) called before storing, e.g. to inspect Redis
        self.save_calls = 0

    def _guard(self) -> None:
        from agent_worker.persistence import DatabaseUnavailableError

        if self.unavailable:
            raise DatabaseUnavailableError("OperationalError: connection refused")

    def exists_for_event(self, event_id):
        self._guard()
        return event_id in self.rows

    def save(self, record):
        from agent_worker.persistence import SaveResult, UnstorableInvestigationError

        self._guard()
        self.save_calls += 1
        if record.incident_id in self.missing_incidents:
            raise UnstorableInvestigationError(f"incident {record.incident_id} does not exist in PostgreSQL")
        if self.on_save is not None:
            self.on_save(record)
        if record.event_id in self.rows or any(r.incident_id == record.incident_id for r in self.rows.values()):
            return SaveResult.ALREADY_EXISTS
        self.rows[record.event_id] = record
        return SaveResult.CREATED

    def check_ready(self):
        from agent_worker.persistence import DatabaseUnavailableError

        self._guard()
        if not self.ready:
            raise DatabaseUnavailableError("table 'investigations' does not exist yet")
