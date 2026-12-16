"""Worker settings, read from environment variables."""

from __future__ import annotations

import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from psycopg.conninfo import make_conninfo

from agent_worker.ai_usage import Pricing

# "gemini" is the legacy spelling of "ai" (kept so existing configurations keep working).
PROCESSOR_MODES = ("placeholder", "ai", "gemini")
# Providers routed by the LiteLLM gateway (infra/litellm/config.yaml); each key stays in the gateway.
AI_PROVIDERS = ("gemini", "deepseek")
AI_FALLBACKS = ("none", "placeholder")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
# simulated: nothing real happens. hybrid: RESTART_SERVICE of the services in REMEDIATION_RESTART_TARGETS really
# restarts them through their own admin endpoint; everything else stays simulated.
REMEDIATION_EXECUTORS = ("simulated", "hybrid")
_SERVICE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
# One DNS label starting with a letter: a Compose service name. Excludes IP addresses (dotted, decimal, IPv6) and
# every name with a dot, i.e. anything outside the Compose network.
_COMPOSE_HOST = re.compile(r"[a-z](?:[a-z0-9_-]{0,61}[a-z0-9])?")
# Added to the restart timeout for the Redis lock of an execution: the requests before the polling starts, a last
# poll, and the database writes.
EXECUTION_LOCK_MARGIN_S = 30
# Added to the lock of an investigation when it may read metrics first (metrics_enricher.TOTAL_TIMEOUT_S, rounded up).
ENRICHMENT_LOCK_MARGIN_S = 5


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
    # placeholder: deterministic rules (default). ai (or legacy "gemini"): an LLM through the LiteLLM gateway.
    processor_mode: str = "placeholder"
    # Which LLM the gateway routes to in ai mode: gemini (default) or deepseek.
    ai_provider: str = "gemini"
    # Model IDs, sent to LiteLLM as <provider>/<id>. The active provider's model is required in ai mode;
    # a "<provider>/" prefix is accepted.
    gemini_model: str = ""
    deepseek_model: str = ""
    litellm_base_url: str = "http://localhost:4000"
    litellm_master_key: str = field(default="", repr=False)
    # One LLM request; must stay below the eventId lock TTL so a slow call cannot outlive the lock.
    ai_request_timeout_s: float = 30.0
    # none: LiteLLM/the provider unavailable -> entry stays pending and is retried.
    # placeholder: LiteLLM/the provider unavailable -> the deterministic processor answers instead.
    ai_fallback: str = "none"
    # AI cooldown after a transient LiteLLM/Gemini failure (429, 503, timeout, connection error): no request
    # is sent until it ends. Doubles per consecutive failure, capped; minus up to jitter seconds (see
    # agent_worker.ai_cooldown). A Retry-After / retryDelay hint is respected as a minimum, also capped.
    ai_retry_base_delay_s: float = 30.0
    ai_retry_max_delay_s: float = 1800.0
    ai_retry_jitter_s: float = 5.0
    # Prices for the ai_usage cost estimate, USD per million tokens, copied from the provider's pricing page.
    # Empty = unknown: estimated_cost_usd stays NULL. Empty cached price = cached tokens at the input price.
    ai_price_input_per_mtok_usd: str = ""
    ai_price_cached_input_per_mtok_usd: str = ""
    ai_price_output_per_mtok_usd: str = ""
    # Metric evidence for the AI (agent_worker.metrics_enricher): for alertmanager incidents of a service with a query
    # template, read a snapshot from Prometheus first. Off by default here; Compose turns it on.
    metrics_enrichment_enabled: bool = False
    prometheus_url: str = "http://prometheus:9090"
    # Remediation proposals expire this many hours after they are stored (expires_at); core-api refuses to
    # approve an expired proposal. 1..720 (30 days).
    remediation_proposal_ttl_hours: int = 24
    # Remediation executor (Task 005b): consumes remediation.approved with its own consumer group and
    # dead-letter stream; the other stream settings (batch, block, claim idle, lock TTL, reconnect) are shared.
    remediation_stream_key: str = "remediation.approved"
    remediation_consumer_group: str = "remediation-executors"
    remediation_dead_letter_stream: str = "remediation.approved.dead-letter"
    # simulated | hybrid; anything else stops the worker at startup.
    remediation_executor: str = "simulated"
    # Allowlist of real restarts in hybrid mode: (serviceName, base URL) pairs, unused in simulated mode.
    remediation_restart_targets: tuple[tuple[str, str], ...] = ()
    # File with the bearer token of the targets' admin endpoints; read per restart, never logged.
    remediation_restart_token_file: str = "/run/secrets/checkout-demo-restart-token"
    remediation_restart_timeout_s: float = 60.0    # until the new process must be healthy
    remediation_restart_cooldown_s: float = 300.0  # between two real restarts of the same service
    # Recovery verification: the incident's alert must resolve within this time after a successful restart.
    remediation_verify_timeout_s: float = 300.0
    # actionTypes the simulated executor fails on purpose (demo of the FAILED path); empty = none.
    simulated_executor_fail_actions: tuple[str, ...] = ()
    # True when PROCESSOR_MODE was given as the legacy "gemini" (normalized to "ai"); not a constructor arg.
    legacy_processor_mode: bool = field(default=False, init=False, compare=False)

    def __post_init__(self) -> None:
        for name in ("redis_port", "postgres_port", "postgres_connect_timeout_s", "batch_size", "block_ms",
                     "lock_ttl_ms", "max_delivery_attempts", "reconnect_max_attempts"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive, got {getattr(self, name)}")
        if not 1 <= self.remediation_proposal_ttl_hours <= 720:
            raise ValueError("REMEDIATION_PROPOSAL_TTL_HOURS must be between 1 and 720, "
                             f"got {self.remediation_proposal_ttl_hours}")
        self._validate_remediation_executor()
        if self.claim_min_idle_ms < 0:
            raise ValueError(f"claim_min_idle_ms must not be negative, got {self.claim_min_idle_ms}")
        if self.reconnect_initial_delay_s < 0 or self.reconnect_max_delay_s < self.reconnect_initial_delay_s:
            raise ValueError("reconnect delays must satisfy 0 <= initial <= max")
        for name in ("redis_host", "postgres_host", "postgres_db", "postgres_user", "stream_key",
                     "consumer_group", "consumer_name", "dead_letter_stream", "key_prefix",
                     "remediation_stream_key", "remediation_consumer_group", "remediation_dead_letter_stream"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be blank")
        if self.processor_mode not in PROCESSOR_MODES:
            raise ValueError(f"processor_mode must be one of {PROCESSOR_MODES}, got '{self.processor_mode}'")
        if self.processor_mode == "gemini":
            # Legacy alias: normalized once, so logs and errors say "ai" next to the real AI_PROVIDER
            # (never the misleading "mode=gemini provider=deepseek"). The worker logs a hint at startup.
            object.__setattr__(self, "processor_mode", "ai")
            object.__setattr__(self, "legacy_processor_mode", True)
        if self.ai_fallback not in AI_FALLBACKS:
            raise ValueError(f"ai_fallback must be one of {AI_FALLBACKS}, got '{self.ai_fallback}'")
        if not 0 < self.ai_retry_base_delay_s <= self.ai_retry_max_delay_s:
            raise ValueError("AI retry delays must satisfy 0 < AI_RETRY_BASE_DELAY_S <= AI_RETRY_MAX_DELAY_S, "
                             f"got {self.ai_retry_base_delay_s} and {self.ai_retry_max_delay_s}")
        if not 0 <= self.ai_retry_jitter_s <= self.ai_retry_base_delay_s:
            raise ValueError("AI_RETRY_JITTER_S must be between 0 and AI_RETRY_BASE_DELAY_S, "
                             f"got {self.ai_retry_jitter_s}")
        self.pricing  # validates the AI_PRICE_* values (raises ValueError)
        if self.ai_provider not in AI_PROVIDERS:
            raise ValueError(f"ai_provider must be one of {AI_PROVIDERS}, got '{self.ai_provider}'")
        if self.ai_enabled:
            self._validate_ai()
        if self.metrics_enrichment_enabled:
            self._validate_prometheus_url()

    def _validate_prometheus_url(self) -> None:
        # The message does not repeat the URL, which could contain credentials by mistake.
        url = self.prometheus_url
        try:
            parts = urlsplit(url)
            valid = (parts.scheme in ("http", "https") and bool(parts.hostname) and parts.port != 0
                     and "@" not in parts.netloc and parts.path in ("", "/") and "?" not in url and "#" not in url
                     and not any(ch.isspace() for ch in url))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("PROMETHEUS_URL must be a plain http(s)://host:port URL without credentials, path or query")

    def _validate_remediation_executor(self) -> None:
        from agent_worker.remediation import CATALOG

        if self.remediation_executor not in REMEDIATION_EXECUTORS:
            raise ValueError(f"REMEDIATION_EXECUTOR must be one of {REMEDIATION_EXECUTORS}, got "
                             f"'{self.remediation_executor}'")
        for variable, value, highest in (
                ("REMEDIATION_RESTART_TIMEOUT_S", self.remediation_restart_timeout_s, 600),
                ("REMEDIATION_RESTART_COOLDOWN_S", self.remediation_restart_cooldown_s, 86_400),
                ("REMEDIATION_VERIFY_TIMEOUT_S", self.remediation_verify_timeout_s, 86_400)):
            if not 1 <= value <= highest:  # also refuses NaN; the cooldown cannot be switched off
                raise ValueError(f"{variable} must be between 1 and {highest} seconds, got {value}")
        unknown = [action for action in self.simulated_executor_fail_actions if action not in CATALOG]
        if unknown:
            raise ValueError(f"SIMULATED_EXECUTOR_FAIL_ACTIONS has actionType(s) {unknown} that are not in the "
                             f"remediation catalog {tuple(CATALOG)}")
        streams = {self.stream_key, self.dead_letter_stream, self.remediation_stream_key,
                   self.remediation_dead_letter_stream}
        if len(streams) != 4:
            raise ValueError("the incident and remediation streams (and their dead-letter streams) must differ")

    @property
    def investigation_lock_ttl_ms(self) -> int:
        """Redis lock of one investigation: the AI request fits into lock_ttl_ms (see _validate_ai), the metric
        snapshot before it needs its own time."""
        return self.lock_ttl_ms + (ENRICHMENT_LOCK_MARGIN_S * 1000 if self.metrics_enrichment_enabled else 0)

    @property
    def execution_lock_ttl_ms(self) -> int:
        """Redis lock of one execution. A real restart may take longer than the normal lock TTL, and a lock that
        ends early would let another worker close the running execution as interrupted."""
        if self.remediation_executor == "simulated":
            return self.lock_ttl_ms
        return max(self.lock_ttl_ms, round((self.remediation_restart_timeout_s + EXECUTION_LOCK_MARGIN_S) * 1000))

    def for_remediation_executor(self) -> Settings:
        """These settings with the remediation stream, group and dead-letter stream in the generic stream_key /
        consumer_group / dead_letter_stream fields, for the shared run loop (ReconnectingConsumer). The incident
        streams move into the remediation_* fields (a swap), so the "four distinct streams" check still holds."""
        return replace(self, stream_key=self.remediation_stream_key,
                       consumer_group=self.remediation_consumer_group,
                       dead_letter_stream=self.remediation_dead_letter_stream,
                       remediation_stream_key=self.stream_key,
                       remediation_dead_letter_stream=self.dead_letter_stream)

    @property
    def pricing(self) -> Pricing:
        return Pricing.from_strings(self.ai_price_input_per_mtok_usd, self.ai_price_cached_input_per_mtok_usd,
                                    self.ai_price_output_per_mtok_usd)

    @property
    def ai_enabled(self) -> bool:
        return self.processor_mode == "ai"

    @property
    def ai_model_id(self) -> str:
        """Model ID of the active provider (without the provider prefix)."""
        return self.deepseek_model if self.ai_provider == "deepseek" else self.gemini_model

    @property
    def litellm_model(self) -> str:
        """The model as LiteLLM routes it: <provider>/<model id>, e.g. deepseek/deepseek-flash."""
        return f"{self.ai_provider}/{self.ai_model_id}"

    def _validate_ai(self) -> None:
        variable = f"{self.ai_provider.upper()}_MODEL"
        field_name = f"{self.ai_provider}_model"
        model_id = getattr(self, field_name).removeprefix(f"{self.ai_provider}/")
        object.__setattr__(self, field_name, model_id)  # frozen dataclass: normalize once
        if not _MODEL_ID.fullmatch(model_id):
            raise ValueError(f"{variable} must be set to a model ID (letters, digits, '.', '_', '-') when "
                             f"PROCESSOR_MODE={self.processor_mode} and AI_PROVIDER={self.ai_provider}, "
                             f"got '{model_id}'")
        if not self.litellm_base_url.startswith(("http://", "https://")):
            raise ValueError(f"LITELLM_BASE_URL must be an http(s) URL, got '{self.litellm_base_url}'")
        if not self.litellm_master_key.strip():
            raise ValueError(f"LITELLM_MASTER_KEY must be set when PROCESSOR_MODE={self.processor_mode}")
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
            ai_provider=get("AI_PROVIDER", "gemini").lower(),
            gemini_model=get("GEMINI_MODEL", ""),
            deepseek_model=get("DEEPSEEK_MODEL", ""),
            litellm_base_url=get("LITELLM_BASE_URL", "http://localhost:4000"),
            litellm_master_key=env.get("LITELLM_MASTER_KEY", ""),
            ai_request_timeout_s=float(get("AI_REQUEST_TIMEOUT_S", "30")),
            ai_fallback=get("AI_FALLBACK", "none").lower(),
            ai_retry_base_delay_s=float(get("AI_RETRY_BASE_DELAY_S", "30")),
            ai_retry_max_delay_s=float(get("AI_RETRY_MAX_DELAY_S", "1800")),
            ai_retry_jitter_s=float(get("AI_RETRY_JITTER_S", "5")),
            ai_price_input_per_mtok_usd=get("AI_PRICE_INPUT_PER_MTOK_USD", ""),
            ai_price_cached_input_per_mtok_usd=get("AI_PRICE_CACHED_INPUT_PER_MTOK_USD", ""),
            ai_price_output_per_mtok_usd=get("AI_PRICE_OUTPUT_PER_MTOK_USD", ""),
            metrics_enrichment_enabled=parse_bool("METRICS_ENRICHMENT_ENABLED",
                                                  get("METRICS_ENRICHMENT_ENABLED", "false")),
            prometheus_url=get("PROMETHEUS_URL", "http://prometheus:9090"),
            remediation_proposal_ttl_hours=int(get("REMEDIATION_PROPOSAL_TTL_HOURS", "24")),
            remediation_stream_key=get("REMEDIATION_STREAM_KEY", "remediation.approved"),
            remediation_consumer_group=get("REMEDIATION_CONSUMER_GROUP", "remediation-executors"),
            remediation_dead_letter_stream=get("REMEDIATION_DEAD_LETTER_STREAM", "remediation.approved.dead-letter"),
            remediation_executor=get("REMEDIATION_EXECUTOR", "simulated").lower(),
            remediation_restart_targets=parse_restart_targets(env.get("REMEDIATION_RESTART_TARGETS", "")),
            remediation_restart_token_file=get("REMEDIATION_RESTART_TOKEN_FILE",
                                               "/run/secrets/checkout-demo-restart-token"),
            remediation_restart_timeout_s=float(get("REMEDIATION_RESTART_TIMEOUT_S", "60")),
            remediation_restart_cooldown_s=float(get("REMEDIATION_RESTART_COOLDOWN_S", "300")),
            remediation_verify_timeout_s=float(get("REMEDIATION_VERIFY_TIMEOUT_S", "300")),
            simulated_executor_fail_actions=parse_action_list(env.get("SIMULATED_EXECUTOR_FAIL_ACTIONS", "")),
        )


def parse_bool(name: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value not in ("true", "false"):
        raise ValueError(f"{name} must be true or false, got '{raw}'")
    return value == "true"


def parse_action_list(raw: str) -> tuple[str, ...]:
    """'SCALE_UP, clear_cache,' -> ('SCALE_UP', 'CLEAR_CACHE'): comma-separated, blanks dropped, upper-cased,
    duplicates removed (first occurrence kept)."""
    actions = (part.strip().upper() for part in raw.split(","))
    return tuple(dict.fromkeys(action for action in actions if action))


def parse_restart_targets(raw: str) -> tuple[tuple[str, str], ...]:
    """'checkout-demo=http://checkout-demo:8090,other=http://other:80' -> (("checkout-demo", "http://..."), ...).

    ValueError for anything but serviceName=http(s)://<compose service>[:port]: no credentials, path, query or
    fragment, no IP address, no localhost, no name with a dot. The messages do not repeat the URL, which could
    contain credentials by mistake."""
    targets: dict[str, str] = {}
    for number, entry in enumerate((part.strip() for part in raw.split(",")), start=1):
        if not entry:
            continue
        where = f"REMEDIATION_RESTART_TARGETS entry {number}"
        service, separator, url = (part.strip() for part in entry.partition("="))
        if not separator or not _SERVICE_NAME.fullmatch(service):
            raise ValueError(f"{where} must look like serviceName=http://host:port")
        if service in targets:
            raise ValueError(f"{where} repeats the service '{service}'")
        try:
            parts = urlsplit(url)
            host, port = parts.hostname or "", parts.port
        except ValueError:
            raise ValueError(f"{where} ('{service}') has an invalid URL") from None
        if (parts.scheme not in ("http", "https") or "@" in parts.netloc or parts.path not in ("", "/")
                or "?" in url or "#" in url or port == 0 or any(ch.isspace() for ch in url)):
            raise ValueError(f"{where} ('{service}') must be a plain http(s)://host:port URL without credentials, "
                             "path or query")
        if not _COMPOSE_HOST.fullmatch(host) or host == "localhost":
            raise ValueError(f"{where} ('{service}') must use the host name of a Compose service, not an IP address, "
                             "localhost or a name with a dot")
        targets[service] = f"{parts.scheme}://{host}" + (f":{port}" if port else "")
    return tuple(targets.items())
