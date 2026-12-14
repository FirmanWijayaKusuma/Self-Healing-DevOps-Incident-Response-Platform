package com.incidentplatform.core.incident;

import java.time.Instant;

/**
 * The Alertmanager alert episode an incident came from (Task 008), or none: {@code status} FIRING or RESOLVED,
 * {@code resolvedAt} the alert's endsAt once Alertmanager reports it resolved. Read from {@code alert_receipts}.
 */
public record IncidentAlert(String status, String alertname, String fingerprint, Instant startsAt,
        Instant lastSeenAt, Instant resolvedAt) {
}
