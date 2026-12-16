package com.incidentplatform.core.investigation;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.jayway.jsonpath.JsonPath;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.data.repository.CrudRepository;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * V3 and V11 schema and the read endpoint against real PostgreSQL. Rows are inserted with plain SQL, the same
 * way the Python worker writes them, because core-api itself never writes investigations.
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class InvestigationIntegrationTest {

    private static final String INSERT = """
            INSERT INTO investigations
                (id, incident_id, event_id, status, summary, root_cause, confidence, recommended_actions,
                 priority, category, processor_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?::jsonb, ?, ?, ?)
            """;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private JdbcTemplate jdbcTemplate;

    @Autowired
    private InvestigationRepository repository;

    @Test
    void returnsInvestigationWrittenByWorker() throws Exception {
        UUID incidentId = createIncident();
        UUID investigationId = UUID.randomUUID();
        UUID eventId = UUID.randomUUID();
        jdbcTemplate.update(INSERT, investigationId, incidentId, eventId, "COMPLETED",
                "P2 error-rate incident on 'payments'", null, null,
                "[\"Inspect recent error logs\", \"Compare with last deployment\"]",
                "P2", "error-rate", "deterministic-placeholder-v1");

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.id").value(investigationId.toString()))
                .andExpect(jsonPath("$.incidentId").value(incidentId.toString()))
                .andExpect(jsonPath("$.eventId").value(eventId.toString()))
                .andExpect(jsonPath("$.status").value("COMPLETED"))
                .andExpect(jsonPath("$.summary").value("P2 error-rate incident on 'payments'"))
                .andExpect(jsonPath("$.rootCause").isEmpty())
                .andExpect(jsonPath("$.confidence").isEmpty())
                .andExpect(jsonPath("$.recommendedActions.length()").value(2))
                .andExpect(jsonPath("$.recommendedActions[1]").value("Compare with last deployment"))
                .andExpect(jsonPath("$.priority").value("P2"))
                .andExpect(jsonPath("$.category").value("error-rate"))
                .andExpect(jsonPath("$.processorVersion").value("deterministic-placeholder-v1"))
                .andExpect(jsonPath("$.createdAt").isNotEmpty())
                .andExpect(jsonPath("$.updatedAt").isNotEmpty());
    }

    @Test
    void mapsAllColumnsIncludingConfidenceAndRootCause() {
        UUID incidentId = createIncidentUnchecked();
        jdbcTemplate.update(INSERT, UUID.randomUUID(), incidentId, UUID.randomUUID(), "FAILED",
                "summary", "disk full", new java.math.BigDecimal("0.875"), "[]", null, null, "v-test");

        Investigation investigation = repository.findByIncidentId(incidentId).orElseThrow();

        assertThat(investigation.getStatus()).isEqualTo(InvestigationStatus.FAILED);
        assertThat(investigation.getRootCause()).isEqualTo("disk full");
        assertThat(investigation.getConfidence()).isEqualByComparingTo("0.875");
        assertThat(investigation.getRecommendedActions()).isEmpty();
        assertThat(investigation.getPriority()).isNull();
        assertThat(investigation.getCreatedAt()).isNotNull();
        assertThat(investigation.getUpdatedAt()).isEqualTo(investigation.getCreatedAt());
    }

    @Test
    void returnsTheEvidenceWrittenByTheWorker() throws Exception {
        UUID incidentId = createIncident();
        insertCompleted(incidentId, UUID.randomUUID());
        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.evidence").value((Object) null));

        setEvidence(incidentId, """
                {"source": "prometheus", "window": {"from": "2026-12-15T09:01:30Z", "stepSeconds": 30},
                 "metrics": [{"name": "error_ratio", "unit": "ratio", "now": null, "max": 0.52}],
                 "topErrorTypes": [{"errorType": "<b>db_timeout</b>", "ratePerSecond": 2.31}]}
                """);
        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.summary").value("summary"))
                .andExpect(jsonPath("$.evidence.source").value("prometheus"))
                .andExpect(jsonPath("$.evidence.window.from").value("2026-12-15T09:01:30Z"))
                .andExpect(jsonPath("$.evidence.window.stepSeconds").value(30))
                .andExpect(jsonPath("$.evidence.metrics[0].now").value((Object) null))
                .andExpect(jsonPath("$.evidence.metrics[0].max").value(0.52))
                .andExpect(jsonPath("$.evidence.topErrorTypes[0].errorType").value("<b>db_timeout</b>"));
    }

    @Test
    void evidenceIsAJsonObjectOrSqlNull() {
        UUID incidentId = createIncidentUnchecked();
        insertCompleted(incidentId, UUID.randomUUID());

        for (String invalid : new String[] {"null", "[]", "\"text\"", "1"}) {
            assertThatThrownBy(() -> setEvidence(incidentId, invalid))
                    .as(invalid)
                    .isInstanceOf(DataIntegrityViolationException.class)
                    .hasMessageContaining("investigations_evidence_check");
        }
        setEvidence(incidentId, null);
    }

    @Test
    void returns404WhileIncidentHasNoInvestigation() throws Exception {
        UUID incidentId = createIncident();

        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Investigation not found"));
    }

    @Test
    void returns404ForUnknownIncident() throws Exception {
        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", UUID.randomUUID()))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Incident not found"));
    }

    @Test
    void eventIdIsUniqueSoADuplicateEventCannotCreateASecondInvestigation() {
        UUID eventId = UUID.randomUUID();
        insertCompleted(createIncidentUnchecked(), eventId);

        assertThatThrownBy(() -> insertCompleted(createIncidentUnchecked(), eventId))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("investigations_event_id_key");
    }

    @Test
    void anIncidentHasAtMostOneInvestigation() {
        UUID incidentId = createIncidentUnchecked();
        insertCompleted(incidentId, UUID.randomUUID());

        assertThatThrownBy(() -> insertCompleted(incidentId, UUID.randomUUID()))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("investigations_incident_id_key");
    }

    @Test
    void investigationRequiresAnExistingIncident() {
        assertThatThrownBy(() -> insertCompleted(UUID.randomUUID(), UUID.randomUUID()))
                .isInstanceOf(DataIntegrityViolationException.class)
                .hasMessageContaining("investigations_incident_fk");
    }

    @Test
    void checkConstraintsRejectInvalidValues() {
        UUID incidentId = createIncidentUnchecked();

        assertThatThrownBy(() -> jdbcTemplate.update(INSERT, UUID.randomUUID(), incidentId, UUID.randomUUID(),
                "RUNNING", "s", null, null, "[]", null, null, "v"))
                .hasMessageContaining("investigations_status_check");
        assertThatThrownBy(() -> jdbcTemplate.update(INSERT, UUID.randomUUID(), incidentId, UUID.randomUUID(),
                "COMPLETED", "s", null, new java.math.BigDecimal("1.5"), "[]", null, null, "v"))
                .hasMessageContaining("investigations_confidence_check");
        assertThatThrownBy(() -> jdbcTemplate.update(INSERT, UUID.randomUUID(), incidentId, UUID.randomUUID(),
                "COMPLETED", "s", null, null, "{\"not\": \"an array\"}", null, null, "v"))
                .hasMessageContaining("investigations_recommended_actions_check");
    }

    @Test
    void repositoryExposesNoWriteOperations() {
        assertThat(CrudRepository.class.isAssignableFrom(InvestigationRepository.class)).isFalse();
    }

    private void setEvidence(UUID incidentId, String json) {
        jdbcTemplate.update("UPDATE investigations SET evidence = ?::jsonb WHERE incident_id = ?", json, incidentId);
    }

    private void insertCompleted(UUID incidentId, UUID eventId) {
        jdbcTemplate.update(INSERT, UUID.randomUUID(), incidentId, eventId, "COMPLETED", "summary", null, null,
                "[]", "P3", "latency", "deterministic-placeholder-v1");
    }

    private UUID createIncidentUnchecked() {
        try {
            return createIncident();
        } catch (Exception ex) {
            throw new IllegalStateException(ex);
        }
    }

    private UUID createIncident() throws Exception {
        String response = mockMvc.perform(post("/api/v1/incidents")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("""
                                {"source": "alertmanager", "serviceName": "payments", "severity": "HIGH",
                                 "title": "Error budget burn", "rawPayload": {"alertname": "ErrorBudgetBurn"}}
                                """))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        return UUID.fromString(JsonPath.read(response, "$.id"));
    }
}
