"""Worker settings, read from environment variables."""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field

from psycopg.conninfo import make_conninfo

PROCESSOR_MODES = ("placeholder", "gemini")
AI_FALLBACKS = ("none", "placeholder")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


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
    # placeholder: deterministic rules (default). gemini: Gemini through the LiteLLM gateway.
    processor_mode: str = "placeholder"
    # Gemini model ID, sent to LiteLLM as gemini/<id>. Required in gemini mode; a "gemini/" prefix is accepted.
    gemini_model: str = ""
    litellm_base_url: str = "http://localhost:4000"
    litellm_master_key: str = field(default="", repr=False)
    # One LLM request; must stay below the eventId lock TTL so a slow call cannot outlive the lock.
    ai_request_timeout_s: float = 30.0
    # none: LiteLLM/Gemini unavailable -> entry stays pending and is retried.
    # placeholder: LiteLLM/Gemini unavailable -> the deterministic processor answers instead.
    ai_fallback: str = "none"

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
        if self.processor_mode not in PROCESSOR_MODES:
            raise ValueError(f"processor_mode must be one of {PROCESSOR_MODES}, got '{self.processor_mode}'")
        if self.ai_fallback not in AI_FALLBACKS:
            raise ValueError(f"ai_fallback must be one of {AI_FALLBACKS}, got '{self.ai_fallback}'")
        if self.processor_mode == "gemini":
            self._validate_gemini()

    def _validate_gemini(self) -> None:
        model_id = self.gemini_model.removeprefix("gemini/")
        object.__setattr__(self, "gemini_model", model_id)  # frozen dataclass: normalize once
        if not _MODEL_ID.fullmatch(model_id):
            raise ValueError("GEMINI_MODEL must be set to a Gemini model ID (letters, digits, '.', '_', '-') "
                             f"when PROCESSOR_MODE=gemini, got '{model_id}'")
        if not self.litellm_base_url.startswith(("http://", "https://")):
            raise ValueError(f"LITELLM_BASE_URL must be an http(s) URL, got '{self.litellm_base_url}'")
        if not self.litellm_master_key.strip():
            raise ValueError("LITELLM_MASTER_KEY must be set when PROCESSOR_MODE=gemini")
        if not 0 < self.ai_request_timeout_s < self.lock_ttl_ms / 1000:
            raise ValueError(f"ai_request_timeout_s must be > 0 and below the lock TTL "
                             f"({self.lock_ttl_ms / 1000:g}s), got {self.ai_request_timeout_s}")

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
            processor_mode=get("PROCESSOR_MODE", "placeholder").lower(),
            gemini_model=get("GEMINI_MODEL", ""),
            litellm_base_url=get("LITELLM_BASE_URL", "http://localhost:4000"),
            litellm_master_key=env.get("LITELLM_MASTER_KEY", ""),
            ai_request_timeout_s=float(get("AI_REQUEST_TIMEOUT_S", "30")),
            ai_fallback=get("AI_FALLBACK", "none").lower(),
        )
