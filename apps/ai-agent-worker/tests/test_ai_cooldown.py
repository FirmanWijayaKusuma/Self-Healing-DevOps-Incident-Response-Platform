"""AI cooldown: exponential backoff with jitter for transient LiteLLM/Gemini failures.

LiteLLM is mocked with httpx.MockTransport (conftest also blocks every real HTTP call); time is a fake
clock, jitter a fixed or seeded random source. No test waits in real time.
"""

from __future__ import annotations

import logging
import random
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import fakeredis
import httpx
import pytest
import redis
from conftest import FakeInvestigationRepository, make_fields, new_incident_envelope
from test_ai_processor import (
    DEAD_LETTER,
    MASTER_KEY,
    MODEL_ID,
    STREAM,
    SYSTEM_PROMPT,
    VALID_ANSWER,
    FakeGateway,
    attempts,
    consumer_for,
    error,
    gemini,
    incident_event,
    ok,
    pending,
)

from agent_worker.ai_cooldown import AiCooldown, BackoffPolicy, CooldownGate, usable_hint
from agent_worker.ai_processor import FallbackProcessor, GeminiInvestigationProcessor, retry_hint
from agent_worker.config import Settings
from agent_worker.main import build_processor
from agent_worker.persistence import InvestigationStatus
from agent_worker.processor import (
    PROCESSOR_NAME,
    AiCooldownActiveError,
    PlaceholderInvestigationProcessor,
    ProcessorUnavailableError,
)
from agent_worker.redis_consumer import Outcome

BASE, MAX, JITTER = 30.0, 1800.0, 5.0
# Built at runtime so no key-shaped literal sits in the repository.
FAKE_GOOGLE_KEY = "AIza" + "Sy" + "FAKE0000000000000000000000000000000"


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FixedJitter(random.Random):
    """uniform(a, b) always returns the same fraction of the range (0 = no jitter, 1 = full jitter)."""

    def __init__(self, fraction: float) -> None:
        super().__init__(0)
        self.fraction = fraction

    def uniform(self, a: float, b: float) -> float:
        return a + self.fraction * (b - a)


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


@pytest.fixture
def clock():
    return Clock()


def cooldown_for(client, clock, jitter: float = 0.0) -> AiCooldown:
    return AiCooldown(client, "agent-worker", BackoffPolicy(BASE, MAX, JITTER), now=clock, rng=FixedJitter(jitter))


def gated(gateway, cooldown) -> CooldownGate:
    return CooldownGate(gemini(gateway), cooldown)


def add_events(client, n: int) -> list[str]:
    return [client.xadd(STREAM, make_fields(new_incident_envelope(title=f"5xx spike {i}"))) for i in range(n)]


def busy(retry_after: str | None = None, status: int = 429, message: str = "quota exceeded") -> httpx.Response:
    response = error(status, message)
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


# ---- backoff policy ------------------------------------------------------------------------------------

def test_backoff_doubles_per_failure_and_is_capped():
    policy = BackoffPolicy(BASE, MAX, JITTER)
    assert [policy.backoff(n) for n in range(1, 9)] == [30, 60, 120, 240, 480, 960, 1800, 1800]
    assert policy.backoff(10_000) == MAX  # no overflow for absurd failure counts


@pytest.mark.parametrize("seed", range(20))
def test_jitter_stays_within_bounds(seed):
    policy = BackoffPolicy(BASE, MAX, JITTER)
    rng = random.Random(seed)
    for failures in range(1, 15):
        backoff = policy.backoff(failures)
        delay = policy.delay(failures, None, rng.uniform(0, JITTER))
        assert backoff - JITTER <= delay <= backoff <= MAX
        hint = rng.uniform(1, 4000)
        delay = policy.delay(failures, hint, rng.uniform(0, JITTER))
        assert delay <= MAX                                   # never above the safe maximum
        assert delay >= min(hint, MAX)                        # never before the gateway allows it
        assert delay >= min(backoff - JITTER, MAX)            # a short hint does not undercut the backoff
    # Out-of-range jitter values are clamped.
    assert policy.delay(1, None, 999) == BASE - JITTER and policy.delay(1, None, -5) == BASE


