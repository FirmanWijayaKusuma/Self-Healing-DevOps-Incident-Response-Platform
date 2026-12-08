package com.incidentplatform.core.outbox;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyMap;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.doReturn;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.when;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.incidentplatform.core.incident.CreateIncidentRequest;
import com.incidentplatform.core.incident.Incident;
import com.incidentplatform.core.incident.IncidentService;
import com.incidentplatform.core.incident.IncidentSeverity;
import java.util.Map;
import java.util.UUID;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.context.annotation.Import;
import org.springframework.data.redis.RedisConnectionFailureException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.springframework.test.util.AopTestUtils;
import org.testcontainers.junit.jupiter.Testcontainers;

/** Failure paths with a real database: atomicity of incident + outbox, and retry after a broker failure. */
@SpringBootTest
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class OutboxFailureIntegrationTest {

    @Autowired
    private IncidentService incidentService;

    @Autowired
    private OutboxPublisher publisher;

    @Autowired
    private OutboxEventRepository outboxRepository;

    @Autowired
    private JdbcTemplate jdbcTemplate;

    @MockitoSpyBean
    private OutboxEventRecorder recorder;

    @MockitoBean
    private EventStreamPublisher streamPublisher;

    @Test
    void incidentIsRolledBackWhenOutboxWriteFails() {
        String title = "atomicity-" + UUID.randomUUID();
        // The spy sits behind the @Transactional proxy; stub the spy itself so stubbing skips the MANDATORY check.
        OutboxEventRecorder spy = AopTestUtils.getUltimateTargetObject(recorder);
        doThrow(new IllegalStateException("outbox insert failed")).when(spy).record(any());

        assertThatThrownBy(() -> incidentService.create(request(title)))
                .hasMessageContaining("outbox insert failed");

        Integer incidents = jdbcTemplate.queryForObject(
                "SELECT count(*) FROM incidents WHERE title = ?", Integer.class, title);
        assertThat(incidents).isZero();
    }

    @Test
    void brokerFailureKeepsRowUnpublishedAndCommitsAttemptThenRetrySucceeds() {
        Incident incident = incidentService.create(request("retry-" + UUID.randomUUID()));
        UUID eventId = jdbcTemplate.queryForObject(
                "SELECT id FROM outbox_events WHERE aggregate_id = ?", UUID.class, incident.getId());
        when(streamPublisher.publish(anyString(), anyMap()))
                .thenThrow(new RedisConnectionFailureException("Redis unavailable"));

        publisher.publishPending();

        OutboxEvent failed = outboxRepository.findById(eventId).orElseThrow();
        assertThat(failed.isPublished()).isFalse();
        assertThat(failed.getAttempts()).isEqualTo(1);
        assertThat(failed.getLastError()).contains("Redis unavailable");

        doReturn("1733569200000-0").when(streamPublisher).publish(anyString(), anyMap());

        publisher.publishPending();

        OutboxEvent retried = outboxRepository.findById(eventId).orElseThrow();
        assertThat(retried.isPublished()).isTrue();
        assertThat(retried.getStreamMessageId()).isEqualTo("1733569200000-0");
        assertThat(retried.getAttempts()).isEqualTo(1);
    }

    private static CreateIncidentRequest request(String title) {
        return new CreateIncidentRequest("prometheus", "checkout", IncidentSeverity.LOW, title, Map.of("k", "v"));
    }
}
