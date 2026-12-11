"""AI usage accounting: one ai_usage record per request to LiteLLM, token parsing, latency, cost estimate,
and best-effort recording that never changes the consumer's decisions.

LiteLLM is mocked with httpx.MockTransport (conftest blocks every real HTTP call); no DeepSeek or Gemini
request is made. Time is a fake timer.
"""

from __future__ import annotations

import json
import logging
from decimal import Decimal
from uuid import UUID

import fakeredis
import httpx
import pytest
from conftest import FakeInvestigationRepository, make_envelope, make_fields, new_incident_envelope
from test_ai_cooldown import Clock, cooldown_for
from test_ai_processor import (
    DEAD_LETTER,
    MASTER_KEY,
    STREAM,
    SYSTEM_PROMPT,
    VALID_ANSWER,
    FakeGateway,
    attempts,
    completion,
    consumer_for,
    error,
    incident_event,
    pending,
)

from agent_worker.ai_cooldown import CooldownGate
from agent_worker.ai_processor import DeepSeekInvestigationProcessor, FallbackProcessor, LiteLlmClient
from agent_worker.ai_usage import (
    NO_USAGE,
    AiUsageRecord,
    BestEffortUsageRecorder,
    Pricing,
    TokenUsage,
    UsageOutcome,
    parse_usage,
)
from agent_worker.config import Settings
from agent_worker.main import build_processor
from agent_worker.persistence import InvestigationStatus
from agent_worker.processor import PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import Outcome

MODEL = "deepseek-flash"
DEEPSEEK_USAGE = {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500,
                  "prompt_cache_hit_tokens": 1000, "prompt_cache_miss_tokens": 200}
PRICES = Pricing(Decimal("0.28"), Decimal("0.028"), Decimal("0.42"))  # test values, not real prices


class ListRecorder:
    def __init__(self) -> None:
        self.rows: list[AiUsageRecord] = []

    def record(self, usage: AiUsageRecord) -> None:
        self.rows.append(usage)


