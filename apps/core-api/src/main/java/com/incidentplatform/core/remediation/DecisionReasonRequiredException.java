package com.incidentplatform.core.remediation;

/** A reject, or the approval of a HIGH-risk action, came without a reason (HTTP 400). */
public class DecisionReasonRequiredException extends RuntimeException {

    public DecisionReasonRequiredException(String message) {
        super(message);
    }
}
