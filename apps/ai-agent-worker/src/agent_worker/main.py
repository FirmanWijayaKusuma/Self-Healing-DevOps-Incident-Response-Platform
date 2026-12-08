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

from agent_worker.config import Settings
from agent_worker.persistence import PostgresInvestigationRepository, build_pool
from agent_worker.processor import PlaceholderInvestigationProcessor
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
    consumer = StreamConsumer(
        client, settings, PlaceholderInvestigationProcessor(), PostgresInvestigationRepository(pool))
    try:
        consumer.run(stop)
        return 0
    except DependencyUnavailableError:
        return 1
    finally:
        pool.close()
        client.close()


if __name__ == "__main__":
    sys.exit(main())
