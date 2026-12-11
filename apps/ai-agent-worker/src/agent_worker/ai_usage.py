"""AI usage accounting: one `ai_usage` row (Flyway V4) per request sent to the LiteLLM gateway.

What is recorded: provider, model, outcome, HTTP status, token counts from the gateway's `usage`
object, latency, and an estimated cost. Never the prompt, the answer, the incident payload or a key.

Outcomes:
- SUCCESS         the gateway answered 200 and the answer passed validation;
- INVALID_OUTPUT  the gateway answered 200 but the answer was unusable (not JSON, schema, truncated, empty);
- HTTP_ERROR      any non-200 answer (402, 429, 503, …), a connection error (http_status NULL) or a 200
                  whose body is not a chat completion;
- TIMEOUT         no answer within AI_REQUEST_TIMEOUT_S (http_status NULL).

No request, no row: during the AI cooldown and with the placeholder processor nothing is written.

Recording is best effort (BestEffortUsageRecorder): any error while writing (PostgreSQL down, table
missing because V4 has not run yet, constraint violation) is logged as a WARNING, rate limited, and
swallowed. It never changes the investigation, the XACK decision or the attempt count.

Cost (estimate, USD): prices per million tokens come from the environment, never from the code:

    cost = (prompt - cached) * INPUT + cached * CACHED_INPUT + completion * OUTPUT   (all / 1e6)

NULL when the input or output price is not set, or when the gateway reported no token counts.
Without a cached-input price, cached tokens are priced as normal input (an upper bound).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from psycopg_pool import ConnectionPool

log = logging.getLogger(__name__)

_MILLION = Decimal(1_000_000)
_COST_QUANTUM = Decimal("0.000001")  # NUMERIC(12,6)
_MAX_INT = 2_147_483_647             # PostgreSQL INT


class UsageOutcome(StrEnum):
    SUCCESS = "SUCCESS"
    INVALID_OUTPUT = "INVALID_OUTPUT"
    HTTP_ERROR = "HTTP_ERROR"
    TIMEOUT = "TIMEOUT"


@dataclass(frozen=True)
class TokenUsage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cached_prompt_tokens: int | None = None


NO_USAGE = TokenUsage()


def _count(value: Any) -> int | None:
    """A token count, or None if missing or not a plausible non-negative integer."""
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_INT:
        return None
    return value


def parse_usage(body: Any) -> TokenUsage:
    """Token counts from a chat-completion body. Missing or malformed fields become None; never raises.

    Cached prompt tokens: DeepSeek's `prompt_cache_hit_tokens`, else the OpenAI-style
    `prompt_tokens_details.cached_tokens` (LiteLLM's normalized form)."""
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return NO_USAGE
    cached = _count(usage.get("prompt_cache_hit_tokens"))
    if cached is None:
        details = usage.get("prompt_tokens_details")
        cached = _count(details.get("cached_tokens")) if isinstance(details, dict) else None
    return TokenUsage(
        prompt_tokens=_count(usage.get("prompt_tokens")),
        completion_tokens=_count(usage.get("completion_tokens")),
        total_tokens=_count(usage.get("total_tokens")),
        cached_prompt_tokens=cached,
    )


@dataclass(frozen=True)
class Pricing:
    """USD per million tokens. None = not configured."""

    input_per_mtok: Decimal | None = None
    cached_input_per_mtok: Decimal | None = None
    output_per_mtok: Decimal | None = None

    @classmethod
    def from_strings(cls, input_price: str, cached_price: str, output_price: str) -> Pricing:
        return cls(_price("AI_PRICE_INPUT_PER_MTOK_USD", input_price),
                   _price("AI_PRICE_CACHED_INPUT_PER_MTOK_USD", cached_price),
                   _price("AI_PRICE_OUTPUT_PER_MTOK_USD", output_price))

    def estimate(self, usage: TokenUsage) -> Decimal | None:
        if self.input_per_mtok is None or self.output_per_mtok is None:
            return None
        if usage.prompt_tokens is None or usage.completion_tokens is None:
            return None
        cached = min(usage.cached_prompt_tokens or 0, usage.prompt_tokens)
        cached_price = self.cached_input_per_mtok if self.cached_input_per_mtok is not None else self.input_per_mtok
        cost = ((usage.prompt_tokens - cached) * self.input_per_mtok
                + cached * cached_price
                + usage.completion_tokens * self.output_per_mtok) / _MILLION
        return cost.quantize(_COST_QUANTUM, rounding=ROUND_HALF_UP)


def _price(name: str, value: str) -> Decimal | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        price = Decimal(value)
    except ArithmeticError:
        raise ValueError(f"{name} must be a number (USD per million tokens), got '{value}'") from None
    if not price.is_finite() or price < 0:
        raise ValueError(f"{name} must be a non-negative number, got '{value}'")
    return price


@dataclass(frozen=True)
class AiUsageRecord:
    """One row of `ai_usage`. Field names follow the column names."""

    id: UUID
    event_id: UUID
    incident_id: UUID
    provider: str
    model: str
    outcome: UsageOutcome
    http_status: int | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    cached_prompt_tokens: int | None
    latency_ms: int
    estimated_cost_usd: Decimal | None

    @classmethod
    def of(cls, *, event_id: UUID, incident_id: UUID, provider: str, model: str, outcome: UsageOutcome,
           http_status: int | None, usage: TokenUsage, latency_s: float, pricing: Pricing) -> AiUsageRecord:
        return cls(
            id=uuid.uuid4(), event_id=event_id, incident_id=incident_id, provider=provider, model=model,
            outcome=outcome, http_status=http_status,
            prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens, cached_prompt_tokens=usage.cached_prompt_tokens,
            latency_ms=min(max(round(latency_s * 1000), 0), _MAX_INT),
            estimated_cost_usd=pricing.estimate(usage),
        )


class UsageRecorder(Protocol):
    def record(self, usage: AiUsageRecord) -> None: ...


class NullUsageRecorder:
    """Records nothing (tests, or a processor built without a database)."""

    def record(self, usage: AiUsageRecord) -> None:
        return None


_INSERT = """
    INSERT INTO ai_usage
        (id, event_id, incident_id, provider, model, outcome, http_status, prompt_tokens, completion_tokens,
         total_tokens, cached_prompt_tokens, latency_ms, estimated_cost_usd)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


class PostgresUsageRepository:
    """Plain INSERT; raises on any database problem (BestEffortUsageRecorder decides what to do)."""

    def __init__(self, pool: ConnectionPool) -> None:
        self._pool = pool

    def record(self, usage: AiUsageRecord) -> None:
        params = (usage.id, usage.event_id, usage.incident_id, usage.provider, usage.model, usage.outcome.value,
                  usage.http_status, usage.prompt_tokens, usage.completion_tokens, usage.total_tokens,
                  usage.cached_prompt_tokens, usage.latency_ms, usage.estimated_cost_usd)
        with self._pool.connection() as conn:
            conn.execute(_INSERT, params)


class BestEffortUsageRecorder:
    """Never raises. A failed write is logged as a WARNING at most once per `warn_interval_s` (the error
    class and its first line only), so a missing table or a database outage does not flood the log."""

    def __init__(self, delegate: UsageRecorder, warn_interval_s: float = 300.0,
                 now: Callable[[], float] = time.monotonic) -> None:
        self._delegate = delegate
        self._warn_interval_s = warn_interval_s
        self._now = now
        self._last_warning: float | None = None
        self.dropped = 0  # rows not written since start (observable in tests and logs)

    def record(self, usage: AiUsageRecord) -> None:
        try:
            self._delegate.record(usage)
        except Exception as exc:  # noqa: BLE001 - best effort by design: nothing may escape
            self.dropped += 1
            now = self._now()
            if self._last_warning is None or now - self._last_warning >= self._warn_interval_s:
                self._last_warning = now
                first_line = (str(exc).strip().splitlines() or [""])[0][:200]
                log.warning("ai_usage row not written (best effort; %d dropped so far; investigation "
                            "unaffected; is Flyway V4 applied?): %s: %s",
                            self.dropped, type(exc).__name__, first_line)
