package com.incidentplatform.core.security;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.delete;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.jayway.jsonpath.JsonPath;
import java.sql.Timestamp;
import java.util.ArrayList;
import java.util.EnumSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.stream.Stream;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.web.context.WebApplicationContext;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * Task 006 end to end: real tokens (V7, SHA-256 lookup), the real filter chain and the access matrix. Requests
 * go through a MockMvc without a default token, so a request without a header really is anonymous.
 */
@SpringBootTest
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class SecurityIntegrationTest {

    private static final String INCIDENT_BODY = """
            {"source":"prometheus","serviceName":"checkout","severity":"HIGH","title":"5xx spike",
             "rawPayload":{"alertname":"HighErrorRate"}}""";

    @Autowired
    private WebApplicationContext context;

    @Autowired
    private ApiTokenService service;

    @Autowired
    private TestApiTokens tokens;

    @Autowired
    private JdbcTemplate jdbc;

    private MockMvc mvc;
    private UUID incidentId;
    private UUID executedProposalId;

    /** Endpoints of the matrix and the roles allowed on each (written out, not derived from SecurityConfig). */
    enum Endpoint {
        CREATE_INCIDENT(201, EnumSet.of(ApiRole.INGEST, ApiRole.ADMIN)),
        LIST_INCIDENTS(200, readers()),
        GET_INCIDENT(200, readers()),
        GET_INVESTIGATION(200, readers()),
        LIST_REMEDIATIONS(200, readers()),
        GET_AUDIT_LOG(200, readers()),
        GET_EXECUTION(200, readers()),
        GET_AI_USAGE(200, readers()),
        APPROVE(200, EnumSet.of(ApiRole.APPROVER, ApiRole.ADMIN)),
        REJECT(200, EnumSet.of(ApiRole.APPROVER, ApiRole.ADMIN)),
        GET_ME(200, EnumSet.allOf(ApiRole.class)),
        ALERTMANAGER_WEBHOOK(200, EnumSet.of(ApiRole.INGEST, ApiRole.ADMIN));

        final int allowedStatus;
        final Set<ApiRole> allowed;

        Endpoint(int allowedStatus, Set<ApiRole> allowed) {
            this.allowedStatus = allowedStatus;
            this.allowed = allowed;
        }

        private static Set<ApiRole> readers() {
            return EnumSet.of(ApiRole.VIEWER, ApiRole.APPROVER, ApiRole.ADMIN);
        }
    }

    static Stream<Arguments> matrix() {
        List<Arguments> cases = new ArrayList<>();
        for (Endpoint endpoint : Endpoint.values()) {
            for (ApiRole role : ApiRole.values()) {
                cases.add(Arguments.of(endpoint, role, endpoint.allowed.contains(role) ? endpoint.allowedStatus : 403));
            }
        }
        return cases.stream();
    }

    @BeforeEach
    void setUp() throws Exception {
        mvc = SecurityTestSupport.securedMockMvc(context);
        String body = mvc.perform(post("/api/v1/incidents").header(HttpHeaders.AUTHORIZATION, bearer(ApiRole.ADMIN))
                        .contentType(MediaType.APPLICATION_JSON).content(INCIDENT_BODY))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        incidentId = UUID.fromString(JsonPath.read(body, "$.id"));
        jdbc.update("""
                INSERT INTO investigations (id, incident_id, event_id, status, summary, processor_version)
                VALUES (?, ?, ?, 'COMPLETED', 'Checkout returns 5xx.', 'test')
                """, UUID.randomUUID(), incidentId, UUID.randomUUID());
        executedProposalId = proposal("NOTIFY_ONCALL", "{\"targetService\":\"checkout\"}", "LOW");
        jdbc.update("""
                INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor, result, finished_at)
                VALUES (?, ?, ?, 'SUCCEEDED', 'simulated-v1', '{"simulated":true}'::jsonb, now())
                """, UUID.randomUUID(), executedProposalId, UUID.randomUUID());
    }

    /** A SCALE_UP proposal of this test's incident (one proposal per action type and investigation). */
    private UUID proposal() {
        return proposal("SCALE_UP", "{\"targetService\":\"checkout\",\"replicas\":3}", "MEDIUM");
    }

    private UUID proposal(String actionType, String parameters, String risk) {
        UUID id = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO remediation_proposals
                    (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status,
                     expires_at)
                SELECT ?, ?, i.id, ?, ?::jsonb, ?, 'Proposed by the model.', 'PROPOSED', now() + interval '1 day'
                FROM investigations i WHERE i.incident_id = ?
                """, id, incidentId, actionType, parameters, risk, incidentId);
        return id;
    }

    /** The token of the matrix user of {@code role} ("sec-viewer", "sec-ingest", ...). */
    private String bearer(ApiRole role) {
        return tokens.bearer(username(role), role);
    }

    private static String username(ApiRole role) {
        return "sec-" + role.name().toLowerCase();
    }

    private MockHttpServletRequestBuilder request(Endpoint endpoint) {
        return switch (endpoint) {
            case CREATE_INCIDENT -> post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON)
                    .content(INCIDENT_BODY);
            case LIST_INCIDENTS -> get("/api/v1/incidents").param("limit", "5");
            case GET_INCIDENT -> get("/api/v1/incidents/{id}", incidentId);
            case GET_INVESTIGATION -> get("/api/v1/incidents/{id}/investigation", incidentId);
            case LIST_REMEDIATIONS -> get("/api/v1/incidents/{id}/remediations", incidentId);
            case GET_AUDIT_LOG -> get("/api/v1/incidents/{id}/audit-log", incidentId);
            case GET_EXECUTION -> get("/api/v1/remediations/{id}/execution", executedProposalId);
            case GET_AI_USAGE -> get("/api/v1/ai-usage/summary");
            case APPROVE -> post("/api/v1/remediations/{id}/approve", proposal());
            case REJECT -> post("/api/v1/remediations/{id}/reject", proposal())
                    .contentType(MediaType.APPLICATION_JSON).content("{\"reason\":\"not now\"}");
            case GET_ME -> get("/api/v1/me");
            case ALERTMANAGER_WEBHOOK -> post("/api/v1/alerts/alertmanager").contentType(MediaType.APPLICATION_JSON)
                    .content("{\"version\":\"4\",\"status\":\"firing\",\"alerts\":[]}");
        };
    }

    @ParameterizedTest(name = "{1} {0} -> {2}")
    @MethodSource("matrix")
    void accessMatrix(Endpoint endpoint, ApiRole role, int expected) throws Exception {
        MvcResult result = mvc.perform(request(endpoint).header(HttpHeaders.AUTHORIZATION, bearer(role)))
                .andReturn();

        assertThat(result.getResponse().getStatus()).as("%s %s", role, endpoint).isEqualTo(expected);
        if (expected == 403) {
            assertThat(result.getResponse().getContentType()).startsWith(MediaType.APPLICATION_PROBLEM_JSON_VALUE);
            assertThat(result.getResponse().getContentAsString())
                    .contains("\"title\":\"Forbidden\"", SecurityProblems.FORBIDDEN_DETAIL);
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"GET_INCIDENT", "CREATE_INCIDENT", "APPROVE", "GET_AI_USAGE", "LIST_INCIDENTS", "GET_ME",
            "ALERTMANAGER_WEBHOOK"})
    void missingTokenIs401(String endpoint) throws Exception {
        mvc.perform(request(Endpoint.valueOf(endpoint)))
                .andExpect(status().isUnauthorized())
                .andExpect(header().string(HttpHeaders.WWW_AUTHENTICATE, "Bearer"))
                .andExpect(content().contentTypeCompatibleWith(MediaType.APPLICATION_PROBLEM_JSON))
                .andExpect(jsonPath("$.status").value(401))
                .andExpect(jsonPath("$.title").value("Unauthorized"))
                .andExpect(jsonPath("$.detail").value(SecurityProblems.UNAUTHORIZED_DETAIL));
    }

    @Test
    void everyInvalidTokenGetsTheSame401() throws Exception {
        String revoked = service.create("sec-revoked", ApiRole.ADMIN, "revoked", null, "test").token();
        service.revoke(ApiTokens.prefixOf(revoked), "test");

        String expired = service.create("sec-expired", ApiRole.ADMIN, "expired", 1, "test").token();
        jdbc.update("""
                UPDATE api_tokens SET created_at = now() - interval '2 days', expires_at = now() - interval '1 second'
                WHERE token_hash = ?""", ApiTokens.hash(expired));

        String inactive = service.create("sec-inactive", ApiRole.ADMIN, "inactive", null, "test").token();
        jdbc.update("UPDATE api_users SET active = false, updated_at = now() WHERE username = 'sec-inactive'");

        String unknown = ApiTokens.generate();
        List<String> headers = List.of("Bearer " + unknown, "Bearer " + revoked, "Bearer " + expired,
                "Bearer " + inactive, "Bearer ", "Bearer not-a-token", "Basic YWxpY2U6c2VjcmV0", unknown);

        String uri = "/api/v1/incidents/" + incidentId;
        for (String value : headers) {
            String body = mvc.perform(get(uri).header(HttpHeaders.AUTHORIZATION, value))
                    .andExpect(status().isUnauthorized())
                    .andExpect(header().string(HttpHeaders.WWW_AUTHENTICATE, "Bearer"))
                    .andExpect(jsonPath("$.detail").value(SecurityProblems.UNAUTHORIZED_DETAIL))
                    .andReturn().getResponse().getContentAsString();
            // Same body for "never existed", revoked, expired and inactive: nothing tells them apart.
            assertThat(body).isEqualTo("{\"type\":\"about:blank\",\"title\":\"Unauthorized\",\"status\":401,"
                    + "\"detail\":\"" + SecurityProblems.UNAUTHORIZED_DETAIL + "\",\"instance\":\"" + uri + "\"}");
        }
        // The same tokens worked before they were revoked / expired / deactivated: re-enable one to prove it.
        jdbc.update("UPDATE api_users SET active = true, updated_at = now() WHERE username = 'sec-inactive'");
        mvc.perform(get(uri).header(HttpHeaders.AUTHORIZATION, "Bearer " + inactive)).andExpect(status().isOk());
    }

    @ParameterizedTest
    @ValueSource(strings = {"VIEWER", "INGEST", "APPROVER", "ADMIN"})
    void meReturnsTheTokenUserForEveryRole(String roleName) throws Exception {
        ApiRole role = ApiRole.valueOf(roleName);
        mvc.perform(get("/api/v1/me").header(HttpHeaders.AUTHORIZATION, bearer(role)))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.username").value(username(role)))
                .andExpect(jsonPath("$.role").value(roleName));
    }

    @Test
    void bearerSchemeIsCaseInsensitive() throws Exception {
        String token = tokens.token(username(ApiRole.VIEWER), ApiRole.VIEWER);
        mvc.perform(get("/api/v1/incidents/{id}", incidentId).header(HttpHeaders.AUTHORIZATION, "bearer " + token))
                .andExpect(status().isOk());
    }

    @Test
    void anythingOutsideTheMatrixIsDenied() throws Exception {
        String admin = bearer(ApiRole.ADMIN);
        mvc.perform(delete("/api/v1/incidents/{id}", incidentId).header(HttpHeaders.AUTHORIZATION, admin))
                .andExpect(status().isForbidden());
        mvc.perform(post("/api/v1/incidents/{id}", incidentId).header(HttpHeaders.AUTHORIZATION, admin))
                .andExpect(status().isForbidden());
        mvc.perform(get("/actuator/env").header(HttpHeaders.AUTHORIZATION, admin))
                .andExpect(status().isForbidden());
        mvc.perform(get("/actuator/env")).andExpect(status().isUnauthorized());
        mvc.perform(get("/not-an-api")).andExpect(status().isUnauthorized());
    }

    @Test
    void probesArePublic() throws Exception {
        for (String probe : List.of("/actuator/health/liveness", "/actuator/health/readiness")) {
            mvc.perform(get(probe))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.status").value("UP"));
        }
    }

    @Test
    void healthShowsComponentsOnlyToAdmin() throws Exception {
        mvc.perform(get("/actuator/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("UP"))
                .andExpect(jsonPath("$.components").doesNotExist());
        for (ApiRole role : List.of(ApiRole.VIEWER, ApiRole.INGEST, ApiRole.APPROVER)) {
            mvc.perform(get("/actuator/health").header(HttpHeaders.AUTHORIZATION, bearer(role)))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.status").value("UP"))
                    .andExpect(jsonPath("$.components").doesNotExist());
        }
        mvc.perform(get("/actuator/health").header(HttpHeaders.AUTHORIZATION, bearer(ApiRole.ADMIN)))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.components.db.status").value("UP"))
                .andExpect(jsonPath("$.components.db.details.database").value("PostgreSQL"));
        // An invalid token does not turn the public summary into a 401.
        mvc.perform(get("/actuator/health").header(HttpHeaders.AUTHORIZATION, "Bearer " + ApiTokens.generate()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.components").doesNotExist());
    }

    @Test
    void decisionsAreRecordedAsTheTokenOwner() throws Exception {
        UUID approved = proposal();
        UUID rejected = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW");
        String approver = bearer(ApiRole.APPROVER);

        mvc.perform(post("/api/v1/remediations/{id}/approve", approved).header(HttpHeaders.AUTHORIZATION, approver))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.decidedBy").value("sec-approver"));
        mvc.perform(post("/api/v1/remediations/{id}/reject", rejected).header(HttpHeaders.AUTHORIZATION,
                        bearer(ApiRole.ADMIN)).contentType(MediaType.APPLICATION_JSON).content("{\"reason\":\"no\"}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.decidedBy").value("sec-admin"));

        assertThat(decidedBy(approved)).isEqualTo("sec-approver");
        assertThat(decidedBy(rejected)).isEqualTo("sec-admin");
        assertThat(auditActors(approved)).containsExactly("sec-approver");
        assertThat(auditActors(rejected)).containsExactly("sec-admin");
    }

    @Test
    void actorInTheBodyIsRefusedAndChangesNothing() throws Exception {
        UUID id = proposal();
        mvc.perform(post("/api/v1/remediations/{id}/approve", id).header(HttpHeaders.AUTHORIZATION,
                        bearer(ApiRole.APPROVER)).contentType(MediaType.APPLICATION_JSON)
                        .content("{\"actor\":\"someone-else\"}"))
                .andExpect(status().isBadRequest())
                .andExpect(content().contentTypeCompatibleWith(MediaType.APPLICATION_PROBLEM_JSON))
                .andExpect(jsonPath("$.detail").value(
                        "actor is derived from the API token; remove it from the request body"));

        assertThat(jdbc.queryForObject("SELECT status FROM remediation_proposals WHERE id = ?", String.class, id))
                .isEqualTo("PROPOSED");
        assertThat(auditActors(id)).isEmpty();
    }

    @Test
    void lastUsedAtIsWrittenAtMostOncePerMinute() throws Exception {
        String token = service.create("sec-touch", ApiRole.VIEWER, "touch", null, "test").token();
        String hash = ApiTokens.hash(token);
        assertThat(lastUsed(hash)).isNull();

        useToken(token);
        Timestamp first = lastUsed(hash);
        String rowVersion = xmin(hash);
        assertThat(first).isNotNull();
        useToken(token);
        useToken(token);
        assertThat(lastUsed(hash)).isEqualTo(first);
        assertThat(xmin(hash)).as("no UPDATE of the row within the minute").isEqualTo(rowVersion);

        jdbc.update("UPDATE api_tokens SET last_used_at = now() - interval '50 seconds' WHERE token_hash = ?", hash);
        Timestamp withinTheMinute = lastUsed(hash);
        useToken(token);
        assertThat(lastUsed(hash)).isEqualTo(withinTheMinute);

        jdbc.update("UPDATE api_tokens SET last_used_at = now() - interval '61 seconds' WHERE token_hash = ?", hash);
        Timestamp stale = lastUsed(hash);
        useToken(token);
        assertThat(lastUsed(hash)).isAfter(stale);
    }

    private void useToken(String token) throws Exception {
        mvc.perform(get("/api/v1/incidents/{id}", incidentId).header(HttpHeaders.AUTHORIZATION, "Bearer " + token))
                .andExpect(status().isOk());
    }

    private Timestamp lastUsed(String hash) {
        return jdbc.queryForObject("SELECT last_used_at FROM api_tokens WHERE token_hash = ?", Timestamp.class, hash);
    }

    /** Transaction id that wrote the row's current version: it changes on every UPDATE of the row. */
    private String xmin(String hash) {
        return jdbc.queryForObject("SELECT xmin::text FROM api_tokens WHERE token_hash = ?", String.class, hash);
    }

    private String decidedBy(UUID id) {
        return jdbc.queryForObject("SELECT decided_by FROM remediation_proposals WHERE id = ?", String.class, id);
    }

    private List<String> auditActors(UUID proposalId) {
        return jdbc.queryForList("SELECT actor FROM audit_logs WHERE entity_id = ? ORDER BY created_at", String.class,
                proposalId);
    }
}
