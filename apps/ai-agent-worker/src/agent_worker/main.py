"""Entry point: `python -m agent_worker.main` (or the `agent-worker` script)."""

from __future__ import annotations

import logging
import signal
import sys
import threading
from collections.abc import Callable
from types import FrameType

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from agent_worker.ai_usage import BestEffortUsageRecorder, PostgresUsageRepository, UsageRecorder
from agent_worker.config import Settings
from agent_worker.persistence import PostgresInvestigationRepository, build_pool
from agent_worker.processor import InvestigationProcessor, PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import DependencyUnavailableError, StreamConsumer

log = logging.getLogger("agent_worker")


def install_signal_handlers(stop: threading.Event) -> Callable[[int, FrameType | None], None]:
    """SIGINT/SIGTERM request a graceful stop: the entry in progress finishes, then the loop exits."""

    def handle(signum: int, _frame: FrameType | None) -> None:
        if not stop.is_set():
            log.info("received %s, finishing current work and shutting down", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGINT, handle)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle)
    return handle


def build_client(settings: Settings) -> redis.Redis:
    return redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=settings.socket_timeout_s,
        health_check_interval=30,
        # redis-py retries connection errors silently by default (10 attempts in redis-py 8). Turn that
        # off so StreamConsumer.run owns reconnects: bounded, exponential backoff, one log line per attempt.
        retry=Retry(NoBackoff(), 0),
    )


def build_processor(settings: Settings, redis_client: redis.Redis | None = None,
                    usage_recorder: UsageRecorder | None = None,
                    ) -> tuple[InvestigationProcessor, Callable[[], None]]:
    """The processor selected by PROCESSOR_MODE, plus a function that releases its resources.

    ai mode (or legacy "gemini"): FallbackProcessor (if AI_FALLBACK=placeholder) -> CooldownGate (if a Redis
    client is given; always in the worker) -> the AI_PROVIDER's processor (Gemini or DeepSeek through
    LiteLLM). The gate sits inside the fallback, so during a cooldown the fallback answers at once without a
    request to LiteLLM. `usage_recorder` receives one ai_usage row per request actually sent (none during a
    cooldown, none for the placeholder); the worker passes a best-effort PostgreSQL recorder."""
    if settings.processor_mode == "placeholder":
        return PlaceholderInvestigationProcessor(), lambda: None

    from agent_worker.ai_cooldown import AiCooldown, BackoffPolicy, CooldownGate
    from agent_worker.ai_processor import PROVIDER_PROCESSORS, FallbackProcessor, LiteLlmClient

    client = LiteLlmClient(settings.litellm_base_url, settings.litellm_master_key, settings.ai_request_timeout_s)
    processor: InvestigationProcessor = PROVIDER_PROCESSORS[settings.ai_provider](
        client, settings.ai_model_id, usage_recorder=usage_recorder, pricing=settings.pricing)
    if redis_client is not None:
        policy = BackoffPolicy(settings.ai_retry_base_delay_s, settings.ai_retry_max_delay_s,
                               settings.ai_retry_jitter_s)
        processor = CooldownGate(processor, AiCooldown(redis_client, settings.key_prefix, policy))
    if settings.ai_fallback == "placeholder":
        processor = FallbackProcessor(processor, PlaceholderInvestigationProcessor())
    return processor, client.close


def log_startup(settings: Settings, processor: InvestigationProcessor) -> None:
    """One line naming the processor, the (normalized) mode and the provider; no keys."""
    log.info("processor=%s mode=%s provider=%s ai_fallback=%s", processor.name, settings.processor_mode,
             settings.ai_provider if settings.ai_enabled else "n/a",
             settings.ai_fallback if settings.ai_enabled else "n/a")
    if settings.legacy_processor_mode:
        log.info("PROCESSOR_MODE=gemini is a legacy alias of 'ai' (provider from AI_PROVIDER); "
                 "set PROCESSOR_MODE=ai")
    if settings.ai_enabled:
        pricing = settings.pricing
        log.info("ai usage: recorded in ai_usage; cost estimate %s", "on" if (
            pricing.input_per_mtok is not None and pricing.output_per_mtok is not None) else
            "off (AI_PRICE_INPUT_PER_MTOK_USD / AI_PRICE_OUTPUT_PER_MTOK_USD not set)")
        log.info("ai retry: base=%gs max=%gs jitter=%gs", settings.ai_retry_base_delay_s,
                 settings.ai_retry_max_delay_s, settings.ai_retry_jitter_s)
        log.info("remediation proposals: stored for human approval (never executed), expire after %dh",
                 settings.remediation_proposal_ttl_hours)


def main() -> int:
    settings = Settings.from_env()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("psycopg.pool").setLevel(logging.WARNING)
    stop = threading.Event()
    install_signal_handlers(stop)

    client = build_client(settings)
    pool = build_pool(settings)
    usage = BestEffortUsageRecorder(PostgresUsageRepository(pool))
    processor, close_processor = build_processor(settings, client, usage)
    log_startup(settings, processor)
    repository = PostgresInvestigationRepository(pool, settings.remediation_proposal_ttl_hours)
    consumer = StreamConsumer(client, settings, processor, repository)
    try:
        consumer.run(stop)
        return 0
    except DependencyUnavailableError:
        return 1
    finally:
        pool.close()
        client.close()
        close_processor()


if __name__ == "__main__":
    sys.exit(main())
