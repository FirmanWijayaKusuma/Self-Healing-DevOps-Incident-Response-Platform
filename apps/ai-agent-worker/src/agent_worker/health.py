"""Readiness probe: `python -m agent_worker.health` exits 0 when Redis and PostgreSQL are usable.

Used by the Docker Compose healthcheck. It checks the same things the worker checks before it polls:
Redis answers PING and has the consumer group, and PostgreSQL is reachable with the `investigations`
table migrated.
"""

from __future__ import annotations

import sys

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from agent_worker.config import Settings
from agent_worker.persistence import (
    DatabaseUnavailableError,
    InvestigationRepository,
    PostgresInvestigationRepository,
    build_pool,
)


def check_dependencies(client: redis.Redis, repository: InvestigationRepository, settings: Settings) -> list[str]:
    """Returns the list of problems; empty means ready. Redis and PostgreSQL are both mandatory."""
    problems: list[str] = []
    try:
        client.ping()
        groups = {g["name"] for g in client.xinfo_groups(settings.stream_key)}
        if settings.consumer_group not in groups:
            problems.append(f"redis: consumer group '{settings.consumer_group}' missing")
    except redis.ResponseError as exc:
        problems.append(f"redis: {exc}")
    except (redis.ConnectionError, redis.TimeoutError) as exc:
        problems.append(f"redis: unreachable ({exc})")

    try:
        repository.check_ready()
    except DatabaseUnavailableError as exc:
        problems.append(f"postgresql: {exc}")
    return problems


def check(settings: Settings) -> list[str]:
    """Builds short-lived Redis and PostgreSQL connections and runs `check_dependencies`."""
    # No hidden redis-py retries (its default retries a refused connection for ~25 s): the probe must
    # answer well inside the Compose healthcheck timeout (10 s).
    client = redis.Redis(host=settings.redis_host, port=settings.redis_port, decode_responses=True,
                         socket_connect_timeout=3, socket_timeout=3, retry=Retry(NoBackoff(), 0))
    pool = build_pool(settings)
    try:
        return check_dependencies(client, PostgresInvestigationRepository(pool), settings)
    finally:
        client.close()
        pool.close()


def main() -> int:
    problems = check(Settings.from_env())
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("ready")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
