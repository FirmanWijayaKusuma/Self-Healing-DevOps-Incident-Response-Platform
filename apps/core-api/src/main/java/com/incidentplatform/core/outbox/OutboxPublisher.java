package com.incidentplatform.core.outbox;

import java.time.Clock;
import java.util.List;
import java.util.Map;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Transactional;

/**
 * Moves unpublished outbox rows to Redis Streams. Delivery is at-least-once: a row is marked
 * published only after Redis acknowledged the XADD, so a crash between the two re-publishes the
 * event and consumers must de-duplicate by {@code eventId}.
 */
@Component
public class OutboxPublisher {

    private static final Logger log = LoggerFactory.getLogger(OutboxPublisher.class);

    private final OutboxEventRepository repository;
    private final EventStreamPublisher streamPublisher;
    private final Clock clock;
    private final int batchSize;

    public OutboxPublisher(
            OutboxEventRepository repository,
            EventStreamPublisher streamPublisher,
            Clock clock,
            @Value("${incident-platform.outbox.publisher.batch-size:100}") int batchSize) {
        this.repository = repository;
        this.streamPublisher = streamPublisher;
        this.clock = clock;
        this.batchSize = batchSize;
    }

    /**
     * Publishes one batch in occurrence order and returns how many rows were published. Stops at
     * the first failure: the failed row stays unpublished with its attempt recorded, and it and
     * every later row are retried on the next run.
     */
    @Transactional
    public int publishPending() {
        List<OutboxEvent> batch = repository.lockNextUnpublished(batchSize);
        int published = 0;
        for (OutboxEvent event : batch) {
            try {
                String messageId = streamPublisher.publish(event.getEventType(), streamFields(event));
                event.markPublished(messageId, clock.instant());
                published++;
            } catch (RuntimeException ex) {
                event.recordFailedAttempt(ex.getClass().getSimpleName() + ": " + ex.getMessage());
                log.warn("Publishing outbox event {} ({}) failed on attempt {}; will retry",
                        event.getId(), event.getEventType(), event.getAttempts(), ex);
                break;
            }
        }
        return published;
    }

    static Map<String, String> streamFields(OutboxEvent event) {
        return Map.of(
                "eventId", event.getId().toString(),
                "eventType", event.getEventType(),
                "event", event.getPayload());
    }
}
