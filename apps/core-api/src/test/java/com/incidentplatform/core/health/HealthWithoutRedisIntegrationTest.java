package com.incidentplatform.core.health;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.outbox.OutboxPublisher;
import com.incidentplatform.core.security.TestApiTokens;
import com.jayway.jsonpath.JsonPath;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.context.TestConfiguration;
import org.springframework.boot.testcontainers.service.connection.ServiceConnection;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Import;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.junit.jupiter.Testcontainers;
import org.testcontainers.postgresql.PostgreSQLContainer;

/**
 * Redis is unreachable for this whole context (only PostgreSQL runs; Redis points at a closed port).
 * The API must stay ready: Redis is a diagnostic concern, and the outbox retries once Redis is back.
 */
@SpringBootTest(properties = {"spring.data.redis.host=127.0.0.1", "spring.data.redis.port=1"})
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import({HealthWithoutRedisIntegrationTest.PostgresOnly.class, TestApiTokens.class})
@Testcontainers(disabledWithoutDocker = true)
class HealthWithoutRedisIntegrationTest {

    @TestConfiguration(proxyBeanMethods = false)
    static class PostgresOnly {
        @Bean
        @ServiceConnection
        PostgreSQLContainer postgres() {
            return new PostgreSQLContainer("postgres:17-alpine");
        }
    }

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private OutboxPublisher publisher;

    @Autowired
    private JdbcTemplate jdbcTemplate;

    @Test
    void diagnosticHealthReportsRedisDown() throws Exception {
        mockMvc.perform(get("/actuator/health"))
                .andExpect(status().isServiceUnavailable())
                .andExpect(jsonPath("$.status").value("DOWN"))
                .andExpect(jsonPath("$.components.redis.status").value("DOWN"))
                .andExpect(jsonPath("$.components.db.status").value("UP"));
    }

    @Test
    void readinessAndLivenessStayUp() throws Exception {
        mockMvc.perform(get("/actuator/health/readiness"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("UP"));
        mockMvc.perform(get("/actuator/health/liveness"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("UP"));
    }

    @Test
    void incidentIsAcceptedAndItsEventWaitsInTheOutbox() throws Exception {
        String response = mockMvc.perform(post("/api/v1/incidents")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("""
                                {"source": "prometheus", "serviceName": "checkout", "severity": "HIGH",
                                 "title": "redis-down", "rawPayload": {}}
                                """))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        UUID incidentId = UUID.fromString(JsonPath.read(response, "$.id"));

        publisher.publishPending();

        Map<String, Object> outbox = jdbcTemplate.queryForMap(
                "SELECT published_at, attempts, last_error FROM outbox_events WHERE aggregate_id = ?", incidentId);
        assertThat(outbox.get("published_at")).isNull();
        assertThat((Integer) outbox.get("attempts")).isPositive();
        assertThat(outbox.get("last_error")).isNotNull();

        mockMvc.perform(get("/actuator/health/readiness")).andExpect(status().isOk());
    }
}
