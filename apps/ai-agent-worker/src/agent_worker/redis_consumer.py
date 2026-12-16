"""Reliable Redis Streams consumer for incident events.

Guarantees, per stream entry:
- the investigation is committed to PostgreSQL *before* the entry is acknowledged (XACK);
- at most one investigation per eventId: PostgreSQL UNIQUE(event_id) is the source of truth;
- invalid or unsupported events (terminal) are dead-lettered and acknowledged at once, never retried;
- processor/data failures are retried (entry left pending, reclaimed with XAUTOCLAIM) until
  `max_delivery_attempts` processing attempts; then a FAILED investigation is recorded (never replacing
  an existing one) and the entry is dead-lettered and acknowledged, so it cannot block anything;
- Redis/PostgreSQL outages are transient: they never use up the attempt budget and are retried with
  backoff by the run loop;
- an unavailable processor dependency (LiteLLM gateway/Gemini: timeout, rate limit, gateway error;
  ProcessorUnavailableError) is transient too: the attempt is refunded and the entry stays pending, to
  be reclaimed after `claim_min_idle_ms`. Polling goes on, so other entries are not blocked.
  Such a failure also starts the AI cooldown (agent_worker.ai_cooldown): until it ends, the processor
  raises AiCooldownActiveError without sending a request, and every entry is deferred the same way.
  Invalid processor output (InvalidProcessorOutputError) is an ordinary processing failure: it counts.

Attempt counting: `{key_prefix}:attempts:{stream}:{entry_id}` (Redis hash, TTL 7 days) is incremented
*before* each processing attempt and refunded when the attempt ends in a transient dependency error.
A worker that crashes while processing therefore still uses up an attempt (poison-pill protection),
while an outage does not. Redis' own delivery counter (XPENDING times_delivered) also counts outage
redeliveries, so it is reported in the dead-letter entry but not used for the decision.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum

import redis

from agent_worker.config import Settings
from agent_worker.models import (
    IncidentCreatedEvent,
    InvalidEventError,
    UnsupportedEventTypeError,
    parse_stream_entry,
    to_incident_created,
)
from agent_worker.persistence import (
    DatabaseUnavailableError,
    InvestigationRecord,
    InvestigationRepository,
    SaveResult,
)
from agent_worker.processor import (
    PROCESSOR_NAME,
    AiCooldownActiveError,
    InvestigationProcessor,
    ProcessorUnavailableError,
)

log = logging.getLogger(__name__)

RETRYABLE_ERRORS = (redis.ConnectionError, redis.TimeoutError, DatabaseUnavailableError)

# Attempt counters of entries that are still pending expire after this (they are deleted on ack anyway).
ATTEMPTS_TTL_S = 7 * 24 * 3600


class Outcome(StrEnum):
    PROCESSED = "processed"          # investigation stored, entry acknowledged
    DUPLICATE = "duplicate"          # eventId already has an investigation: acknowledged without a new row
    REJECTED = "rejected"            # invalid/unsupported/unstorable (terminal): dead-lettered and acknowledged
    FAILED = "failed"                # processing raised, attempts left: left pending for retry
    DEFERRED = "deferred"            # processor dependency unavailable: left pending, attempt not counted
    DEAD_LETTERED = "dead_lettered"  # attempts exhausted: FAILED investigation if possible, dead-lettered, acked
    IN_PROGRESS = "in_progress"      # another consumer holds the eventId lock: left pending


class DependencyUnavailableError(RuntimeError):
    """Redis or PostgreSQL stayed unavailable for more than the configured number of attempts."""


# Kept for callers of the Task 003 API.
RedisUnavailableError = DependencyUnavailableError


class ReconnectingConsumer:
    """Run loop shared by the stream consumers: readiness gate, then polling; Redis/PostgreSQL outages are
    retried with capped exponential backoff and give up after `reconnect_max_attempts` consecutive failures.

    Subclasses set `_redis`, `_settings` (stream_key, consumer_group, consumer_name, reconnect_*) and implement
    `check_ready()` and `poll_once()`."""

    _redis: redis.Redis
    _settings: Settings
    _ready: bool = False

    def check_ready(self) -> None:
        raise NotImplementedError

    def poll_once(self) -> list:
        raise NotImplementedError

    def ensure_group(self) -> None:
        """Creates the consumer group (and stream) if missing. Starts at 0 so earlier events are consumed."""
        s = self._settings
        try:
            self._redis.xgroup_create(s.stream_key, s.consumer_group, id="0", mkstream=True)
            log.info("created consumer group group=%s stream=%s", s.consumer_group, s.stream_key)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def run(self, stop: threading.Event) -> None:
        """Polls until `stop` is set. Redis/PostgreSQL outages are retried with capped exponential backoff."""
        s = self._settings
        failures = 0
        log.info("worker started stream=%s group=%s consumer=%s", s.stream_key, s.consumer_group,
                 s.consumer_name)
        while not stop.is_set():
            try:
                if not self._ready:
                    self.check_ready()
                    self._ready = True
                    log.info("dependencies ready (redis, postgresql)")
                self.poll_once()
                if failures:
                    log.info("dependencies restored after %d failed attempt(s)", failures)
                failures = 0
            except RETRYABLE_ERRORS as exc:
                self._ready = False  # re-check both dependencies before polling again
                failures += 1
                dependency = "postgresql" if isinstance(exc, DatabaseUnavailableError) else "redis"
                if failures > s.reconnect_max_attempts:
                    log.error("%s unavailable after %d attempts, giving up: %s",
                              dependency, s.reconnect_max_attempts, exc)
                    raise DependencyUnavailableError(str(exc)) from exc
                delay = self.backoff_delay(failures)
                log.warning("%s unavailable (attempt %d/%d), retrying in %.1fs: %s",
                            dependency, failures, s.reconnect_max_attempts, delay, exc)
                stop.wait(delay)  # interruptible: shutdown does not wait for the backoff
            except redis.ResponseError as exc:
                if "NOGROUP" not in str(exc):
                    raise
                log.warning("consumer group missing (stream deleted?), recreating: %s", exc)
                self._ready = False
        log.info("worker stopped consumer=%s", s.consumer_name)

    def backoff_delay(self, attempt: int) -> float:
        s = self._settings
        return min(s.reconnect_initial_delay_s * 2 ** (attempt - 1), s.reconnect_max_delay_s)


class StreamConsumer(ReconnectingConsumer):
    def __init__(
        self,
        client: redis.Redis,
        settings: Settings,
        processor: InvestigationProcessor,
        repository: InvestigationRepository,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._redis = client
        self._settings = settings
        self._processor = processor
        self._repository = repository
        self._clock = clock
        self._ready = False

    def lock_key(self, event_id: str) -> str:
        return f"{self._settings.key_prefix}:lock:{event_id}"

    def attempts_key(self, entry_id: str) -> str:
        return f"{self._settings.key_prefix}:attempts:{self._settings.stream_key}:{entry_id}"

    # ---- lifecycle --------------------------------------------------------------------------

    def check_ready(self) -> None:
        """Readiness: Redis reachable + consumer group present, PostgreSQL reachable + migrated."""
        self._redis.ping()
        self.ensure_group()
        self._repository.check_ready()

    # ---- polling ----------------------------------------------------------------------------

    def poll_once(self) -> list[Outcome]:
        """Retries stale pending entries first, then reads new ones. Returns the outcome per entry."""
        s = self._settings
        outcomes: list[Outcome] = []

        claimed = self._redis.xautoclaim(
            s.stream_key, s.consumer_group, s.consumer_name,
            min_idle_time=s.claim_min_idle_ms, start_id="0-0", count=s.batch_size,
        )
        for entry_id, fields in claimed[1]:
            if fields:  # entries deleted from the stream come back empty
                outcomes.append(self.handle(entry_id, fields))

        response = self._redis.xreadgroup(
            s.consumer_group, s.consumer_name, {s.stream_key: ">"}, count=s.batch_size, block=s.block_ms,
        )
        for _stream, entries in response or []:
            for entry_id, fields in entries:
                outcomes.append(self.handle(entry_id, fields))
        return outcomes

    def handle(self, entry_id: str, fields: Mapping[str, str]) -> Outcome:
        """Processes one entry. Raises a RETRYABLE_ERRORS exception (entry left pending) on outages."""
        s = self._settings
        try:
            event = to_incident_created(parse_stream_entry(fields))
        except InvalidEventError as exc:
            failure_type = "unsupported-event-type" if isinstance(exc, UnsupportedEventTypeError) else "invalid-event"
            self._dead_letter(entry_id, fields, failure_type, str(exc))
            return Outcome.REJECTED

        event_id = event.envelope.event_id
        if self._repository.exists_for_event(event_id):
            self._ack(entry_id)
            log.info("duplicate event acknowledged, investigation already stored event_id=%s entry_id=%s",
                     event_id, entry_id)
            return Outcome.DUPLICATE

        lock_key = self.lock_key(str(event_id))
        if not self._redis.set(lock_key, s.consumer_name, nx=True, px=s.investigation_lock_ttl_ms):
            log.info("event is being processed elsewhere, leaving pending event_id=%s entry_id=%s",
                     event_id, entry_id)
            return Outcome.IN_PROGRESS

        try:
            attempt = self._begin_attempt(entry_id)
            if attempt > s.max_delivery_attempts:
                # Earlier attempts never reported back: the worker crashed or was killed while processing.
                started = attempt - 1
                reason = self._last_error(entry_id) or (
                    f"processing did not complete in {started} attempt(s) (worker crashed or was killed)")
                return self._give_up(entry_id, fields, event, started, reason)

            try:
                result = self._processor.process(event)
            except AiCooldownActiveError as exc:
                self._refund_attempt(entry_id)  # no request was sent: nothing happened to this event
                log.debug("AI cooldown active (%.0fs left), entry left pending event_id=%s entry_id=%s",
                          exc.remaining_s, event_id, entry_id)
                return Outcome.DEFERRED
            except ProcessorUnavailableError as exc:
                self._refund_attempt(entry_id)  # the AI gateway's outage is not the event's fault
                log.warning("processor unavailable, entry left pending for retry (attempt not counted) "
                            "event_id=%s entry_id=%s: %s", event_id, entry_id, exc)
                return Outcome.DEFERRED
            except RETRYABLE_ERRORS:
                # Redis/PostgreSQL failed inside the processor (e.g. reading the AI cooldown): an outage,
                # handled by the run loop's reconnect backoff like any other; the attempt does not count.
                self._refund_attempt(entry_id)
                raise
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                if attempt >= s.max_delivery_attempts:
                    log.exception("processing failed (attempt %d/%d), giving up event_id=%s entry_id=%s",
                                  attempt, s.max_delivery_attempts, event_id, entry_id)
                    return self._give_up(entry_id, fields, event, attempt, reason)
                self._record_error(entry_id, reason)
                # Not acknowledged: stays pending and is reclaimed after claim_min_idle_ms.
                log.exception("processing failed (attempt %d/%d), entry left pending for retry "
                              "event_id=%s entry_id=%s", attempt, s.max_delivery_attempts, event_id, entry_id)
                return Outcome.FAILED

            try:
                saved = self._repository.save(InvestigationRecord.completed(result))
            except InvalidEventError as exc:  # UnstorableInvestigationError: retrying cannot succeed
                self._dead_letter(entry_id, fields, "unstorable", str(exc), event=event, attempts=attempt)
                return Outcome.REJECTED
            except DatabaseUnavailableError:
                self._refund_attempt(entry_id)  # an outage is not the event's fault
                log.warning("investigation not stored, entry left pending for retry event_id=%s entry_id=%s",
                            event_id, entry_id)
                raise

            # Only now, with the row committed, is the entry acknowledged.
            self._ack(entry_id)
        finally:
            self._redis.delete(lock_key)

        if saved is SaveResult.ALREADY_EXISTS:
            log.info("duplicate event acknowledged, investigation already stored event_id=%s entry_id=%s",
                     event_id, entry_id)
            return Outcome.DUPLICATE
        log.info("investigation stored and event acknowledged event_id=%s entry_id=%s incident_id=%s "
                 "priority=%s category=%s", event_id, entry_id, result.incident_id, result.priority,
                 result.category)
        return Outcome.PROCESSED

    # ---- retry budget -----------------------------------------------------------------------

    def _begin_attempt(self, entry_id: str) -> int:
        key = self.attempts_key(entry_id)
        pipe = self._redis.pipeline(transaction=True)
        pipe.hincrby(key, "attempts", 1)
        pipe.expire(key, ATTEMPTS_TTL_S)
        attempt, _ = pipe.execute()
        return int(attempt)

    def _refund_attempt(self, entry_id: str) -> None:
        try:
            self._redis.hincrby(self.attempts_key(entry_id), "attempts", -1)
        except redis.RedisError as exc:  # Redis down too: at most this one attempt is lost from the budget
            log.warning("could not refund processing attempt entry_id=%s: %s", entry_id, exc)

    def _record_error(self, entry_id: str, reason: str) -> None:
        self._redis.hset(self.attempts_key(entry_id), "last_error", reason[:1000])

    def _last_error(self, entry_id: str) -> str | None:
        return self._redis.hget(self.attempts_key(entry_id), "last_error")

    def delivery_count(self, entry_id: str) -> int:
        """How often Redis delivered this pending entry (XPENDING times_delivered); 0 if not pending."""
        s = self._settings
        rows = self._redis.xpending_range(s.stream_key, s.consumer_group, min=entry_id, max=entry_id, count=1)
        return int(rows[0]["times_delivered"]) if rows else 0

    def _give_up(self, entry_id: str, fields: Mapping[str, str], event: IncidentCreatedEvent, attempts: int,
                 reason: str) -> Outcome:
        """Attempts exhausted: record a FAILED investigation (never replacing one), then dead-letter + ack.

        A DatabaseUnavailableError while recording propagates: the entry stays pending and the next
        delivery comes straight back here (the attempt counter is already above the limit).
        """
        record = InvestigationRecord.failed(
            incident_id=event.payload.incident_id, event_id=event.envelope.event_id, attempts=attempts,
            reason=reason, processor_version=getattr(self._processor, "name", PROCESSOR_NAME))
        try:
            saved = self._repository.save(record)
            investigation = "failed-recorded" if saved is SaveResult.CREATED else "existing-kept"
        except InvalidEventError as exc:  # e.g. the incident no longer exists
            investigation = "not-recorded"
            reason = f"{reason}; FAILED investigation not recorded: {exc}"
        self._dead_letter(entry_id, fields, "max-attempts-exceeded", reason, event=event, attempts=attempts,
                          extra={"investigation": investigation})
        return Outcome.DEAD_LETTERED

    # ---- acknowledgement / dead-letter --------------------------------------------------------

    def _ack(self, entry_id: str) -> None:
        s = self._settings
        pipe = self._redis.pipeline(transaction=True)
        pipe.xack(s.stream_key, s.consumer_group, entry_id)
        pipe.delete(self.attempts_key(entry_id))
        pipe.execute()

    def _dead_letter(self, entry_id: str, fields: Mapping[str, str], failure_type: str, reason: str, *,
                     event: IncidentCreatedEvent | None = None, attempts: int = 0,
                     extra: Mapping[str, str] | None = None) -> None:
        s = self._settings
        dead_letter = {
            "originalStream": s.stream_key,
            "originalMessageId": entry_id,
            # From the validated envelope when available, else whatever the raw entry carried.
            "eventId": str(event.envelope.event_id) if event else fields.get("eventId", ""),
            "eventType": event.envelope.event_type if event else fields.get("eventType", ""),
            "deliveryCount": str(self.delivery_count(entry_id)),
            "processingAttempts": str(attempts),
            "failureType": failure_type,
            "failureReason": reason[:1000],
            "failedAt": self._clock().isoformat(),
            "consumer": s.consumer_name,
            "originalFields": json.dumps(dict(fields)),
            **(extra or {}),
        }
        pipe = self._redis.pipeline(transaction=True)
        pipe.xadd(s.dead_letter_stream, dead_letter, maxlen=10_000, approximate=True)
        pipe.xack(s.stream_key, s.consumer_group, entry_id)
        pipe.delete(self.attempts_key(entry_id))
        pipe.execute()
        log.error("event dead-lettered type=%s entry_id=%s event_id=%s deliveries=%s attempts=%d reason=%s",
                  failure_type, entry_id, dead_letter["eventId"], dead_letter["deliveryCount"], attempts, reason)
