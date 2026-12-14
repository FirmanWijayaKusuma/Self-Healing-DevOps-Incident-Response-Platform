package com.incidentplatform.core.security;

import java.util.List;
import java.util.Locale;
import java.util.Optional;
import org.springframework.security.core.GrantedAuthority;
import org.springframework.security.core.authority.SimpleGrantedAuthority;

/**
 * Roles of API users (api_users.role). Hierarchy: ADMIN > APPROVER > VIEWER, so an ADMIN may do what an
 * APPROVER may, and an APPROVER what a VIEWER may. INGEST stands apart: it may only create incidents. ADMIN may
 * create incidents too (see SecurityConfig). The hierarchy is applied by granting every reachable role.
 */
public enum ApiRole {
    VIEWER,
    INGEST,
    APPROVER,
    ADMIN;

    /** Spring Security authorities of this role, including the roles below it in the hierarchy. */
    public List<GrantedAuthority> authorities() {
        List<ApiRole> reachable = switch (this) {
            case ADMIN -> List.of(ADMIN, APPROVER, VIEWER);
            case APPROVER -> List.of(APPROVER, VIEWER);
            case VIEWER -> List.of(VIEWER);
            case INGEST -> List.of(INGEST);
        };
        return reachable.stream().<GrantedAuthority>map(role -> new SimpleGrantedAuthority("ROLE_" + role.name()))
                .toList();
    }

    public static Optional<ApiRole> parse(String value) {
        if (value == null) {
            return Optional.empty();
        }
        try {
            return Optional.of(valueOf(value.strip().toUpperCase(Locale.ROOT)));
        } catch (IllegalArgumentException ex) {
            return Optional.empty();
        }
    }
}
