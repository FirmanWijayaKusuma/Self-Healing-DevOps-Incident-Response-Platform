package com.incidentplatform.core.outbox;

import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.context.annotation.Configuration;
import org.springframework.scheduling.annotation.EnableScheduling;
import org.springframework.scheduling.annotation.Scheduled;

/** Polls the outbox. Disable with {@code incident-platform.outbox.publisher.enabled=false}. */
@Configuration(proxyBeanMethods = false)
@EnableScheduling
@ConditionalOnProperty(
        prefix = "incident-platform.outbox.publisher", name = "enabled", havingValue = "true", matchIfMissing = true)
class OutboxPublishScheduler {

    private final OutboxPublisher publisher;

    OutboxPublishScheduler(OutboxPublisher publisher) {
        this.publisher = publisher;
    }

    @Scheduled(
            initialDelayString = "${incident-platform.outbox.publisher.poll-interval:PT1S}",
            fixedDelayString = "${incident-platform.outbox.publisher.poll-interval:PT1S}")
    void publishPending() {
        publisher.publishPending();
    }
}
