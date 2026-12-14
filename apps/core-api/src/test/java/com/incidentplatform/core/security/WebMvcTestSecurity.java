package com.incidentplatform.core.security;

import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;

import java.nio.charset.StandardCharsets;
import java.util.Optional;
import java.util.UUID;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcBuilderCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;

/**
 * The real {@link SecurityConfig} for {@code @WebMvcTest} slices, with an in-memory authenticator instead of the
 * database: {@link #bearer} builds a token that names its user and role. MockMvc sends an ADMIN token by default.
 */
@TestConfiguration(proxyBeanMethods = false)
@Import(SecurityConfig.class)
public class WebMvcTestSecurity {

    public static final String DEFAULT_ADMIN = "test-admin";
    private static final String TEST_PREFIX = ApiTokens.PREFIX + "test.";

    /** A token the fake authenticator accepts as {@code username} with {@code role}. */
    public static String bearer(String username, ApiRole role) {
        return "Bearer " + TEST_PREFIX + role.name() + "." + username;
    }

    @Bean
    ApiTokenAuthenticator fakeApiTokenAuthenticator() {
        return token -> {
            if (!token.startsWith(TEST_PREFIX)) {
                return Optional.empty();
            }
            String[] parts = token.substring(TEST_PREFIX.length()).split("\\.", 2);
            if (parts.length != 2) {
                return Optional.empty();
            }
            return ApiRole.parse(parts[0]).map(role -> new ApiPrincipal(
                    UUID.nameUUIDFromBytes(parts[1].getBytes(StandardCharsets.UTF_8)), parts[1], role,
                    UUID.nameUUIDFromBytes(token.getBytes(StandardCharsets.UTF_8))));
        };
    }

    @Bean
    MockMvcBuilderCustomizer defaultAdminToken() {
        return builder -> builder.defaultRequest(
                get("/").header(HttpHeaders.AUTHORIZATION, bearer(DEFAULT_ADMIN, ApiRole.ADMIN)));
    }
}