def test_jitter_spreads_the_retries_of_several_workers():
    delays = {BackoffPolicy(BASE, MAX, JITTER).delay(1, None, random.Random(s).uniform(0, JITTER))
              for s in range(10)}
    assert len(delays) == 10 and all(BASE - JITTER <= d <= BASE for d in delays)


@pytest.mark.parametrize("hint", [None, 0.0, -3.0, float("nan")])
def test_implausible_hints_are_ignored(hint):
    assert usable_hint(hint) is None


def test_huge_hints_are_capped_before_use():
    assert usable_hint(1e12) == 24 * 3600


# ---- retry hints from the gateway ----------------------------------------------------------------------

def test_retry_after_header_in_seconds():
    assert retry_hint(busy(retry_after="120")) == 120.0


def test_retry_after_header_as_http_date():
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    response = busy(retry_after=format_datetime(now + timedelta(seconds=90), usegmt=True))
    assert retry_hint(response, now=now) == 90.0


def test_gemini_retry_delay_passed_on_by_litellm_is_found():
    # LiteLLM wraps Gemini's error JSON as text inside its own message (quotes escaped).
    gemini_error = ('litellm.RateLimitError: VertexAIException - {"error": {"code": 429, "details": '
                    '[{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"}]}}')
    assert retry_hint(error(429, gemini_error)) == 34.0
    escaped = httpx.Response(429, text='{"error": {"message": "{\\"retryDelay\\": \\"41.5s\\"}"}}')
    assert retry_hint(escaped) == 41.5


def test_please_retry_in_message_is_found():
    assert retry_hint(error(429, "You exceeded your current quota. Please retry in 12.5s.")) == 12.5


@pytest.mark.parametrize("response", [
    error(429, "quota exceeded"),
    busy(retry_after="soon"),
    httpx.Response(503, text="<html>Service Unavailable</html>"),
])
def test_no_or_unparsable_hint_is_none(response):
    assert retry_hint(response) is None


# ---- the gate: which failures start a cooldown, and how long ---------------------------------------------

def test_429_uses_retry_after(client, clock):
    cooldown = cooldown_for(client, clock)
    gateway = FakeGateway(busy(retry_after="120"))

    with pytest.raises(ProcessorUnavailableError) as raised:
        gated(gateway, cooldown).process(incident_event())

    assert raised.value.retry_after_s == 120.0
    assert cooldown.remaining() == 120.0  # Retry-After (> the 30 s base) wins
    assert client.hget(cooldown.key, "reason") == "HTTP 429"


def test_retry_after_is_capped_at_the_max_delay(client, clock):
    cooldown = cooldown_for(client, clock)
    with pytest.raises(ProcessorUnavailableError):
        gated(FakeGateway(busy(retry_after="86400")), cooldown).process(incident_event())
    assert cooldown.remaining() == MAX


def test_short_retry_after_does_not_undercut_the_backoff(client, clock):
    cooldown = cooldown_for(client, clock)
    with pytest.raises(ProcessorUnavailableError):
        gated(FakeGateway(busy(retry_after="2")), cooldown).process(incident_event())
    assert cooldown.remaining() == BASE


def test_gemini_retry_delay_is_used(client, clock):
    cooldown = cooldown_for(client, clock, jitter=1.0)
    body = 'Gemini quota exceeded {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "45s"}'
    with pytest.raises(ProcessorUnavailableError):
        gated(FakeGateway(error(429, body)), cooldown).process(incident_event())
    assert cooldown.remaining() == 45 + JITTER  # hint plus jitter: never earlier than asked


def test_503_uses_exponential_backoff(client, clock):
    cooldown = cooldown_for(client, clock)
    gateway = FakeGateway(error(503, "The model is overloaded"))
    processor = gated(gateway, cooldown)
    delays = []
    for _ in range(8):
        with pytest.raises(ProcessorUnavailableError):
            processor.process(incident_event())
        delays.append(cooldown.remaining())
        clock.advance(cooldown.remaining())  # cooldown over: the next call is the probe
    assert delays == [30, 60, 120, 240, 480, 960, 1800, 1800]
    assert len(gateway.requests) == 8
    assert client.hget(cooldown.key, "reason") == "HTTP 503"


