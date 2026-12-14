package com.incidentplatform.core.security;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;

import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcBuilderCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.http.HttpHeaders;

/**
 * Real API tokens for integration tests, created through {@link ApiTokenService} (so through V7 and the real
 * authenticator). The auto-configured MockMvc sends {@link #DEFAULT_ADMIN}'s token on every request unless the
 * request sets its own {@code Authorization} header; per-user tokens come from {@link #bearer}.
 */
@TestConfiguration(proxyBeanMethods = false)
public class TestApiTokens {

    public static final String DEFAULT_ADMIN = "test-admin";

    private final ApiTokenService service;
    private final Map<String, String> tokens = new ConcurrentHashMap<>();

    public TestApiTokens(ApiTokenService service) {
        this.service = service;
    }

    /** {@code Bearer <token>} of {@code username}, created with {@code role} on first use and then reused. */
    public String bearer(String username, ApiRole role) {
        return "Bearer " + token(username, role);
    }

    public String token(String username, ApiRole role) {
        return tokens.computeIfAbsent(username + "/" + role,
                key -> service.create(username, role, "integration tests", null, "test").token());
    }

    @Bean
    MockMvcBuilderCustomizer defaultAdminToken() {
        return builder -> builder.defaultRequest(
                get("/").header(HttpHeaders.AUTHORIZATION, bearer(DEFAULT_ADMIN, ApiRole.ADMIN)));
    }
}
