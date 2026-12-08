from __future__ import annotations

import json
import signal
import threading
from uuid import UUID

import fakeredis
import pytest
import redis
from conftest import FakeInvestigationRepository, make_envelope, make_fields, new_incident_envelope

from agent_worker.config import Settings
from agent_worker.main import build_client, install_signal_handlers
from agent_worker.persistence import DatabaseUnavailableError, InvestigationStatus
from agent_worker.processor import PROCESSOR_NAME, PlaceholderInvestigationProcessor
from agent_worker.redis_consumer import DependencyUnavailableError, Outcome, StreamConsumer

STREAM = "incident.created"
GROUP = "incident-investigators"
EVENT_ID = UUID(make_envelope()["eventId"])


def settings(**overrides) -> Settings:
    defaults = dict(
        consumer_name="test-worker",
        block_ms=1,
        claim_min_idle_ms=0,  # reclaim failed entries immediately so retry is observable in one test
        reconnect_max_attempts=3,
        reconnect_initial_delay_s=0.001,
        reconnect_max_delay_s=0.004,
    )
    return Settings(**{**defaults, **overrides})


class CountingProcessor(PlaceholderInvestigationProcessor):
    def __init__(self, failures: int = 0) -> None:
        self.calls = 0
        self.failures = failures

    def process(self, event):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("simulated processing failure")
        return super().process(event)


@pytest.fixture
def client():
    return fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)


@pytest.fixture
def repo():
    return FakeInvestigationRepository()


def make_consumer(client, repo, processor=None, **overrides) -> StreamConsumer:
    consumer = StreamConsumer(client, settings(**overrides), processor or CountingProcessor(), repo)
    consumer.ensure_group()
    return consumer


def publish(client, envelope=None, fields=None) -> str:
    return client.xadd(STREAM, fields if fields is not None else make_fields(envelope))


def pending_ids(client) -> list[str]:
    return [p["message_id"] for p in client.xpending_range(STREAM, GROUP, min="-", max="+", count=100)]


def dead_letters(client) -> list[dict[str, str]]:
    return [fields for _id, fields in client.xrange("incident.created.dead-letter")]


# ---- group setup / readiness --------------------------------------------------------------------


def test_ensure_group_is_idempotent_and_starts_from_beginning(client, repo):
    publish(client)  # published before the worker existed
    consumer = make_consumer(client, repo)
    consumer.ensure_group()

    assert [g["name"] for g in client.xinfo_groups(STREAM)] == [GROUP]
    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert EVENT_ID in repo.rows


def test_check_ready_requires_migrated_database(client, repo):
    consumer = make_consumer(client, repo)
    repo.ready = False

    with pytest.raises(DatabaseUnavailableError, match="investigations"):
        consumer.check_ready()

    repo.ready = True
    consumer.check_ready()


# ---- success: stored in PostgreSQL before XACK --------------------------------------------------


def test_completed_investigation_is_saved_before_ack(client, repo):
    consumer = make_consumer(client, repo)
    entry_id = publish(client)
    pending_at_save = []
    repo.on_save = lambda record: pending_at_save.extend(pending_ids(client))

    assert consumer.poll_once() == [Outcome.PROCESSED]

    assert pending_at_save == [entry_id], "entry must still be unacknowledged while the row is written"
    assert pending_ids(client) == []
    record = repo.rows[EVENT_ID]
    assert record.status is InvestigationStatus.COMPLETED
    assert record.incident_id == UUID(make_envelope()["aggregateId"])
    assert record.summary == "P2 error-rate incident on 'checkout' from prometheus: 5xx spike"
    assert record.root_cause is None and record.confidence is None
    assert record.recommended_actions
    assert (record.priority, record.category) == ("P2", "error-rate")
    assert record.processor_version == PROCESSOR_NAME
    assert not client.exists(consumer.lock_key(str(EVENT_ID)))


# ---- failures leave the entry pending -----------------------------------------------------------


def test_database_failure_leaves_entry_pending_and_releases_lock(client, repo):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor, claim_min_idle_ms=60_000)
    entry_id = publish(client)
    original_save = repo.save

    def failing_save(record):
        repo.unavailable = True  # PostgreSQL goes away exactly when the investigation is written
        return original_save(record)

    repo.save = failing_save

    with pytest.raises(DatabaseUnavailableError):
        consumer.poll_once()

    assert pending_ids(client) == [entry_id]
    assert repo.rows == {}
    assert not client.exists(consumer.lock_key(str(EVENT_ID))), "lock released so a retry can proceed"


