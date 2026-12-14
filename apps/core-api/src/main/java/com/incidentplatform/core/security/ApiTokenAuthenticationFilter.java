package com.incidentplatform.core.security;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import java.io.IOException;
import java.util.Optional;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DataAccessException;
import org.springframework.http.HttpHeaders;
import org.springframework.http.HttpStatus;
import org.springframework.security.authentication.UsernamePasswordAuthenticationToken;
import org.springframework.security.core.context.SecurityContext;
import org.springframework.security.core.context.SecurityContextHolder;
import org.springframework.security.core.context.SecurityContextHolderStrategy;
import org.springframework.web.filter.OncePerRequestFilter;

/**
 * Reads {@code Authorization: Bearer <token>} and, for a valid token, puts its owner ({@link ApiPrincipal}) in the
 * security context for this request only (stateless: nothing is stored in a session). A missing or invalid token
 * leaves the request anonymous; the authorization rules then answer 401 where a token is required, while public
 * endpoints (health probes) still work.
 *
 * <p>The token and the header are never logged, stored in the context (credentials are null) or echoed. Not a
 * Spring bean on purpose, so Spring Boot does not also register it as a plain servlet filter.
 */
final class ApiTokenAuthenticationFilter extends OncePerRequestFilter {

    private static final Logger log = LoggerFactory.getLogger(ApiTokenAuthenticationFilter.class);
    private static final String BEARER = "Bearer ";

    private final ApiTokenAuthenticator authenticator;
    private final SecurityProblems problems;
    private final SecurityContextHolderStrategy contexts = SecurityContextHolder.getContextHolderStrategy();

    ApiTokenAuthenticationFilter(ApiTokenAuthenticator authenticator, SecurityProblems problems) {
        this.authenticator = authenticator;
        this.problems = problems;
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        String header = request.getHeader(HttpHeaders.AUTHORIZATION);
        if (header != null && header.regionMatches(true, 0, BEARER, 0, BEARER.length())) {
            Optional<ApiPrincipal> principal;
            try {
                principal = authenticator.authenticate(header.substring(BEARER.length()).strip());
            } catch (DataAccessException ex) {
                // PostgreSQL unavailable: the token cannot be checked. Not a 401 (the token may well be valid).
                log.warn("API token check failed, database unavailable: {}", ex.getClass().getSimpleName());
                problems.write(request, response, HttpStatus.SERVICE_UNAVAILABLE, "Service Unavailable",
                        "API tokens cannot be checked right now; retry later");
                return;
            }
            principal.ifPresent(this::authenticate);
        }
        chain.doFilter(request, response);
    }

    private void authenticate(ApiPrincipal principal) {
        SecurityContext context = contexts.createEmptyContext();
        context.setAuthentication(
                UsernamePasswordAuthenticationToken.authenticated(principal, null, principal.role().authorities()));
        contexts.setContext(context);
    }
}
