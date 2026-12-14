package com.incidentplatform.core.incident;

/** A query parameter of {@code GET /api/v1/incidents} is invalid (400). */
public class InvalidIncidentQueryException extends RuntimeException {

    public InvalidIncidentQueryException(String message) {
        super(message);
    }
}