def test_first_failure_is_about_the_base_delay_with_jitter(client, clock):
    cooldown = cooldown_for(client, clock, jitter=0.6)
    with pytest.raises(ProcessorUnavailableError):
        gated(FakeGateway(error(503)), cooldown).process(incident_event())
    assert cooldown.remaining() == pytest.approx(BASE - 0.6 * JITTER)


@pytest.mark.parametrize(("failure", "reason"), [
    (httpx.ReadTimeout("read timed out"), "timeout"),
    (httpx.ConnectError("connection refused"), "connection error"),
    (error(502, "bad gateway"), "HTTP 502"),
    (httpx.Response(200, text="not json"), "malformed gateway response"),
])
def test_timeouts_and_gateway_outages_start_a_cooldown(client, clock, failure, reason):
    cooldown = cooldown_for(client, clock)
    with pytest.raises(ProcessorUnavailableError):
        gated(FakeGateway(failure), cooldown).process(incident_event())
    assert cooldown.remaining() == BASE
    assert client.hget(cooldown.key, "reason") == reason


def test_cooldown_sends_no_request_until_it_ends(client, clock):
    cooldown = cooldown_for(client, clock)
    gateway = FakeGateway(httpx.ReadTimeout("read timed out"), ok())
    processor = gated(gateway, cooldown)
    with pytest.raises(ProcessorUnavailableError):
        processor.process(incident_event())

    for _ in range(5):
        clock.advance(5)
        with pytest.raises(AiCooldownActiveError) as raised:
            processor.process(incident_event())
        assert raised.value.remaining_s == pytest.approx(cooldown.remaining())
    assert len(gateway.requests) == 1  # only the request that failed

    clock.advance(cooldown.remaining())
    assert processor.process(incident_event()).ai_generated
    assert len(gateway.requests) == 2
    assert not client.exists(cooldown.key)  # recovered: reset


def test_cooldown_is_shared_by_all_workers_using_the_same_redis(client, clock):
    first, second = FakeGateway(error(503)), FakeGateway(ok())
    with pytest.raises(ProcessorUnavailableError):
        gated(first, cooldown_for(client, clock)).process(incident_event())
    with pytest.raises(AiCooldownActiveError):
        gated(second, cooldown_for(client, clock)).process(incident_event())
    assert second.requests == []


# ---- consumer: entries stay pending, attempts are not used up --------------------------------------------

def test_cooldown_prevents_requests_for_other_events_and_keeps_them_pending(client, repo, clock):
    gateway = FakeGateway(error(503, "The model is overloaded"))
    consumer = consumer_for(client, repo, gated(gateway, cooldown_for(client, clock)))
    entries = add_events(client, 3)

    # First poll: one request fails; the other two events see the cooldown and send nothing.
    assert consumer.poll_once() == [Outcome.DEFERRED] * 3
    assert len(gateway.requests) == 1

    # Many more polls during the cooldown (claim_min_idle_ms=0: every entry is reclaimed each time),
    # far more than max_delivery_attempts=3: still no request, nothing counted, failed or dead-lettered.
    for _ in range(10):
        clock.advance(2)
        assert consumer.poll_once() == [Outcome.DEFERRED] * 3
    assert len(gateway.requests) == 1
    assert pending(client) == entries
    assert all(attempts(consumer, client, e) == 0 for e in entries)
    assert client.xlen(DEAD_LETTER) == 0
    assert repo.rows == {}


def test_recovery_after_the_cooldown_stores_investigations_and_acks(client, repo, clock):
    gateway = FakeGateway(busy(retry_after="60"), ok())
    cooldown = cooldown_for(client, clock)
    consumer = consumer_for(client, repo, gated(gateway, cooldown))
    entries = add_events(client, 3)
    assert consumer.poll_once() == [Outcome.DEFERRED] * 3

    clock.advance(59)
    assert consumer.poll_once() == [Outcome.DEFERRED] * 3  # Retry-After not over yet
    assert len(gateway.requests) == 1

    clock.advance(1)
    assert consumer.poll_once() == [Outcome.PROCESSED] * 3
    assert len(gateway.requests) == 4
    assert pending(client) == []
    assert {r.status for r in repo.rows.values()} == {InvestigationStatus.COMPLETED}
    assert {r.processor_version for r in repo.rows.values()} == {f"litellm:gemini/{MODEL_ID}"}
    assert not client.exists(cooldown.key)
    assert all(not client.exists(consumer.attempts_key(e)) for e in entries)


