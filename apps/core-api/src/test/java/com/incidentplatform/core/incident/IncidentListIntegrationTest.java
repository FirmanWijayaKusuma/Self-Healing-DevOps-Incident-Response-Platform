package com.incidentplatform.core.incident;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.jayway.jsonpath.JsonPath;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.temporal.ChronoUnit;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Comparator;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * {@code GET /api/v1/incidents} against real PostgreSQL (Flyway V8). Each test uses its own service name, so the
 * other tests' incidents in the shared database do not interfere. The default MockMvc token is ADMIN.
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class IncidentListIntegrationTest {

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private JdbcTemplate jdbc;

    private String service;

    record Row(UUID id, Instant createdAt) {
    }

    @BeforeEach
    void uniqueService() {
        service = "list-" + UUID.randomUUID().toString().substring(0, 8);
    }

    private UUID incident(String severity, Instant createdAt) {
        UUID id = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO incidents (id, source, service_name, severity, title, raw_payload, status, created_at)
                VALUES (?, 'prometheus', ?, ?, ?, '{}'::jsonb, 'OPEN', ?::timestamptz)
                """, id, service, severity, "incident " + id, createdAt.toString());
        return id;
    }

    private UUID investigation(UUID incidentId, String status) {
        UUID id = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO investigations (id, incident_id, event_id, status, summary, priority, category,
                                            processor_version)
                VALUES (?, ?, ?, ?, 'summary', 'P2', 'latency', 'litellm:deepseek/deepseek-flash')
                """, id, incidentId, UUID.randomUUID(), status);
        return id;
    }

    private void proposal(UUID incidentId, UUID investigationId, String actionType, String createdOffset,
            String expiresOffset) {
        jdbc.update("""
                INSERT INTO remediation_proposals
                    (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status,
                     created_at, expires_at)
                VALUES (?, ?, ?, ?, jsonb_build_object('targetService', ?::text), 'LOW', 'r', 'PROPOSED',
                        now() + ?::interval, now() + ?::interval)
                """, UUID.randomUUID(), incidentId, investigationId, actionType, service, createdOffset,
                expiresOffset);
    }

    private String page(MockHttpServletRequestBuilder request) throws Exception {
        return mockMvc.perform(request).andExpect(status().isOk()).andReturn().getResponse().getContentAsString();
    }

    private MockHttpServletRequestBuilder list() {
        return get("/api/v1/incidents").param("serviceName", service);
    }

    @Test
    void pagesAreStableWithTiesAndConcurrentInserts() throws Exception {
        Instant base = Instant.now().minus(1, ChronoUnit.HOURS).truncatedTo(ChronoUnit.MICROS);
        List<Row> rows = new ArrayList<>();
        for (int i = 0; i < 23; i++) {
            // Groups of three share a created_at, so the id tie-break decides the order inside a group.
            Instant createdAt = base.plusSeconds(i / 3);
            rows.add(new Row(incident("HIGH", createdAt), createdAt));
        }
        List<UUID> expected = rows.stream()
                // PostgreSQL orders uuid by its bytes, i.e. like the lowercase string (not like UUID.compareTo).
                .sorted(Comparator.comparing(Row::createdAt).thenComparing(row -> row.id().toString()).reversed())
                .map(Row::id).toList();

        List<UUID> seen = new ArrayList<>();
        String cursor = null;
        int pages = 0;
        do {
            MockHttpServletRequestBuilder request = list().param("limit", "5");
            if (cursor != null) {
                request.param("cursor", cursor);
            }
            String body = page(request);
            List<String> ids = JsonPath.read(body, "$.items[*].id");
            ids.forEach(id -> seen.add(UUID.fromString(id)));
            cursor = JsonPath.read(body, "$.nextCursor");
            pages++;
            if (pages == 2) {
                // A newer incident arriving mid-way must not shift later pages (keyset, not offset).
                incident("HIGH", Instant.now());
            }
        } while (cursor != null);

        assertThat(pages).isEqualTo(5);
        assertThat(new HashSet<>(seen)).hasSize(seen.size());
        assertThat(seen).containsExactlyElementsOf(expected);
    }

    @Test
    void lastFullPageHasNoNextCursorAndDefaultLimitIs20() throws Exception {
        Instant base = Instant.now().minus(1, ChronoUnit.HOURS);
        for (int i = 0; i < 21; i++) {
            incident("LOW", base.plusSeconds(i));
        }
        String first = page(list());
        assertThat(JsonPath.<List<Object>>read(first, "$.items")).hasSize(20);
        String next = JsonPath.read(first, "$.nextCursor");
        assertThat(next).isNotNull().matches("[A-Za-z0-9_-]+");

        String second = page(list().param("cursor", next));
        assertThat(JsonPath.<List<Object>>read(second, "$.items")).hasSize(1);
        assertThat(JsonPath.<Object>read(second, "$.nextCursor")).isNull();

        String exact = page(list().param("limit", "21"));
        assertThat(JsonPath.<Object>read(exact, "$.nextCursor")).isNull();
    }

    @Test
    void itemsCarryTheInvestigationHeadlineAndPendingProposals() throws Exception {
        Instant now = Instant.now();
        UUID completed = incident("CRITICAL", now.minusSeconds(30));
        UUID investigation = investigation(completed, "COMPLETED");
        proposal(completed, investigation, "SCALE_UP", "0 seconds", "1 day");             // pending
        proposal(completed, investigation, "CLEAR_CACHE", "0 seconds", "2 hours");        // pending
        proposal(completed, investigation, "NOTIFY_ONCALL", "-2 days", "-1 day");         // expired: not counted
        proposal(completed, investigation, "RESTART_SERVICE", "-2 days", "-1 second");    // expired: not counted
        jdbc.update("""
                INSERT INTO remediation_proposals
                    (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status,
                     decided_by, decided_at, expires_at)
                VALUES (?, ?, ?, 'ROLLBACK_DEPLOYMENT', jsonb_build_object('targetService', ?::text), 'HIGH', 'r',
                        'APPROVED', 'alice', now(), now() + interval '1 day')
                """, UUID.randomUUID(), completed, investigation, service);                // decided: not counted
        UUID pending = incident("LOW", now.minusSeconds(60));

        String body = page(list());

        assertThat(JsonPath.<List<String>>read(body, "$.items[*].id"))
                .containsExactly(completed.toString(), pending.toString());
        Map<String, Object> first = JsonPath.read(body, "$.items[0]");
        assertThat(first).containsEntry("source", "prometheus").containsEntry("serviceName", service)
                .containsEntry("severity", "CRITICAL").containsEntry("pendingProposals", 2)
                .containsKeys("title", "createdAt").doesNotContainKey("rawPayload");
        assertThat(JsonPath.<Map<String, Object>>read(body, "$.items[0].investigation"))
                .containsExactlyInAnyOrderEntriesOf(Map.of("status", "COMPLETED", "priority", "P2",
                        "category", "latency", "processorVersion", "litellm:deepseek/deepseek-flash"));
        assertThat(JsonPath.<Object>read(body, "$.items[1].investigation")).isNull();
        assertThat(JsonPath.<Integer>read(body, "$.items[1].pendingProposals")).isZero();
    }

    @Test
    void filtersBySeverityServiceAndInvestigationStatus() throws Exception {
        Instant now = Instant.now();
        UUID highCompleted = incident("HIGH", now.minusSeconds(10));
        investigation(highCompleted, "COMPLETED");
        UUID highFailed = incident("HIGH", now.minusSeconds(20));
        investigation(highFailed, "FAILED");
        UUID lowPending = incident("LOW", now.minusSeconds(30));
        UUID highPending = incident("HIGH", now.minusSeconds(40));

        assertThat(ids(list().param("severity", "HIGH")))
                .containsExactly(highCompleted, highFailed, highPending);
        assertThat(ids(list().param("severity", "low"))).containsExactly(lowPending);
        assertThat(ids(list().param("investigationStatus", "COMPLETED"))).containsExactly(highCompleted);
        assertThat(ids(list().param("investigationStatus", "FAILED"))).containsExactly(highFailed);
        assertThat(ids(list().param("investigationStatus", "PENDING"))).containsExactly(lowPending, highPending);
        assertThat(ids(list().param("investigationStatus", "PENDING").param("severity", "HIGH")))
                .containsExactly(highPending);
        assertThat(ids(get("/api/v1/incidents").param("serviceName", service + "-other"))).isEmpty();
    }

    private List<UUID> ids(MockHttpServletRequestBuilder request) throws Exception {
        List<String> ids = JsonPath.read(page(request), "$.items[*].id");
        return ids.stream().map(UUID::fromString).toList();
    }

    @ParameterizedTest
    @ValueSource(strings = {"limit=0", "limit=101", "limit=-1", "limit=abc", "limit=", "severity=URGENT",
            "investigationStatus=RUNNING", "serviceName=", "cursor=not*base64", "cursor=bm9wZQ",
            "cursor=MjAyNi0xMi0xNFQxMDowMDowMFp8bm90LWEtdXVpZA", "cursor="})
    void invalidParametersAre400(String query) throws Exception {
        String[] parts = query.split("=", 2);
        mockMvc.perform(get("/api/v1/incidents").param(parts[0], parts[1]))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.title").value("Invalid query"));
    }

    @Test
    void tamperedCursorIs400ButAWellFormedOneWorks() throws Exception {
        String wellFormed = Base64.getUrlEncoder().withoutPadding().encodeToString(
                (Instant.now() + "|" + UUID.randomUUID()).getBytes(StandardCharsets.UTF_8));
        mockMvc.perform(get("/api/v1/incidents").param("cursor", wellFormed)).andExpect(status().isOk());

        String noId = Base64.getUrlEncoder().withoutPadding().encodeToString(
                Instant.now().toString().getBytes(StandardCharsets.UTF_8));
        mockMvc.perform(get("/api/v1/incidents").param("cursor", noId))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.detail").value("cursor is invalid"));
        mockMvc.perform(get("/api/v1/incidents").param("cursor", "x".repeat(201)))
                .andExpect(status().isBadRequest());
    }
}