class BrokenRecorder:
    """Every write fails, like PostgreSQL down or a missing ai_usage table."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc or RuntimeError('relation "ai_usage" does not exist')
        self.calls = 0

    def record(self, usage: AiUsageRecord) -> None:
        self.calls += 1
        raise self.exc


class StepTimer:
    """perf_counter stand-in: each call advances by `step` seconds."""

    def __init__(self, step: float = 0.25) -> None:
        self.t = 100.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def answer(content=VALID_ANSWER, usage=DEEPSEEK_USAGE, finish_reason="stop") -> httpx.Response:
    body = completion(content if isinstance(content, str) else json.dumps(content), finish_reason)
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def deepseek(gateway, recorder, pricing=PRICES, timer=None) -> DeepSeekInvestigationProcessor:
    http = LiteLlmClient("http://litellm:4000/", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return DeepSeekInvestigationProcessor(http, MODEL, usage_recorder=recorder, pricing=pricing,
                                          timer=timer or StepTimer())


# ---- usage parsing -------------------------------------------------------------------------------------

def test_deepseek_usage_with_cache_hit_tokens_is_parsed():
    assert parse_usage({"usage": DEEPSEEK_USAGE}) == TokenUsage(1200, 300, 1500, 1000)


def test_openai_style_cached_tokens_are_used_when_deepseek_fields_are_absent():
    usage = {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55,
             "prompt_tokens_details": {"cached_tokens": 32}}
    assert parse_usage({"usage": usage}) == TokenUsage(50, 5, 55, 32)


@pytest.mark.parametrize("body", [
    {}, {"usage": None}, {"usage": "many"}, {"usage": []}, "not a dict", None,
])
def test_missing_usage_gives_null_tokens(body):
    assert parse_usage(body) == NO_USAGE


def test_malformed_counts_become_null_instead_of_failing():
    usage = {"prompt_tokens": "12", "completion_tokens": -1, "total_tokens": True,
             "prompt_cache_hit_tokens": 3.5, "prompt_tokens_details": {"cached_tokens": 2 ** 40}}
    assert parse_usage({"usage": usage}) == NO_USAGE


# ---- cost estimate -------------------------------------------------------------------------------------

def test_cost_uses_the_cached_input_price_for_cache_hits():
    # 200 uncached * 0.28 + 1000 cached * 0.028 + 300 output * 0.42 = 56 + 28 + 126 = 210 per 1e6
    assert PRICES.estimate(TokenUsage(1200, 300, 1500, 1000)) == Decimal("0.000210")


def test_cost_without_cached_tokens():
    assert PRICES.estimate(TokenUsage(1_000_000, 1_000_000, 2_000_000, None)) == Decimal("0.700000")


def test_cached_tokens_fall_back_to_the_input_price_when_no_cached_price_is_set():
    pricing = Pricing(Decimal("0.28"), None, Decimal("0.42"))
    assert pricing.estimate(TokenUsage(1200, 300, 1500, 1000)) == Decimal("0.000462")  # (1200*.28+300*.42)/1e6


def test_cached_tokens_above_prompt_tokens_are_clipped():
    assert PRICES.estimate(TokenUsage(100, 0, 100, 500)) == PRICES.estimate(TokenUsage(100, 0, 100, 100))


@pytest.mark.parametrize(("pricing", "usage"), [
    (Pricing(), TokenUsage(1200, 300, 1500, 1000)),                                # no prices at all
    (Pricing(Decimal("0.28"), Decimal("0.028"), None), TokenUsage(1200, 300, 1500, 0)),  # output missing
    (Pricing(None, None, Decimal("0.42")), TokenUsage(1200, 300, 1500, 0)),        # input missing
    (PRICES, NO_USAGE),                                                            # tokens unknown
    (PRICES, TokenUsage(1200, None, None, None)),                                  # completion unknown
])
def test_cost_is_null_when_prices_or_tokens_are_missing(pricing, usage):
    assert pricing.estimate(usage) is None


def test_cost_is_rounded_to_numeric_12_6():
    assert PRICES.estimate(TokenUsage(1, 1, 2, 0)) == Decimal("0.000001")  # 0.7e-6 rounds half up


def test_price_settings_are_read_from_the_environment_and_empty_means_unknown():
    settings = Settings.from_env({"AI_PRICE_INPUT_PER_MTOK_USD": "0.28", "AI_PRICE_CACHED_INPUT_PER_MTOK_USD": "",
                                  "AI_PRICE_OUTPUT_PER_MTOK_USD": "0.42"})
    assert settings.pricing == Pricing(Decimal("0.28"), None, Decimal("0.42"))
    assert Settings.from_env({}).pricing == Pricing()


@pytest.mark.parametrize("value", ["abc", "-1", "nan", "inf"])
def test_invalid_prices_are_rejected_at_startup(value):
    with pytest.raises(ValueError, match="AI_PRICE_OUTPUT_PER_MTOK_USD"):
        Settings.from_env({"AI_PRICE_OUTPUT_PER_MTOK_USD": value})


# ---- one record per request ----------------------------------------------------------------------------

def test_success_records_tokens_latency_cost_and_ids():
    recorder = ListRecorder()
    event = incident_event()
    deepseek(FakeGateway(answer()), recorder, timer=StepTimer(0.25)).process(event)

    [row] = recorder.rows
    assert row.outcome is UsageOutcome.SUCCESS and row.http_status == 200
    assert (row.provider, row.model) == ("deepseek", MODEL)
    assert (row.event_id, row.incident_id) == (event.envelope.event_id, event.payload.incident_id)
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens, row.cached_prompt_tokens) == \
        (1200, 300, 1500, 1000)
    assert row.latency_ms == 250  # one timer step between start and end
    assert row.estimated_cost_usd == Decimal("0.000210")


def test_answer_without_usage_is_recorded_with_null_tokens_and_cost():
    recorder = ListRecorder()
    deepseek(FakeGateway(answer(usage=None)), recorder).process(incident_event())
    [row] = recorder.rows
    assert row.outcome is UsageOutcome.SUCCESS
    assert (row.prompt_tokens, row.completion_tokens, row.total_tokens, row.cached_prompt_tokens) == \
        (None, None, None, None)
    assert row.estimated_cost_usd is None


def test_no_prices_means_null_cost_even_with_tokens():
    recorder = ListRecorder()
    deepseek(FakeGateway(answer()), recorder, pricing=Pricing()).process(incident_event())
    assert recorder.rows[0].total_tokens == 1500 and recorder.rows[0].estimated_cost_usd is None


@pytest.mark.parametrize("response", [
    answer("this is not json"),
    answer({**VALID_ANSWER, "priority": "P0"}),
    answer(VALID_ANSWER, finish_reason="length"),
    answer("   "),
])
def test_invalid_output_is_recorded_with_the_tokens_spent(response):
    recorder = ListRecorder()
    with pytest.raises(Exception):  # noqa: B017 - InvalidProcessorOutputError; asserted below
        deepseek(FakeGateway(response), recorder).process(incident_event())
    [row] = recorder.rows
    assert row.outcome is UsageOutcome.INVALID_OUTPUT and row.http_status == 200
    assert row.total_tokens == 1500 and row.estimated_cost_usd == Decimal("0.000210")


@pytest.mark.parametrize(("response", "outcome", "status"), [
    (error(402, "Insufficient Balance"), UsageOutcome.HTTP_ERROR, 402),
    (error(429, "rate limited"), UsageOutcome.HTTP_ERROR, 429),
    (error(503, "overloaded"), UsageOutcome.HTTP_ERROR, 503),
    (httpx.ReadTimeout("timed out"), UsageOutcome.TIMEOUT, None),
    (httpx.ConnectError("connection refused"), UsageOutcome.HTTP_ERROR, None),
    (httpx.Response(200, text="not json"), UsageOutcome.HTTP_ERROR, 200),
])
def test_failed_requests_are_recorded(response, outcome, status):
    recorder = ListRecorder()
    with pytest.raises(Exception):  # noqa: B017 - ProcessorUnavailableError
        deepseek(FakeGateway(response), recorder).process(incident_event())
    [row] = recorder.rows
    assert row.outcome is outcome and row.http_status == status
    assert row.total_tokens is None and row.estimated_cost_usd is None
    assert row.latency_ms >= 0


# ---- consumer: what gets recorded, and nothing changes the flow -----------------------------------------

def test_cooldown_sends_no_request_and_records_no_row(client, repo):
    recorder, clock = ListRecorder(), Clock()
    gateway = FakeGateway(error(503))
    consumer = consumer_for(client, repo, CooldownGate(deepseek(gateway, recorder), cooldown_for(client, clock)))
    for _ in range(3):
        client.xadd(STREAM, make_fields(new_incident_envelope()))

    for _ in range(5):
        assert consumer.poll_once() == [Outcome.DEFERRED] * 3
        clock.advance(2)
    assert len(gateway.requests) == 1
    assert [r.outcome for r in recorder.rows] == [UsageOutcome.HTTP_ERROR]  # only the request that was sent


def test_placeholder_writes_no_usage(client, repo):
    recorder = ListRecorder()
    processor, close = build_processor(Settings.from_env({}), client, recorder)
    consumer = consumer_for(client, repo, processor)
    client.xadd(STREAM, make_fields())
    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert recorder.rows == []
    close()


def test_fallback_answer_is_not_recorded_only_the_failed_request_is(client, repo):
    recorder = ListRecorder()
    gateway = FakeGateway(error(429, "rate limited"))
    processor = FallbackProcessor(CooldownGate(deepseek(gateway, recorder), cooldown_for(client, Clock())),
                                  PlaceholderInvestigationProcessor())
    consumer = consumer_for(client, repo, processor)
    for _ in range(2):
        client.xadd(STREAM, make_fields(new_incident_envelope()))
    assert consumer.poll_once() == [Outcome.PROCESSED] * 2
    assert [(r.outcome, r.http_status) for r in recorder.rows] == [(UsageOutcome.HTTP_ERROR, 429)]


def test_worker_wiring_passes_the_recorder_and_prices_to_the_ai_processor(client):
    recorder = ListRecorder()
    env = {"PROCESSOR_MODE": "ai", "AI_PROVIDER": "deepseek", "DEEPSEEK_MODEL": MODEL,
           "LITELLM_MASTER_KEY": MASTER_KEY, "AI_PRICE_INPUT_PER_MTOK_USD": "0.28",
           "AI_PRICE_OUTPUT_PER_MTOK_USD": "0.42"}
    processor, close = build_processor(Settings.from_env(env), client, recorder)
    inner = processor._primary
    assert isinstance(inner, DeepSeekInvestigationProcessor)
    assert inner._pricing == Pricing(Decimal("0.28"), None, Decimal("0.42"))
    assert inner._usage._delegate is recorder  # wrapped: best effort
    close()


def test_failing_usage_write_does_not_change_a_successful_investigation(client, repo):
    broken = BrokenRecorder()
    consumer = consumer_for(client, repo, deepseek(FakeGateway(answer()), broken))
    [entry] = [client.xadd(STREAM, make_fields())]

    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert broken.calls == 1
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.COMPLETED
    assert pending(client) == [] and not client.exists(consumer.attempts_key(entry))


def test_failing_usage_write_does_not_change_retry_counting_for_invalid_output(client, repo):
    broken = BrokenRecorder()
    consumer = consumer_for(client, repo, deepseek(FakeGateway(answer("not json")), broken),
                            max_delivery_attempts=2)
    [entry] = [client.xadd(STREAM, make_fields())]

    assert consumer.poll_once() == [Outcome.FAILED]
    assert attempts(consumer, client, entry) == 1  # exactly one attempt, as without usage recording
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]
    assert client.xlen(DEAD_LETTER) == 1


def test_failing_usage_write_does_not_change_deferral_on_gateway_errors(client, repo):
    broken = BrokenRecorder()
    consumer = consumer_for(client, repo, deepseek(FakeGateway(error(503)), broken))
    [entry] = [client.xadd(STREAM, make_fields())]

    for _ in range(4):
        assert consumer.poll_once() == [Outcome.DEFERRED]
    assert attempts(consumer, client, entry) == 0 and pending(client) == [entry]
    assert client.xlen(DEAD_LETTER) == 0 and broken.calls == 4


def test_usage_write_failures_are_logged_rate_limited_without_secrets(caplog):
    broken = BrokenRecorder(RuntimeError('relation "ai_usage" does not exist\nDETAIL: row (secret)'))
    now = [0.0]
    recorder = BestEffortUsageRecorder(broken, warn_interval_s=300, now=lambda: now[0])
    row = AiUsageRecord.of(event_id=UUID(int=1), incident_id=UUID(int=2), provider="deepseek", model=MODEL,
                           outcome=UsageOutcome.SUCCESS, http_status=200, usage=NO_USAGE, latency_s=0.1,
                           pricing=Pricing())
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            recorder.record(row)   # never raises
        now[0] = 301
        recorder.record(row)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2 and recorder.dropped == 6
    assert 'relation "ai_usage" does not exist' in caplog.text
    assert "DETAIL" not in caplog.text and "(secret)" not in caplog.text  # first line only


def test_logs_contain_no_key_prompt_answer_or_payload(client, repo, caplog):
    broken = BrokenRecorder()
    consumer = consumer_for(client, repo, deepseek(FakeGateway(answer()), broken))
    client.xadd(STREAM, make_fields(new_incident_envelope(title="password=hunter2-usage in logs")))
    with caplog.at_level(logging.DEBUG):
        assert consumer.poll_once() == [Outcome.PROCESSED]
    for forbidden in (MASTER_KEY, "hunter2-usage", SYSTEM_PROMPT.splitlines()[0], VALID_ANSWER["summary"],
                      VALID_ANSWER["rootCause"]):
        assert forbidden not in caplog.text


def test_record_holds_no_prompt_answer_or_payload():
    recorder = ListRecorder()
    event = incident_event(make_envelope())
    deepseek(FakeGateway(answer()), recorder).process(event)
    stored = " ".join(str(v) for v in vars(recorder.rows[0]).values())
    for forbidden in (MASTER_KEY, VALID_ANSWER["summary"], event.payload.title, "HighErrorRate"):
        assert forbidden not in stored


def test_env_example_lists_valid_peak_prices():
    """Prices are not secrets: .env.example ships the deepseek-flash peak prices (an upper bound). They must
    parse as valid prices; the code itself has no price defaults."""
    import re
    from pathlib import Path

    example = (Path(__file__).resolve().parents[3] / "infra" / ".env.example").read_text(encoding="utf-8")
    values = {}
    for name in ("AI_PRICE_INPUT_PER_MTOK_USD", "AI_PRICE_CACHED_INPUT_PER_MTOK_USD", "AI_PRICE_OUTPUT_PER_MTOK_USD"):
        match = re.search(rf"^{name}=(.*)$", example, re.MULTILINE)
        assert match, f"{name} must be listed"
        values[name] = match.group(1).strip()
    assert Settings.from_env(values).pricing == Pricing(Decimal("0.3"), Decimal("0.006"), Decimal("1.2"))
    assert "PEAK" in example and "0.15 / 0.003 / 0.6" in example and "pricing page" in example
    assert Settings.from_env({}).pricing == Pricing()  # no price is hard-coded
