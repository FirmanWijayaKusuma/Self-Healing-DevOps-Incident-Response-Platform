"""Gemini through LiteLLM: request payload, response validation, failure classes, consumer behaviour.

LiteLLM is mocked with httpx.MockTransport; no API key or network is needed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import fakeredis
import httpx
import pytest
from conftest import FakeInvestigationRepository, make_envelope, make_fields

from agent_worker.ai_processor import (
    SYSTEM_PROMPT,
    FallbackProcessor,
    GeminiInvestigationProcessor,
    LiteLlmClient,
    parse_ai_investigation,
)
from agent_worker.config import Settings
from agent_worker.main import build_processor
from agent_worker.models import parse_stream_entry, to_incident_created
from agent_worker.persistence import InvestigationStatus
from agent_worker.processor import (
    PROCESSOR_NAME,
    InvalidProcessorOutputError,
    PlaceholderInvestigationProcessor,
    ProcessorUnavailableError,
)
from agent_worker.redis_consumer import Outcome, StreamConsumer

MODEL_ID = "gemini-test-flash"
MASTER_KEY = "sk-unit-test-master-key"
STREAM = "incident.created"
GROUP = "incident-investigators"
DEAD_LETTER = "incident.created.dead-letter"
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)

VALID_ANSWER = {
    "summary": "Checkout returns 5xx because the orders database rejects connections.",
    "rootCause": "PostgreSQL connection pool exhausted after the 10:00 deployment",
    "confidence": 0.8567,
    "recommendedActions": ["Roll back the 10:00 deployment", "Check PostgreSQL max_connections"],
    "priority": "P1",
    "category": "Dependency",
}


def completion(content, finish_reason="stop") -> dict:
    return {"id": "chatcmpl-1", "object": "chat.completion", "model": MODEL_ID,
            "choices": [{"index": 0, "finish_reason": finish_reason,
                         "message": {"role": "assistant", "content": content}}]}


class FakeGateway:
    """httpx transport standing in for LiteLLM: records requests, replays queued responses."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


def ok(answer=VALID_ANSWER, **kwargs) -> httpx.Response:
    content = answer if isinstance(answer, str) else json.dumps(answer)
    return httpx.Response(200, json=completion(content, **kwargs))


def error(status: int, message: str = "upstream error") -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "code": str(status)}})


