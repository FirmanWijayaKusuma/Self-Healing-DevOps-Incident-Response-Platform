package com.incidentplatform.core.incident;

import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Size;
import java.util.Map;

public record CreateIncidentRequest(
        @NotBlank @Size(max = 100) String source,
        @NotBlank @Size(max = 200) String serviceName,
        @NotNull IncidentSeverity severity,
        @NotBlank @Size(max = 500) String title,
        @NotNull Map<String, Object> rawPayload) {
}
