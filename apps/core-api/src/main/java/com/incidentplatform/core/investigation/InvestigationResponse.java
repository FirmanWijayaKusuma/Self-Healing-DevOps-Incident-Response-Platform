package com.incidentplatform.core.investigation;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;

public record InvestigationResponse(
        UUID id,
        UUID incidentId,
        UUID eventId,
        InvestigationStatus status,
        String summary,
        String rootCause,
        BigDecimal confidence,
        List<String> recommendedActions,
        String priority,
        String category,
        String processorVersion,
        Map<String, Object> evidence,
        Instant createdAt,
        Instant updatedAt) {

    static InvestigationResponse from(Investigation investigation) {
        return new InvestigationResponse(
                investigation.getId(),
                investigation.getIncidentId(),
                investigation.getEventId(),
                investigation.getStatus(),
                investigation.getSummary(),
                investigation.getRootCause(),
                investigation.getConfidence(),
                investigation.getRecommendedActions(),
                investigation.getPriority(),
                investigation.getCategory(),
                investigation.getProcessorVersion(),
                investigation.getEvidence(),
                investigation.getCreatedAt(),
                investigation.getUpdatedAt());
    }
}