def gemini(gateway: FakeGateway) -> GeminiInvestigationProcessor:
    client = LiteLlmClient("http://litellm:4000/", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return GeminiInvestigationProcessor(client, MODEL_ID)


def incident_event(envelope=None):
    return to_incident_created(parse_stream_entry(make_fields(envelope or make_envelope())))


# ---- request sent to LiteLLM ---------------------------------------------------------------------------

def test_request_goes_to_litellm_with_master_key_and_gemini_model():
    gateway = FakeGateway(ok())
    gemini(gateway).process(incident_event())

    [request] = gateway.requests
    assert request.method == "POST"
    assert str(request.url) == "http://litellm:4000/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {MASTER_KEY}"
    body = gateway.bodies[0]
    assert body["model"] == f"gemini/{MODEL_ID}"
    assert body["response_format"] == {"type": "json_object"}
    assert "temperature" not in body  # rejected by newer Gemini models (LiteLLM UnsupportedParamsError)
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["messages"][0]["content"] == SYSTEM_PROMPT


def test_user_message_is_exactly_the_sanitized_context():
    envelope = make_envelope()
    envelope["payload"]["rawPayload"] = {
        "alertname": "HighErrorRate", "errorType": "TimeoutError",
        "log": "upstream timeout password=hunter2 user=ops@example.com",
        "customer": {"email": "ops@example.com"}, "headers": {"Cookie": "session=abc"},
    }
    gateway = FakeGateway(ok())
    gemini(gateway).process(incident_event(envelope))

    user_message = gateway.bodies[0]["messages"][1]["content"]
    assert json.loads(user_message) == {
        "source": "prometheus", "serviceName": "checkout", "severity": "HIGH", "title": "5xx spike",
        "alertname": "HighErrorRate", "errorType": "TimeoutError",
        "logExcerpt": "upstream timeout password=[REDACTED] user=[EMAIL]",
    }
    raw_request = gateway.requests[0].content.decode()
    for leaked in ("hunter2", "ops@example.com", "session=abc", "Cookie", "incidentId", envelope["eventId"]):
        assert leaked not in raw_request


# ---- response validation -------------------------------------------------------------------------------

def test_valid_answer_becomes_an_ai_investigation_result():
    result = gemini(FakeGateway(ok())).process(incident_event())

    assert result.summary == VALID_ANSWER["summary"]
    assert result.root_cause == VALID_ANSWER["rootCause"]
    assert result.confidence == 0.8567
    assert result.recommended_actions == tuple(VALID_ANSWER["recommendedActions"])
    assert result.priority == "P1"
    assert result.category == "dependency"  # normalized to lower case
    assert result.processor == f"litellm:gemini/{MODEL_ID}"
    assert result.ai_generated is True


def test_markdown_fenced_json_and_null_root_cause_are_accepted():
    answer = {**VALID_ANSWER, "rootCause": None, "confidence": 0}
    parsed = parse_ai_investigation("```json\n" + json.dumps(answer) + "\n```")

    assert parsed.root_cause is None and parsed.confidence == 0


@pytest.mark.parametrize("content", [
    "The checkout service is down.",                                     # not JSON
    "[1, 2]",                                                            # not an object
    json.dumps({k: v for k, v in VALID_ANSWER.items() if k != "summary"}),  # missing key
    json.dumps({k: v for k, v in VALID_ANSWER.items() if k != "rootCause"}),  # rootCause must be present
    json.dumps({**VALID_ANSWER, "confidence": 1.5}),
    json.dumps({**VALID_ANSWER, "confidence": "0.9"}),                   # strict: no strings for numbers
    json.dumps({**VALID_ANSWER, "confidence": True}),
    json.dumps({**VALID_ANSWER, "priority": "HIGH"}),
    json.dumps({**VALID_ANSWER, "recommendedActions": []}),
    json.dumps({**VALID_ANSWER, "recommendedActions": "Roll back"}),
    json.dumps({**VALID_ANSWER, "recommendedActions": ["ok", " "]}),
    json.dumps({**VALID_ANSWER, "summary": "   "}),
    json.dumps({**VALID_ANSWER, "category": "x" * 51}),                 # VARCHAR(50)
    json.dumps({**VALID_ANSWER, "extra": "not in the schema"}),
    '{"summary": "s", "confidence": NaN}',
])
def test_invalid_answers_are_rejected(content):
    with pytest.raises(InvalidProcessorOutputError):
        gemini(FakeGateway(ok(content))).process(incident_event())


@pytest.mark.parametrize("response", [
    ok(finish_reason="length"),          # truncated by max_tokens
    ok(finish_reason="content_filter"),
    ok(""),
    httpx.Response(200, json=completion(None)),
])
def test_incomplete_or_empty_answers_are_invalid_output(response):
    with pytest.raises(InvalidProcessorOutputError):
        gemini(FakeGateway(response)).process(incident_event())


# ---- unavailability: timeout, rate limit, gateway errors -------------------------------------------------

@pytest.mark.parametrize("response, message", [
    (httpx.ReadTimeout("timed out"), "timed out"),
    (httpx.ConnectTimeout("timed out"), "timed out"),
    (httpx.ConnectError("connection refused"), "unreachable"),
    (error(429, "RESOURCE_EXHAUSTED"), "rate limited (HTTP 429): RESOURCE_EXHAUSTED"),
    (error(500, "Missing Gemini API key"), "HTTP 500"),
    (error(502), "HTTP 502"),
    (error(503), "HTTP 503"),
    (error(401, "Authentication Error"), "HTTP 401"),
    (httpx.Response(200, text="<html>proxy</html>"), "unexpected response body"),
])
def test_timeouts_rate_limits_and_gateway_errors_are_unavailability(response, message):
    with pytest.raises(ProcessorUnavailableError, match=message.replace("(", r"\(").replace(")", r"\)")):
        gemini(FakeGateway(response)).process(incident_event())


# ---- consumer: ack only after a valid answer is stored -----------------------------------------------

@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def consumer_for(client, repo, processor, **overrides) -> StreamConsumer:
    defaults = dict(consumer_name="test-worker", block_ms=1, claim_min_idle_ms=0, max_delivery_attempts=3)
    consumer = StreamConsumer(client, Settings(**{**defaults, **overrides}), processor, repo, clock=lambda: NOW)
    consumer.ensure_group()
    return consumer


def pending(client) -> list[str]:
    return [p["message_id"] for p in client.xpending_range(STREAM, GROUP, min="-", max="+", count=100)]


def attempts(consumer, client, entry_id) -> int:
    return int(client.hget(consumer.attempts_key(entry_id), "attempts") or 0)


def test_valid_answer_is_stored_as_completed_and_acked(client, repo):
    consumer = consumer_for(client, repo, gemini(FakeGateway(ok())))
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.COMPLETED
    assert record.event_id == UUID(make_envelope()["eventId"])
    assert record.root_cause == VALID_ANSWER["rootCause"]
    assert record.confidence == Decimal("0.857")  # NUMERIC(4,3)
    assert record.priority == "P1" and record.category == "dependency"
    assert record.recommended_actions == tuple(VALID_ANSWER["recommendedActions"])
    assert record.processor_version == f"litellm:gemini/{MODEL_ID}"
    assert pending(client) == []


def test_invalid_answer_is_not_acked_and_retried_until_the_limit(client, repo):
    gateway = FakeGateway(ok("not json"))
    consumer = consumer_for(client, repo, gemini(gateway))
    entry_id = client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.FAILED]
    assert pending(client) == [entry_id] and repo.rows == {}
    assert attempts(consumer, client, entry_id) == 1
    assert consumer.poll_once() == [Outcome.FAILED]

    # Third (last) attempt: dead-lettered and acked; a FAILED investigation, never a COMPLETED one.
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.FAILED
    assert record.processor_version == f"litellm:gemini/{MODEL_ID}"
    assert "not valid JSON" in record.summary
    [(_id, dead)] = client.xrange(DEAD_LETTER)
    assert dead["failureType"] == "max-attempts-exceeded" and dead["processingAttempts"] == "3"
    assert pending(client) == [] and len(gateway.requests) == 3


