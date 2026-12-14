package com.incidentplatform.core.remediation;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

/**
 * The execution of an APPROVED proposal, as stored by the worker's remediation executor (Flyway V6).
 * {@code status} is RUNNING, SUCCEEDED or FAILED; {@code result} is set for SUCCEEDED, {@code error} for FAILED.
 */
public record RemediationExecution(
        UUID id,
        UUID proposalId,
        UUID eventId,
        String status,
        String executor,
        Map<String, Object> result,
        String error,
        Instant startedAt,
        Instant finishedAt,
        Instant createdAt,
        Instant updatedAt) {
}