def test_entry_pending_after_database_failure_is_stored_once_database_is_back(client, repo, caplog):
    caplog.set_level("INFO", logger="agent_worker")
    stop = threading.Event()
    consumer = make_consumer(client, repo)
    publish(client)
    repo.unavailable = True
    attempts = []

    original_check = repo.check_ready

    def check_ready_recovering():
        attempts.append(1)
        if len(attempts) >= 3:
            repo.unavailable = False
        original_check()

    repo.check_ready = check_ready_recovering
    original_save = repo.save

    def save_then_stop(record):
        result = original_save(record)
        stop.set()
        return result

    repo.save = save_then_stop

    consumer.run(stop)

    assert EVENT_ID in repo.rows
    assert pending_ids(client) == []
    assert "postgresql unavailable (attempt 1/3)" in caplog.text
    assert "dependencies ready (redis, postgresql)" in caplog.text


def test_failed_processing_leaves_entry_pending_without_investigation(client, repo):
    processor = CountingProcessor(failures=1)
    consumer = make_consumer(client, repo, processor, claim_min_idle_ms=60_000)
    entry_id = publish(client)

    assert consumer.poll_once() == [Outcome.FAILED]

    assert pending_ids(client) == [entry_id]
    assert repo.rows == {}
    assert not client.exists(consumer.lock_key(str(EVENT_ID)))


def test_failed_entry_is_reclaimed_and_retried_until_success(client, repo):
    processor = CountingProcessor(failures=2)
    consumer = make_consumer(client, repo, processor)
    publish(client)

    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.FAILED]
    assert consumer.poll_once() == [Outcome.PROCESSED]

    assert processor.calls == 3
    assert pending_ids(client) == []


def test_pending_entry_of_a_dead_consumer_is_taken_over(client, repo):
    publish(client)
    client.xgroup_create(STREAM, GROUP, id="0")
    client.xreadgroup(GROUP, "crashed-worker", {STREAM: ">"})  # delivered, never acknowledged
    consumer = StreamConsumer(client, settings(), CountingProcessor(), repo)

    assert consumer.poll_once() == [Outcome.PROCESSED]
    assert pending_ids(client) == []


# ---- idempotency (PostgreSQL is the source of truth) --------------------------------------------


def test_duplicate_event_id_creates_one_investigation_and_acks_both_entries(client, repo):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    publish(client)
    publish(client)  # same eventId again, as after a core-api re-publish (at-least-once)

    assert consumer.poll_once() == [Outcome.PROCESSED, Outcome.DUPLICATE]

    assert processor.calls == 1
    assert len(repo.rows) == 1
    assert pending_ids(client) == []


def test_event_already_stored_in_database_is_acked_without_processing(client, repo):
    """E.g. the worker crashed after the INSERT committed but before XACK."""
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    publish(client)
    consumer.poll_once()
    publish(client)

    assert consumer.poll_once() == [Outcome.DUPLICATE]
    assert processor.calls == 1
    assert repo.save_calls == 1


def test_insert_conflict_is_treated_as_duplicate(client, repo):
    """Two consumers raced past exists_for_event; the database constraint decides."""
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    publish(client)
    original_exists = repo.exists_for_event
    repo.exists_for_event = lambda event_id: False  # the race: both saw "not stored yet"
    consumer.poll_once()

    publish(client)
    assert consumer.poll_once() == [Outcome.DUPLICATE]
    assert len(repo.rows) == 1
    assert pending_ids(client) == []
    repo.exists_for_event = original_exists


def test_event_locked_by_another_consumer_stays_pending(client, repo):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor, claim_min_idle_ms=60_000)
    client.set(consumer.lock_key(str(EVENT_ID)), "other-worker", px=60_000)
    publish(client)

    assert consumer.poll_once() == [Outcome.IN_PROGRESS]
    assert processor.calls == 0
    assert len(pending_ids(client)) == 1


def test_different_events_are_each_processed(client, repo):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    for _ in range(3):
        publish(client, new_incident_envelope())

    assert consumer.poll_once() == [Outcome.PROCESSED] * 3
    assert len(repo.rows) == 3


# ---- rejection ----------------------------------------------------------------------------------


def test_unsupported_event_type_is_dead_lettered_and_worker_continues(client, repo):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    publish(client, make_envelope(eventType="incident.resolved"))
    publish(client, new_incident_envelope())

    assert consumer.poll_once() == [Outcome.REJECTED, Outcome.PROCESSED]

    assert processor.calls == 1
    assert pending_ids(client) == []
    [dead] = dead_letters(client)
    assert "unsupported event type 'incident.resolved'" in dead["failureReason"]
    assert dead["failureType"] == "unsupported-event-type"
    assert dead["originalStream"] == STREAM
    assert dead["eventType"] == "incident.resolved"
    assert dead["deliveryCount"] == "1"
    assert json.loads(dead["originalFields"])["eventType"] == "incident.resolved"