def test_invalid_answer_then_valid_answer_completes(client, repo):
    consumer = consumer_for(client, repo, gemini(FakeGateway(ok({"summary": "only"}), ok())))
    entry_id = client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert [r.status for r in repo.rows.values()] == [InvestigationStatus.COMPLETED]
    assert pending(client) == [] and not client.exists(consumer.attempts_key(entry_id))


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("timed out"), error(429, "RESOURCE_EXHAUSTED"), error(503)])
def test_timeout_and_rate_limit_stay_pending_without_using_up_attempts(client, repo, failure):
    gateway = FakeGateway(*([failure] * 6), ok())
    consumer = consumer_for(client, repo, gemini(gateway), max_delivery_attempts=2)
    entry_id = client.xadd(STREAM, make_fields())

    # Far more failures than the budget of 2: never dead-lettered, never acked, nothing stored.
    for _ in range(6):
        assert consumer.poll_once() == [Outcome.DEFERRED]
        assert pending(client) == [entry_id]
        assert attempts(consumer, client, entry_id) == 0
    assert repo.rows == {} and client.xlen(DEAD_LETTER) == 0

    # Gateway back: processed normally.
    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert [r.status for r in repo.rows.values()] == [InvestigationStatus.COMPLETED]
    assert pending(client) == []


