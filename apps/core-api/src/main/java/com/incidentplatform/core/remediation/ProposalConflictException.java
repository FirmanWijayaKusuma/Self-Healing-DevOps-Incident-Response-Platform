package com.incidentplatform.core.remediation;

import java.time.Instant;
import java.util.UUID;

/** The proposal cannot be decided (HTTP 409): already decided, expired, or no longer valid for the catalog. */
public class ProposalConflictException extends RuntimeException {

    private final String title;

    private ProposalConflictException(String title, String message) {
        super(message);
        this.title = title;
    }

    static ProposalConflictException alreadyDecided(UUID id, ProposalStatus status) {
        return new ProposalConflictException("Remediation proposal already decided",
                "Remediation proposal " + id + " is " + status + "; only PROPOSED proposals can be decided");
    }

    static ProposalConflictException expired(UUID id, Instant expiresAt) {
        return new ProposalConflictException("Remediation proposal expired",
                "Remediation proposal " + id + " expired at " + expiresAt);
    }

    static ProposalConflictException invalid(UUID id, String problem) {
        return new ProposalConflictException("Remediation proposal not valid",
                "Remediation proposal " + id + " does not match the remediation catalog: " + problem);
    }

    public String title() {
        return title;
    }
}
