package com.incidentplatform.core.alert;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

import com.incidentplatform.core.TestcontainersConfiguration;
import com.incidentplatform.core.security.ApiRole;
import com.incidentplatform.core.security.TestApiTokens;
import com.jayway.jsonpath.JsonPath;
import java.nio.charset.StandardCharsets;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.Callable;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.ThreadLocalRandom;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.context.annotation.Import;
import org.springframework.http.HttpHeaders;
import org.springframework.http.MediaType;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.ResultActions;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.support.TransactionTemplate;
import org.testcontainers.junit.jupiter.Testcontainers;

/**
 * {@code POST /api/v1/alerts/alertmanager} against real PostgreSQL (Flyway V9): incidents through the normal
 * incident path, episode deduplication, resolution with an audit row, batch behaviour and limits. Each test uses
 * random fingerprints, so tests do not see each other's receipts. The default MockMvc token is ADMIN.
 */
@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Import(TestcontainersConfiguration.class)
@Testcontainers(disabledWithoutDocker = true)
class AlertmanagerWebhookIntegrationTest {

    private static final String URL = "/api/v1/alerts/alertmanager";
    private static final String STARTS_AT = "2026-12-14T10:00:00.5Z";

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private JdbcTemplate jdbc;

    @Autowired
    private TestApiTokens tokens;

    @Autowired
    private PlatformTransactionManager transactionManager;

    private static String fingerprint() {
        byte[] bytes = new byte[8];
        ThreadLocalRandom.current().nextBytes(bytes);
        return HexFormat.of().formatHex(bytes);
    }

    private static String alert(String status, String fingerprint, String startsAt, String service) {
        String serviceLabel = service == null ? "" : ",\"service\":\"" + service + "\"";
        return """
                {"status":"%s","labels":{"alertname":"CheckoutDemoHighErrorRate","severity":"critical"%s},
                 "annotations":{"summary":"Checkout error rate above 20%%","description":"<b>30%%</b> fail"},
                 "startsAt":"%s","endsAt":"%s","generatorURL":"http://prometheus:9090/graph",
                 "fingerprint":"%s"}""".formatted(status, serviceLabel, startsAt,
                "resolved".equals(status) ? "2026-12-14T10:07:00Z" : "0001-01-01T00:00:00Z", fingerprint);
    }

    private static String firing(String fingerprint) {
        return alert("firing", fingerprint, STARTS_AT, "checkout-demo");
    }

    private static String resolved(String fingerprint) {
        return alert("resolved", fingerprint, STARTS_AT, "checkout-demo");
    }

    private static String webhook(String... alerts) {
        return """
                {"version":"4","groupKey":"{}:{alertname=\\"CheckoutDemoHighErrorRate\\"}","status":"firing",
                 "receiver":"core-api","groupLabels":{},"commonLabels":{},"commonAnnotations":{},
                 "externalURL":"http://alertmanager:9093","truncatedAlerts":0,"alerts":[%s]}"""
                .formatted(String.join(",", alerts));
    }

    private ResultActions send(String body) throws Exception {
        return mockMvc.perform(post(URL).contentType(MediaType.APPLICATION_JSON).content(body));
    }

    private String ok(String body) throws Exception {
        return send(body).andExpect(status().isOk()).andReturn().getResponse().getContentAsString();
    }

    private int incidentsFor(String fingerprint) {
        Integer count = jdbc.queryForObject(
                "SELECT count(*) FROM incidents WHERE raw_payload ->> 'fingerprint' = ?", Integer.class, fingerprint);
        return count == null ? 0 : count;
    }

    private Map<String, Object> receipt(String fingerprint) {
        return jdbc.queryForMap("SELECT * FROM alert_receipts WHERE fingerprint = ?", fingerprint);
    }

