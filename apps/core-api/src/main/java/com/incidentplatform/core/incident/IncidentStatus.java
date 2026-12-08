package com.incidentplatform.core.incident;

/** Lifecycle state of an incident. Only OPEN is assigned in the first slice. */
public enum IncidentStatus {
    OPEN,
    ACKNOWLEDGED,
    RESOLVED
}
