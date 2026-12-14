package com.incidentplatform.core.remediation;

import java.util.UUID;

/** The proposal exists but has no execution (yet). */
public class RemediationExecutionNotFoundException extends RuntimeException {

    public RemediationExecutionNotFoundException(UUID proposalId) {
        super("Remediation proposal " + proposalId + " has no execution");
    }
}
