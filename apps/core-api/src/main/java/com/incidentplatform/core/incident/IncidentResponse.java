package com.incidentplatform.core.incident;

import java.time.Instant;
import java.util.Map;
import java.util.UUID;

public record IncidentResponse(
        UUID id,
        String source,
        String serviceName,
        IncidentSeverity severity,
        String title,
        Map<String, Object> rawPayload,
        IncidentStatus status,
        Instant createdAt,
        IncidentAlert alert) {

    /** Without alert information (POST response: a new incident from the generic endpoint). */
    static IncidentResponse from(Incident incident) {
        return from(incident, null);
    }

    /** {@code alert} is null unless the incident came from an Alertmanager alert (Task 008). */
    static IncidentResponse from(Incident incident, IncidentAlert alert) {
        return new IncidentResponse(
                incident.getId(),
                incident.getSource(),
                incident.getServiceName(),
                incident.getSeverity(),
                incident.getTitle(),
                incident.getRawPayload(),
                incident.getStatus(),
                incident.getCreatedAt(),
                alert);
    }
}
