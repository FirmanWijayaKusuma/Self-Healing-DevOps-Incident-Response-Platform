"""The sanitizer: only allowlisted, redacted, bounded incident data may reach the LLM."""

from __future__ import annotations

import json

import pytest
from conftest import make_envelope, make_fields

from agent_worker.models import parse_stream_entry, to_incident_created
from agent_worker.sanitizer import MAX_LOG_CHARS, MAX_LOG_LINES, MAX_TITLE, incident_context, redact

SECRETS = [
    "hunter2-very-secret",
    "AKIAIOSFODNN7EXAMPLE",
    "AIzaSyD-1234567890abcdefghijklmnopqrstu",
    "sk-proj-abcdefghijklmnopqrstuvwx",
    "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    "s3cr3tP@ss",
    "dbuser-pass-42",
    "abc123tokenvalue",
]
PII = ["jane.doe@example.com", "+62 812-3456-7890", "4111 1111 1111 1111", "3201234567890001", "203.0.113.42"]

RAW_PAYLOAD = {
    "alertname": "HighErrorRate",
    "errorType": "PSQLException",
    "log": "\n".join([
        "ERROR connection to postgres://dbuser:dbuser-pass-42@db.internal:5432/orders failed",
        "Authorization: Bearer abc123tokenvalue",
        'config {"password": "hunter2-very-secret", "region": "eu-west-1"}',
        "aws key AKIAIOSFODNN7EXAMPLE google AIzaSyD-1234567890abcdefghijklmnopqrstu",
        "llm key sk-proj-abcdefghijklmnopqrstuvwx github ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "user jane.doe@example.com phone +62 812-3456-7890 card 4111 1111 1111 1111 nik 3201234567890001",
        "client_ip=203.0.113.42 api_key=s3cr3tP@ss",
    ]),
    # Not on the allowlist: must never be sent, whatever it contains.
    "customer": {"name": "Jane Doe", "email": "jane.doe@example.com"},
    "headers": {"X-Api-Key": "hunter2-very-secret"},
    "annotations": {"runbook": "https://wiki/run"},
}


def event(raw_payload=None, **payload_overrides):
    envelope = make_envelope()
    envelope["payload"] = {**envelope["payload"], "rawPayload": RAW_PAYLOAD if raw_payload is None else raw_payload,
                           **payload_overrides}
    return to_incident_created(parse_stream_entry(make_fields(envelope)))


def test_context_contains_only_allowlisted_fields():
    context = incident_context(event().payload)

    assert set(context) == {"source", "serviceName", "severity", "title", "alertname", "errorType", "logExcerpt"}
    assert context["source"] == "prometheus"
    assert context["serviceName"] == "checkout"
    assert context["severity"] == "HIGH"
    assert context["title"] == "5xx spike"
    assert context["alertname"] == "HighErrorRate"
    assert context["errorType"] == "PSQLException"
    assert "incidentId" not in context and "rawPayload" not in context


def test_credentials_and_pii_never_reach_the_context():
    serialized = json.dumps(incident_context(event().payload))

    for value in SECRETS + PII + ["Jane Doe", "X-Api-Key", "runbook"]:
        assert value not in serialized, value


def test_redacted_log_keeps_the_useful_parts():
    log = incident_context(event().payload)["logExcerpt"]

    assert "postgres://[REDACTED]@db.internal:5432/orders failed" in log
    assert "Authorization: [REDACTED]" in log
    assert '"password": [REDACTED]' in log and '"region": "eu-west-1"' in log
    assert "[EMAIL]" in log and "[PHONE]" in log and "[IP]" in log and "[NUMBER]" in log
    assert "[REDACTED]]" not in log  # no double redaction artefacts


def test_title_and_service_name_are_redacted_too():
    context = incident_context(event(title="Login failing for jane.doe@example.com token=abc123tokenvalue",
                                     serviceName="auth").payload)

    assert context["title"] == "Login failing for [EMAIL] token=[REDACTED]"


@pytest.mark.parametrize("text, expected", [
    ("password=hunter2", "password=[REDACTED]"),
    ("DB_PASSWORD: 'p a s s'", "DB_PASSWORD: [REDACTED]"),
    ("client_secret=xyz&scope=read", "client_secret=[REDACTED]&scope=read"),
    ("Authorization: Basic dXNlcjpwYXNz", "Authorization: [REDACTED]"),
    ("curl -H 'Bearer abcdefghijklmnop'", "curl -H 'Bearer [REDACTED]'"),
    ("redis://:pw@cache:6379", "redis://[REDACTED]@cache:6379"),
    ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "[REDACTED]"),
    ("opaque 9f8e7d6c5b4a39281706f5e4d3c2b1a0ffeeddcc", "opaque [REDACTED]"),
    ("latency p99=1530ms on 2026-12-08 10:00:01", "latency p99=1530ms on 2026-12-08 10:00:01"),
    ("HTTP 503 from payments-api (3 of 4 pods)", "HTTP 503 from payments-api (3 of 4 pods)"),
])
def test_redact(text, expected):
    assert redact(text) == expected


def test_log_excerpt_and_title_are_bounded():
    many_lines = "\n".join(f"line {i} " + "x" * 30 for i in range(500))
    context = incident_context(event({"log": many_lines}, title="t" * 1_000).payload)

    assert len(context["logExcerpt"].splitlines()) <= MAX_LOG_LINES
    assert len(context["logExcerpt"]) <= MAX_LOG_CHARS
    assert len(context["title"]) == MAX_TITLE


def test_secret_on_the_cut_line_is_redacted_before_truncation():
    log = "x" * (MAX_LOG_CHARS - 10) + " password=hunter2-very-secret"
    excerpt = incident_context(event({"log": log}).payload)["logExcerpt"]

    assert "hunter2" not in excerpt


def test_alertmanager_labels_and_nested_error_and_log_lists_are_supported():
    raw = {"labels": {"alertname": "KubePodCrashLooping"},
           "error": {"type": "OOMKilled", "message": "secret=abc"},
           "logs": ["container restarted", "exit code 137"]}
    context = incident_context(event(raw).payload)

    assert context["alertname"] == "KubePodCrashLooping"
    assert context["errorType"] == "OOMKilled"
    assert context["logExcerpt"] == "container restarted\nexit code 137"


def test_missing_optional_fields_are_omitted_and_control_chars_removed():
    context = incident_context(event({"unrelated": 1}, title="bad\x00title\x1b[31m").payload)

    assert set(context) == {"source", "serviceName", "severity", "title"}
    assert "\x00" not in context["title"] and "\x1b" not in context["title"]
