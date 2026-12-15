package com.incidentplatform.core.remediation;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.hamcrest.Matchers.nullValue;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.incidentplatform.core.outbox.OutboxPublisher;
import com.incidentplatform.core.security.ApiRole;
import com.incidentplatform.core.security.TestApiTokens;
import com.jayway.jsonpath.JsonPath;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.data.domain.Range;
import org.springframework.data.redis.connection.stream.MapRecord;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.testcontainers.junit.jupiter.Testcontainers;
import tools.jackson.databind.json.JsonMapper;

/**
 * Task 005b against real PostgreSQL and Redis: an approval writes exactly one remediation.approved outbox event
 * (reject and expiry write none), the publisher sends it to its own stream without touching incident.created,
 * Flyway V6 (remediation_executions) and the read-only execution endpoint. Executions are inserted with plain
 * SQL, the way the worker's executor writes them (core-api never executes anything).
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class RemediationExecutionIntegrationTest {

    private static final String INSERT_EXECUTION = """
            INSERT INTO remediation_executions (id, proposal_id, event_id, status, executor, result, error, finished_at)
            VALUES (?, ?, ?, ?, 'simulated-v1', ?::jsonb, ?, CASE WHEN ? = 'RUNNING' THEN NULL ELSE now() END)
            """;

    private static final String INSERT_VERIFICATION = """
            INSERT INTO remediation_verifications (id, execution_id, incident_id, status, deadline_at)
            VALUES (?, ?, ?, ?, now() + interval '5 minutes')
            """;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private TestApiTokens tokens;

    @Autowired
    private JdbcTemplate jdbc;

    @Autowired
    private OutboxPublisher publisher;

    @Autowired
    private StringRedisTemplate redis;

    @Autowired
    private JsonMapper json;

    private UUID incidentId;
    private UUID investigationId;

    @BeforeEach
    void createIncidentAndInvestigation() throws Exception {
        String body = mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON).content("""
                        {"source":"prometheus","serviceName":"checkout","severity":"HIGH","title":"OOMKilled",
                         "rawPayload":{"alertname":"KubePodCrashLooping"}}"""))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        incidentId = UUID.fromString(JsonPath.read(body, "$.id"));
        investigationId = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO investigations (id, incident_id, event_id, status, summary, processor_version)
                VALUES (?, ?, ?, 'COMPLETED', 'Pods run out of memory.', 'litellm:deepseek/deepseek-flash')
                """, investigationId, incidentId, UUID.randomUUID());
    }

    private UUID proposal(String actionType, String parameters, String risk, String expiresOffset) {
        UUID id = UUID.randomUUID();
        jdbc.update("""
                INSERT INTO remediation_proposals
                    (id, incident_id, investigation_id, action_type, parameters, risk_level, rationale, status,
                     created_at, expires_at)
                VALUES (?, ?, ?, ?, ?::jsonb, ?, 'Proposed by the model.', 'PROPOSED',
                        least(now(), now() + ?::interval - interval '1 hour'), now() + ?::interval)
                """, id, incidentId, investigationId, actionType, parameters, risk, expiresOffset, expiresOffset);
        return id;
    }

    /** Approve or reject as {@code user}, an APPROVER: the actor comes from the API token, not the body. */
    private ResultActions decide(UUID id, String decision, String user, String body) throws Exception {
        return mockMvc.perform(post("/api/v1/remediations/{id}/" + decision, id)
                .header(HttpHeaders.AUTHORIZATION, tokens.bearer(user, ApiRole.APPROVER))
                .contentType(MediaType.APPLICATION_JSON).content(body));
    }

    private List<Map<String, Object>> outboxRows(UUID proposalId) {
        return jdbc.queryForList("""
                SELECT id, event_type, aggregate_type, payload::text AS payload, published_at
                FROM outbox_events WHERE aggregate_id = ?""", proposalId);
    }

    @Test
    @SuppressWarnings("unchecked")
    void approvalWritesExactlyOneRemediationApprovedOutboxEvent() throws Exception {
        UUID id = proposal("SCALE_UP", "{\"targetService\":\"checkout\",\"replicas\":4}", "MEDIUM", "24 hours");

        decide(id, "approve", "alice", "{}").andExpect(status().isOk());
        decide(id, "approve", "bob", "{}").andExpect(status().isConflict());
        decide(id, "reject", "bob", "{\"reason\":\"too late\"}").andExpect(status().isConflict());

        List<Map<String, Object>> rows = outboxRows(id);
        assertThat(rows).hasSize(1);
        assertThat(rows.getFirst())
                .containsEntry("event_type", "remediation.approved")
                .containsEntry("aggregate_type", "remediation_proposal");
        assertThat(rows.getFirst().get("published_at")).isNull();

        Map<String, Object> envelope = json.readValue((String) rows.getFirst().get("payload"), Map.class);
        assertThat(envelope)
                .containsEntry("eventId", rows.getFirst().get("id").toString())
                .containsEntry("eventType", "remediation.approved")
                .containsEntry("aggregateId", id.toString());
        Map<String, Object> payload = (Map<String, Object>) envelope.get("payload");
        String decidedAt = jdbc.queryForObject(
                "SELECT to_char(decided_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') FROM remediation_proposals"
                        + " WHERE id = ?", String.class, id);
        assertThat(payload)
                .containsOnlyKeys("proposalId", "incidentId", "actionType", "parameters", "riskLevel", "approvedBy",
                        "approvedAt")
                .containsEntry("proposalId", id.toString())
                .containsEntry("incidentId", incidentId.toString())
                .containsEntry("actionType", "SCALE_UP")
                .containsEntry("parameters", Map.of("targetService", "checkout", "replicas", 4))
                .containsEntry("riskLevel", "MEDIUM")
                .containsEntry("approvedBy", "alice");
        assertThat((String) payload.get("approvedAt")).startsWith(decidedAt).endsWith("Z");
        assertThat((String) envelope.get("occurredAt")).isEqualTo(payload.get("approvedAt"));
    }

    @Test
    void rejectionWritesNoEvent() throws Exception {
        UUID id = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW", "24 hours");

        decide(id, "reject", "bob", "{\"reason\":\"cache is fine\"}").andExpect(status().isOk());

        assertThat(outboxRows(id)).isEmpty();
    }

    @Test
    void expiryAndRefusedApprovalsWriteNoEvent() throws Exception {
        UUID expired = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW", "-1 hour");
        UUID highRisk = proposal("ROLLBACK_DEPLOYMENT", "{\"targetService\":\"checkout\"}", "HIGH", "24 hours");
        UUID wrongService = proposal("RESTART_SERVICE", "{\"targetService\":\"payments\"}", "MEDIUM", "24 hours");

        decide(expired, "approve", "alice", "{}").andExpect(status().isConflict());
        decide(highRisk, "approve", "alice", "{}").andExpect(status().isBadRequest());
        decide(wrongService, "approve", "alice", "{}").andExpect(status().isConflict());

        assertThat(jdbc.queryForObject("SELECT status FROM remediation_proposals WHERE id = ?", String.class, expired))
                .isEqualTo("EXPIRED");
        assertThat(outboxRows(expired)).isEmpty();
        assertThat(outboxRows(highRisk)).isEmpty();
        assertThat(outboxRows(wrongService)).isEmpty();
    }

    @Test
    void publisherSendsTheEventToItsOwnStreamAndLeavesIncidentCreatedAlone() throws Exception {
        publisher.publishPending();  // earlier tests' events, so this test sees only its own
        Long incidentEntriesBefore = redis.opsForStream().size("incident.created");
        UUID secondIncident = createIncident("payments");
        UUID id = proposal("ROLLBACK_DEPLOYMENT", "{\"targetService\":\"checkout\"}", "HIGH", "24 hours");
        decide(id, "approve", "alice", "{\"reason\":\"Errors started with v2.14.0.\"}")
                .andExpect(status().isOk());

        publisher.publishPending();

        Map<String, Object> row = jdbc.queryForMap(
                "SELECT id, stream_message_id, published_at FROM outbox_events WHERE aggregate_id = ?", id);
        assertThat(row.get("published_at")).isNotNull();
        String entryId = (String) row.get("stream_message_id");
        List<MapRecord<String, Object, Object>> entries =
                redis.opsForStream().range("remediation.approved", Range.closed(entryId, entryId));
        assertThat(entries).hasSize(1);
        assertThat(entries.getFirst().getValue())
                .containsEntry("eventId", row.get("id").toString())
                .containsEntry("eventType", "remediation.approved")
                .containsKey("event");

        // incident.created got exactly the new incident's event (format unchanged), never a remediation event.
        assertThat(redis.opsForStream().size("incident.created")).isEqualTo(incidentEntriesBefore + 1);
        List<MapRecord<String, Object, Object>> latest =
                redis.opsForStream().reverseRange("incident.created", Range.unbounded());
        assertThat(latest.getFirst().getValue())
                .containsOnlyKeys("eventId", "eventType", "event")
                .containsEntry("eventType", "incident.created");
        assertThat((String) latest.getFirst().getValue().get("event")).contains(secondIncident.toString());
        assertThat(redis.opsForStream().range("incident.created", Range.unbounded()))
                .noneMatch(entry -> "remediation.approved".equals(entry.getValue().get("eventType")));
    }

    @Test
    void executionEndpointIs404UntilTheWorkerStoresAnExecution() throws Exception {
        UUID id = proposal("SCALE_UP", "{\"targetService\":\"checkout\",\"replicas\":3}", "MEDIUM", "24 hours");
        decide(id, "approve", "alice", "{}").andExpect(status().isOk());

        mockMvc.perform(get("/api/v1/remediations/{id}/execution", id))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation execution not found"));
        mockMvc.perform(get("/api/v1/remediations/{id}/execution", UUID.randomUUID()))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Remediation proposal not found"));

        UUID executionId = UUID.randomUUID();
        UUID eventId = UUID.randomUUID();
        jdbc.update(INSERT_EXECUTION, executionId, id, eventId, "SUCCEEDED",
                "{\"simulated\":true,\"replicas\":3}", null, "SUCCEEDED");

        mockMvc.perform(get("/api/v1/remediations/{id}/execution", id))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.id").value(executionId.toString()))
                .andExpect(jsonPath("$.proposalId").value(id.toString()))
                .andExpect(jsonPath("$.eventId").value(eventId.toString()))
                .andExpect(jsonPath("$.status").value("SUCCEEDED"))
                .andExpect(jsonPath("$.executor").value("simulated-v1"))
                .andExpect(jsonPath("$.result.replicas").value(3))
                .andExpect(jsonPath("$.error").isEmpty())
                .andExpect(jsonPath("$.startedAt").isNotEmpty())
                .andExpect(jsonPath("$.finishedAt").isNotEmpty())
                // Additive (Task 009): present, null when the execution has no recovery verification.
                .andExpect(jsonPath("$.verification").value(nullValue()))
                .andExpect(jsonPath("$.length()").value(12));
    }

    @Test
    void executionShowsItsRecoveryVerification() throws Exception {
        UUID id = proposal("RESTART_SERVICE", "{\"targetService\":\"checkout\"}", "MEDIUM", "24 hours");
        UUID executionId = UUID.randomUUID();
        jdbc.update(INSERT_EXECUTION, executionId, id, UUID.randomUUID(), "SUCCEEDED", "{\"restarted\":true}", null,
                "SUCCEEDED");
        jdbc.update(INSERT_VERIFICATION, UUID.randomUUID(), executionId, incidentId, "PENDING");

        mockMvc.perform(get("/api/v1/remediations/{id}/execution", id))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("SUCCEEDED"))
                .andExpect(jsonPath("$.result.restarted").value(true))
                .andExpect(jsonPath("$.verification.length()").value(3))
                .andExpect(jsonPath("$.verification.status").value("PENDING"))
                .andExpect(jsonPath("$.verification.checkedAt").value(nullValue()))
                .andExpect(jsonPath("$.verification.details").isEmpty());

        jdbc.update("""
                UPDATE remediation_verifications SET status = 'RECOVERED', checked_at = now(), updated_at = now(),
                       details = '{"resolvedAt":"2026-12-15T10:02:00+00:00","secondsAfterExecution":95.0}'
                WHERE execution_id = ?""", executionId);

        mockMvc.perform(get("/api/v1/remediations/{id}/execution", id))
                .andExpect(jsonPath("$.verification.status").value("RECOVERED"))
                .andExpect(jsonPath("$.verification.checkedAt").isNotEmpty())
                .andExpect(jsonPath("$.verification.details.resolvedAt").value("2026-12-15T10:02:00+00:00"))
                .andExpect(jsonPath("$.verification.details.secondsAfterExecution").value(95.0));
    }

    @Test
    void schemaAllowsOneVerificationPerExecutionAndOnlyConsistentRows() throws Exception {
        UUID id = proposal("RESTART_SERVICE", "{\"targetService\":\"checkout\"}", "MEDIUM", "24 hours");
        UUID executionId = UUID.randomUUID();
        jdbc.update(INSERT_EXECUTION, executionId, id, UUID.randomUUID(), "SUCCEEDED", "{}", null, "SUCCEEDED");
        jdbc.update(INSERT_VERIFICATION, UUID.randomUUID(), executionId, incidentId, "NOT_APPLICABLE");

        assertThatThrownBy(() -> jdbc.update(INSERT_VERIFICATION, UUID.randomUUID(), executionId, incidentId,
                "PENDING"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_verifications_execution_key");
        assertThatThrownBy(() -> jdbc.update(INSERT_VERIFICATION, UUID.randomUUID(), UUID.randomUUID(), incidentId,
                "PENDING"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_verifications_execution_fk");
        for (String change : List.of("status = 'DONE'", "status = 'RECOVERED'", "checked_at = now()")) {
            assertThatThrownBy(() -> jdbc.update(
                    "UPDATE remediation_verifications SET " + change + " WHERE execution_id = ?", executionId))
                    .isInstanceOf(DataIntegrityViolationException.class);
        }
    }

    @Test
    void schemaAllowsOneExecutionPerProposalAndOnlyConsistentRows() throws Exception {
        UUID id = proposal("NOTIFY_ONCALL", "{\"targetService\":\"checkout\"}", "LOW", "24 hours");
        UUID other = proposal("CLEAR_CACHE", "{\"targetService\":\"checkout\"}", "LOW", "24 hours");
        UUID eventId = UUID.randomUUID();
        jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), id, eventId, "RUNNING", null, null, "RUNNING");

        assertThatThrownBy(() -> jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), id, UUID.randomUUID(), "RUNNING",
                null, null, "RUNNING"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_proposal_id_key");
        assertThatThrownBy(() -> jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), other, eventId, "RUNNING",
                null, null, "RUNNING"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_event_id_key");
        assertThatThrownBy(() -> jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), other, UUID.randomUUID(), "DONE",
                null, null, "DONE"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_status_check");
        assertThatThrownBy(() -> jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), other, UUID.randomUUID(),
                "FAILED", null, null, "FAILED"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_error_check");
        assertThatThrownBy(() -> jdbc.update(INSERT_EXECUTION, UUID.randomUUID(), other, UUID.randomUUID(),
                "SUCCEEDED", null, null, "SUCCEEDED"))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_succeeded_check");
        assertThatThrownBy(() -> jdbc.update(
                "UPDATE remediation_executions SET status = 'FAILED', error = 'x' WHERE proposal_id = ?", id))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("remediation_executions_finished_check");
    }

    private UUID createIncident(String serviceName) throws Exception {
        String body = mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON).content("""
                        {"source":"prometheus","serviceName":"%s","severity":"LOW","title":"Latency",
                         "rawPayload":{}}""".formatted(serviceName)))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        return UUID.fromString(JsonPath.read(body, "$.id"));
    }
}
