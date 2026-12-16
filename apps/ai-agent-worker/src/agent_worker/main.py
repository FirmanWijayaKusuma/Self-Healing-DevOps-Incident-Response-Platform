"""Entry point: `python -m agent_worker.main` (or the `agent-worker` script).

Runs three loops in one process, each in its own thread with its own connections:
  * incident.created     -> investigations (+ remediation proposals)  [StreamConsumer]
  * remediation.approved -> execution of APPROVED proposals           [RemediationExecutionConsumer]
  * PostgreSQL, every 15 s -> did the alert resolve after a restart?  [RecoveryVerifier]
When any loop ends (shutdown signal, or a dependency that stayed down), the others are stopped too, so the
container restarts the whole worker.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
from collections.abc import Callable
from types import FrameType
from typing import Protocol

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from agent_worker.ai_usage import BestEffortUsageRecorder, PostgresUsageRepository, UsageRecorder
from agent_worker.config import Settings
from agent_worker.execution_store import PostgresExecutionRepository
from agent_worker.executor import build_executor
from agent_worker.persistence import PostgresInvestigationRepository, build_pool
from agent_worker.processor import InvestigationProcessor, PlaceholderInvestigationProcessor
from agent_worker.recovery_verifier import PostgresVerificationRepository, RecoveryVerifier
from agent_worker.redis_consumer import DependencyUnavailableError, StreamConsumer
from agent_worker.remediation_executor import RemediationExecutionConsumer

log = logging.getLogger("agent_worker")


class Loop(Protocol):
    def run(self, stop: threading.Event) -> None: ...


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
    cooldown, none for the placeholder); the worker passes a best-effort PostgreSQL recorder. The metric snapshot is
    taken inside the AI processor, so neither a cooldown nor the placeholder causes a Prometheus query."""
    if settings.processor_mode == "placeholder":
        return PlaceholderInvestigationProcessor(), lambda: None

    from agent_worker.ai_cooldown import AiCooldown, BackoffPolicy, CooldownGate
    from agent_worker.ai_processor import PROVIDER_PROCESSORS, FallbackProcessor, LiteLlmClient
    from agent_worker.metrics_enricher import PrometheusMetricsEnricher

    client = LiteLlmClient(settings.litellm_base_url, settings.litellm_master_key, settings.ai_request_timeout_s)
    processor: InvestigationProcessor = PROVIDER_PROCESSORS[settings.ai_provider](
        client, settings.ai_model_id, usage_recorder=usage_recorder, pricing=settings.pricing,
        enricher=PrometheusMetricsEnricher(settings.prometheus_url) if settings.metrics_enrichment_enabled else None)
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
        log.info("metrics enrichment: %s", f"on (alertmanager incidents, {settings.prometheus_url})"
                 if settings.metrics_enrichment_enabled else "off (METRICS_ENRICHMENT_ENABLED)")
        log.info("remediation proposals: stored for human approval, expire after %dh",
                 settings.remediation_proposal_ttl_hours)
    log.info("remediation executor=%s (%s) stream=%s group=%s fail_actions=%s", settings.remediation_executor,
             describe_executor(settings), settings.remediation_stream_key, settings.remediation_consumer_group,
             ",".join(settings.simulated_executor_fail_actions) or "none")
    if settings.remediation_executor == "hybrid" and not settings.remediation_restart_targets:
        log.warning("REMEDIATION_EXECUTOR=hybrid with an empty REMEDIATION_RESTART_TARGETS: every action is simulated")


def describe_executor(settings: Settings) -> str:
    targets = settings.remediation_restart_targets
    if settings.remediation_executor == "simulated" or not targets:
        return "simulated: no real infrastructure is touched"
    return (f"REAL restarts of {', '.join(f'{name} via {url}' for name, url in targets)}; "
            f"timeout {settings.remediation_restart_timeout_s:g}s, "
            f"cooldown {settings.remediation_restart_cooldown_s:g}s; everything else is simulated")


def run_consumers(consumers: list[Loop], stop: threading.Event) -> int:
    """Runs each consumer's loop in its own thread until `stop` is set. The first loop to end (normally or not)
    sets `stop` for the others. Returns 0 after a clean shutdown, 1 when a loop gave up or crashed."""
    failed: list[str] = []

    def run(consumer: Loop) -> None:
        try:
            consumer.run(stop)
        except DependencyUnavailableError:
            failed.append(type(consumer).__name__)
        except Exception:
            log.exception("%s crashed", type(consumer).__name__)
            failed.append(type(consumer).__name__)
        finally:
            stop.set()

    threads = [threading.Thread(target=run, args=(consumer,), name=type(consumer).__name__, daemon=True)
               for consumer in consumers]
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        for thread in threads:
            thread.join(timeout=0.5)  # short joins keep the main thread responsive to SIGINT/SIGTERM
    if failed:
        log.error("worker stopping: %s ended with an error", ", ".join(failed))
    return 1 if failed else 0


def load_settings() -> Settings | None:
    """Settings from the environment, or None (after printing why) when they are invalid, e.g. an unknown
    REMEDIATION_EXECUTOR. The worker then exits with status 2 instead of starting."""
    try:
        return Settings.from_env()
    except ValueError as exc:
        print(f"agent-worker: invalid configuration: {exc}", file=sys.stderr)
        return None


def main() -> int:
    settings = load_settings()
    if settings is None:
        return 2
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
    investigations = StreamConsumer(client, settings, processor, repository)
    executor_client = build_client(settings)
    executor_pool = build_pool(settings)
    executions = RemediationExecutionConsumer(executor_client, settings, build_executor(settings),
                                              PostgresExecutionRepository(
                                                  executor_pool, settings.remediation_verify_timeout_s))
    verifier_pool = build_pool(settings)
    verifier = RecoveryVerifier(PostgresVerificationRepository(verifier_pool))
    try:
        return run_consumers([investigations, executions, verifier], stop)
    finally:
        for resource in (pool, executor_pool, verifier_pool, client, executor_client):
            resource.close()
        close_processor()


if __name__ == "__main__":
    sys.exit(main())