    @Test
    void firingAlertCreatesAnIncidentThroughTheIncidentPath() throws Exception {
        String fp = fingerprint();

        String response = ok(webhook(firing(fp)));

        assertThat((Integer) JsonPath.read(response, "$.created")).isEqualTo(1);
        List<String> ids = JsonPath.read(response, "$.incidentIds");
        UUID incidentId = UUID.fromString(ids.getFirst());
        Map<String, Object> incident = jdbc.queryForMap(
                "SELECT source, service_name, severity, title, status, raw_payload::text AS raw FROM incidents "
                        + "WHERE id = ?", incidentId);
        assertThat(incident).containsEntry("source", "alertmanager").containsEntry("service_name", "checkout-demo")
                .containsEntry("severity", "CRITICAL").containsEntry("title", "Checkout error rate above 20%")
                .containsEntry("status", "OPEN");
        assertThat((String) incident.get("raw")).contains("\"fingerprint\": \"" + fp + "\"")
                .doesNotContain("groupKey", "receiver", "externalURL");

        // Same transaction as POST /api/v1/incidents: exactly one incident.created outbox event.
        assertThat(jdbc.queryForObject("SELECT count(*) FROM outbox_events WHERE aggregate_id = ? AND event_type = ?",
                Integer.class, incidentId, "incident.created")).isEqualTo(1);

        Map<String, Object> receipt = receipt(fp);
        assertThat(receipt).containsEntry("incident_id", incidentId).containsEntry("status", "FIRING")
                .containsEntry("alertname", "CheckoutDemoHighErrorRate").containsEntry("service_name", "checkout-demo");
        assertThat(((Timestamp) receipt.get("starts_at")).toInstant()).isEqualTo(Instant.parse(STARTS_AT));
        assertThat(receipt.get("resolved_at")).isNull();

        mockMvc.perform(get("/api/v1/incidents/{id}", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.alert.status").value("FIRING"))
                .andExpect(jsonPath("$.alert.fingerprint").value(fp))
                .andExpect(jsonPath("$.alert.resolvedAt").isEmpty())
                .andExpect(jsonPath("$.rawPayload.annotations.description").value("<b>30%</b> fail"));
    }

    /**
     * A body captured from Alertmanager v0.35.1 (profile "demo" with a stub receiver): every field Alertmanager really
     * sends, incl. notification_reason, routeLabels and truncatedAlerts. Then the same alert resolved.
     */
    @Test
    void realAlertmanagerPayloadCreatesAndResolvesAnIncident() throws Exception {
        String fp = fingerprint();
        String firingBody;
        try (var in = getClass().getResourceAsStream("/alertmanager/firing-v4.json")) {
            firingBody = new String(in.readAllBytes(), StandardCharsets.UTF_8)
                    .replace("4e60d208408a1a9a", fp);
        }

        String created = ok(firingBody);

        assertThat((Integer) JsonPath.read(created, "$.created")).isEqualTo(1);
        UUID incidentId = UUID.fromString(JsonPath.<List<String>>read(created, "$.incidentIds").getFirst());
        mockMvc.perform(get("/api/v1/incidents/{id}", incidentId))
                .andExpect(jsonPath("$.source").value("alertmanager"))
                .andExpect(jsonPath("$.serviceName").value("checkout-demo"))
                .andExpect(jsonPath("$.severity").value("CRITICAL"))
                .andExpect(jsonPath("$.title").value("checkout-demo error rate above 20%"))
                .andExpect(jsonPath("$.rawPayload.labels.alertname").value("CheckoutDemoHighErrorRate"))
                .andExpect(jsonPath("$.alert.startsAt").value("2026-12-14T09:18:05.354Z"));

        String resolvedBody = firingBody.replace("\"status\": \"firing\"", "\"status\": \"resolved\"")
                .replace("0001-01-01T00:00:00Z", "2026-12-14T09:21:20.354Z");
        String resolved = ok(resolvedBody);

        assertThat((Integer) JsonPath.read(resolved, "$.resolved")).isEqualTo(1);
        assertThat(receipt(fp)).containsEntry("status", "RESOLVED");
    }

    @Test
    void repeatedFiringOfTheSameEpisodeIsDeduplicated() throws Exception {
        String fp = fingerprint();
        ok(webhook(firing(fp)));
        Instant firstSeen = ((Timestamp) receipt(fp).get("last_seen_at")).toInstant();

        String response = ok(webhook(firing(fp)));

        assertThat((Integer) JsonPath.read(response, "$.created")).isZero();
        assertThat((Integer) JsonPath.read(response, "$.deduplicated")).isEqualTo(1);
        assertThat((List<?>) JsonPath.read(response, "$.incidentIds")).isEmpty();
        assertThat(incidentsFor(fp)).isEqualTo(1);
        assertThat(((Timestamp) receipt(fp).get("last_seen_at")).toInstant()).isAfterOrEqualTo(firstSeen);
    }

    @Test
    void sameFingerprintWithANewStartsAtIsANewEpisode() throws Exception {
        String fp = fingerprint();
        ok(webhook(firing(fp)));
        ok(webhook(resolved(fp)));

        String response = ok(webhook(alert("firing", fp, "2026-12-14T11:30:00Z", "checkout-demo")));

        assertThat((Integer) JsonPath.read(response, "$.created")).isEqualTo(1);
        assertThat(incidentsFor(fp)).isEqualTo(2);
        assertThat(jdbc.queryForList("SELECT status FROM alert_receipts WHERE fingerprint = ? ORDER BY starts_at",
                String.class, fp)).containsExactly("RESOLVED", "FIRING");
    }

    @Test
    void resolvedAlertResolvesTheReceiptOnceWithAnAuditRow() throws Exception {
        String fp = fingerprint();
        String created = ok(webhook(firing(fp)));
        UUID incidentId = UUID.fromString(JsonPath.<List<String>>read(created, "$.incidentIds").getFirst());

        String response = mockMvc.perform(post(URL).contentType(MediaType.APPLICATION_JSON)
                        .header(HttpHeaders.AUTHORIZATION, tokens.bearer("alertmanager-it", ApiRole.INGEST))
                        .content(webhook(resolved(fp))))
                .andExpect(status().isOk()).andReturn().getResponse().getContentAsString();

        assertThat((Integer) JsonPath.read(response, "$.resolved")).isEqualTo(1);
        Map<String, Object> receipt = receipt(fp);
        assertThat(receipt).containsEntry("status", "RESOLVED");
        assertThat(((Timestamp) receipt.get("resolved_at")).toInstant()).isEqualTo(Instant.parse("2026-12-14T10:07:00Z"));
        List<Map<String, Object>> audit = jdbc.queryForList("""
                SELECT entity_type, entity_id, action, actor, details ->> 'fingerprint' AS fingerprint
                FROM audit_logs WHERE incident_id = ?""", incidentId);
        assertThat(audit).singleElement().satisfies(row -> assertThat(row)
                .containsEntry("entity_type", "ALERT").containsEntry("entity_id", receipt.get("id"))
                .containsEntry("action", "ALERT_RESOLVED").containsEntry("actor", "alertmanager-it")
                .containsEntry("fingerprint", fp));

        // Alertmanager repeats resolved notifications: the second one changes nothing.
        String again = ok(webhook(resolved(fp)));
        assertThat((Integer) JsonPath.read(again, "$.resolved")).isZero();
        assertThat((Integer) JsonPath.read(again, "$.ignored")).isEqualTo(1);
        assertThat(jdbc.queryForObject("SELECT count(*) FROM audit_logs WHERE incident_id = ?", Integer.class,
                incidentId)).isEqualTo(1);

        mockMvc.perform(get("/api/v1/incidents/{id}", incidentId))
                .andExpect(jsonPath("$.alert.status").value("RESOLVED"))
                .andExpect(jsonPath("$.alert.resolvedAt").value("2026-12-14T10:07:00Z"));
        mockMvc.perform(get("/api/v1/incidents/{id}/audit-log", incidentId))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$[0].action").value("ALERT_RESOLVED"));
    }

    @Test
    void resolvedWithoutAReceiptIsIgnored() throws Exception {
        String fp = fingerprint();

        String response = ok(webhook(resolved(fp)));

        assertThat((Integer) JsonPath.read(response, "$.ignored")).isEqualTo(1);
        assertThat((Integer) JsonPath.read(response, "$.resolved")).isZero();
        assertThat(jdbc.queryForObject("SELECT count(*) FROM alert_receipts WHERE fingerprint = ?", Integer.class, fp))
                .isZero();
    }

    @Test
    void mixedBatchCountsEveryAlertAndOneBadAlertDoesNotFailTheOthers() throws Exception {
        String known = fingerprint();
        String toResolve = fingerprint();
        ok(webhook(firing(known), firing(toResolve)));
        String fresh = fingerprint();
        String noService = fingerprint();

        String response = ok(webhook(
                firing(fresh),                                              // 0 created
                firing(known),                                              // 1 deduplicated
                resolved(toResolve),                                        // 2 resolved
                resolved(fingerprint()),                                    // 3 ignored
                alert("firing", noService, STARTS_AT, null),                // 4 skipped: no service label
                alert("pending", fingerprint(), STARTS_AT, "checkout-demo"), // 5 skipped: bad status
                "42"));                                                     // 6 skipped: not an object

        assertThat((Integer) JsonPath.read(response, "$.created")).isEqualTo(1);
        assertThat((Integer) JsonPath.read(response, "$.deduplicated")).isEqualTo(1);
        assertThat((Integer) JsonPath.read(response, "$.resolved")).isEqualTo(1);
        assertThat((Integer) JsonPath.read(response, "$.ignored")).isEqualTo(1);
        assertThat((Integer) JsonPath.read(response, "$.skipped")).isEqualTo(3);
        assertThat(JsonPath.<List<Integer>>read(response, "$.skippedAlerts[*].index")).containsExactly(4, 5, 6);
        assertThat(JsonPath.<List<String>>read(response, "$.skippedAlerts[*].reason")).containsExactly(
                "label service is missing", "status must be firing or resolved", "alert is not an object");
        assertThat(incidentsFor(fresh)).isEqualTo(1);
        assertThat(incidentsFor(noService)).isZero();
        assertThat(receipt(toResolve)).containsEntry("status", "RESOLVED");
    }

    @Test
    void emptyAlertListIsAccepted() throws Exception {
        send(webhook()).andExpect(status().isOk())
                .andExpect(jsonPath("$.created").value(0))
                .andExpect(jsonPath("$.skipped").value(0));
    }

    @Test
    void invalidPayloadsAre400() throws Exception {
        List<String> bodies = List.of(
                "", "not json", "[]", "{\"version\":\"4\"}", "{\"version\":4,\"alerts\":[]}",
                "{\"version\":\"3\",\"alerts\":[]}", "{\"version\":\"4\",\"alerts\":{}}",
                webhook(String.join(",", Collections.nCopies(101, firing(fingerprint())))));
        for (String body : bodies) {
            send(body).andExpect(status().isBadRequest())
                    .andExpect(jsonPath("$.title").value("Invalid alert payload"));
        }
        send(webhook(String.join(",", Collections.nCopies(101, firing(fingerprint())))))
                .andExpect(jsonPath("$.detail").value("at most 100 alerts per request"));
    }

    @Test
    void bodyOver256KbIs413AndNothingIsCreated() throws Exception {
        String fp = fingerprint();
        String padding = "x".repeat(AlertmanagerController.MAX_BODY_BYTES);
        String body = webhook(firing(fp)).replace("\"receiver\":\"core-api\"", "\"receiver\":\"" + padding + "\"");

        send(body).andExpect(status().isContentTooLarge())
                .andExpect(jsonPath("$.title").value("Payload too large"));
        assertThat(incidentsFor(fp)).isZero();
    }

    @Test
    void concurrentWebhooksForTheSameAlertCreateOneIncident() throws Exception {
        int rounds = 5;
        int senders = 4;
        ExecutorService pool = Executors.newFixedThreadPool(senders);
        try {
            for (int round = 0; round < rounds; round++) {
                String fp = fingerprint();
                String body = webhook(firing(fp));
                CountDownLatch start = new CountDownLatch(1);
                List<Future<String>> results = new ArrayList<>();
                for (int i = 0; i < senders; i++) {
                    Callable<String> call = () -> {
                        start.await();
                        return ok(body);
                    };
                    results.add(pool.submit(call));
                }
                start.countDown();
                int created = 0;
                int deduplicated = 0;
                for (Future<String> result : results) {
                    String response = result.get();
                    created += JsonPath.<Integer>read(response, "$.created");
                    deduplicated += JsonPath.<Integer>read(response, "$.deduplicated");
                }
                assertThat(created).as("round %d", round).isEqualTo(1);
                assertThat(deduplicated).isEqualTo(senders - 1);
                assertThat(incidentsFor(fp)).isEqualTo(1);
                // The losers' incidents and outbox events were rolled back, not left behind.
                assertThat(jdbc.queryForObject("""
                        SELECT count(*) FROM outbox_events o JOIN incidents i ON i.id = o.aggregate_id
                        WHERE i.raw_payload ->> 'fingerprint' = ?""", Integer.class, fp)).isEqualTo(1);
            }
        } finally {
            pool.shutdownNow();
        }
    }

    /**
     * Deterministic version of the race: another transaction holds the episode's key (uncommitted) while the webhook
     * runs. The webhook's claim waits for it, then finds the key taken, rolls back its own incident and outbox event
     * and reports the alert as deduplicated.
     */
    @Test
    void webhookThatLosesTheClaimRollsBackItsIncident() throws Exception {
        String fp = fingerprint();
        UUID winner = UUID.randomUUID();
        CountDownLatch claimed = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        ExecutorService pool = Executors.newSingleThreadExecutor();
        try {
            Future<?> holder = pool.submit(() -> new TransactionTemplate(transactionManager).executeWithoutResult(tx -> {
                jdbc.update("""
                        INSERT INTO incidents (id, source, service_name, severity, title, raw_payload, status, created_at)
                        VALUES (?, 'alertmanager', 'checkout-demo', 'CRITICAL', 'winner',
                                jsonb_build_object('fingerprint', ?::text), 'OPEN', now())""", winner, fp);
                jdbc.update("""
                        INSERT INTO alert_receipts (id, fingerprint, starts_at, incident_id, service_name)
                        VALUES (?, ?, ?, ?, 'checkout-demo')""", UUID.randomUUID(), fp,
                        Timestamp.from(Instant.parse(STARTS_AT)), winner);
                claimed.countDown();
                try {
                    assertThat(release.await(30, TimeUnit.SECONDS)).isTrue();
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                }
            }));
            assertThat(claimed.await(30, TimeUnit.SECONDS)).isTrue();

            ExecutorService sender = Executors.newSingleThreadExecutor();
            try {
                Future<String> response = sender.submit(() -> ok(webhook(firing(fp))));
                // Give the webhook time to reach the blocked INSERT, then let the holder commit.
                waitForLockWait();
                release.countDown();
                holder.get(30, TimeUnit.SECONDS);

                String body = response.get(30, TimeUnit.SECONDS);
                assertThat((Integer) JsonPath.read(body, "$.created")).isZero();
                assertThat((Integer) JsonPath.read(body, "$.deduplicated")).isEqualTo(1);
            } finally {
                sender.shutdownNow();
            }
            assertThat(jdbc.queryForList("SELECT id FROM incidents WHERE raw_payload ->> 'fingerprint' = ?", UUID.class,
                    fp)).containsExactly(winner);
            assertThat(jdbc.queryForObject("""
                    SELECT count(*) FROM outbox_events o JOIN incidents i ON i.id = o.aggregate_id
                    WHERE i.raw_payload ->> 'fingerprint' = ?""", Integer.class, fp)).isZero();
        } finally {
            release.countDown();
            pool.shutdownNow();
        }
    }

    /** Waits until some session is blocked on a lock (the webhook's INSERT ... ON CONFLICT). */
    private void waitForLockWait() throws InterruptedException {
        for (int i = 0; i < 300; i++) {
            Integer waiting = jdbc.queryForObject("""
                    SELECT count(*) FROM pg_stat_activity
                    WHERE wait_event_type = 'Lock' AND query LIKE 'INSERT INTO alert_receipts%'""", Integer.class);
            if (waiting != null && waiting > 0) {
                return;
            }
            Thread.sleep(50);
        }
        throw new AssertionError("the webhook never waited for the held episode key");
    }
}
