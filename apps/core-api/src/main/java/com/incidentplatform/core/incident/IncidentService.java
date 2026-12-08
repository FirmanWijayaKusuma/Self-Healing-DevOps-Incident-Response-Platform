package com.incidentplatform.core.incident;

import com.incidentplatform.core.outbox.OutboxEventRecorder;
import java.time.Clock;
import java.time.temporal.ChronoUnit;
import java.util.UUID;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
public class IncidentService {

    private final IncidentRepository repository;
    private final OutboxEventRecorder outbox;
    private final Clock clock;

    public IncidentService(IncidentRepository repository, OutboxEventRecorder outbox, Clock clock) {
        this.repository = repository;
        this.outbox = outbox;
        this.clock = clock;
    }

    /** Persists the incident and its {@code incident.created} outbox event in one transaction. */
    @Transactional
    public Incident create(CreateIncidentRequest request) {
        Incident incident = Incident.open(
                request.source().strip(),
                request.serviceName().strip(),
                request.severity(),
                request.title().strip(),
                request.rawPayload(),
                // PostgreSQL timestamptz keeps microseconds; truncate so the POST response matches later reads.
                clock.instant().truncatedTo(ChronoUnit.MICROS));
        Incident saved = repository.save(incident);
        outbox.record(IncidentEvents.created(saved));
        return saved;
    }

    @Transactional(readOnly = true)
    public Incident get(UUID id) {
        return repository.findById(id).orElseThrow(() -> new IncidentNotFoundException(id));
    }
}
