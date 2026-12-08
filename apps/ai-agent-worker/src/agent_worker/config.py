"""Worker settings, read from environment variables."""

from __future__ import annotations

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field

from psycopg.conninfo import make_conninfo


@dataclass(frozen=True)
class Settings:
    redis_host: str = "localhost"
    redis_port: int = 6379
    # Same variable names and defaults as core-api (apps/core-api/src/main/resources/application.yml).
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "incident_platform"
    postgres_user: str = "incident"
    postgres_password: str = field(default="incident", repr=False)
    postgres_connect_timeout_s: int = 5
    stream_key: str = "incident.created"
    consumer_group: str = "incident-investigators"
    consumer_name: str = "agent-worker"
    dead_letter_stream: str = "incident.created.dead-letter"
    key_prefix: str = "agent-worker"
    batch_size: int = 10
    block_ms: int = 2_000
    # Pending entries idle longer than this are reclaimed and retried (own failures or dead consumers).
    claim_min_idle_ms: int = 30_000
    # Lock that keeps two duplicates of one eventId from being processed concurrently.
    lock_ttl_ms: int = 60_000
    # Processing attempts (processor/data errors, crashes) before an entry is dead-lettered and acknowledged.
    # Redis/PostgreSQL outages do not count: they are retried with backoff indefinitely.
    max_delivery_attempts: int = 5
    # Consecutive Redis/PostgreSQL failures tolerated (with backoff) before the worker exits.
    reconnect_max_attempts: int = 10
    reconnect_initial_delay_s: float = 1.0
    reconnect_max_delay_s: float = 30.0
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        for name in ("redis_port", "postgres_port", "postgres_connect_timeout_s", "batch_size", "block_ms",
                     "lock_ttl_ms", "max_delivery_attempts", "reconnect_max_attempts"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive, got {getattr(self, name)}")
        if self.claim_min_idle_ms < 0:
            raise ValueError(f"claim_min_idle_ms must not be negative, got {self.claim_min_idle_ms}")
        if self.reconnect_initial_delay_s < 0 or self.reconnect_max_delay_s < self.reconnect_initial_delay_s:
            raise ValueError("reconnect delays must satisfy 0 <= initial <= max")
        for name in ("redis_host", "postgres_host", "postgres_db", "postgres_user", "stream_key",
                     "consumer_group", "consumer_name", "dead_letter_stream", "key_prefix"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be blank")

    @property
    def socket_timeout_s(self) -> float:
        # XREADGROUP blocks for block_ms; the socket timeout must outlast it.
        return self.block_ms / 1000 + 5

    @property
    def postgres_conninfo(self) -> str:
        return make_conninfo(
            host=self.postgres_host,
            port=self.postgres_port,
            dbname=self.postgres_db,
            user=self.postgres_user,
            password=self.postgres_password,
            connect_timeout=self.postgres_connect_timeout_s,
            application_name="ai-agent-worker",
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def get(name: str, default: str) -> str:
            value = env.get(name, "").strip()
            return value or default

        return cls(
            redis_host=get("REDIS_HOST", "localhost"),
            redis_port=int(get("REDIS_PORT", "6379")),
            postgres_host=get("POSTGRES_HOST", "localhost"),
            postgres_port=int(get("POSTGRES_PORT", "5432")),
            postgres_db=get("POSTGRES_DB", "incident_platform"),
            postgres_user=get("POSTGRES_USER", "incident"),
            postgres_password=env.get("POSTGRES_PASSWORD", "incident"),
            postgres_connect_timeout_s=int(get("POSTGRES_CONNECT_TIMEOUT_S", "5")),
            stream_key=get("STREAM_KEY", "incident.created"),
            consumer_group=get("CONSUMER_GROUP", "incident-investigators"),
            consumer_name=get("CONSUMER_NAME", f"{socket.gethostname()}-{os.getpid()}"),
            dead_letter_stream=get("DEAD_LETTER_STREAM", "incident.created.dead-letter"),
            batch_size=int(get("BATCH_SIZE", "10")),
            block_ms=int(get("BLOCK_MS", "2000")),
            claim_min_idle_ms=int(get("CLAIM_MIN_IDLE_MS", "30000")),
            lock_ttl_ms=int(get("LOCK_TTL_MS", "60000")),
            max_delivery_attempts=int(get("MAX_DELIVERY_ATTEMPTS", "5")),
            reconnect_max_attempts=int(get("RECONNECT_MAX_ATTEMPTS", get("REDIS_RECONNECT_MAX_ATTEMPTS", "10"))),
            reconnect_initial_delay_s=float(
                get("RECONNECT_INITIAL_DELAY_S", get("REDIS_RECONNECT_INITIAL_DELAY_S", "1"))),
            reconnect_max_delay_s=float(get("RECONNECT_MAX_DELAY_S", get("REDIS_RECONNECT_MAX_DELAY_S", "30"))),
            log_level=get("LOG_LEVEL", "INFO").upper(),
        )
