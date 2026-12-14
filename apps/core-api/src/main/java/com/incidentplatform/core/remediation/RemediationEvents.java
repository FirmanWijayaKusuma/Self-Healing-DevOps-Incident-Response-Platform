package com.incidentplatform.core.remediation;

import com.incidentplatform.core.outbox.EventEnvelope;
import java.time.Instant;
import java.util.Map;
import java.util.Objects;
import java.util.UUID;

/**
 * Domain events of the remediation proposal aggregate. The event type is also the Redis stream key
 * (OutboxPublisher), so {@code remediation.approved} goes to its own stream, next to {@code incident.created}.
 */
public final class RemediationEvents {

    public static final String AGGREGATE_TYPE = "remediation_proposal";
    public static final String REMEDIATION_APPROVED = "remediation.approved";

    private RemediationEvents() {
    }

    /** For a proposal that was just APPROVED: {@code decidedBy} and {@code decidedAt} are set. */
    public static EventEnvelope approved(RemediationProposal proposal) {
        Objects.requireNonNull(proposal.decidedAt(), "decidedAt");
        var payload = new RemediationApprovedPayload(
                proposal.id(),
                proposal.incidentId(),
                proposal.actionType(),
                proposal.parameters(),
                proposal.riskLevel(),
                proposal.decidedBy(),
                proposal.decidedAt());
        return EventEnvelope.create(
                REMEDIATION_APPROVED, proposal.decidedAt(), AGGREGATE_TYPE, proposal.id(), payload);
    }

    /**
     * Event schema for {@code remediation.approved}; the eventId is the envelope's. One field per line: the
     * worker's contract test (tests/test_remediation_executor.py) parses this record and compares the names.
     */
    public record RemediationApprovedPayload(
            UUID proposalId,
            UUID incidentId,
            String actionType,
            Map<String, Object> parameters,
            String riskLevel,
            String approvedBy,
            Instant approvedAt) {
    }
}
