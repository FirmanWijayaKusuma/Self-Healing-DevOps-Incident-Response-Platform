package com.incidentplatform.core.outbox;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.jayway.jsonpath.JsonPath;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.data.domain.Range;
import org.springframework.data.redis.connection.stream.MapRecord;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.junit.jupiter.Testcontainers;
import tools.jackson.databind.json.JsonMapper;

/** Incident -> outbox -> Redis Stream against real PostgreSQL and Redis. */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class OutboxIntegrationTest {

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private JdbcTemplate jdbcTemplate;

    @Autowired
    private OutboxPublisher publisher;

    @Autowired
    private OutboxEventRepository outboxRepository;

    @Autowired
    private StringRedisTemplate redis;

    @Autowired
    private JsonMapper jsonMapper;

    @Test
    void creatingIncidentWritesIncidentAndOutboxRowTogether() throws Exception {
        UUID incidentId = createIncident();

        Integer incidents = jdbcTemplate.queryForObject(
                "SELECT count(*) FROM incidents WHERE id = ?", Integer.class, incidentId);
        Map<String, Object> outboxRow = jdbcTemplate.queryForMap("""
                SELECT event_type, aggregate_type, published_at, attempts, jsonb_typeof(payload) AS payload_type,
                       payload ->> 'eventId' = id::text AS event_id_matches
                FROM outbox_events WHERE aggregate_id = ?
                """, incidentId);

        assertThat(incidents).isEqualTo(1);
        assertThat(outboxRow)
                .containsEntry("event_type", "incident.created")
                .containsEntry("aggregate_type", "incident")
                .containsEntry("payload_type", "object")
                .containsEntry("event_id_matches", true)
                .containsEntry("attempts", 0);
        assertThat(outboxRow.get("published_at")).isNull();
    }

    @Test
    @SuppressWarnings("unchecked")
    void publisherAppendsEventToRedisStreamAndMarksRowPublished() throws Exception {
        UUID incidentId = createIncident();
        UUID eventId = jdbcTemplate.queryForObject(
                "SELECT id FROM outbox_events WHERE aggregate_id = ?", UUID.class, incidentId);

        publisher.publishPending();

        OutboxEvent row = outboxRepository.findById(eventId).orElseThrow();
        assertThat(row.isPublished()).isTrue();
        assertThat(row.getStreamMessageId()).isNotBlank();

        List<MapRecord<String, Object, Object>> entries =
                redis.opsForStream().range("incident.created", Range.closed(row.getStreamMessageId(), row.getStreamMessageId()));
        assertThat(entries).hasSize(1);
        Map<Object, Object> fields = entries.getFirst().getValue();
        assertThat(fields)
                .containsEntry("eventId", eventId.toString())
                .containsEntry("eventType", "incident.created");

        Map<String, Object> event = jsonMapper.readValue((String) fields.get("event"), Map.class);
        assertThat(event)
                .containsEntry("eventId", eventId.toString())
                .containsEntry("eventType", "incident.created")
                .containsEntry("aggregateId", incidentId.toString())
                .containsKeys("occurredAt", "payload");
        assertThat((Map<String, Object>) event.get("payload"))
                .containsEntry("incidentId", incidentId.toString())
                .containsEntry("serviceName", "payments");
    }

    private UUID createIncident() throws Exception {
        String response = mockMvc.perform(post("/api/v1/incidents")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("""
                                {
                                  "source": "alertmanager",
                                  "serviceName": "payments",
                                  "severity": "HIGH",
                                  "title": "Queue backlog",
                                  "rawPayload": {"queue": "settlements", "depth": 12000}
                                }
                                """))
                .andExpect(status().isCreated())
                .andReturn().getResponse().getContentAsString();
        return UUID.fromString(JsonPath.read(response, "$.id"));
    }
}
