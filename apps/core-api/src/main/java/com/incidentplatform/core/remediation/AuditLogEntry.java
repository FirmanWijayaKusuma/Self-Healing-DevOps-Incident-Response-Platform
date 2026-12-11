package com.incidentplatform.core.remediation;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

/** One row of the append-only {@code audit_logs} table. */
public record AuditLogEntry(
        long id,
        UUID incidentId,
        String entityType,
        UUID entityId,
        String action,
        String actor,
        Map<String, Object> details,
        Instant createdAt) {
}
