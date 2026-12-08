package com.incidentplatform.core.outbox;

import org.springframework.stereotype.Component;
import org.springframework.transaction.annotation.Propagation;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.json.JsonMapper;

/** Writes domain events to the outbox as part of the caller's database transaction. */
@Component
public class OutboxEventRecorder {

    private final OutboxEventRepository repository;
    private final JsonMapper jsonMapper;

    public OutboxEventRecorder(OutboxEventRepository repository, JsonMapper jsonMapper) {
        this.repository = repository;
        this.jsonMapper = jsonMapper;
    }

    /**
     * MANDATORY: recording outside a transaction would break the outbox guarantee (event row and
     * aggregate change committed or rolled back together), so it fails fast instead.
     */
    @Transactional(propagation = Propagation.MANDATORY)
    public OutboxEvent record(EventEnvelope envelope) {
        String json = jsonMapper.writeValueAsString(envelope);
        return repository.save(OutboxEvent.pending(envelope, json));
    }
}