def test_failed_probe_starts_a_longer_cooldown(client, repo, clock):
    gateway = FakeGateway(error(503), error(503), ok())
    cooldown = cooldown_for(client, clock)
    consumer = consumer_for(client, repo, gated(gateway, cooldown))
    add_events(client, 2)

    consumer.poll_once()
    clock.advance(BASE)
    assert consumer.poll_once() == [Outcome.DEFERRED] * 2  # probe fails, second event waits
    assert cooldown.remaining() == 2 * BASE and cooldown.failures() == 2
    assert len(gateway.requests) == 2

    clock.advance(2 * BASE)
    assert consumer.poll_once() == [Outcome.PROCESSED] * 2
    assert cooldown.failures() == 0


def test_invalid_ai_output_keeps_the_normal_retry_limit(client, repo, clock):
    gateway = FakeGateway(ok("this is not json"))
    cooldown = cooldown_for(client, clock)
    consumer = consumer_for(client, repo, gated(gateway, cooldown), max_delivery_attempts=3)
    [entry] = add_events(client, 1)

    assert consumer.poll_once() == [Outcome.FAILED]
    assert attempts(consumer, client, entry) == 1
    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]

    assert len(gateway.requests) == 3       # no cooldown: the model did answer
    assert not client.exists(cooldown.key)
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.FAILED
    assert pending(client) == []
    [(_, dead_letter)] = client.xrange(DEAD_LETTER)
    assert dead_letter["failureType"] == "max-attempts-exceeded"


def test_invalid_output_after_an_outage_resets_the_cooldown(client, repo, clock):
    gateway = FakeGateway(error(503), ok("not json"))
    cooldown = cooldown_for(client, clock)
    consumer = consumer_for(client, repo, gated(gateway, cooldown))
    [entry] = add_events(client, 1)

    assert consumer.poll_once() == [Outcome.DEFERRED]
    clock.advance(BASE)
    assert consumer.poll_once() == [Outcome.FAILED]  # counted: the gateway is back, the answer is bad
    assert attempts(consumer, client, entry) == 1
    assert not client.exists(cooldown.key)


def test_fallback_answers_at_once_and_sends_no_request_during_the_cooldown(client, repo, clock):
    gateway = FakeGateway(error(429, "quota exceeded"))
    processor = FallbackProcessor(gated(gateway, cooldown_for(client, clock)), PlaceholderInvestigationProcessor())
    consumer = consumer_for(client, repo, processor)
    add_events(client, 3)

    assert consumer.poll_once() == [Outcome.PROCESSED] * 3
    assert len(gateway.requests) == 1  # the 2nd and 3rd event went straight to the placeholder
    assert {r.processor_version for r in repo.rows.values()} == {PROCESSOR_NAME}
    assert {r.status for r in repo.rows.values()} == {InvestigationStatus.COMPLETED}
    assert pending(client) == []


def test_redis_failure_in_the_gate_is_an_outage_not_a_processing_failure(client, repo, clock):
    down = fakeredis.FakeServer()
    down.connected = False
    gateway = FakeGateway(ok())
    gate_client = fakeredis.FakeRedis(server=down, decode_responses=True)
    consumer = consumer_for(client, repo, gated(gateway, cooldown_for(gate_client, clock)))
    [entry] = add_events(client, 1)

    with pytest.raises(redis.ConnectionError):
        consumer.poll_once()
    assert attempts(consumer, client, entry) == 0  # refunded: handled by the run loop's reconnect backoff
    assert pending(client) == [entry]
    assert gateway.requests == []
    assert client.xlen(DEAD_LETTER) == 0


# ---- logging -------------------------------------------------------------------------------------------

