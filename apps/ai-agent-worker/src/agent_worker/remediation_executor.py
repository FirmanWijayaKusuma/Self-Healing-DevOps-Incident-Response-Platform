"""Consumer of `remediation.approved` (consumer group `remediation-executors`): runs APPROVED remediation actions
with the configured executor: simulated by default, or a real restart through the service's own admin endpoint for
allowlisted services (REMEDIATION_EXECUTOR=hybrid, see agent_worker.executor).

Per stream entry:
  1. invalid envelope/payload -> dead-letter (`remediation.approved.dead-letter`) and XACK, nothing else;
  2. Redis lock per proposal (SET NX PX): a second delivery of the same proposal waits (entry left pending);
  3. one PostgreSQL transaction under the proposal's row lock (execution_store.claim):
       - an execution already SUCCEEDED/FAILED      -> XACK (duplicate event, idempotent);
       - an execution still RUNNING (worker crashed) -> FAILED "interrupted; manual review required" + audit
                                                       EXECUTION_FAILED, XACK; the action is NOT run again;
       - proposal missing, not APPROVED, parameters failing the catalog, or the event not matching the stored
         proposal -> audit EXECUTION_REFUSED, then dead-letter + XACK, no execution;
       - a real restart while the service is in its restart cooldown -> FAILED "restart cooldown active" + audit
         EXECUTION_FAILED, XACK, no execution;
       - otherwise INSERT the RUNNING row + audit EXECUTION_STARTED (the claim), committed BEFORE execution;
  4. run the executor (an exception is a FAILED execution, never a retry);
  5. RUNNING -> SUCCEEDED/FAILED + audit EXECUTION_SUCCEEDED/EXECUTION_FAILED (+ the recovery verification of a
     restart) in one transaction, then XACK.

Redis/PostgreSQL outages (before the claim) leave the entry pending and are retried by the shared run loop
(ReconnectingConsumer) with backoff; the executor is not called. An outage AFTER the executor ran but before
step 5 committed leaves the RUNNING row behind: the redelivery closes it as interrupted (manual review), it does
not run the action a second time.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import redis

from agent_worker.config import Settings
from agent_worker.execution_store import Claim, ClaimKind, ExecutionRepository, StoredProposal
from agent_worker.executor import ExecutionFailedError, ExecutionRequest, ExecutorRouter, RemediationExecutor
from agent_worker.models import (
    InvalidEventError,
    RemediationApprovedEvent,
    UnsupportedEventTypeError,
    parse_stream_entry,
    to_remediation_approved,
)
from agent_worker.redis_consumer import ReconnectingConsumer
from agent_worker.remediation import CATALOG, InvalidProposalError, validate_parameters

log = logging.getLogger(__name__)


class ExecutionOutcome(StrEnum):
    SUCCEEDED = "succeeded"        # executed, SUCCEEDED stored, acknowledged
    FAILED = "failed"              # executed, FAILED stored (executor error), acknowledged
    COOLDOWN = "cooldown"          # service restarted too recently: FAILED stored, acknowledged, not executed
    DUPLICATE = "duplicate"        # the proposal already has a finished execution: acknowledged, not executed
    INTERRUPTED = "interrupted"    # stale RUNNING execution closed as FAILED: acknowledged, not executed
    REJECTED = "rejected"          # invalid event or refused proposal: dead-lettered and acknowledged
    IN_PROGRESS = "in_progress"    # another delivery holds the proposal lock: left pending


def refusal_reason(proposal: StoredProposal | None, event: RemediationApprovedEvent) -> str | None:
    """Why this proposal must not be executed for this event (None = execute). Checked under the row lock."""
    if proposal is None:
        return "proposal does not exist"
    if proposal.status != "APPROVED":
        return f"proposal status is {proposal.status}, not APPROVED"
    sent = event.payload
    mismatched = [name for name, stored, value in (
        ("incidentId", proposal.incident_id, sent.incident_id),
        ("actionType", proposal.action_type, sent.action_type),
        ("parameters", proposal.parameters, sent.parameters),
        ("riskLevel", proposal.risk_level, sent.risk_level),
        ("approvedBy", proposal.decided_by, sent.approved_by),
    ) if stored != value]
    if mismatched:
        return f"event does not match the stored proposal: {', '.join(mismatched)}"
    spec = CATALOG.get(proposal.action_type)
    if spec is None:
        return "actionType is not in the remediation catalog"
    if proposal.risk_level != spec.risk:
        return f"riskLevel {proposal.risk_level} does not match the catalog ({spec.risk})"
    try:
        validate_parameters(proposal.action_type, proposal.parameters, proposal.service_name)
    except InvalidProposalError as exc:
        return f"parameters fail the catalog: {exc}"
    return None


class RemediationExecutionConsumer(ReconnectingConsumer):
    def __init__(
        self,
        client: redis.Redis,
        settings: Settings,
        executor: ExecutorRouter,
        repository: ExecutionRepository,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._redis = client
        # stream_key / consumer_group / dead_letter_stream now name the remediation streams (shared run loop).
        self._settings = settings.for_remediation_executor()
        self._router = executor
        self._repository = repository
        self._clock = clock
        self._ready = False

    @property
    def settings(self) -> Settings:
        return self._settings

    def lock_key(self, proposal_id: str) -> str:
        return f"{self._settings.key_prefix}:remediation-lock:{proposal_id}"

    def check_ready(self) -> None:
        """Readiness: Redis reachable + consumer group present, PostgreSQL reachable + migrated (V10)."""
        self._redis.ping()
        self.ensure_group()
        self._repository.check_ready()

    def poll_once(self) -> list[ExecutionOutcome]:
        """Stale pending entries first (XAUTOCLAIM), then new ones. Returns the outcome per entry."""
        s = self._settings
        outcomes: list[ExecutionOutcome] = []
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

    def handle(self, entry_id: str, fields: Mapping[str, str]) -> ExecutionOutcome:
        """Processes one entry. Raises a Redis/PostgreSQL outage error (entry left pending) to the run loop."""
        try:
            event = to_remediation_approved(parse_stream_entry(fields))
        except InvalidEventError as exc:
            failure_type = "unsupported-event-type" if isinstance(exc, UnsupportedEventTypeError) else "invalid-event"
            self._dead_letter(entry_id, fields, failure_type, str(exc))
            return ExecutionOutcome.REJECTED

        proposal_id, event_id = event.payload.proposal_id, event.envelope.event_id
        lock_key = self.lock_key(str(proposal_id))
        if not self._redis.set(lock_key, self._settings.consumer_name, nx=True,
                               px=self._settings.execution_lock_ttl_ms):
            log.info("proposal is being executed elsewhere, leaving pending proposal_id=%s entry_id=%s",
                     proposal_id, entry_id)
            return ExecutionOutcome.IN_PROGRESS
        try:
            # Chosen from the event; the claim refuses an event that differs from the stored proposal.
            executor = self._router.select(event.payload.action_type, event.payload.parameters)
            claim = self._repository.claim(proposal_id, event_id, executor.name,
                                           lambda proposal: refusal_reason(proposal, event), executor.cooldown_s)
            return self._after_claim(entry_id, fields, event, claim, executor)
        finally:
            self._redis.delete(lock_key)

    def _after_claim(self, entry_id: str, fields: Mapping[str, str], event: RemediationApprovedEvent,
                     claim: Claim, executor: RemediationExecutor) -> ExecutionOutcome:
        proposal_id, event_id = event.payload.proposal_id, event.envelope.event_id
        if claim.kind is ClaimKind.ALREADY_FINISHED:
            self._ack(entry_id)
            log.info("duplicate event acknowledged, execution already %s proposal_id=%s event_id=%s",
                     claim.status or "finished", proposal_id, event_id)
            return ExecutionOutcome.DUPLICATE
        if claim.kind is ClaimKind.INTERRUPTED:
            self._ack(entry_id)
            log.warning("interrupted execution closed as FAILED, not re-run (manual review required) "
                        "proposal_id=%s execution_id=%s event_id=%s", proposal_id, claim.execution_id, event_id)
            return ExecutionOutcome.INTERRUPTED
        if claim.kind is ClaimKind.COOLDOWN:
            self._ack(entry_id)
            log.warning("remediation not executed proposal_id=%s execution_id=%s: %s", proposal_id,
                        claim.execution_id, claim.reason)
            return ExecutionOutcome.COOLDOWN
        if claim.kind is ClaimKind.REFUSED:
            self._dead_letter(entry_id, fields, "execution-refused", claim.reason or "refused", event=event)
            return ExecutionOutcome.REJECTED

        proposal = claim.proposal
        assert proposal is not None and claim.execution_id is not None
        request = ExecutionRequest(proposal_id=proposal.id, incident_id=proposal.incident_id,
                                   action_type=proposal.action_type, parameters=dict(proposal.parameters),
                                   risk_level=proposal.risk_level)
        result, error = self._execute(executor, request)
        finished = self._repository.finish(claim.execution_id, proposal, event_id, executor.name, result, error)
        self._ack(entry_id)
        if not finished:
            log.warning("execution was closed by another delivery before it finished proposal_id=%s "
                        "execution_id=%s", proposal_id, claim.execution_id)
        log.info("remediation executed status=%s action=%s proposal_id=%s execution_id=%s executor=%s",
                 "FAILED" if error is not None else "SUCCEEDED", proposal.action_type, proposal_id,
                 claim.execution_id, executor.name)
        return ExecutionOutcome.FAILED if error is not None else ExecutionOutcome.SUCCEEDED

    @staticmethod
    def _execute(executor: RemediationExecutor,
                 request: ExecutionRequest) -> tuple[dict[str, Any] | None, str | None]:
        """(result, None) or (None, error). Any executor exception is a FAILED execution, never a retry."""
        try:
            return executor.execute(request), None
        except ExecutionFailedError as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001 - an executor bug must not leave the claim RUNNING
            log.exception("executor raised proposal_id=%s", request.proposal_id)
            return None, f"{type(exc).__name__}: {exc}"

    # ---- acknowledgement / dead-letter --------------------------------------------------------

    def _ack(self, entry_id: str) -> None:
        self._redis.xack(self._settings.stream_key, self._settings.consumer_group, entry_id)

    def delivery_count(self, entry_id: str) -> int:
        s = self._settings
        rows = self._redis.xpending_range(s.stream_key, s.consumer_group, min=entry_id, max=entry_id, count=1)
        return int(rows[0]["times_delivered"]) if rows else 0

    def _dead_letter(self, entry_id: str, fields: Mapping[str, str], failure_type: str, reason: str, *,
                     event: RemediationApprovedEvent | None = None) -> None:
        s = self._settings
        dead_letter = {
            "originalStream": s.stream_key,
            "originalMessageId": entry_id,
            "eventId": str(event.envelope.event_id) if event else fields.get("eventId", ""),
            "eventType": event.envelope.event_type if event else fields.get("eventType", ""),
            "proposalId": str(event.payload.proposal_id) if event else "",
            "deliveryCount": str(self.delivery_count(entry_id)),
            "failureType": failure_type,
            "failureReason": reason[:1000],
            "failedAt": self._clock().isoformat(),
            "consumer": s.consumer_name,
            "originalFields": json.dumps(dict(fields)),
        }
        pipe = self._redis.pipeline(transaction=True)
        pipe.xadd(s.dead_letter_stream, dead_letter, maxlen=10_000, approximate=True)
        pipe.xack(s.stream_key, s.consumer_group, entry_id)
        pipe.execute()
        log.error("remediation event dead-lettered type=%s entry_id=%s event_id=%s proposal_id=%s reason=%s",
                  failure_type, entry_id, dead_letter["eventId"], dead_letter["proposalId"] or "-", reason)
