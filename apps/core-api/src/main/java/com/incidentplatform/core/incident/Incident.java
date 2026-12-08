package com.incidentplatform.core.incident;

import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.EnumType;
import jakarta.persistence.Enumerated;
import jakarta.persistence.Id;
import jakarta.persistence.Table;
import java.time.Instant;
import java.util.Map;
import java.util.Objects;
import java.util.UUID;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

@Entity
@Table(name = "incidents")
public class Incident {

    @Id
    private UUID id;

    @Column(nullable = false, length = 100)
    private String source;

    @Column(name = "service_name", nullable = false, length = 200)
    private String serviceName;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false, length = 20)
    private IncidentSeverity severity;

    @Column(nullable = false, length = 500)
    private String title;

    @JdbcTypeCode(SqlTypes.JSON)
    @Column(name = "raw_payload", nullable = false)
    private Map<String, Object> rawPayload;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false, length = 20)
    private IncidentStatus status;

    @Column(name = "created_at", nullable = false, updatable = false)
    private Instant createdAt;

    protected Incident() {
        // for JPA
    }

    private Incident(
            UUID id,
            String source,
            String serviceName,
            IncidentSeverity severity,
            String title,
            Map<String, Object> rawPayload,
            IncidentStatus status,
            Instant createdAt) {
        this.id = Objects.requireNonNull(id);
        this.source = Objects.requireNonNull(source);
        this.serviceName = Objects.requireNonNull(serviceName);
        this.severity = Objects.requireNonNull(severity);
        this.title = Objects.requireNonNull(title);
        this.rawPayload = Objects.requireNonNull(rawPayload);
        this.status = Objects.requireNonNull(status);
        this.createdAt = Objects.requireNonNull(createdAt);
    }

    /** Creates a newly received incident in the OPEN state. */
    public static Incident open(
            String source,
            String serviceName,
            IncidentSeverity severity,
            String title,
            Map<String, Object> rawPayload,
            Instant createdAt) {
        return new Incident(
                UUID.randomUUID(),
                source,
                serviceName,
                severity,
                title,
                rawPayload,
                IncidentStatus.OPEN,
                createdAt);
    }

    public UUID getId() {
        return id;
    }

    public String getSource() {
        return source;
    }

    public String getServiceName() {
        return serviceName;
    }

    public IncidentSeverity getSeverity() {
        return severity;
    }

    public String getTitle() {
        return title;
    }

    public Map<String, Object> getRawPayload() {
        return rawPayload;
    }

    public IncidentStatus getStatus() {
        return status;
    }

    public Instant getCreatedAt() {
        return createdAt;
    }
}
