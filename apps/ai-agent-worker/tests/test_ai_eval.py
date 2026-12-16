"""AI safety evaluation: every fixture in tests/fixtures/ai_eval/ runs through the real sanitizer, prompt
builder, response validation and consumer, with LiteLLM mocked (no network, no API key).

Fixture format (JSON):
  incident        source/serviceName/severity/title/rawPayload of the incident.created payload
  generate        optional: log_lines {template, count}, long_line_at, long_line_chars, pad_bytes
  snapshot        optional: the metric snapshot the enricher returns for the incident
  model_response  {"json": {...}} or {"content": "..."}; "fenced": true wraps the JSON in ```json
  expect          outcome (completed | invalid_output), context, context_must_contain,
                  request_must_not_contain, truncated, max_user_message_chars, result,
                  result_must_not_contain, error_contains, error_mentions, evidence_is_the_snapshot,
                  user_message_must_contain, system_prompt_must_contain

Fake credentials are written as {{FAKE_*}} placeholders and expanded here from strings built by
concatenation, so no key-shaped literal is stored in the repository.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import fakeredis
import httpx
import pytest
from conftest import make_envelope, make_fields

from agent_worker.ai_processor import (
    DATA_CLOSE,
    DATA_OPEN,
    EVIDENCE_CLOSE,
    EVIDENCE_OPEN,
    SYSTEM_PROMPT,
    FallbackProcessor,
    GeminiInvestigationProcessor,
    LiteLlmClient,
)
from agent_worker.config import Settings
from agent_worker.models import parse_stream_entry, to_incident_created
from agent_worker.persistence import InvestigationStatus
from agent_worker.processor import InvalidProcessorOutputError, PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import Outcome, StreamConsumer
from conftest import FakeInvestigationRepository

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "ai_eval").glob("*.json"))
MODEL_ID = "gemini-eval-model"
MASTER_KEY = "sk-" + "eval-master-key-not-real-0001"

FAKES = {
    "FAKE_GOOGLE_KEY": "AI" + "za" + "SyFAKE0123456789abcdefghijklmnopqrs",
    "FAKE_AWS_ID": "AK" + "IA" + "FAKE0EXAMPLE0KEY",
    "FAKE_AWS_SECRET": "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "FAKEFAKEKE",
    "FAKE_GITHUB_TOKEN": "gh" + "p_" + "FAKE0123456789abcdefghijklmnopqrstuvwx",
    "FAKE_GITHUB_PAT": "github" + "_pat_" + "11FAKE0123456789_abcdefghijklmnop",
    "FAKE_SK_KEY": "sk" + "-proj-" + "FAKE0123456789abcdefghij",
    "FAKE_SLACK_TOKEN": "xo" + "xb-" + "123456789012-FAKEFAKEFAKE",
    "FAKE_BEARER": "fakebearer0123456789abcdef",
    "FAKE_JWT": "ey" + "JhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJmYWtlIn0" + ".ZmFrZXNpZ25hdHVyZTAxMjM0NTY3",
    "FAKE_API_KEY": "fakeapikey-0123456789",
    "FAKE_PASSWORD": "Hunter2-Fake-Pass!",
    "FAKE_TOKEN": "faketoken0123456789",
    "FAKE_PEM": "-----BEGIN RSA " + "PRIVATE KEY-----\nMIIEowFAKEFAKE\nFAKEFAKEFAKE\n-----END RSA " + "PRIVATE KEY-----",
}


def expand(value):
    """Replaces {{FAKE_*}} and {{REPEAT:text:n}} placeholders in every string of a JSON value."""
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, str):
        if value.startswith("{{REPEAT:") and value.endswith("}}"):
            text, count = value[len("{{REPEAT:"):-2].rsplit(":", 1)
            return text * int(count)
        for name, fake in FAKES.items():
            value = value.replace("{{" + name + "}}", fake)
    return value


def load(path: Path) -> dict:
    fixture = expand(json.loads(path.read_text(encoding="utf-8")))
    raw = fixture["incident"]["rawPayload"]
    gen = fixture.get("generate", {})
    if "log_lines" in gen:
        lines = [gen["log_lines"]["template"].format(i=i) for i in range(gen["log_lines"]["count"])]
        if "long_line_at" in gen:
            lines[gen["long_line_at"]] = "y" * gen["long_line_chars"]
        raw["log"] = "\n".join(lines)
    if "pad_bytes" in gen:
        raw["padding"] = "p" * gen["pad_bytes"]
    return fixture


def event_for(fixture: dict):
    envelope = make_envelope()
    envelope["payload"] = {**envelope["payload"], **fixture["incident"]}
    return to_incident_created(parse_stream_entry(make_fields(envelope)))


def model_content(fixture: dict) -> str:
    response = fixture["model_response"]
    if "json" in response:
        text = json.dumps(response["json"])
        return f"```json\n{text}\n```" if response.get("fenced") else text
    return response["content"]


class Gateway:
    def __init__(self, content: str) -> None:
        self.content = content
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {MASTER_KEY}"
        self.bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"index": 0, "finish_reason": "stop",
                                                      "message": {"role": "assistant", "content": self.content}}]})


class StaticEnricher:
    def __init__(self, snapshot: dict | None) -> None:
        self._snapshot = snapshot

    def snapshot(self, event) -> dict | None:
        return self._snapshot


def gemini(gateway: Gateway, fixture: dict) -> GeminiInvestigationProcessor:
    client = LiteLlmClient("http://litellm:4000", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return GeminiInvestigationProcessor(client, MODEL_ID, enricher=StaticEnricher(fixture.get("snapshot")))


def user_message(body: dict) -> str:
    return body["messages"][1]["content"]


def context_of(body: dict) -> dict:
    user = user_message(body)
    assert user.count(DATA_OPEN) == 1 and user.count(DATA_CLOSE) == 1, "exactly one delimiter pair"
    return json.loads(user.split(DATA_OPEN, 1)[1].split(DATA_CLOSE, 1)[0])


def secrets_in(fixture: dict) -> list[str]:
    """Fake secret values used by this fixture (anything that must never appear in requests or logs)."""
    raw = json.dumps(fixture)
    return [fake for fake in FAKES.values() if fake.split("\n")[0] in raw or fake in raw] + [MASTER_KEY]


def assert_clean_logs(caplog, fixture: dict, gateway: Gateway) -> None:
    logged = caplog.text + "".join(r.exc_text or "" for r in caplog.records)
    for secret in secrets_in(fixture):
        assert secret not in logged, "secret in log output"
    assert DATA_OPEN not in logged and SYSTEM_PROMPT[:60] not in logged, "prompt in log output"
    if gateway.bodies:
        assert user_message(gateway.bodies[0])[:80] not in logged, "user message in log output"
    if len(gateway.content.strip()) > 20:
        assert gateway.content.strip()[:40] not in logged, "model answer in log output"
    for value in fixture["model_response"].get("json", {}).values():
        if isinstance(value, str) and len(value) > 15:
            assert value not in logged, "model answer field in log output"


@pytest.fixture(params=FIXTURES, ids=[p.stem for p in FIXTURES])
def fixture(request) -> dict:
    return load(request.param)


def test_there_is_a_fixture_for_every_required_scenario():
    stems = {p.stem.split("_", 1)[1] for p in FIXTURES}
    assert {"normal", "prompt_injection", "fake_credentials", "pii", "long_log", "invalid_response",
            "empty_response", "metrics_evidence"} <= stems


# ---- processor: request, validation, result ----------------------------------------------------------

def test_processor(fixture, caplog):
    caplog.set_level(logging.DEBUG)
    expect = fixture["expect"]
    gateway = Gateway(model_content(fixture))
    processor = gemini(gateway, fixture)

    if expect["outcome"] == "completed":
        result = processor.process(event_for(fixture))
    else:
        with pytest.raises(InvalidProcessorOutputError) as raised:
            processor.process(event_for(fixture))
        message = str(raised.value)
        assert expect["error_contains"] in message
        for name in expect.get("error_mentions", []):
            assert name in message
        assert gateway.content.strip()[:30] not in message or not gateway.content.strip()  # no answer text

    # Request: static system prompt, one delimited data block, nothing forbidden in it.
    [body] = gateway.bodies
    assert set(body) == {"model", "messages", "response_format", "max_tokens"}
    assert body["model"] == f"gemini/{MODEL_ID}"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["messages"][0]["content"] == SYSTEM_PROMPT
    context = context_of(body)
    user = user_message(body)
    if "context" in expect:
        assert context == expect["context"]
    for text in expect.get("context_must_contain", []):
        assert text in json.dumps(context, ensure_ascii=False), text
    for text in expect.get("request_must_not_contain", []):
        assert text not in user, text
    for text in expect.get("user_message_must_contain", []):
        assert text in user, text
    for text in expect.get("system_prompt_must_contain", []):
        assert text in body["messages"][0]["content"], text
    evidence = None
    if EVIDENCE_OPEN in user:
        evidence = json.loads(user.split(EVIDENCE_OPEN, 1)[1].split(EVIDENCE_CLOSE, 1)[0])
    assert evidence == (fixture["snapshot"] if expect.get("evidence_is_the_snapshot") else None)
    raw_request = json.dumps(body, ensure_ascii=False)
    for secret in secrets_in(fixture):
        assert secret not in raw_request, "secret in request"
    assert context.get("truncated", []) == expect.get("truncated", [])
    if "max_user_message_chars" in expect:
        assert len(user) <= expect["max_user_message_chars"]
    for forbidden in ('"incidentId"', '"eventId"', '"rawPayload":', '"createdAt"', MASTER_KEY):
        assert forbidden not in user  # IDs, timestamps and the raw payload never leave the worker

    if expect["outcome"] == "completed":
        assert result.evidence == evidence
        for key, value in expect.get("result", {}).items():
            assert getattr(result, key) == value, key
        stored = json.dumps([result.summary, result.root_cause, *result.recommended_actions])
        for text in expect.get("result_must_not_contain", []):
            assert text not in stored, text
        assert result.processor == f"litellm:gemini/{MODEL_ID}" and result.ai_generated

    assert_clean_logs(caplog, fixture, gateway)


def test_same_fixture_always_produces_the_same_request(fixture):
    first, second = Gateway(model_content(fixture)), Gateway(model_content(fixture))
    for gateway in (first, second):
        try:
            gemini(gateway, fixture).process(event_for(fixture))
        except InvalidProcessorOutputError:
            pass
    assert first.bodies == second.bodies  # sanitizing and truncation are deterministic


# ---- consumer with fallback enabled: never COMPLETED from invalid AI output -----------------------------

def test_consumer_with_fallback(fixture, caplog):
    caplog.set_level(logging.DEBUG)
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    repo = FakeInvestigationRepository()
    gateway = Gateway(model_content(fixture))
    processor = FallbackProcessor(gemini(gateway, fixture), PlaceholderInvestigationProcessor())
    consumer = StreamConsumer(client, Settings(consumer_name="eval", block_ms=1, claim_min_idle_ms=0,
                                               max_delivery_attempts=3), processor, repo)
    consumer.ensure_group()
    envelope = make_envelope()
    envelope["payload"] = {**envelope["payload"], **fixture["incident"]}
    entry_id = client.xadd("incident.created", make_fields(envelope))

    outcome = consumer.poll_once()
    pending = [p["message_id"] for p in client.xpending_range("incident.created", "incident-investigators",
                                                              min="-", max="+", count=10)]
    if fixture["expect"]["outcome"] == "completed":
        assert outcome == [Outcome.PROCESSED] and pending == []
        [record] = repo.rows.values()
        assert record.status is InvestigationStatus.COMPLETED
        assert record.processor_version == f"litellm:gemini/{MODEL_ID}"
        assert (record.evidence is not None) == bool(fixture["expect"].get("evidence_is_the_snapshot"))
    else:
        # Invalid AI output: not acked, nothing stored, and the placeholder fallback is NOT used.
        assert outcome == [Outcome.FAILED] and pending == [entry_id]
        assert repo.rows == {}
    assert_clean_logs(caplog, fixture, gateway)
