package com.incidentplatform.core.investigation;

import jakarta.persistence.Column;
import jakarta.persistence.Entity;
import jakarta.persistence.EnumType;
import jakarta.persistence.Enumerated;
import jakarta.persistence.Id;
import jakarta.persistence.Table;
import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.hibernate.annotations.Immutable;
import org.hibernate.annotations.JdbcTypeCode;
import org.hibernate.type.SqlTypes;

/**
 * Investigation written by the Python ai-agent-worker. Read-only here: {@link Immutable} makes
 * Hibernate ignore any change, and {@link InvestigationRepository} exposes no write methods.
 */
@Entity
@Immutable
@Table(name = "investigations")
public class Investigation {

    @Id
    private UUID id;

    @Column(name = "incident_id", nullable = false)
    private UUID incidentId;

    @Column(name = "event_id", nullable = false)
    private UUID eventId;

    @Enumerated(EnumType.STRING)
    @Column(nullable = false, length = 20)
    private InvestigationStatus status;

    @Column(nullable = false, columnDefinition = "text")
    private String summary;

    @Column(name = "root_cause", columnDefinition = "text")
    private String rootCause;

    @Column(precision = 4, scale = 3)
    private BigDecimal confidence;

    @JdbcTypeCode(SqlTypes.JSON)
    @Column(name = "recommended_actions", nullable = false)
    private List<String> recommendedActions;

    @Column(length = 10)
    private String priority;

    @Column(length = 50)
    private String category;

    @Column(name = "processor_version", nullable = false, length = 100)
    private String processorVersion;

    /** Metric snapshot the AI received (V11); null when none was sent. */
    @JdbcTypeCode(SqlTypes.JSON)
    @Column
    private Map<String, Object> evidence;

    @Column(name = "created_at", nullable = false)
    private Instant createdAt;

    @Column(name = "updated_at", nullable = false)
    private Instant updatedAt;

    protected Investigation() {
        // for JPA
    }

    public UUID getId() {
        return id;
    }

    public UUID getIncidentId() {
        return incidentId;
    }

    public UUID getEventId() {
        return eventId;
    }

    public InvestigationStatus getStatus() {
        return status;
    }

    public String getSummary() {
        return summary;
    }

    public String getRootCause() {
        return rootCause;
    }

    public BigDecimal getConfidence() {
        return confidence;
    }

    public List<String> getRecommendedActions() {
        return recommendedActions;
    }

    public String getPriority() {
        return priority;
    }

    public String getCategory() {
        return category;
    }

    public String getProcessorVersion() {
        return processorVersion;
    }

    public Map<String, Object> getEvidence() {
        return evidence;
    }

    public Instant getCreatedAt() {
        return createdAt;
    }

    public Instant getUpdatedAt() {
        return updatedAt;
    }
}
