package com.incidentplatform.core.outbox;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

import com.incidentplatform.core.incident.Incident;
import com.incidentplatform.core.incident.IncidentEvents;
import com.incidentplatform.core.incident.IncidentSeverity;
import java.time.Instant;
import java.util.Map;
import org.junit.jupiter.api.Test;
import tools.jackson.databind.json.JsonMapper;

class OutboxEventRecorderTest {

    private final JsonMapper jsonMapper = JsonMapper.builder().build();

    @Test
    @SuppressWarnings("unchecked")
    void incidentCreatedEventIsStoredAsJsonEnvelope() {
        OutboxEventRepository repository = mock(OutboxEventRepository.class);
        when(repository.save(any(OutboxEvent.class))).thenAnswer(invocation -> invocation.getArgument(0));
        var recorder = new OutboxEventRecorder(repository, jsonMapper);
        Incident incident = Incident.open("prometheus", "checkout", IncidentSeverity.HIGH, "5xx spike",
                Map.of("alertname", "HighErrorRate"), Instant.parse("2026-12-07T10:15:30.123456Z"));

        OutboxEvent row = recorder.record(IncidentEvents.created(incident));

        Map<String, Object> json = jsonMapper.readValue(row.getPayload(), Map.class);
        assertThat(json).containsOnlyKeys(
                "eventId", "eventType", "occurredAt", "aggregateType", "aggregateId", "payload");
        assertThat(json)
                .containsEntry("eventId", row.getId().toString())
                .containsEntry("eventType", "incident.created")
                .containsEntry("occurredAt", "2026-12-07T10:15:30.123456Z")
                .containsEntry("aggregateType", "incident")
                .containsEntry("aggregateId", incident.getId().toString());
        assertThat((Map<String, Object>) json.get("payload"))
                .containsEntry("incidentId", incident.getId().toString())
                .containsEntry("source", "prometheus")
                .containsEntry("serviceName", "checkout")
                .containsEntry("severity", "HIGH")
                .containsEntry("title", "5xx spike")
                .containsEntry("status", "OPEN")
                .containsEntry("createdAt", "2026-12-07T10:15:30.123456Z")
                .containsEntry("rawPayload", Map.of("alertname", "HighErrorRate"));

        assertThat(row.getEventType()).isEqualTo("incident.created");
        assertThat(row.getAggregateId()).isEqualTo(incident.getId());
        assertThat(row.getOccurredAt()).isEqualTo(incident.getCreatedAt());
        assertThat(row.isPublished()).isFalse();
        assertThat(row.getAttempts()).isZero();
    }
}
