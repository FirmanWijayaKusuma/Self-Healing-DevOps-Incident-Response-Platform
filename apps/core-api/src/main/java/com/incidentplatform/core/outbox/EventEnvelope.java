package com.incidentplatform.core.outbox;

import java.time.Instant;
import java.util.Objects;
import java.util.UUID;

/**
 * JSON envelope for every published domain event. Serialized once when the event is recorded in the
 * outbox and published to Redis unchanged.
 */
public record EventEnvelope(
        UUID eventId,
        String eventType,
        Instant occurredAt,
        String aggregateType,
        UUID aggregateId,
        Object payload) {

    public EventEnvelope {
        Objects.requireNonNull(eventId, "eventId");
        Objects.requireNonNull(eventType, "eventType");
        Objects.requireNonNull(occurredAt, "occurredAt");
        Objects.requireNonNull(aggregateType, "aggregateType");
        Objects.requireNonNull(aggregateId, "aggregateId");
        Objects.requireNonNull(payload, "payload");
    }

    public static EventEnvelope create(
            String eventType, Instant occurredAt, String aggregateType, UUID aggregateId, Object payload) {
        return new EventEnvelope(UUID.randomUUID(), eventType, occurredAt, aggregateType, aggregateId, payload);
    }
}