def test_no_secret_prompt_answer_or_payload_in_the_logs(client, repo, clock, caplog):
    leaky_error = f"quota exceeded for key {FAKE_GOOGLE_KEY}; retry in 20s"
    gateway = FakeGateway(error(429, leaky_error), httpx.ReadTimeout("timed out"), ok())
    consumer = consumer_for(client, repo, gated(gateway, cooldown_for(client, clock)))
    secret_title = "db password=hunter2-cooldown in checkout logs"
    client.xadd(STREAM, make_fields(new_incident_envelope(
        title=secret_title, rawPayload={"alertname": "HighErrorRate", "log": "user alice@example.com"})))

    with caplog.at_level(logging.DEBUG):
        consumer.poll_once()
        clock.advance(BASE)
        consumer.poll_once()
        clock.advance(10)
        consumer.poll_once()  # cooldown: debug line only
        clock.advance(2 * BASE)
        assert consumer.poll_once() == [Outcome.PROCESSED]

    logs = caplog.text
    assert "cooldown reset" in logs and "no AI request for" in logs  # the events are logged...
    for forbidden in (MASTER_KEY, FAKE_GOOGLE_KEY, "hunter2-cooldown", secret_title, "alice@example.com",
                      SYSTEM_PROMPT.splitlines()[0], VALID_ANSWER["summary"], VALID_ANSWER["rootCause"],
                      "incident_data"):
        assert forbidden not in logs  # ...but no key, payload, prompt or answer
    stored = " ".join(client.hgetall("agent-worker:ai-cooldown").values())
    assert FAKE_GOOGLE_KEY not in stored


# ---- configuration and wiring ----------------------------------------------------------------------------

GEMINI_ENV = {"PROCESSOR_MODE": "gemini", "GEMINI_MODEL": MODEL_ID, "LITELLM_MASTER_KEY": MASTER_KEY}


def test_retry_settings_have_documented_defaults_and_are_read_from_the_environment():
    defaults = Settings.from_env({})
    assert (defaults.ai_retry_base_delay_s, defaults.ai_retry_max_delay_s, defaults.ai_retry_jitter_s) == \
        (30.0, 1800.0, 5.0)
    custom = Settings.from_env({"AI_RETRY_BASE_DELAY_S": "10", "AI_RETRY_MAX_DELAY_S": "600",
                                "AI_RETRY_JITTER_S": "2.5"})
    assert (custom.ai_retry_base_delay_s, custom.ai_retry_max_delay_s, custom.ai_retry_jitter_s) == \
        (10.0, 600.0, 2.5)


@pytest.mark.parametrize("env", [
    {"AI_RETRY_BASE_DELAY_S": "0"},
    {"AI_RETRY_BASE_DELAY_S": "60", "AI_RETRY_MAX_DELAY_S": "30"},
    {"AI_RETRY_JITTER_S": "-1"},
    {"AI_RETRY_JITTER_S": "31"},
    {"AI_RETRY_MAX_DELAY_S": "nan"},
])
def test_invalid_retry_settings_are_rejected(env):
    with pytest.raises(ValueError, match="AI"):
        Settings.from_env(env)


def test_worker_wires_the_gate_inside_the_fallback(client):
    processor, close = build_processor(Settings.from_env(GEMINI_ENV), client)
    assert isinstance(processor, CooldownGate) and processor.name == f"litellm:gemini/{MODEL_ID}"
    close()

    processor, close = build_processor(Settings.from_env({**GEMINI_ENV, "AI_FALLBACK": "placeholder"}), client)
    assert isinstance(processor, FallbackProcessor)
    assert isinstance(processor._primary, CooldownGate)
    assert isinstance(processor._primary._primary, GeminiInvestigationProcessor)
    close()


def test_placeholder_mode_has_no_cooldown(client):
    processor, close = build_processor(Settings.from_env({}), client)
    assert isinstance(processor, PlaceholderInvestigationProcessor)
    assert processor.process(incident_event()).processor == PROCESSOR_NAME
    assert client.keys("*") == []
    close()


def test_a_day_long_outage_costs_only_a_few_dozen_requests(client, clock):
    """A full day of HTTP 503 with the default settings: 5 pending events, each retried every 30 s (the
    claim interval), as the consumer would. Without the cooldown that is 5 * 2880 = 14 400 requests."""
    gateway = FakeGateway(error(503))
    processor = gated(gateway, cooldown_for(client, clock))
    events = [incident_event(new_incident_envelope()) for _ in range(5)]
    for _ in range(24 * 60 * 2):
        for event in events:
            with pytest.raises(ProcessorUnavailableError):
                processor.process(event)
        clock.advance(30)
    # 30+60+…+960 = 1890 s for the first 6 failures, then one request per 1800 s.
    assert len(gateway.requests) <= 6 + (24 * 3600 - 1890) // 1800 + 1
