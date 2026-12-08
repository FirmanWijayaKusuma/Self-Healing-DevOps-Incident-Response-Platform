package com.incidentplatform.core.incident;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import com.incidentplatform.core.outbox.EventEnvelope;
import com.incidentplatform.core.outbox.OutboxEventRecorder;
import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockito.ArgumentCaptor;

class IncidentServiceTest {

    private static final Instant NOW = Instant.parse("2026-12-07T10:15:30.123456789Z");

    private IncidentRepository repository;
    private OutboxEventRecorder outbox;
    private IncidentService service;

    @BeforeEach
    void setUp() {
        repository = mock(IncidentRepository.class);
        outbox = mock(OutboxEventRecorder.class);
        when(repository.save(any(Incident.class))).thenAnswer(invocation -> invocation.getArgument(0));
        service = new IncidentService(repository, outbox, Clock.fixed(NOW, ZoneOffset.UTC));
    }

    @Test
    void createOpensIncidentWithGeneratedIdAndCurrentTimestamp() {
        var request = new CreateIncidentRequest(
                " prometheus ", " checkout-service ", IncidentSeverity.HIGH, " High error rate ",
                Map.of("alertname", "HighErrorRate"));

        Incident incident = service.create(request);

        assertThat(incident.getId()).isNotNull();
        assertThat(incident.getSource()).isEqualTo("prometheus");
        assertThat(incident.getServiceName()).isEqualTo("checkout-service");
        assertThat(incident.getSeverity()).isEqualTo(IncidentSeverity.HIGH);
        assertThat(incident.getTitle()).isEqualTo("High error rate");
        assertThat(incident.getRawPayload()).containsEntry("alertname", "HighErrorRate");
        assertThat(incident.getStatus()).isEqualTo(IncidentStatus.OPEN);
        assertThat(incident.getCreatedAt()).isEqualTo(Instant.parse("2026-12-07T10:15:30.123456Z"));
    }

    @Test
    void createRecordsIncidentCreatedEventForTheSavedIncident() {
        var request = new CreateIncidentRequest(
                "prometheus", "checkout-service", IncidentSeverity.CRITICAL, "Down", Map.of("k", "v"));

        Incident incident = service.create(request);

        ArgumentCaptor<EventEnvelope> captor = ArgumentCaptor.forClass(EventEnvelope.class);
        verify(outbox).record(captor.capture());
        EventEnvelope event = captor.getValue();
        assertThat(event.eventType()).isEqualTo(IncidentEvents.INCIDENT_CREATED);
        assertThat(event.aggregateType()).isEqualTo(IncidentEvents.AGGREGATE_TYPE);
        assertThat(event.aggregateId()).isEqualTo(incident.getId());
        assertThat(event.occurredAt()).isEqualTo(incident.getCreatedAt());
        assertThat(event.payload()).isInstanceOf(IncidentEvents.IncidentCreatedPayload.class);
    }

    @Test
    void getThrowsWhenIncidentDoesNotExist() {
        UUID id = UUID.randomUUID();
        when(repository.findById(id)).thenReturn(Optional.empty());

        assertThatThrownBy(() -> service.get(id))
                .isInstanceOf(IncidentNotFoundException.class)
                .hasMessageContaining(id.toString());
    }
}
