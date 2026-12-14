package com.incidentplatform.core.security;

import java.util.Optional;

/** Resolves a bearer token to its owner. Implementations must never log or keep the token. */
public interface ApiTokenAuthenticator {

    /**
     * The owner of {@code token} when the token is valid: known hash, not revoked, not expired, user active.
     * Empty otherwise, whatever the reason, so callers cannot tell a revoked or expired token from an unknown one.
     */
    Optional<ApiPrincipal> authenticate(String token);
}
