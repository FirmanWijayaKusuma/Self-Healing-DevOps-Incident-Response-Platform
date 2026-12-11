package com.incidentplatform.core.aiusage;

/** The requested summary window is malformed, inverted, or too long. Answered with HTTP 400. */
public class InvalidUsageWindowException extends RuntimeException {

    public InvalidUsageWindowException(String message) {
        super(message);
    }
}
