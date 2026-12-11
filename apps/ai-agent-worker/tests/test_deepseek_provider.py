"""DeepSeek as the active provider (AI_PROVIDER=deepseek) through LiteLLM, next to Gemini.

LiteLLM is mocked with httpx.MockTransport (conftest also blocks every real HTTP call): no DeepSeek or
Gemini request is ever made, and no real key is used. The fake provider key below is built at runtime.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import fakeredis
import httpx
import pytest
from conftest import FakeInvestigationRepository, make_fields, new_incident_envelope
from test_ai_cooldown import Clock, cooldown_for
from test_ai_processor import (
    DEAD_LETTER,
    MASTER_KEY,
    STREAM,
    SYSTEM_PROMPT,
    VALID_ANSWER,
    FakeGateway,
    attempts,
    consumer_for,
    error,
    incident_event,
    ok,
    pending,
)

from agent_worker.ai_cooldown import CooldownGate
from agent_worker.ai_processor import (
    DeepSeekInvestigationProcessor,
    FallbackProcessor,
    GeminiInvestigationProcessor,
    LiteLlmClient,
    LiteLlmInvestigationProcessor,
)
from agent_worker.config import Settings
from agent_worker.main import build_processor, log_startup
from agent_worker.persistence import InvestigationStatus
from agent_worker.processor import PROCESSOR_NAME, PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import Outcome

DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_VERSION = "litellm:deepseek/deepseek-flash"
FAKE_DEEPSEEK_KEY = "sk-" + "deepseekFAKE" + "0123456789abcdef"  # never a real key; built at runtime
DEEPSEEK_ENV = {"PROCESSOR_MODE": "ai", "AI_PROVIDER": "deepseek", "DEEPSEEK_MODEL": DEEPSEEK_MODEL,
                "LITELLM_MASTER_KEY": MASTER_KEY, "LITELLM_BASE_URL": "http://litellm:4000"}
INFRA = Path(__file__).resolve().parents[3] / "infra"


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def deepseek(gateway: FakeGateway) -> DeepSeekInvestigationProcessor:
    client = LiteLlmClient("http://litellm:4000/", MASTER_KEY, 5, transport=httpx.MockTransport(gateway))
    return DeepSeekInvestigationProcessor(client, DEEPSEEK_MODEL)


# ---- settings ------------------------------------------------------------------------------------------

def test_deepseek_settings_select_the_litellm_model():
    settings = Settings.from_env(DEEPSEEK_ENV)
    assert settings.ai_enabled and settings.ai_provider == "deepseek"
    assert settings.ai_model_id == DEEPSEEK_MODEL
    assert settings.litellm_model == "deepseek/deepseek-flash"


def test_provider_prefix_is_accepted_and_not_doubled():
    settings = Settings.from_env({**DEEPSEEK_ENV, "DEEPSEEK_MODEL": "deepseek/deepseek-flash"})
    assert settings.litellm_model == "deepseek/deepseek-flash"


def test_legacy_processor_mode_gemini_also_runs_the_configured_provider():
    settings = Settings.from_env({**DEEPSEEK_ENV, "PROCESSOR_MODE": "gemini"})
    assert settings.ai_enabled and settings.litellm_model == "deepseek/deepseek-flash"
    assert settings.processor_mode == "ai" and settings.legacy_processor_mode  # normalized once


def test_documented_mode_ai_is_not_flagged_as_legacy():
    settings = Settings.from_env(DEEPSEEK_ENV)
    assert settings.processor_mode == "ai" and not settings.legacy_processor_mode
    assert Settings.from_env({}).processor_mode == "placeholder"


@pytest.mark.parametrize(("mode", "legacy_hint"), [("ai", False), ("gemini", True)])
def test_startup_log_names_mode_ai_and_the_real_provider(client, caplog, mode, legacy_hint):
    settings = Settings.from_env({**DEEPSEEK_ENV, "PROCESSOR_MODE": mode})
    processor, close = build_processor(settings, client)
    with caplog.at_level(logging.INFO, logger="agent_worker"):
        log_startup(settings, processor)
    close()

    assert f"processor={DEEPSEEK_VERSION} mode=ai provider=deepseek ai_fallback=none" in caplog.text
    assert "mode=gemini" not in caplog.text  # the confusing "mode=gemini provider=deepseek" is gone
    assert ("legacy alias" in caplog.text) is legacy_hint
    assert MASTER_KEY not in caplog.text


def test_gemini_stays_the_default_provider():
    settings = Settings.from_env({"PROCESSOR_MODE": "ai", "GEMINI_MODEL": "gemma-4-31b-it",
                                  "LITELLM_MASTER_KEY": MASTER_KEY})
    assert settings.ai_provider == "gemini" and settings.litellm_model == "gemini/gemma-4-31b-it"


@pytest.mark.parametrize(("env", "message"), [
    ({**DEEPSEEK_ENV, "DEEPSEEK_MODEL": ""}, "DEEPSEEK_MODEL"),
    ({**DEEPSEEK_ENV, "DEEPSEEK_MODEL": "bad model!"}, "DEEPSEEK_MODEL"),
    ({**DEEPSEEK_ENV, "LITELLM_MASTER_KEY": ""}, "LITELLM_MASTER_KEY"),
    ({**DEEPSEEK_ENV, "AI_PROVIDER": "openai"}, "ai_provider"),
])
def test_invalid_deepseek_settings_are_rejected(env, message):
    with pytest.raises(ValueError, match=message):
        Settings.from_env(env)


def test_only_the_active_providers_model_is_required():
    # DeepSeek active: GEMINI_MODEL may be empty (and vice versa).
    assert Settings.from_env({**DEEPSEEK_ENV, "GEMINI_MODEL": ""}).litellm_model == "deepseek/deepseek-flash"


def test_worker_settings_never_hold_a_provider_key():
    settings = Settings.from_env({**DEEPSEEK_ENV, "DEEPSEEK_API_KEY": FAKE_DEEPSEEK_KEY,
                                  "GEMINI_API_KEY": "AIza" + "FAKE" * 9})
    values = [str(getattr(settings, f)) for f in settings.__dataclass_fields__]
    assert not any(FAKE_DEEPSEEK_KEY in v or "AIzaFAKE" in v for v in values)
    assert FAKE_DEEPSEEK_KEY not in repr(settings) and MASTER_KEY not in repr(settings)


# ---- wiring --------------------------------------------------------------------------------------------

def test_worker_builds_the_deepseek_processor_behind_the_cooldown_gate(client):
    processor, close = build_processor(Settings.from_env(DEEPSEEK_ENV), client)
    assert isinstance(processor, CooldownGate) and processor.name == DEEPSEEK_VERSION
    assert isinstance(processor._primary, DeepSeekInvestigationProcessor)
    close()

    processor, close = build_processor(Settings.from_env({**DEEPSEEK_ENV, "AI_FALLBACK": "placeholder"}), client)
    assert isinstance(processor, FallbackProcessor) and processor.name == DEEPSEEK_VERSION
    assert isinstance(processor._primary._primary, DeepSeekInvestigationProcessor)
    close()


def test_gemini_provider_is_still_supported(client):
    env = {"PROCESSOR_MODE": "ai", "AI_PROVIDER": "gemini", "GEMINI_MODEL": "gemma-4-31b-it",
           "LITELLM_MASTER_KEY": MASTER_KEY}
    processor, close = build_processor(Settings.from_env(env), client)
    assert isinstance(processor._primary, GeminiInvestigationProcessor)
    assert processor.name == "litellm:gemini/gemma-4-31b-it"
    close()


# ---- request: same sanitizer, prompt and format as Gemini ----------------------------------------------

def test_request_uses_deepseek_model_master_key_and_sanitized_context():
    gateway = FakeGateway(ok())
    secret_log = f"connect failed api_key={FAKE_DEEPSEEK_KEY} user alice@example.com from 10.1.2.3"
    deepseek(gateway).process(incident_event(new_incident_envelope(
        rawPayload={"alertname": "HighErrorRate", "log": secret_log})))

    [request] = gateway.requests
    assert str(request.url) == "http://litellm:4000/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {MASTER_KEY}"  # the gateway key, never a provider key
    body = json.loads(request.content)
    assert body["model"] == "deepseek/deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}
    assert body["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    sent = request.content.decode()
    for leaked in (FAKE_DEEPSEEK_KEY, "alice@example.com", "10.1.2.3"):
        assert leaked not in sent
    assert "[REDACTED]" in sent and "[EMAIL]" in sent and "[IP]" in sent


def test_deepseek_and_gemini_requests_differ_only_in_the_model():
    event = incident_event()
    client = LiteLlmClient("http://litellm:4000", MASTER_KEY, 5, transport=httpx.MockTransport(FakeGateway(ok())))
    deepseek_body = DeepSeekInvestigationProcessor(client, DEEPSEEK_MODEL).request_body(event)
    gemini_body = GeminiInvestigationProcessor(client, "gemma-4-31b-it").request_body(event)
    assert deepseek_body.pop("model") == "deepseek/deepseek-flash"
    assert gemini_body.pop("model") == "gemini/gemma-4-31b-it"
    assert deepseek_body == gemini_body


def test_generic_processor_names_the_provider():
    client = LiteLlmClient("http://litellm:4000", MASTER_KEY, 5, transport=httpx.MockTransport(FakeGateway(ok())))
    processor = LiteLlmInvestigationProcessor(client, "deepseek", DEEPSEEK_MODEL)
    assert processor.provider == "deepseek" and processor.name == DEEPSEEK_VERSION


# ---- consumer: validation, retry limit, dead-letter, cooldown, fallback ----------------------------------

def test_valid_deepseek_answer_is_stored_with_its_processor_version(client, repo):
    consumer = consumer_for(client, repo, deepseek(FakeGateway(ok())))
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.COMPLETED
    assert record.processor_version == DEEPSEEK_VERSION
    assert record.summary == VALID_ANSWER["summary"] and record.category == "dependency"
    assert pending(client) == []


@pytest.mark.parametrize("answer", [
    "not json",
    json.dumps({**VALID_ANSWER, "priority": "P0"}),
    json.dumps({**VALID_ANSWER, "confidence": 1.5}),
    json.dumps({**VALID_ANSWER, "extra": "field"}),
])
def test_invalid_deepseek_output_hits_the_retry_limit_and_is_dead_lettered(client, repo, answer):
    gateway = FakeGateway(ok(answer))
    consumer = consumer_for(client, repo, deepseek(gateway), max_delivery_attempts=3)
    [entry] = [client.xadd(STREAM, make_fields())]

    assert consumer.poll_once() == [Outcome.FAILED]
    assert attempts(consumer, client, entry) == 1
    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]
    [record] = repo.rows.values()
    assert record.status is InvestigationStatus.FAILED and record.processor_version == DEEPSEEK_VERSION
    [(_, dead_letter)] = client.xrange(DEAD_LETTER)
    assert dead_letter["failureType"] == "max-attempts-exceeded"
    assert len(gateway.requests) == 3


def test_deepseek_rate_limit_starts_the_cooldown_and_keeps_events_pending(client, repo):
    clock = Clock()
    gateway = FakeGateway(error(429, "DeepseekException - Rate limit reached"), ok())
    gateway.responses[0].headers["Retry-After"] = "90"
    cooldown = cooldown_for(client, clock)
    consumer = consumer_for(client, repo, CooldownGate(deepseek(gateway), cooldown))
    entries = [client.xadd(STREAM, make_fields(new_incident_envelope())) for _ in range(2)]

    assert consumer.poll_once() == [Outcome.DEFERRED] * 2
    assert len(gateway.requests) == 1 and cooldown.remaining() == 90
    assert pending(client) == entries and all(attempts(consumer, client, e) == 0 for e in entries)

    clock.advance(90)
    assert consumer.poll_once() == [Outcome.PROCESSED] * 2
    assert {r.processor_version for r in repo.rows.values()} == {DEEPSEEK_VERSION}
    assert not client.exists(cooldown.key) and client.xlen(DEAD_LETTER) == 0


def test_deepseek_outage_falls_back_to_the_placeholder_when_configured(client, repo):
    gateway = FakeGateway(httpx.ConnectError("connection refused"))
    processor = FallbackProcessor(CooldownGate(deepseek(gateway), cooldown_for(client, Clock())),
                                  PlaceholderInvestigationProcessor())
    consumer = consumer_for(client, repo, processor)
    client.xadd(STREAM, make_fields())

    assert consumer.poll_once() == [Outcome.PROCESSED]
    [record] = repo.rows.values()
    assert record.processor_version == PROCESSOR_NAME


def test_no_key_prompt_or_answer_in_the_logs(client, repo, caplog, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", FAKE_DEEPSEEK_KEY)  # even when present in the environment
    gateway = FakeGateway(error(503, f"upstream rejected key {FAKE_DEEPSEEK_KEY}"), ok())
    clock = Clock()
    consumer = consumer_for(client, repo, CooldownGate(deepseek(gateway), cooldown_for(client, clock)))
    client.xadd(STREAM, make_fields(new_incident_envelope(title="token=hunter2-deepseek leaked")))

    with caplog.at_level(logging.DEBUG):
        consumer.poll_once()
        clock.advance(30)
        assert consumer.poll_once() == [Outcome.PROCESSED]

    for forbidden in (FAKE_DEEPSEEK_KEY, MASTER_KEY, "hunter2-deepseek", SYSTEM_PROMPT.splitlines()[0],
                      VALID_ANSWER["summary"], VALID_ANSWER["rootCause"]):
        assert forbidden not in caplog.text


# ---- infrastructure: the provider key reaches only the gateway -------------------------------------------

def compose_service(name: str) -> str:
    """The text block of one service in infra/docker-compose.yml (2-space indented service keys)."""
    text = (INFRA / "docker-compose.yml").read_text(encoding="utf-8")
    match = re.search(rf"^  {re.escape(name)}:\n(?P<body>(?:^(?:    .*|\s*)\n)+)", text, re.MULTILINE)
    assert match, f"service {name} not found"
    return match.group("body")


def test_deepseek_key_is_passed_only_to_the_litellm_service():
    worker, litellm = compose_service("ai-agent-worker"), compose_service("litellm")
    assert "DEEPSEEK_API_KEY: ${DEEPSEEK_API_KEY:-}" in litellm
    assert "DEEPSEEK_API_KEY" not in worker and "GEMINI_API_KEY" not in worker
    assert "LITELLM_MASTER_KEY: ${LITELLM_MASTER_KEY:-}" in worker
    assert "AI_PROVIDER: ${AI_PROVIDER:-gemini}" in worker and "DEEPSEEK_MODEL: ${DEEPSEEK_MODEL:-}" in worker


def test_litellm_routes_deepseek_with_the_key_from_its_environment():
    config = (INFRA / "litellm" / "config.yaml").read_text(encoding="utf-8")
    assert 'model_name: "deepseek/*"' in config and "api_key: os.environ/DEEPSEEK_API_KEY" in config
    assert 'model_name: "gemini/*"' in config and "api_key: os.environ/GEMINI_API_KEY" in config


def test_env_example_holds_no_provider_key():
    example = (INFRA / ".env.example").read_text(encoding="utf-8")
    for name in ("DEEPSEEK_API_KEY", "GEMINI_API_KEY", "LITELLM_MASTER_KEY"):
        assert re.search(rf"^{name}=$", example, re.MULTILINE), f"{name} must be empty in .env.example"
    assert re.search(r"^AI_PROVIDER=deepseek$", example, re.MULTILINE)
    assert re.search(r"^DEEPSEEK_MODEL=deepseek-flash$", example, re.MULTILINE)
