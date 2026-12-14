package com.incidentplatform.core.remediation;

import com.fasterxml.jackson.annotation.JsonAnySetter;
import jakarta.validation.constraints.Size;
import java.util.Map;

/**
 * Body of approve / reject: only {@code reason}, required to reject and to approve a HIGH-risk action. The actor is
 * the owner of the API token (Task 006). A body that still sends {@code actor} (even {@code null}) is refused with
 * 400, so an old client cannot believe it decides as someone else. Other unknown fields are ignored, as before.
 */
public record DecisionRequest(
        @Size(max = 2000) String reason,
        @JsonAnySetter Map<String, Object> otherFields) {

    static final String ACTOR_FIELD = "actor";

    public DecisionRequest {
        otherFields = otherFields == null ? Map.of() : otherFields;
    }

    static DecisionRequest empty() {
        return new DecisionRequest(null, Map.of());
    }

    boolean sendsActor() {
        return otherFields.containsKey(ACTOR_FIELD);
    }

    /** The reason without surrounding whitespace; null when missing or blank. */
    String trimmedReason() {
        return reason == null || reason.isBlank() ? null : reason.strip();
    }
}
