package com.incidentplatform.core.remediation;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

/**
 * The execution of an APPROVED proposal, as stored by the worker's remediation executor (Flyway V6).
 * {@code status} is RUNNING, SUCCEEDED or FAILED; {@code result} is set for SUCCEEDED, {@code error} for FAILED.
 * {@code verification} (V10) says whether the incident's alert resolved afterwards; null when there is none, i.e.
 * for everything but a successful RESTART_SERVICE, and for executions older than V10.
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
        Instant updatedAt,
        Verification verification) {

    /**
     * Recovery verification, written by the worker. {@code status} is PENDING, RECOVERED, NOT_RECOVERED or
     * NOT_APPLICABLE (the incident did not come from an alert); {@code checkedAt} is null until it is decided.
     */
    public record Verification(String status, Instant checkedAt, Map<String, Object> details) {
    }
}
