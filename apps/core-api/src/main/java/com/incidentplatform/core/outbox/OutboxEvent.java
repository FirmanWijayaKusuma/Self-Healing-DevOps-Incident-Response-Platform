package com.incidentplatform.core.outbox;

import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.Id;
import jakarta.persistence.Table;
import java.time.Instant;
import java.util.Objects;
import java.util.UUID;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

@Entity
@Table(name = "outbox_events")
public class OutboxEvent {

    static final int MAX_ERROR_LENGTH = 1000;

    @Id
    private UUID id;

    @Column(name = "aggregate_type", nullable = false, length = 50)
    private String aggregateType;

    @Column(name = "aggregate_id", nullable = false)
    private UUID aggregateId;

    @Column(name = "event_type", nullable = false, length = 100)
    private String eventType;

    @JdbcTypeCode(SqlTypes.JSON)
    @Column(nullable = false)
    private String payload;

    @Column(name = "occurred_at", nullable = false, updatable = false)
    private Instant occurredAt;

    @Column(name = "published_at")
    private Instant publishedAt;

    @Column(name = "stream_message_id", length = 64)
    private String streamMessageId;

    @Column(nullable = false)
    private int attempts;

    @Column(name = "last_error", length = MAX_ERROR_LENGTH)
    private String lastError;

    protected OutboxEvent() {
        // for JPA
    }

    private OutboxEvent(EventEnvelope envelope, String payloadJson) {
        this.id = envelope.eventId();
        this.aggregateType = envelope.aggregateType();
        this.aggregateId = envelope.aggregateId();
        this.eventType = envelope.eventType();
        this.occurredAt = envelope.occurredAt();
        this.payload = Objects.requireNonNull(payloadJson);
    }

    static OutboxEvent pending(EventEnvelope envelope, String payloadJson) {
        return new OutboxEvent(envelope, payloadJson);
    }

    void markPublished(String streamMessageId, Instant publishedAt) {
        this.streamMessageId = Objects.requireNonNull(streamMessageId);
        this.publishedAt = Objects.requireNonNull(publishedAt);
        this.lastError = null;
    }

    void recordFailedAttempt(String error) {
        this.attempts++;
        this.lastError = error == null || error.length() <= MAX_ERROR_LENGTH
                ? error
                : error.substring(0, MAX_ERROR_LENGTH);
    }

    public boolean isPublished() {
        return publishedAt != null;
    }

    public UUID getId() {
        return id;
    }

    public String getAggregateType() {
        return aggregateType;
    }

    public UUID getAggregateId() {
        return aggregateId;
    }

    public String getEventType() {
        return eventType;
    }

    public String getPayload() {
        return payload;
    }

    public Instant getOccurredAt() {
        return occurredAt;
    }

    public Instant getPublishedAt() {
        return publishedAt;
    }

    public String getStreamMessageId() {
        return streamMessageId;
    }

    public int getAttempts() {
        return attempts;
    }

    public String getLastError() {
        return lastError;
    }
}
