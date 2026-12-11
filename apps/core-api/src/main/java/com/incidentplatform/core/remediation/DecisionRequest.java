package com.incidentplatform.core.remediation;

import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;

/**
 * Body of approve / reject. There is no authentication yet: {@code actor} is whatever the caller sends and is
 * only good enough for the demo stage. {@code reason} is required to reject, and to approve a HIGH-risk action.
 */
public record DecisionRequest(
        @NotBlank @Size(max = 100) String actor,
        @Size(max = 2000) String reason) {

    String trimmedActor() {
        return actor.strip();
    }

    /** The reason without surrounding whitespace; null when missing or blank. */
    String trimmedReason() {
        return reason == null || reason.isBlank() ? null : reason.strip();
    }
}