def test_unavailability_does_not_block_other_entries(client, repo):
    gateway = FakeGateway(error(429), ok())
    consumer = consumer_for(client, repo, gemini(gateway), claim_min_idle_ms=60_000)
    first = client.xadd(STREAM, make_fields())
    other = make_envelope(eventId="11111111-1111-4111-8111-111111111111",
                          aggregateId="22222222-2222-4222-8222-222222222222")
    other["payload"]["incidentId"] = other["aggregateId"]
    client.xadd(STREAM, make_fields(other))

    assert consumer.poll_once() == [Outcome.DEFERRED, Outcome.PROCESSED]
    assert pending(client) == [first]


# ---- deterministic fallback ---------------------------------------------------------------------------

def test_fallback_answers_with_the_placeholder_when_the_gateway_is_unavailable(client, repo):
    processor = FallbackProcessor(gemini(FakeGateway(httpx.ConnectError("refused"))),
                                  PlaceholderInvestigationProcessor())
    consumer = consumer_for(client, repo, processor)
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.COMPLETED
    assert record.processor_version == PROCESSOR_NAME  # honest: the placeholder produced it
    assert record.root_cause is None and record.confidence is None
    assert pending(client) == []


def test_fallback_is_not_used_for_invalid_ai_output(client, repo):
    processor = FallbackProcessor(gemini(FakeGateway(ok("garbage"))), PlaceholderInvestigationProcessor())
    consumer = consumer_for(client, repo, processor)
    entry_id = client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.FAILED]
    assert repo.rows == {} and pending(client) == [entry_id]


def test_placeholder_mode_is_the_default_and_makes_no_http_call():
    settings = Settings.from_env({})
    processor, close = build_processor(settings)

    assert settings.processor_mode == "placeholder"
    assert isinstance(processor, PlaceholderInvestigationProcessor)
    assert processor.process(incident_event()).processor == PROCESSOR_NAME
    close()


def test_gemini_mode_builds_the_gemini_processor_with_optional_fallback():
    env = {"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": f"gemini/{MODEL_ID}", "LITELLM_MASTER_KEY": MASTER_KEY,
           "LITELLM_BASE_URL": "http://litellm:4000"}
    processor, close = build_processor(Settings.from_env(env))
    assert isinstance(processor, GeminiInvestigationProcessor)
    assert processor.name == f"litellm:gemini/{MODEL_ID}"  # the gemini/ prefix is not doubled
    close()

    processor, close = build_processor(Settings.from_env({**env, "AI_FALLBACK": "placeholder"}))
    assert isinstance(processor, FallbackProcessor) and processor.name == f"litellm:gemini/{MODEL_ID}"
    close()


# ---- configuration ----------------------------------------------------------------------------------

@pytest.mark.parametrize("env, message", [
    ({"PROCESSOR_MODE": "openai"}, "processor_mode"),
    ({"AI_FALLBACK": "retry"}, "ai_fallback"),
    ({"PROCESSOR_MODE": "gemini", "LITELLM_MASTER_KEY": MASTER_KEY}, "GEMINI_MODEL"),
    ({"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": "bad model!", "LITELLM_MASTER_KEY": MASTER_KEY}, "GEMINI_MODEL"),
    ({"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": MODEL_ID}, "LITELLM_MASTER_KEY"),
    ({"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": MODEL_ID, "LITELLM_MASTER_KEY": MASTER_KEY,
      "LITELLM_BASE_URL": "litellm:4000"}, "LITELLM_BASE_URL"),
    ({"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": MODEL_ID, "LITELLM_MASTER_KEY": MASTER_KEY,
      "AI_REQUEST_TIMEOUT_S": "60", "LOCK_TTL_MS": "60000"}, "lock TTL"),
])
def test_invalid_ai_configuration_fails_at_startup(env, message):
    with pytest.raises(ValueError, match=message):
        Settings.from_env(env)


def test_master_key_is_not_in_the_settings_repr():
    settings = Settings.from_env({"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": MODEL_ID,
                                  "LITELLM_MASTER_KEY": MASTER_KEY})
    assert MASTER_KEY not in repr(settings)
