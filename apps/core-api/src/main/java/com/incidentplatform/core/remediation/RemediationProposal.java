package com.incidentplatform.core.remediation;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

/**
 * A remediation proposal as returned by the API. {@code status} is the effective status: a PROPOSED row
 * whose {@code expiresAt} has passed is reported as EXPIRED.
 */
public record RemediationProposal(
        UUID id,
        UUID incidentId,
        UUID investigationId,
        String actionType,
        Map<String, Object> parameters,
        String riskLevel,
        String rationale,
        ProposalStatus status,
        String decidedBy,
        String decisionReason,
        Instant decidedAt,
        Instant expiresAt,
        Instant createdAt,
        Instant updatedAt) {
}
