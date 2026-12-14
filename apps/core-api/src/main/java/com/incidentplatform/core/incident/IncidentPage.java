package com.incidentplatform.core.incident;

import com.incidentplatform.core.investigation.InvestigationStatus;
import java.time.Instant;
import java.util.List;
import java.util.UUID;

/** One page of {@code GET /api/v1/incidents}; {@code nextCursor} is null on the last page. */
public record IncidentPage(List<Item> items, String nextCursor) {

    /** An incident in the list, with the headline of its investigation (null while none is stored). */
    public record Item(
            UUID id,
            String source,
            String serviceName,
            IncidentSeverity severity,
            String title,
            Instant createdAt,
            InvestigationHeadline investigation,
            int pendingProposals) {
    }

    public record InvestigationHeadline(
            InvestigationStatus status,
            String priority,
            String category,
            String processorVersion) {
    }
}
