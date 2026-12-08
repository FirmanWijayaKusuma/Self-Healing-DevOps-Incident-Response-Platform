package com.incidentplatform.core.incident;

import com.incidentplatform.core.outbox.EventEnvelope;
import java.time.Instant;
import java.util.Map;
import java.util.UUID;

/** Domain events emitted by the incident aggregate. */
public final class IncidentEvents {

    public static final String AGGREGATE_TYPE = "incident";
    public static final String INCIDENT_CREATED = "incident.created";

    private IncidentEvents() {
    }

    public static EventEnvelope created(Incident incident) {
        var payload = new IncidentCreatedPayload(
                incident.getId(),
                incident.getSource(),
                incident.getServiceName(),
                incident.getSeverity(),
                incident.getTitle(),
                incident.getStatus(),
                incident.getCreatedAt(),
                incident.getRawPayload());
        return EventEnvelope.create(
                INCIDENT_CREATED, incident.getCreatedAt(), AGGREGATE_TYPE, incident.getId(), payload);
    }

    /** Event schema for {@code incident.created}; kept separate from the HTTP response on purpose. */
    public record IncidentCreatedPayload(
            UUID incidentId,
            String source,
            String serviceName,
            IncidentSeverity severity,
            String title,
            IncidentStatus status,
            Instant createdAt,
            Map<String, Object> rawPayload) {
    }
}
