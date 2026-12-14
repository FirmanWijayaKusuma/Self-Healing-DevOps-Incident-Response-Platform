package com.incidentplatform.core.alert;

import static org.assertj.core.api.Assertions.assertThat;

import com.incidentplatform.core.alert.AlertmanagerAlert.Firing;
import com.incidentplatform.core.alert.AlertmanagerAlert.Parsed;
import com.incidentplatform.core.alert.AlertmanagerAlert.Resolved;
import com.incidentplatform.core.alert.AlertmanagerAlert.Skipped;
import com.incidentplatform.core.incident.IncidentSeverity;
import java.time.Instant;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

class AlertmanagerAlertTest {

    private static final JsonMapper JSON = JsonMapper.builder().build();
    private static final Instant NOW = Instant.parse("2026-12-14T12:00:00Z");

    private static ObjectNode alert() {
        return (ObjectNode) JSON.readTree("""
                {"status":"firing",
                 "labels":{"alertname":"CheckoutDemoHighErrorRate","service":"checkout-demo","severity":"critical",
                           "instance":"checkout-demo:8090"},
                 "annotations":{"summary":"Checkout error rate above 20%","description":"30% of requests fail"},
                 "startsAt":"2026-12-14T10:00:00.123456789Z","endsAt":"0001-01-01T00:00:00Z",
                 "generatorURL":"http://prometheus:9090/graph?g0.expr=x","fingerprint":"a1b2c3d4e5f60718"}""");
    }

    private static Parsed parse(JsonNode node) {
        return AlertmanagerAlert.parse(node, NOW);
    }

    @Test
    void firingAlertBecomesAnIncidentRequest() {
        Firing firing = (Firing) parse(alert());

        assertThat(firing.fingerprint()).isEqualTo("a1b2c3d4e5f60718");
        // PostgreSQL keeps microseconds; the episode key is truncated the same way on every notification.
        assertThat(firing.startsAt()).isEqualTo(Instant.parse("2026-12-14T10:00:00.123456Z"));
        assertThat(firing.alertname()).isEqualTo("CheckoutDemoHighErrorRate");
        assertThat(firing.incident().source()).isEqualTo("alertmanager");
        assertThat(firing.incident().serviceName()).isEqualTo("checkout-demo");
        assertThat(firing.incident().severity()).isEqualTo(IncidentSeverity.CRITICAL);
        assertThat(firing.incident().title()).isEqualTo("Checkout error rate above 20%");
        assertThat(firing.incident().rawPayload())
                .containsOnlyKeys("labels", "annotations", "startsAt", "fingerprint", "generatorURL")
                .containsEntry("startsAt", "2026-12-14T10:00:00.123456789Z")
                .containsEntry("fingerprint", "a1b2c3d4e5f60718");
        assertThat(firing.incident().rawPayload().get("labels")).isEqualTo(Map.of("alertname",
                "CheckoutDemoHighErrorRate", "service", "checkout-demo", "severity", "critical",
                "instance", "checkout-demo:8090"));
    }

    @ParameterizedTest
    @CsvSource(nullValues = "null", value = {
            "critical, CRITICAL", "CRITICAL, CRITICAL", "high, HIGH", "warning, MEDIUM", "info, LOW", "Info, LOW",
            "page, MEDIUM", "'', MEDIUM", "null, MEDIUM"})
    void severityMapping(String label, IncidentSeverity expected) {
        ObjectNode node = alert();
        ObjectNode labels = (ObjectNode) node.get("labels");
        if (label == null) {
            labels.remove("severity");
        } else {
            labels.put("severity", label);
        }
        assertThat(((Firing) parse(node)).incident().severity()).isEqualTo(expected);
    }

    @Test
    void titleFallsBackToAlertnameAndIsCutToTheColumnSize() {
        ObjectNode node = alert();
        ((ObjectNode) node.get("annotations")).put("summary", "  ");
        assertThat(((Firing) parse(node)).incident().title()).isEqualTo("CheckoutDemoHighErrorRate");

        node.remove("annotations");
        ((ObjectNode) node.get("labels")).remove("alertname");
        Firing untitled = (Firing) parse(node);
        assertThat(untitled.incident().title()).isEqualTo(AlertmanagerAlert.UNTITLED);
        assertThat(untitled.alertname()).isNull();

        ObjectNode longTitle = alert();
        ((ObjectNode) longTitle.get("annotations")).put("summary", "x".repeat(499) + "😀" + "tail");
        String title = ((Firing) parse(longTitle)).incident().title();
        assertThat(title).hasSizeLessThanOrEqualTo(500).isEqualTo("x".repeat(499));   // no half surrogate pair
    }

