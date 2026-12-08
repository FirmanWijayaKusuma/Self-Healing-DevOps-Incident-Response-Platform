package com.incidentplatform.core.outbox;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.ArgumentMatchers.anyMap;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

import java.time.Clock;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.data.redis.RedisConnectionFailureException;

class OutboxPublisherTest {

    private static final Instant NOW = Instant.parse("2026-12-07T11:00:00Z");

    private OutboxEventRepository repository;
    private EventStreamPublisher streamPublisher;
    private OutboxPublisher publisher;

    @BeforeEach
    void setUp() {
        repository = mock(OutboxEventRepository.class);
        streamPublisher = mock(EventStreamPublisher.class);
        publisher = new OutboxPublisher(repository, streamPublisher, Clock.fixed(NOW, ZoneOffset.UTC), 10);
    }

    @Test
    void successfulPublishMarksRowPublishedWithStreamId() {
        OutboxEvent event = pendingEvent();
        when(repository.lockNextUnpublished(10)).thenReturn(List.of(event));
        when(streamPublisher.publish(eq("incident.created"), anyMap())).thenReturn("1733569200000-0");

        int published = publisher.publishPending();

        assertThat(published).isEqualTo(1);
        assertThat(event.isPublished()).isTrue();
        assertThat(event.getPublishedAt()).isEqualTo(NOW);
        assertThat(event.getStreamMessageId()).isEqualTo("1733569200000-0");
        assertThat(event.getAttempts()).isZero();
        verify(streamPublisher).publish("incident.created", Map.of(
                "eventId", event.getId().toString(),
                "eventType", "incident.created",
                "event", event.getPayload()));
    }

    @Test
    void failedPublishLeavesRowUnpublishedAndStopsBatchForRetry() {
        OutboxEvent first = pendingEvent();
        OutboxEvent second = pendingEvent();
        when(repository.lockNextUnpublished(10)).thenReturn(List.of(first, second));
        when(streamPublisher.publish(anyString(), anyMap()))
                .thenThrow(new RedisConnectionFailureException("Unable to connect to Redis"));

        int published = publisher.publishPending();

        assertThat(published).isZero();
        assertThat(first.isPublished()).isFalse();
        assertThat(first.getStreamMessageId()).isNull();
        assertThat(first.getAttempts()).isEqualTo(1);
        assertThat(first.getLastError()).contains("RedisConnectionFailureException", "Unable to connect");
        // Order is preserved: later rows are not attempted after a failure.
        assertThat(second.getAttempts()).isZero();
        verify(streamPublisher, never()).publish(anyString(), eq(OutboxPublisher.streamFields(second)));
    }

    @Test
    void retryAfterFailurePublishesTheSameRow() {
        OutboxEvent event = pendingEvent();
        when(repository.lockNextUnpublished(10)).thenReturn(List.of(event));
        when(streamPublisher.publish(anyString(), anyMap()))
                .thenThrow(new RedisConnectionFailureException("down"))
                .thenReturn("1733569200001-0");

        publisher.publishPending();
        publisher.publishPending();

        assertThat(event.isPublished()).isTrue();
        assertThat(event.getAttempts()).isEqualTo(1);
        assertThat(event.getLastError()).isNull();
    }

    @Test
    void failedAttemptErrorIsTruncatedToColumnSize() {
        OutboxEvent event = pendingEvent();

        event.recordFailedAttempt("x".repeat(5000));

        assertThat(event.getLastError()).hasSize(OutboxEvent.MAX_ERROR_LENGTH);
    }

    private static OutboxEvent pendingEvent() {
        UUID aggregateId = UUID.randomUUID();
        EventEnvelope envelope = EventEnvelope.create(
                "incident.created", NOW, "incident", aggregateId, Map.of("incidentId", aggregateId));
        return OutboxEvent.pending(envelope, "{\"eventId\":\"" + envelope.eventId() + "\"}");
    }
}
