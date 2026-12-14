package com.incidentplatform.core.remediation;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.incidentplatform.core.security.ApiRole;
import com.incidentplatform.core.security.TestApiTokens;
import com.jayway.jsonpath.JsonPath;
import java.sql.Connection;
import java.sql.PreparedStatement;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import javax.sql.DataSource;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.dao.DataAccessException;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;
import org.springframework.test.web.servlet.ResultActions;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * Flyway V5 and the remediation endpoints against real PostgreSQL. Proposals are inserted with plain SQL,
 * the way the Python worker writes them (core-api never creates proposals). Each test uses its own incident.
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class RemediationIntegrationTest {

    private static final String INSERT_PROPOSAL = """
            INSERT INTO remediation_proposals
                (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status,
                 created_at, expires_at)
            VALUES (?, ?, ?, ?, ?::jsonb, ?, ?, 'PROPOSED', now() + ?::interval, now() + ?::interval)
            """;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private TestApiTokens tokens;

    @Autowired
    private JdbcTemplate jdbc;

    @Autowired
    private DataSource dataSource;

    private UUID incidentId;
    private UUID investigationId;

    @BeforeEach
    void createIncidentAndInvestigation() throws Exception {
        String body = mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON).content("""
                        {"source":"prometheus","serviceName":"checkout","severity":"HIGH","title":"5xx spike",
                         "rawPayload":{"alertname":"HighErrorRate"}}"""))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        incidentId = UUID.fromString(JsonPath.read(body, "$.id"));
        investigationId = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO investigations (id, incident_id, event_id, status, summary, processor_version)
                VALUES (?, ?, ?, 'COMPLETED', 'Checkout returns 5xx.', 'litellm:deepseek/deepseek-flash')
                """, investigationId, incidentId, UUID.randomUUID());
    }

    private UUID proposal(String actionType, String parameters, String risk) {
        return proposal(actionType, parameters, risk, "0 seconds", "24 hours");
    }

    private UUID proposal(String actionType, String parameters, String risk, String createdOffset,
            String expiresOffset) {
        UUID id = UUID.randomUUID();
        jdbc.update(INSERT_PROPOSAL, id, incidentId, investigationId, actionType, parameters, risk,
                "Proposed by the model.", createdOffset, expiresOffset);
        return id;
    }

    private UUID restart() {
        return proposal("RESTART_SERVICE", "{\"targetService\":\"checkout\"}", "MEDIUM");
    }

    /** Approve or reject as {@code user}, an APPROVER: the actor comes from the API token, not the body. */
    private ResultActions decide(UUID id, String decision, String user, String body) throws Exception {
        return mockMvc.perform(post("/api/v1/remediations/{id}/" + decision, id)
                .header(HttpHeaders.AUTHORIZATION, tokens.bearer(user, ApiRole.APPROVER))
                .contentType(MediaType.APPLICATION_JSON).content(body));
    }

    private List<Map<String, Object>> auditRows(UUID entityId) {
        return jdbc.queryForList("SELECT action, actor, details::text AS details FROM audit_logs "
                + "WHERE entity_id = ? ORDER BY id", entityId);
    }

    private String storedStatus(UUID id) {
        return jdbc.queryForObject("SELECT status FROM remediation_proposals WHERE id = ?", String.class, id);
    }

    @Test
    void listsProposalsOfTheIncident() throws Exception {
        UUID scale = proposal("SCALE_UP", "{\"targetService\":\"checkout\",\"replicas\":4}", "MEDIUM");
        UUID old = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW", "-2 days", "-1 day");

        mockMvc.perform(get("/api/v1/incidents/{id}/remediations", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.length()").value(2))
                .andExpect(jsonPath("$[0].id").value(old.toString()))
                .andExpect(jsonPath("$[0].status").value("EXPIRED"))  // PROPOSED in the table, but expired
                .andExpect(jsonPath("$[1].id").value(scale.toString()))
                .andExpect(jsonPath("$[1].incidentId").value(incidentId.toString()))
                .andExpect(jsonPath("$[1].investigationId").value(investigationId.toString()))
                .andExpect(jsonPath("$[1].actionType").value("SCALE_UP"))
                .andExpect(jsonPath("$[1].parameters.replicas").value(4))
                .andExpect(jsonPath("$[1].parameters.targetService").value("checkout"))
                .andExpect(jsonPath("$[1].riskLevel").value("MEDIUM"))
                .andExpect(jsonPath("$[1].status").value("PROPOSED"))
                .andExpect(jsonPath("$[1].decidedBy").isEmpty())
                .andExpect(jsonPath("$[1].expiresAt").isNotEmpty());
        assertThat(storedStatus(old)).isEqualTo("PROPOSED");  // reading never writes
    }

    @Test
    void unknownIncidentOrProposalIs404() throws Exception {
        UUID unknown = UUID.randomUUID();
        mockMvc.perform(get("/api/v1/incidents/{id}/remediations", unknown)).andExpect(status().isNotFound());
        mockMvc.perform(get("/api/v1/incidents/{id}/audit-log", unknown)).andExpect(status().isNotFound());
        decide(unknown, "approve", "alice", "{}")
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation proposal not found"));
    }

    @Test
    void approveRecordsTheDecisionAndOneAuditRow() throws Exception {
        UUID id = restart();

        decide(id, "approve", "alice", "{}")
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("APPROVED"))
                .andExpect(jsonPath("$.decidedBy").value("alice"))
                .andExpect(jsonPath("$.decisionReason").isEmpty())
                .andExpect(jsonPath("$.decidedAt").isNotEmpty());

        assertThat(storedStatus(id)).isEqualTo("APPROVED");
        List<Map<String, Object>> audit = auditRows(id);
        assertThat(audit).hasSize(1);
        assertThat(audit.get(0)).containsEntry("action", "APPROVED").containsEntry("actor", "alice");
        assertThat((String) audit.get(0).get("details")).contains("\"actionType\": \"RESTART_SERVICE\"")
                .contains("\"previousStatus\": \"PROPOSED\"").contains("\"reason\": null");

        mockMvc.perform(get("/api/v1/incidents/{id}/audit-log", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.length()").value(1))
                .andExpect(jsonPath("$[0].incidentId").value(incidentId.toString()))
                .andExpect(jsonPath("$[0].entityType").value("REMEDIATION_PROPOSAL"))
                .andExpect(jsonPath("$[0].entityId").value(id.toString()))
                .andExpect(jsonPath("$[0].action").value("APPROVED"))
                .andExpect(jsonPath("$[0].actor").value("alice"))
                .andExpect(jsonPath("$[0].details.riskLevel").value("MEDIUM"))
                .andExpect(jsonPath("$[0].createdAt").isNotEmpty());
    }

    @Test
    void rejectRecordsTheDecisionReasonAndOneAuditRow() throws Exception {
        UUID id = restart();

        decide(id, "reject", "bob", "{\"reason\":\" Restart would drop in-flight payments. \"}")
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("REJECTED"))
                .andExpect(jsonPath("$.decidedBy").value("bob"))
                .andExpect(jsonPath("$.decisionReason").value("Restart would drop in-flight payments."));

        List<Map<String, Object>> audit = auditRows(id);
        assertThat(audit).hasSize(1);
        assertThat(audit.get(0)).containsEntry("action", "REJECTED").containsEntry("actor", "bob");
        assertThat((String) audit.get(0).get("details")).contains("Restart would drop in-flight payments.");
    }

    @Test
    void rejectWithoutReasonIs400AndChangesNothing() throws Exception {
        UUID id = restart();

        decide(id, "reject", "bob", "{}")
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.title").value("Reason required"));
        decide(id, "reject", "bob", "{\"reason\":\"   \"}").andExpect(status().isBadRequest());

        assertThat(storedStatus(id)).isEqualTo("PROPOSED");
        assertThat(auditRows(id)).isEmpty();
    }

    @Test
    void highRiskApprovalNeedsAReason() throws Exception {
        UUID id = proposal("ROLLBACK_DEPLOYMENT", "{\"targetService\":\"checkout\"}", "HIGH");

        decide(id, "approve", "alice", "{}")
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.detail").value("A reason is required to approve the HIGH-risk action "
                        + "ROLLBACK_DEPLOYMENT"));
        assertThat(storedStatus(id)).isEqualTo("PROPOSED");
        assertThat(auditRows(id)).isEmpty();

        decide(id, "approve", "alice", "{\"reason\":\"Errors started with release 42.\"}")
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("APPROVED"))
                .andExpect(jsonPath("$.decisionReason").value("Errors started with release 42."));
        assertThat(auditRows(id)).hasSize(1);
    }

    @Test
    void decidedProposalCannotBeDecidedAgain() throws Exception {
        UUID id = restart();
        decide(id, "approve", "alice", "{}").andExpect(status().isOk());

        decide(id, "reject", "bob", "{\"reason\":\"changed my mind\"}")
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.title").value("Remediation proposal already decided"));
        decide(id, "approve", "bob", "{}").andExpect(status().isConflict());

        assertThat(storedStatus(id)).isEqualTo("APPROVED");
        assertThat(auditRows(id)).extracting(row -> row.get("action")).containsExactly("APPROVED");
    }

    @Test
    void expiredProposalCannotBeApprovedAndIsMarkedExpired() throws Exception {
        UUID id = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW", "-25 hours", "-1 hour");

        decide(id, "approve", "alice", "{}")
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.title").value("Remediation proposal expired"));

        assertThat(storedStatus(id)).isEqualTo("EXPIRED");
        List<Map<String, Object>> audit = auditRows(id);
        assertThat(audit).hasSize(1);
        assertThat(audit.get(0)).containsEntry("action", "EXPIRED").containsEntry("actor", "core-api");
        assertThat((String) audit.get(0).get("details")).contains("\"attemptedBy\": \"alice\"")
                .contains("\"attemptedDecision\": \"APPROVED\"");

        decide(id, "reject", "bob", "{\"reason\":\"too late\"}")
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.title").value("Remediation proposal expired"));
        assertThat(auditRows(id)).hasSize(1);
        mockMvc.perform(get("/api/v1/incidents/{id}/remediations", incidentId))
                .andExpect(jsonPath("$[0].status").value("EXPIRED"))
                .andExpect(jsonPath("$[0].decidedBy").isEmpty());
    }

    @Test
    void concurrentApprovalsOnlyOneWins() throws Exception {
        UUID id = proposal("SCALE_UP", "{\"targetService\":\"checkout\",\"replicas\":3}", "MEDIUM");
        ExecutorService executor = Executors.newFixedThreadPool(2);
        try (Connection lock = dataSource.getConnection()) {
            // Hold the row lock so both requests reach their conditional UPDATE and wait there together.
            lock.setAutoCommit(false);
            try (PreparedStatement select = lock.prepareStatement(
                    "SELECT 1 FROM remediation_proposals WHERE id = ? FOR UPDATE")) {
                select.setObject(1, id);
                select.executeQuery().close();
            }
            Future<MvcResult> alice = executor.submit(() -> decide(id, "approve", "alice", "{}").andReturn());
            Future<MvcResult> bob = executor.submit(() -> decide(id, "approve", "bob", "{}").andReturn());
            awaitUpdatesWaitingForLock(2);
            lock.rollback();

            MvcResult first = alice.get(30, TimeUnit.SECONDS);
            MvcResult second = bob.get(30, TimeUnit.SECONDS);
            List<Integer> statuses = List.of(first.getResponse().getStatus(), second.getResponse().getStatus());
            assertThat(statuses).containsExactlyInAnyOrder(200, 409);

            String winner = first.getResponse().getStatus() == 200 ? "alice" : "bob";
            MvcResult loser = first.getResponse().getStatus() == 200 ? second : first;
            assertThat(loser.getResponse().getContentAsString()).contains("Remediation proposal already decided");
            assertThat(jdbc.queryForObject("SELECT decided_by FROM remediation_proposals WHERE id = ?",
                    String.class, id)).isEqualTo(winner);
            List<Map<String, Object>> audit = auditRows(id);
            assertThat(audit).hasSize(1);
            assertThat(audit.get(0)).containsEntry("action", "APPROVED").containsEntry("actor", winner);
            assertThat(jdbc.queryForObject("SELECT count(*) FROM outbox_events WHERE aggregate_id = ?",
                    Integer.class, id)).isEqualTo(1);  // only the winning approval queues remediation.approved
        } finally {
            executor.shutdownNow();
        }
    }

    private void awaitUpdatesWaitingForLock(int expected) throws InterruptedException {
        Instant deadline = Instant.now().plus(Duration.ofSeconds(15));
        while (Instant.now().isBefore(deadline)) {
            Integer waiting = jdbc.queryForObject("""
                    SELECT count(*) FROM pg_stat_activity
                    WHERE wait_event_type = 'Lock' AND query LIKE 'UPDATE remediation_proposals%'
                    """, Integer.class);
            if (waiting != null && waiting >= expected) {
                return;
            }
            Thread.sleep(20);
        }
        throw new AssertionError("the two approvals did not both reach the conditional UPDATE");
    }

    @Test
    void approvalIsRefusedWhenTheStoredProposalBreaksTheCatalog() throws Exception {
        UUID id = proposal("SCALE_UP", "{\"targetService\":\"payments\",\"replicas\":3}", "MEDIUM");

        decide(id, "approve", "alice", "{}")
                .andExpect(status().isConflict())
                .andExpect(jsonPath("$.title").value("Remediation proposal not valid"))
                .andExpect(jsonPath("$.detail").value(org.hamcrest.Matchers.endsWith(
                        "parameters.targetService must equal the incident's serviceName")));
        assertThat(storedStatus(id)).isEqualTo("PROPOSED");
        assertThat(auditRows(id)).isEmpty();

        decide(id, "reject", "bob", "{\"reason\":\"wrong service\"}").andExpect(status().isOk());
    }

    @Test
    void auditLogIsAppendOnly() throws Exception {
        UUID id = restart();
        decide(id, "approve", "alice", "{}").andExpect(status().isOk());

        assertThatThrownBy(() -> jdbc.update("UPDATE audit_logs SET actor = 'mallory' WHERE entity_id = ?", id))
                .isInstanceOf(DataAccessException.class).rootCause().hasMessageContaining("append-only");
        assertThatThrownBy(() -> jdbc.update("DELETE FROM audit_logs WHERE entity_id = ?", id))
                .isInstanceOf(DataAccessException.class).rootCause().hasMessageContaining("append-only");
        assertThat(auditRows(id)).extracting(row -> row.get("actor")).containsExactly("alice");
    }

    @Test
    void schemaRejectsDuplicatesAndImpossibleValues() {
        restart();
        assertThatThrownBy(this::restart).isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_investigation_action_key");
        assertThatThrownBy(() -> proposal("DROP_DATABASE", "{\"targetService\":\"checkout\"}", "LOW"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_action_type_check");
        assertThatThrownBy(() -> proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "EXTREME"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_risk_level_check");
        assertThatThrownBy(() -> proposal("CLEAR_CACHE", "[\"checkout\"]", "LOW"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_parameters_check");
        assertThatThrownBy(() -> proposal("NOTIFY_ONCALL", "{\"targetService\":\"checkout\"}", "LOW", "0 seconds",
                "-1 hour"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_expires_after_created_check");
        UUID id = proposal("NOTIFY_ONCALL", "{\"targetService\":\"checkout\"}", "LOW");
        assertThatThrownBy(() -> jdbc.update("UPDATE remediation_proposals SET status = 'APPROVED' WHERE id = ?", id))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_decision_check");
        assertThatThrownBy(() -> jdbc.update("UPDATE remediation_proposals SET status = 'DONE' WHERE id = ?", id))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_status_check");
        assertThatThrownBy(() -> jdbc.update("""
                UPDATE remediation_proposals SET status = 'REJECTED', decided_by = 'bob', decided_at = now()
                WHERE id = ?""", id))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_proposals_reject_reason_check");
    }
}
