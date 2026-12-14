package com.incidentplatform.core.security;

import java.util.UUID;

/**
 * The authenticated caller: the owner of a valid API token. {@code username} is the actor of every decision the
 * request makes (decided_by, audit_logs.actor). Holds no token material.
 */
public record ApiPrincipal(UUID userId, String username, ApiRole role, UUID tokenId) {

    @Override
    public String toString() {
        return username + " (" + role + ")";
    }
}
