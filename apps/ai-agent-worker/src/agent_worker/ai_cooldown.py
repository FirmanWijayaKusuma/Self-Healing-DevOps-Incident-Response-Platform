"""Cooldown for the AI gateway: exponential backoff with jitter after transient LiteLLM/Gemini failures.

Without it, every pending entry is retried each CLAIM_MIN_IDLE_MS (30 s), and each retry is a request to
Gemini: a rate limit or an outage would burn the (free-tier) quota. With it:

- a transient failure (ProcessorUnavailableError: HTTP 429/503/other gateway errors, timeout, connection
  error) starts a cooldown. While it is active, *no* request is sent to LiteLLM, for any event: the gate
  raises AiCooldownActiveError, the consumer refunds the attempt and leaves the entry pending (never
  FAILED, never dead-lettered). With AI_FALLBACK=placeholder the fallback answers at once instead.
- consecutive failures grow the cooldown exponentially up to AI_RETRY_MAX_DELAY_S;
- a hint from the gateway (HTTP Retry-After, Gemini's retryDelay) is respected as a minimum, still capped
  at AI_RETRY_MAX_DELAY_S;
- the first request after the cooldown is the probe: success (or any answer from the model, even an
  invalid one) resets the cooldown; another transient failure starts a longer one.

Delay for failure n (n = 1, 2, …), with j drawn uniformly from [0, AI_RETRY_JITTER_S]:

    backoff = min(BASE * 2**(n-1), MAX)
    delay   = max(backoff - j, 0)                      without a hint
    delay   = min(max(hint + j, backoff - j), MAX)     with a hint (never earlier than the hint, below MAX)

The jitter is subtracted from the backoff, so a delay never exceeds MAX, and added to a hint, so a retry
never comes before the gateway allows it. It spreads the retries of several workers.

The state is a Redis hash `{key_prefix}:ai-cooldown` (fields `until` epoch seconds, `failures`,
`reason`), so every worker instance shares one cooldown and a restart does not reset it. It holds no
prompt, answer, payload or key: `reason` is only the failure class ("HTTP 429", "timeout", …).
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import redis

from agent_worker.models import IncidentCreatedEvent
from agent_worker.processor import (
    AiCooldownActiveError,
    InvalidProcessorOutputError,
    InvestigationProcessor,
    InvestigationResult,
    ProcessorUnavailableError,
)

log = logging.getLogger(__name__)

# A gateway hint above this is treated as nonsense before the AI_RETRY_MAX_DELAY_S cap applies anyway.
MAX_HINT_S = 24 * 3600.0


@dataclass(frozen=True)
class BackoffPolicy:
    base_delay_s: float = 30.0
    max_delay_s: float = 1800.0
    jitter_s: float = 5.0

    def __post_init__(self) -> None:
        if not 0 < self.base_delay_s <= self.max_delay_s:
            raise ValueError("AI retry delays must satisfy 0 < AI_RETRY_BASE_DELAY_S <= AI_RETRY_MAX_DELAY_S")
        if not 0 <= self.jitter_s <= self.base_delay_s:
            raise ValueError("AI_RETRY_JITTER_S must be between 0 and AI_RETRY_BASE_DELAY_S")

    def backoff(self, failures: int) -> float:
        """Delay before jitter for the n-th consecutive failure (n >= 1)."""
        exponent = min(max(failures, 1) - 1, 32)  # 2**32 * base is far above any max: no overflow
        return min(self.base_delay_s * 2 ** exponent, self.max_delay_s)

    def delay(self, failures: int, hint_s: float | None, jitter: float) -> float:
        """`jitter` in [0, jitter_s]. Result in [0, max_delay_s]; >= hint (capped) when a hint is given."""
        jitter = min(max(jitter, 0.0), self.jitter_s)
        backoff = max(self.backoff(failures) - jitter, 0.0)
        if hint_s is None:
            return backoff
        return min(max(hint_s + jitter, backoff), self.max_delay_s)


def usable_hint(value: float | None) -> float | None:
    """A gateway retry hint in seconds, or None if missing or not plausible."""
    if value is None or value != value or value <= 0:  # value != value: NaN
        return None
    return min(value, MAX_HINT_S)


class AiCooldown:
    """Shared cooldown state in Redis. Times come from `now` (epoch seconds) so tests can control them."""

    def __init__(self, client: redis.Redis, key_prefix: str, policy: BackoffPolicy,
                 now: Callable[[], float] = time.time, rng: random.Random | None = None) -> None:
        self._redis = client
        self.key = f"{key_prefix}:ai-cooldown"
        self.policy = policy
        self._now = now
        self._rng = rng or random.Random()

    def remaining(self) -> float:
        """Seconds until requests are allowed again; 0 when no cooldown is active."""
        until = self._redis.hget(self.key, "until")
        return max(float(until) - self._now(), 0.0) if until else 0.0

    def failures(self) -> int:
        return int(self._redis.hget(self.key, "failures") or 0)

    def record_failure(self, reason: str, hint_s: float | None) -> tuple[int, float]:
        """Starts the next cooldown. Returns (consecutive failures, delay in seconds)."""
        failures = int(self._redis.hincrby(self.key, "failures", 1))
        delay = self.policy.delay(failures, usable_hint(hint_s), self._rng.uniform(0, self.policy.jitter_s))
        pipe = self._redis.pipeline(transaction=True)
        pipe.hset(self.key, mapping={"until": repr(self._now() + delay), "reason": reason[:40]})
        # Outlives the cooldown, so the failure count (and the backoff) keeps growing on the next failure.
        pipe.expire(self.key, int(2 * self.policy.max_delay_s + 3600))
        pipe.execute()
        return failures, delay

    def reset(self) -> int:
        """Clears the cooldown. Returns how many consecutive failures it had recorded."""
        pipe = self._redis.pipeline(transaction=True)
        pipe.hget(self.key, "failures")
        pipe.delete(self.key)
        failures, _ = pipe.execute()
        return int(failures or 0)


def failure_class(exc: ProcessorUnavailableError) -> str:
    """Short, payload-free label of a transient failure, stored in the cooldown state."""
    message = str(exc)
    for marker in ("HTTP 429", "HTTP 503", "timed out", "unreachable", "unexpected response body"):
        if marker in message:
            return {"timed out": "timeout", "unreachable": "connection error",
                    "unexpected response body": "malformed gateway response"}.get(marker, marker)
    if "HTTP " in message:
        return "HTTP " + message.split("HTTP ", 1)[1][:3]
    return "unavailable"


class CooldownGate:
    """Wraps the AI processor. Sends no request while the cooldown is active; starts or extends the
    cooldown on transient failures; resets it as soon as the model answers again."""

    def __init__(self, primary: InvestigationProcessor, cooldown: AiCooldown) -> None:
        self._primary = primary
        self._cooldown = cooldown
        self.name = primary.name

    def process(self, event: IncidentCreatedEvent) -> InvestigationResult:
        remaining = self._cooldown.remaining()
        if remaining > 0:
            raise AiCooldownActiveError(remaining)
        try:
            result = self._primary.process(event)
        except AiCooldownActiveError:
            raise
        except ProcessorUnavailableError as exc:
            reason = failure_class(exc)
            failures, delay = self._cooldown.record_failure(reason, exc.retry_after_s)
            hint = f", gateway asked for {exc.retry_after_s:.0f}s" if exc.retry_after_s else ""
            log.warning("AI gateway unavailable (%s), consecutive failure %d: no AI request for %.1fs%s",
                        reason, failures, delay, hint)
            raise
        except InvalidProcessorOutputError:
            self._recovered()  # the model answered: the gateway is up again, the answer just was unusable
            raise
        self._recovered()
        return result

    def _recovered(self) -> None:
        failures = self._cooldown.reset()
        if failures:
            log.info("AI gateway answered again after %d consecutive failure(s): cooldown reset", failures)