    @Test
    void serviceLabelIsRequiredAndBounded() {
        ObjectNode missing = alert();
        ((ObjectNode) missing.get("labels")).remove("service");
        assertThat(parse(missing)).isEqualTo(new Skipped("label service is missing"));

        ObjectNode blank = alert();
        ((ObjectNode) blank.get("labels")).put("service", "   ");
        assertThat(parse(blank)).isEqualTo(new Skipped("label service is missing"));

        ObjectNode tooLong = alert();
        ((ObjectNode) tooLong.get("labels")).put("service", "s".repeat(201));
        assertThat(parse(tooLong)).isEqualTo(new Skipped("label service is longer than 200 characters"));

        ObjectNode padded = alert();
        ((ObjectNode) padded.get("labels")).put("service", "  checkout-demo ");
        assertThat(((Firing) parse(padded)).incident().serviceName()).isEqualTo("checkout-demo");
    }

    @Test
    void malformedAlertsAreSkippedWithAFixedReason() {
        assertThat(parse(JSON.readTree("\"text\""))).isEqualTo(new Skipped("alert is not an object"));

        ObjectNode status = alert().put("status", "pending");
        assertThat(parse(status)).isEqualTo(new Skipped("status must be firing or resolved"));

        ObjectNode fingerprint = alert().put("fingerprint", "<script>");
        assertThat(parse(fingerprint)).isEqualTo(new Skipped("fingerprint is missing or invalid"));

        ObjectNode noFingerprint = alert();
        noFingerprint.remove("fingerprint");
        assertThat(parse(noFingerprint)).isEqualTo(new Skipped("fingerprint is missing or invalid"));

        assertThat(parse(alert().put("startsAt", "yesterday"))).isEqualTo(new Skipped("startsAt is missing or invalid"));
        assertThat(parse(alert().put("startsAt", "0001-01-01T00:00:00Z")))
                .isEqualTo(new Skipped("startsAt is missing or invalid"));

        ObjectNode labels = alert();
        labels.put("labels", "service=checkout-demo");
        assertThat(parse(labels)).isEqualTo(new Skipped("labels are missing"));
    }

    @Test
    void resolvedAlertUsesEndsAtOrNow() {
        ObjectNode offset = alert().put("status", "resolved").put("endsAt", "2026-12-14T17:05:00+07:00");
        assertThat(parse(offset)).isEqualTo(new Resolved("a1b2c3d4e5f60718",
                Instant.parse("2026-12-14T10:00:00.123456Z"), Instant.parse("2026-12-14T10:05:00Z")));

        // 10:05+07:00 is 03:05Z, before startsAt: not a valid end, so the time of receipt is used.
        ObjectNode beforeStart = alert().put("status", "resolved").put("endsAt", "2026-12-14T10:05:00+07:00");
        assertThat(((Resolved) parse(beforeStart)).endsAt()).isEqualTo(NOW);

        ObjectNode later = alert().put("status", "resolved").put("endsAt", "2026-12-14T10:05:00Z");
        assertThat(((Resolved) parse(later)).endsAt()).isEqualTo(Instant.parse("2026-12-14T10:05:00Z"));

        ObjectNode zero = alert().put("status", "resolved");   // endsAt is Go's zero time
        assertThat(((Resolved) parse(zero)).endsAt()).isEqualTo(NOW);

        // A resolved alert needs no service label: it is matched by its episode, not by its labels.
        ObjectNode noService = alert().put("status", "resolved").put("endsAt", "2026-12-14T10:05:00Z");
        ((ObjectNode) noService.get("labels")).remove("service");
        assertThat(parse(noService)).isInstanceOf(Resolved.class);
    }

    @Test
    void rawPayloadIsBounded() {
        ObjectNode node = alert();
        ObjectNode labels = (ObjectNode) node.get("labels");
        for (int i = 0; i < 40; i++) {
            labels.put("extra%02d".formatted(i), "v");
        }
        ((ObjectNode) node.get("annotations")).put("description", "d".repeat(5000));
        node.put("generatorURL", "http://prometheus/" + "g".repeat(3000));

        Map<String, Object> raw = ((Firing) parse(node)).incident().rawPayload();

        assertThat(raw).containsEntry("truncated", true);
        @SuppressWarnings("unchecked")
        Map<String, String> keptLabels = (Map<String, String>) raw.get("labels");
        assertThat(keptLabels).hasSize(AlertmanagerAlert.MAX_MAP_ENTRIES);
        @SuppressWarnings("unchecked")
        Map<String, String> keptAnnotations = (Map<String, String>) raw.get("annotations");
        assertThat(keptAnnotations.get("description")).hasSize(AlertmanagerAlert.MAX_VALUE);
        assertThat((String) raw.get("generatorURL")).hasSize(AlertmanagerAlert.MAX_URL);

        // Non-string label values (not sent by Alertmanager) are kept as their JSON text, not dropped.
        ObjectNode numeric = alert();
        ((ObjectNode) numeric.get("labels")).put("replicas", 3);
        @SuppressWarnings("unchecked")
        Map<String, String> numericLabels = (Map<String, String>) ((Firing) parse(numeric)).incident().rawPayload()
                .get("labels");
        assertThat(numericLabels).containsEntry("replicas", "3");
    }
}