@pytest.mark.parametrize(
    "fields",
    [
        {"event": "{broken"},
        {"something": "else"},
        make_fields(make_envelope(eventId="not-a-uuid")),
    ],
)
def test_invalid_entry_is_dead_lettered_not_retried(client, repo, fields):
    processor = CountingProcessor()
    consumer = make_consumer(client, repo, processor)
    publish(client, fields=fields)

    assert consumer.poll_once() == [Outcome.REJECTED]
    assert consumer.poll_once() == []  # not redelivered
    assert processor.calls == 0
    assert pending_ids(client) == []
    assert len(dead_letters(client)) == 1


def test_event_for_incident_missing_in_database_is_dead_lettered(client, repo):
    consumer = make_consumer(client, repo)
    repo.missing_incidents.add(UUID(make_envelope()["aggregateId"]))
    publish(client)

    assert consumer.poll_once() == [Outcome.REJECTED]

    assert pending_ids(client) == []
    [dead] = dead_letters(client)
    assert "does not exist in PostgreSQL" in dead["failureReason"]
    assert dead["failureType"] == "unstorable"
    assert not client.exists(consumer.lock_key(str(EVENT_ID)))


# ---- connection loss / backoff ------------------------------------------------------------------


class FlakyRedis:
    """Delegates to a real (fake) client but fails the first `failures` polls with ConnectionError."""

    def __init__(self, inner, failures: int, stop: threading.Event | None = None, stop_after_polls: int = 0):
        self._inner = inner
        self.failures = failures
        self.polls = 0
        self._stop = stop
        self._stop_after = stop_after_polls

    def xautoclaim(self, *args, **kwargs):
        self.polls += 1
        if self.polls <= self.failures:
            raise redis.ConnectionError("Connection refused")
        if self._stop is not None and self.polls >= self._stop_after:
            self._stop.set()
        return self._inner.xautoclaim(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_client_leaves_reconnects_to_the_worker_loop():
    client = build_client(settings(redis_host="redis.invalid", block_ms=2_000))
    try:
        assert client.get_retry().get_retries() == 0  # no hidden library retries masking an outage
        kwargs = client.connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] > 2  # longer than the XREADGROUP block
        assert kwargs["decode_responses"] is True
    finally:
        client.close()


def test_backoff_is_exponential_and_capped():
    consumer = StreamConsumer(None, settings(reconnect_initial_delay_s=1, reconnect_max_delay_s=5), None, None)
    assert [consumer.backoff_delay(n) for n in range(1, 6)] == [1, 2, 4, 5, 5]


def test_redis_connection_loss_is_retried_and_processing_resumes(client, repo, caplog):
    caplog.set_level("INFO", logger="agent_worker")
    stop = threading.Event()
    flaky = FlakyRedis(client, failures=2, stop=stop, stop_after_polls=3)
    processor = CountingProcessor()
    consumer = make_consumer(flaky, repo, processor)
    publish(client)

    consumer.run(stop)

    assert processor.calls == 1
    assert pending_ids(client) == []
    assert "redis unavailable (attempt 1/3)" in caplog.text
    assert "dependencies restored after 2 failed attempt(s)" in caplog.text


def test_worker_gives_up_after_max_attempts(client, repo):
    flaky = FlakyRedis(client, failures=100)
    consumer = make_consumer(flaky, repo)

    with pytest.raises(DependencyUnavailableError):
        consumer.run(threading.Event())
    assert flaky.polls == 4  # 1 + 3 retries


def test_worker_gives_up_when_database_stays_down(client, repo):
    repo.unavailable = True
    consumer = make_consumer(client, repo)

    with pytest.raises(DependencyUnavailableError):
        consumer.run(threading.Event())


# ---- shutdown -----------------------------------------------------------------------------------


def test_run_returns_when_stop_is_set(client, repo):
    stop = threading.Event()
    stop.set()
    make_consumer(client, repo).run(stop)  # returns immediately instead of polling forever


def test_signal_handler_requests_graceful_stop():
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        stop = threading.Event()
        handler = install_signal_handlers(stop)
        assert signal.getsignal(signal.SIGINT) is handler
        assert signal.getsignal(signal.SIGTERM) is handler

        handler(signal.SIGTERM, None)
        assert stop.is_set()
    finally:
        for sig, original in previous.items():
            signal.signal(sig, original)


def test_shutdown_during_backoff_does_not_wait_for_full_delay(client, repo):
    stop = threading.Event()
    flaky = FlakyRedis(client, failures=100)
    consumer = make_consumer(flaky, repo, reconnect_initial_delay_s=30, reconnect_max_delay_s=30)
    timer = threading.Timer(0.2, stop.set)
    timer.start()
    try:
        consumer.run(stop)  # would block 30s per attempt without the interruptible wait
    finally:
        timer.cancel()
    assert flaky.polls == 1  # first poll failed, then shutdown interrupted the 30 s backoff
