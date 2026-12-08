package com.incidentplatform.core.investigation;

import java.util.UUID;

public class InvestigationNotFoundException extends RuntimeException {

    public InvestigationNotFoundException(UUID incidentId) {
        super("Incident " + incidentId + " has no investigation yet");
    }
}
