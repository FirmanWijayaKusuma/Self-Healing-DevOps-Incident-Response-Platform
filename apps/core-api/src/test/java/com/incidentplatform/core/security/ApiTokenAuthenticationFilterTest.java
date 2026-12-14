package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;

import jakarta.servlet.FilterChain;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;
import org.springframework.dao.DataAccessResourceFailureException;
import org.springframework.http.HttpHeaders;
import org.springframework.mock.web.MockFilterChain;
import org.springframework.mock.web.MockHttpServletRequest;
import org.springframework.mock.web.MockHttpServletResponse;
import org.springframework.security.core.Authentication;
import org.springframework.security.core.context.SecurityContextHolder;
import tools.jackson.databind.json.JsonMapper;

@ExtendWith(OutputCaptureExtension.class)
class ApiTokenAuthenticationFilterTest {

    private final SecurityProblems problems = new SecurityProblems(JsonMapper.builder().build());

    @AfterEach
    void clearContext() {
        SecurityContextHolder.clearContext();
    }

    private static MockHttpServletRequest request(String authorization) {
        MockHttpServletRequest request = new MockHttpServletRequest("GET", "/api/v1/ai-usage/summary");
        if (authorization != null) {
            request.addHeader(HttpHeaders.AUTHORIZATION, authorization);
        }
        return request;
    }

    @Test
    void validTokenAuthenticatesWithoutKeepingTheToken() throws Exception {
        String token = ApiTokens.generate();
        ApiPrincipal alice = new ApiPrincipal(UUID.randomUUID(), "alice", ApiRole.APPROVER, UUID.randomUUID());
        AtomicReference<Authentication> seen = new AtomicReference<>();
        FilterChain chain = (req, res) -> seen.set(SecurityContextHolder.getContext().getAuthentication());

        new ApiTokenAuthenticationFilter(t -> t.equals(token) ? Optional.of(alice) : Optional.empty(), problems)
                .doFilter(request("Bearer " + token), new MockHttpServletResponse(), chain);

        assertThat(seen.get().getPrincipal()).isEqualTo(alice);
        assertThat(seen.get().getCredentials()).isNull();
        assertThat(seen.get().getAuthorities()).extracting(Object::toString)
                .containsExactly("ROLE_APPROVER", "ROLE_VIEWER");
        assertThat(seen.get().toString()).doesNotContain(token);
    }

    @Test
    void missingOrForeignSchemeStaysAnonymousWithoutALookup() throws Exception {
        for (String header : new String[] {null, "Basic YWxpY2U6c2VjcmV0", "Token abc"}) {
            MockFilterChain chain = new MockFilterChain();
            new ApiTokenAuthenticationFilter(t -> {
                throw new AssertionError("no lookup expected");
            }, problems).doFilter(request(header), new MockHttpServletResponse(), chain);
            assertThat(chain.getRequest()).isNotNull();
            assertThat(SecurityContextHolder.getContext().getAuthentication()).isNull();
        }
    }

    @Test
    void databaseFailureIs503AndLogsNoToken(CapturedOutput output) throws Exception {
        String token = ApiTokens.generate();
        MockHttpServletResponse response = new MockHttpServletResponse();
        MockFilterChain chain = new MockFilterChain();

        new ApiTokenAuthenticationFilter(t -> {
            throw new DataAccessResourceFailureException("connection refused");
        }, problems).doFilter(request("Bearer " + token), response, chain);

        assertThat(response.getStatus()).isEqualTo(503);
        assertThat(response.getContentType()).startsWith("application/problem+json");
        assertThat(response.getContentAsString()).contains("API tokens cannot be checked right now")
                .doesNotContain(token);
        assertThat(chain.getRequest()).as("the request does not go on").isNull();
        assertThat(output.getAll()).contains("database unavailable").doesNotContain(token);
    }
}
