package com.incidentplatform.core.remediation;

import java.util.UUID;

public class RemediationProposalNotFoundException extends RuntimeException {

    public RemediationProposalNotFoundException(UUID id) {
        super("Remediation proposal " + id + " was not found");
    }
}
