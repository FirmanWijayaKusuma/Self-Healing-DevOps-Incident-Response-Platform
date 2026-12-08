"""Retry limit and poison-event handling (MAX_DELIVERY_ATTEMPTS).

Terminal errors are dead-lettered at once; processor/data errors are retried up to the limit; Redis and
PostgreSQL outages never use up the budget.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from uuid import UUID

import fakeredis
import pytest
import redis
from conftest import FakeInvestigationRepository, make_envelope, make_fields, new_incident_envelope

from agent_worker.config import Settings
from agent_worker.models import parse_stream_entry, to_incident_created
from agent_worker.persistence import (
    DatabaseUnavailableError,
    InvestigationRecord,
    InvestigationStatus,
)
from agent_worker.processor import PROCESSOR_NAME, PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import ATTEMPTS_TTL_S, Outcome, StreamConsumer

STREAM = "incident.created"
GROUP = "incident-investigators"
DEAD_LETTER = "incident.created.dead-letter"
NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
POISON = make_envelope()
POISON_EVENT_ID = UUID(POISON["eventId"])
POISON_INCIDENT_ID = UUID(POISON["aggregateId"])


def settings(**overrides) -> Settings:
    defaults = dict(consumer_name="test-worker", block_ms=1, claim_min_idle_ms=0, max_delivery_attempts=3,
                    reconnect_max_attempts=10, reconnect_initial_delay_s=0.001, reconnect_max_delay_s=0.002)
    return Settings(**{**defaults, **overrides})


class PoisonProcessor(PlaceholderInvestigationProcessor):
    """Fails for the poison incident (all attempts, or only the first `failures`); fine for others."""

    def __init__(self, failures: int | None = None, error: BaseException | None = None) -> None:
        self.calls = 0
        self.poison_calls = 0
        self.failures = failures
        self.error = error or ValueError("cannot categorize payload")

    def process(self, event):
        self.calls += 1
        if event.payload.incident_id == POISON_INCIDENT_ID:
            self.poison_calls += 1
            if self.failures is None or self.poison_calls <= self.failures:
                raise self.error
        return super().process(event)


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def make_consumer(client, repo, processor, **overrides) -> StreamConsumer:
    consumer = StreamConsumer(client, settings(**overrides), processor, repo, clock=lambda: NOW)
    consumer.ensure_group()
    return consumer


def publish(client, envelope=None) -> str:
    return client.xadd(STREAM, make_fields(envelope))


def pending_ids(client) -> list[str]:
    return [p["message_id"] for p in client.xpending_range(STREAM, GROUP, min="-", max="+", count=100)]


def times_delivered(client, entry_id) -> int:
    [row] = client.xpending_range(STREAM, GROUP, min=entry_id, max=entry_id, count=1)
    return row["times_delivered"]


def dead_letters(client) -> list[dict[str, str]]:
    return [fields for _id, fields in client.xrange(DEAD_LETTER)]


def completed_record(envelope) -> InvestigationRecord:
    event = to_incident_created(parse_stream_entry(make_fields(envelope)))
    return InvestigationRecord.completed(PlaceholderInvestigationProcessor().process(event))


# ---- processor failures: retry up to the limit -----------------------------------------------------


def test_processor_failure_is_retried_until_the_limit_then_dead_lettered_and_acked(client, repo):
    processor = PoisonProcessor()
    consumer = make_consumer(client, repo, processor)
    entry_id = publish(client, POISON)

    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.FAILED]
    assert pending_ids(client) == [entry_id]                 # still pending between attempts
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]   # attempt 3 of 3

    assert processor.poison_calls == 3
    assert pending_ids(client) == []                         # acknowledged
    assert not client.exists(consumer.attempts_key(entry_id))
    [dead] = dead_letters(client)
    assert dead == {
        "originalStream": STREAM,
        "originalMessageId": entry_id,
        "eventId": str(POISON_EVENT_ID),
        "eventType": "incident.created",
        "deliveryCount": "3",
        "processingAttempts": "3",
        "failureType": "max-attempts-exceeded",
        "failureReason": "ValueError: cannot categorize payload",
        "failedAt": NOW.isoformat(),
        "consumer": "test-worker",
        "originalFields": dead["originalFields"],
        "investigation": "failed-recorded",
    }
    assert json.loads(dead["originalFields"]) == make_fields(POISON)
    assert consumer.poll_once() == []                        # nothing left to retry


def test_failed_investigation_is_recorded_for_a_known_incident(client, repo):
    consumer = make_consumer(client, repo, PoisonProcessor())
    publish(client, POISON)

    for _ in range(3):
        consumer.poll_once()

    record = repo.rows[POISON_EVENT_ID]
    assert record.status is InvestigationStatus.FAILED
    assert record.incident_id == POISON_INCIDENT_ID
    assert record.summary == "Investigation failed after 3 attempt(s): ValueError: cannot categorize payload"
    assert (record.priority, record.category, record.root_cause, record.confidence) == (None, None, None, None)
    assert record.processor_version == PROCESSOR_NAME


def test_failure_below_the_limit_recovers_and_clears_the_attempt_counter(client, repo):
    consumer = make_consumer(client, repo, PoisonProcessor(failures=2))
    entry_id = publish(client, POISON)

    assert consumer.poll_once() == [Outcome.FAILED]
    assert client.hget(consumer.attempts_key(entry_id), "attempts") == "1"
    assert 0 < client.ttl(consumer.attempts_key(entry_id)) <= ATTEMPTS_TTL_S
    assert client.hget(consumer.attempts_key(entry_id), "last_error") == "ValueError: cannot categorize payload"
    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.PROCESSED]       # 3rd attempt succeeds: no dead-letter

    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.COMPLETED
    assert dead_letters(client) == []
    assert not client.exists(consumer.attempts_key(entry_id))


# ---- delivery count -------------------------------------------------------------------------------


def test_delivery_count_matches_redis_times_delivered(client, repo):
    consumer = make_consumer(client, repo, PoisonProcessor(), max_delivery_attempts=4)
    entry_id = publish(client, POISON)

    for expected in (1, 2, 3):
        consumer.poll_once()
        assert consumer.delivery_count(entry_id) == times_delivered(client, entry_id) == expected
    consumer.poll_once()

    assert dead_letters(client)[0]["deliveryCount"] == "4"
    assert consumer.delivery_count(entry_id) == 0             # no longer pending


def test_invalid_event_is_dead_lettered_immediately_with_metadata(client, repo):
    processor = PoisonProcessor()
    consumer = make_consumer(client, repo, processor)
    entry_id = client.xadd(STREAM, {"eventId": "not-a-uuid", "eventType": "incident.created", "event": "{oops"})

    assert consumer.poll_once() == [Outcome.REJECTED]

    assert processor.calls == 0
    assert pending_ids(client) == []
    [dead] = dead_letters(client)
    assert dead["failureType"] == "invalid-event"
    assert dead["originalMessageId"] == entry_id
    assert (dead["eventId"], dead["eventType"]) == ("not-a-uuid", "incident.created")   # raw values
    assert (dead["deliveryCount"], dead["processingAttempts"]) == ("1", "0")
    assert "not valid JSON" in dead["failureReason"]


def test_unsupported_event_type_is_dead_lettered_immediately(client, repo):
    consumer = make_consumer(client, repo, PoisonProcessor())
    publish(client, make_envelope(eventType="incident.resolved"))

    assert consumer.poll_once() == [Outcome.REJECTED]

    [dead] = dead_letters(client)
    assert dead["failureType"] == "unsupported-event-type"
    assert dead["eventType"] == "incident.resolved"
    assert dead["deliveryCount"] == "1"


# ---- poison events do not block others -------------------------------------------------------------


def test_poison_event_does_not_block_other_events(client, repo):
    consumer = make_consumer(client, repo, PoisonProcessor())
    publish(client, POISON)
    first = new_incident_envelope()
    publish(client, first)

    assert consumer.poll_once() == [Outcome.FAILED, Outcome.PROCESSED]   # good event not held back
    second = new_incident_envelope()
    publish(client, second)
    assert consumer.poll_once() == [Outcome.FAILED, Outcome.PROCESSED]
    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]
    third = new_incident_envelope()
    publish(client, third)
    assert consumer.poll_once() == [Outcome.PROCESSED]                   # after the dead-letter too

    assert pending_ids(client) == []
    for envelope in (first, second, third):
        assert repo.rows[UUID(envelope["eventId"])].status is InvestigationStatus.COMPLETED


# ---- transient dependencies never use up the budget --------------------------------------------------


@pytest.mark.parametrize("failing_call", ["lookup", "save"])
def test_transient_postgres_failure_keeps_retrying_beyond_the_limit(client, repo, failing_call):
    consumer = make_consumer(client, repo, PoisonProcessor(failures=0), max_delivery_attempts=2)
    entry_id = publish(client, POISON)
    outage = {"left": 6}

    def fail_save(record):
        if outage["left"] > 0:
            outage["left"] -= 1
            raise DatabaseUnavailableError("OperationalError: connection refused")

    if failing_call == "lookup":
        repo.unavailable = True
    else:
        repo.on_save = fail_save

    for _ in range(6):                                      # 3x the attempt budget
        with pytest.raises(DatabaseUnavailableError):
            consumer.poll_once()
    assert times_delivered(client, entry_id) == 6            # Redis counts every redelivery ...
    assert int(client.hget(consumer.attempts_key(entry_id), "attempts") or 0) == 0   # ... the budget does not
    assert pending_ids(client) == [entry_id]

    repo.unavailable = False
    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert dead_letters(client) == []
    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.COMPLETED


class FailingRedis:
    """Delegates to a fake client; the named command raises ConnectionError for its first `times` calls."""

    def __init__(self, inner, command: str, times: int):
        self._inner = inner
        self._command = command
        self.left = times

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if name != self._command:
            return attr

        def failing(*args, **kwargs):
            if self.left > 0:
                self.left -= 1
                raise redis.ConnectionError("Connection reset by peer")
            return attr(*args, **kwargs)
        return failing


def test_transient_redis_failure_mid_processing_keeps_retrying_beyond_the_limit(client, repo):
    # pipeline() is what starts an attempt (HINCRBY) and what acknowledges; failing it 5x simulates
    # Redis dropping while an entry is being handled.
    flaky = FailingRedis(client, "pipeline", times=5)
    consumer = StreamConsumer(flaky, settings(max_delivery_attempts=2), PoisonProcessor(failures=0), repo,
                              clock=lambda: NOW)
    consumer.ensure_group()
    entry_id = publish(client, POISON)

    for _ in range(5):
        with pytest.raises(redis.ConnectionError):
            consumer.poll_once()
    assert times_delivered(client, entry_id) == 5
    assert pending_ids(client) == [entry_id]

    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert dead_letters(client) == []
    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.COMPLETED


def test_transient_redis_outage_in_run_loop_keeps_retrying_beyond_the_limit(client, repo):
    """Run loop: Redis down for more polls than the attempt budget; the event is processed afterwards."""
    stop = threading.Event()
    polls = {"n": 0}

    class Outage:
        def __getattr__(self, name):
            return getattr(client, name)

        def xautoclaim(self, *args, **kwargs):
            polls["n"] += 1
            if polls["n"] <= 6:
                raise redis.ConnectionError("Connection refused")
            if polls["n"] >= 8:
                stop.set()
            return client.xautoclaim(*args, **kwargs)

    consumer = StreamConsumer(Outage(), settings(max_delivery_attempts=2), PoisonProcessor(failures=0), repo)
    publish(client, POISON)

    consumer.run(stop)

    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.COMPLETED
    assert dead_letters(client) == []
    assert pending_ids(client) == []


# ---- FAILED never overwrites -----------------------------------------------------------------------


def test_completed_investigation_is_never_overwritten_by_failed(client, repo):
    # The incident already has a COMPLETED investigation from another event (e.g. backfill, earlier copy).
    existing = completed_record(make_envelope(eventId="11111111-1111-4111-8111-111111111111"))
    repo.rows[existing.event_id] = existing
    consumer = make_consumer(client, repo, PoisonProcessor())
    publish(client, POISON)   # different eventId, same incident

    for _ in range(3):
        consumer.poll_once()

    assert repo.rows == {existing.event_id: existing}          # untouched, no FAILED row added
    assert existing.status is InvestigationStatus.COMPLETED
    [dead] = dead_letters(client)
    assert dead["investigation"] == "existing-kept"
    assert pending_ids(client) == []


def test_event_with_completed_investigation_is_acked_without_processing(client, repo):
    processor = PoisonProcessor()
    consumer = make_consumer(client, repo, processor)
    repo.rows[POISON_EVENT_ID] = completed_record(POISON)
    publish(client, POISON)

    assert consumer.poll_once() == [Outcome.DUPLICATE]
    assert processor.calls == 0
    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.COMPLETED


# ---- edge cases ------------------------------------------------------------------------------------


class Crash(BaseException):
    """Stands in for the worker process dying mid-processing (not an Exception, so not handled)."""


def test_worker_crashes_while_processing_count_as_attempts(client, repo):
    processor = PoisonProcessor(error=Crash())
    consumer = make_consumer(client, repo, processor)
    entry_id = publish(client, POISON)

    for _ in range(3):
        with pytest.raises(Crash):
            consumer.poll_once()
    assert processor.poison_calls == 3

    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]   # 4th delivery: not processed again
    assert processor.poison_calls == 3
    [dead] = dead_letters(client)
    assert dead["processingAttempts"] == "3"
    assert dead["deliveryCount"] == "4"
    assert "worker crashed or was killed" in dead["failureReason"]
    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.FAILED
    assert pending_ids(client) == [] and not client.exists(consumer.attempts_key(entry_id))


def test_failed_investigation_not_recorded_when_incident_is_missing(client, repo):
    repo.missing_incidents.add(POISON_INCIDENT_ID)
    consumer = make_consumer(client, repo, PoisonProcessor())
    publish(client, POISON)

    for _ in range(3):
        consumer.poll_once()

    [dead] = dead_letters(client)
    assert dead["investigation"] == "not-recorded"
    assert "does not exist" in dead["failureReason"]
    assert repo.rows == {}
    assert pending_ids(client) == []


def test_database_down_while_recording_failed_keeps_entry_pending_then_gives_up(client, repo):
    processor = PoisonProcessor()
    consumer = make_consumer(client, repo, processor)
    entry_id = publish(client, POISON)
    down = {"once": True}

    def fail_failed_record_once(record):
        if record.status is InvestigationStatus.FAILED and down["once"]:
            down["once"] = False
            raise DatabaseUnavailableError("OperationalError: connection refused")

    repo.on_save = fail_failed_record_once
    consumer.poll_once()
    consumer.poll_once()
    with pytest.raises(DatabaseUnavailableError):
        consumer.poll_once()                                  # 3rd failure, FAILED record not stored
    assert pending_ids(client) == [entry_id]
    assert dead_letters(client) == []

    assert consumer.poll_once() == [Outcome.DEAD_LETTERED]   # straight to give-up, no 4th processing
    assert processor.poison_calls == 3
    assert repo.rows[POISON_EVENT_ID].status is InvestigationStatus.FAILED
    assert dead_letters(client)[0]["processingAttempts"] == "3"


# ---- configuration ---------------------------------------------------------------------------------


def test_max_delivery_attempts_setting():
    assert Settings().max_delivery_attempts == 5
    assert Settings.from_env({"MAX_DELIVERY_ATTEMPTS": "8"}).max_delivery_attempts == 8
    with pytest.raises(ValueError, match="max_delivery_attempts"):
        Settings(max_delivery_attempts=0)
