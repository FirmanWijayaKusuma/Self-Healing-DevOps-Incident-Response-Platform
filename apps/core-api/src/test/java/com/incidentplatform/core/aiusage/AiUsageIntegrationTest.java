package com.incidentplatform.core.aiusage;

import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.jayway.jsonpath.JsonPath;
import java.math.BigDecimal;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.UUID;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.dao.DataIntegrityViolationException;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * V4 schema and the summary endpoint against real PostgreSQL. Rows are inserted with plain SQL, the same
 * way the Python worker writes them; core-api never writes ai_usage. Each test uses its own time window
 * (far from the others) so tests do not see each other's rows.
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class AiUsageIntegrationTest {

    private static final String INSERT = """
            INSERT INTO ai_usage
                (id, event_id, incident_id, provider, model, outcome, http_status, prompt_tokens,
                 completion_tokens, total_tokens, cached_prompt_tokens, latency_ms, estimated_cost_usd, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private JdbcTemplate jdbc;

    private UUID incidentId;

    @BeforeEach
    void createIncident() throws Exception {
        String body = mockMvc.perform(post("/api/v1/incidents").contentType(MediaType.APPLICATION_JSON).content("""
                        {"source":"prometheus","serviceName":"checkout","severity":"HIGH","title":"5xx spike",
                         "rawPayload":{"alertname":"HighErrorRate"}}"""))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        incidentId = UUID.fromString(JsonPath.read(body, "$.id"));
    }

    private void insert(String createdAt, String provider, String model, String outcome, Integer httpStatus,
            Integer prompt, Integer completion, Integer total, Integer cached, int latencyMs, String cost) {
        jdbc.update(INSERT, UUID.randomUUID(), UUID.randomUUID(), incidentId, provider, model, outcome, httpStatus,
                prompt, completion, total, cached, latencyMs, cost == null ? null : new BigDecimal(cost),
                Timestamp.from(Instant.parse(createdAt)));
    }

    @Test
    void emptyWindowReturnsZerosAndNulls() throws Exception {
        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", "2020-01-01T00:00:00Z").param("to", "2020-01-02T00:00:00Z"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.from").value("2020-01-01T00:00:00Z"))
                .andExpect(jsonPath("$.totalRequests").value(0))
                .andExpect(jsonPath("$.requestsByOutcome.SUCCESS").value(0))
                .andExpect(jsonPath("$.requestsByOutcome.INVALID_OUTPUT").value(0))
                .andExpect(jsonPath("$.requestsByOutcome.HTTP_ERROR").value(0))
                .andExpect(jsonPath("$.requestsByOutcome.TIMEOUT").value(0))
                .andExpect(jsonPath("$.tokens.total").value(0))
                .andExpect(jsonPath("$.latencyMs.avg").isEmpty())
                .andExpect(jsonPath("$.latencyMs.p95").isEmpty())
                .andExpect(jsonPath("$.estimatedCostUsd").isEmpty())
                .andExpect(jsonPath("$.requestsWithCostEstimate").value(0))
                .andExpect(jsonPath("$.byModel.length()").value(0));
    }

    @Test
    void aggregatesTotalsOutcomesTokensLatencyCostAndModels() throws Exception {
        String day = "2021-03-01T";
        insert(day + "10:00:00Z", "deepseek", "deepseek-flash", "SUCCESS", 200, 1200, 300, 1500, 1000, 1000,
                "0.000210");
        insert(day + "10:05:00Z", "deepseek", "deepseek-flash", "INVALID_OUTPUT", 200, 1000, 100, 1100, 0, 2000,
                "0.000322");
        insert(day + "10:10:00Z", "deepseek", "deepseek-flash", "HTTP_ERROR", 429, null, null, null, null, 100,
                null);
        insert(day + "10:15:00Z", "gemini", "gemma-4-31b-it", "TIMEOUT", null, null, null, null, null, 30000,
                null);

        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", day + "00:00:00Z").param("to", "2021-03-02T00:00:00Z"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalRequests").value(4))
                .andExpect(jsonPath("$.requestsByOutcome.SUCCESS").value(1))
                .andExpect(jsonPath("$.requestsByOutcome.INVALID_OUTPUT").value(1))
                .andExpect(jsonPath("$.requestsByOutcome.HTTP_ERROR").value(1))
                .andExpect(jsonPath("$.requestsByOutcome.TIMEOUT").value(1))
                .andExpect(jsonPath("$.tokens.prompt").value(2200))
                .andExpect(jsonPath("$.tokens.cachedPrompt").value(1000))
                .andExpect(jsonPath("$.tokens.completion").value(400))
                .andExpect(jsonPath("$.tokens.total").value(2600))
                .andExpect(jsonPath("$.latencyMs.avg").value(8275.0))     // (1000+2000+100+30000)/4
                .andExpect(jsonPath("$.latencyMs.p95").value(25800.0))    // 2000 + 0.85 * (30000 - 2000)
                .andExpect(jsonPath("$.estimatedCostUsd").value(0.000532))
                .andExpect(jsonPath("$.requestsWithCostEstimate").value(2))
                .andExpect(jsonPath("$.byModel.length()").value(2))
                .andExpect(jsonPath("$.byModel[0].provider").value("deepseek"))
                .andExpect(jsonPath("$.byModel[0].model").value("deepseek-flash"))
                .andExpect(jsonPath("$.byModel[0].requests").value(3))
                .andExpect(jsonPath("$.byModel[0].requestsByOutcome.HTTP_ERROR").value(1))
                .andExpect(jsonPath("$.byModel[0].tokens.total").value(2600))
                .andExpect(jsonPath("$.byModel[0].estimatedCostUsd").value(0.000532))
                .andExpect(jsonPath("$.byModel[1].provider").value("gemini"))
                .andExpect(jsonPath("$.byModel[1].requests").value(1))
                .andExpect(jsonPath("$.byModel[1].estimatedCostUsd").isEmpty())
                .andExpect(jsonPath("$.byModel[1].latencyMs.avg").value(30000.0));
    }

    @Test
    void windowIsHalfOpenAndFiltersByCreatedAt() throws Exception {
        insert("2022-05-01T23:59:59Z", "deepseek", "deepseek-flash", "SUCCESS", 200, 10, 1, 11, 0, 50, null);
        insert("2022-05-02T00:00:00Z", "deepseek", "deepseek-flash", "SUCCESS", 200, 20, 2, 22, 0, 60, null);
        insert("2022-05-02T12:00:00Z", "deepseek", "deepseek-flash", "SUCCESS", 200, 30, 3, 33, 0, 70, null);
        insert("2022-05-03T00:00:00Z", "deepseek", "deepseek-flash", "SUCCESS", 200, 40, 4, 44, 0, 80, null);

        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", "2022-05-02T00:00:00Z").param("to", "2022-05-03T00:00:00Z"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalRequests").value(2))         // from inclusive, to exclusive
                .andExpect(jsonPath("$.tokens.total").value(55))
                .andExpect(jsonPath("$.estimatedCostUsd").isEmpty());     // no prices configured
    }

    @Test
    void invalidRangeIsRejectedWith400() throws Exception {
        mockMvc.perform(get("/api/v1/ai-usage/summary")
                        .param("from", "2022-01-01T00:00:00Z").param("to", "2022-03-01T00:00:00Z"))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.title").value("Invalid time range"));
    }

    @Test
    void schemaRejectsUnknownOutcomesAndNegativeValues() {
        assertThatThrownBy(() -> insert("2023-01-01T00:00:00Z", "deepseek", "m", "BOGUS", 200, 1, 1, 2, 0, 1, null))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThatThrownBy(() -> insert("2023-01-01T00:00:00Z", "deepseek", "m", "SUCCESS", 200, -1, 1, 2, 0, 1, null))
                .isInstanceOf(DataIntegrityViolationException.class);
        assertThatThrownBy(() -> insert("2023-01-01T00:00:00Z", "deepseek", "m", "SUCCESS", 200, 1, 1, 2, 0, -1, null))
                .isInstanceOf(DataIntegrityViolationException.class);
    }

    @Test
    void usageRowsNeedAnExistingIncident() {
        assertThatThrownBy(() -> jdbc.update(INSERT, UUID.randomUUID(), UUID.randomUUID(), UUID.randomUUID(),
                "deepseek", "m", "SUCCESS", 200, 1, 1, 2, 0, 1, null, Timestamp.from(Instant.now())))
                .isInstanceOf(DataIntegrityViolationException.class);
    }

    @Test
    void investigationEndpointIsUnchanged() throws Exception {
        mockMvc.perform(get("/api/v1/incidents/{id}/investigation", incidentId))
                .andExpect(status().isNotFound())
                .andExpect(jsonPath("$.title").value("Investigation not found"));
    }
}
