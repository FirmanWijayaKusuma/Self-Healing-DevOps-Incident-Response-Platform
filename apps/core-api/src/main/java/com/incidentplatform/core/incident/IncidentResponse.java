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
        Instant createdAt) {

    static IncidentResponse from(Incident incident) {
        return new IncidentResponse(
                incident.getId(),
                incident.getSource(),
                incident.getServiceName(),
                incident.getSeverity(),
                incident.getTitle(),
                incident.getRawPayload(),
                incident.getStatus(),
                incident.getCreatedAt());
    }
}
