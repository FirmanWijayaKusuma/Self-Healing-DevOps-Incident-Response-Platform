package com.incidentplatform.core.alert;

import com.incidentplatform.core.incident.CreateIncidentRequest;
import com.incidentplatform.core.incident.IncidentSeverity;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;
import java.time.temporal.ChronoUnit;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.TreeMap;
import java.util.regex.Pattern;
import tools.jackson.databind.JsonNode;

/**
 * One alert of an Alertmanager v4 webhook, parsed into what the platform needs. Pure functions, no I/O: every
 * rule about the alert's shape, the severity mapping, the title and the size of the stored payload lives here.
 * A malformed alert is a {@link Skipped} with a fixed reason (never an echo of the input), so one bad alert does
 * not fail the rest of the batch.
 */
public final class AlertmanagerAlert {

    public static final String SOURCE = "alertmanager";

    static final int MAX_SERVICE_NAME = 200;   // incidents.service_name
    static final int MAX_TITLE = 500;          // incidents.title
    static final int MAX_ALERTNAME = 200;      // alert_receipts.alertname
    static final int MAX_MAP_ENTRIES = 32;     // labels / annotations kept in rawPayload
    static final int MAX_KEY = 100;
    static final int MAX_VALUE = 1000;
    static final int MAX_URL = 2000;
    static final String UNTITLED = "Alertmanager alert";

    private static final Pattern FINGERPRINT = Pattern.compile("[A-Za-z0-9._:-]{1,128}");

    private AlertmanagerAlert() {
    }

    /** The result of parsing one alert. */
    public sealed interface Parsed permits Firing, Resolved, Skipped {
    }

    /** A firing alert, ready to become an incident (unless its episode already has one). */
    public record Firing(String fingerprint, Instant startsAt, String alertname, CreateIncidentRequest incident)
            implements Parsed {
    }

    /** A resolved alert; {@code endsAt} is when Alertmanager says it ended (or now, if it did not say). */
    public record Resolved(String fingerprint, Instant startsAt, Instant endsAt) implements Parsed {
    }

    public record Skipped(String reason) implements Parsed {
    }

    public static Parsed parse(JsonNode alert, Instant now) {
        if (alert == null || !alert.isObject()) {
            return new Skipped("alert is not an object");
        }
        String status = text(alert.get("status"));
        String fingerprint = text(alert.get("fingerprint"));
        if (fingerprint == null || !FINGERPRINT.matcher(fingerprint).matches()) {
            return new Skipped("fingerprint is missing or invalid");
        }
        Instant startsAt = instant(text(alert.get("startsAt")));
        if (startsAt == null) {
            return new Skipped("startsAt is missing or invalid");
        }
        JsonNode labels = alert.get("labels");
        if (labels == null || !labels.isObject()) {
            return new Skipped("labels are missing");
        }
        if ("resolved".equals(status)) {
            Instant endsAt = instant(text(alert.get("endsAt")));
            // Alertmanager sends endsAt with a resolved alert; fall back to now rather than refuse the resolution.
            return new Resolved(fingerprint, startsAt, endsAt == null || endsAt.isBefore(startsAt) ? now : endsAt);
        }
        if (!"firing".equals(status)) {
            return new Skipped("status must be firing or resolved");
        }
        String service = text(labels.get("service"));
        if (service == null) {
            return new Skipped("label service is missing");
        }
        if (service.length() > MAX_SERVICE_NAME) {
            return new Skipped("label service is longer than 200 characters");
        }
        JsonNode annotations = alert.get("annotations");
        String alertname = text(labels.get("alertname"));
        return new Firing(fingerprint, startsAt, alertname == null ? null : truncate(alertname, MAX_ALERTNAME),
                new CreateIncidentRequest(SOURCE, service, severity(text(labels.get("severity"))),
                        title(annotations, alertname), rawPayload(alert, labels, annotations, fingerprint)));
    }

    /** critical → CRITICAL, high → HIGH, warning → MEDIUM, info → LOW; anything else or missing → MEDIUM. */
    public static IncidentSeverity severity(String label) {
        if (label == null) {
            return IncidentSeverity.MEDIUM;
        }
        return switch (label.toLowerCase(Locale.ROOT)) {
            case "critical" -> IncidentSeverity.CRITICAL;
            case "high" -> IncidentSeverity.HIGH;
            case "info" -> IncidentSeverity.LOW;
            default -> IncidentSeverity.MEDIUM;   // "warning" and unknown values
        };
    }

    /** annotations.summary, else labels.alertname, cut to the column size. */
    static String title(JsonNode annotations, String alertname) {
        String summary = annotations != null && annotations.isObject() ? text(annotations.get("summary")) : null;
        String title = summary != null ? summary : alertname != null ? alertname : UNTITLED;
        return truncate(title, MAX_TITLE);
    }

    /**
     * Only what describes the alert: labels, annotations, startsAt, fingerprint and generatorURL (not the whole
     * webhook body). At most 32 labels and 32 annotations (sorted by name), keys cut to 100 and values to 1000
     * characters; {@code truncated: true} says something was cut.
     */
    static Map<String, Object> rawPayload(JsonNode alert, JsonNode labels, JsonNode annotations, String fingerprint) {
        boolean[] truncated = {false};
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("labels", boundedMap(labels, truncated));
        payload.put("annotations", annotations != null && annotations.isObject()
                ? boundedMap(annotations, truncated) : Map.of());
        payload.put("startsAt", truncate(text(alert.get("startsAt")), 64));
        payload.put("fingerprint", fingerprint);
        String url = text(alert.get("generatorURL"));
        if (url != null) {
            if (url.length() > MAX_URL) {
                truncated[0] = true;
            }
            payload.put("generatorURL", truncate(url, MAX_URL));
        }
        if (truncated[0]) {
            payload.put("truncated", true);
        }
        return payload;
    }

    private static Map<String, String> boundedMap(JsonNode object, boolean[] truncated) {
        Map<String, String> sorted = new TreeMap<>();
        for (Map.Entry<String, JsonNode> entry : object.properties()) {
            JsonNode value = entry.getValue();
            String text = value == null || value.isNull() ? "" : value.isString() ? value.stringValue() : value.toString();
            sorted.put(entry.getKey(), text);
        }
        Map<String, String> bounded = new LinkedHashMap<>();
        for (Map.Entry<String, String> entry : sorted.entrySet()) {
            if (bounded.size() == MAX_MAP_ENTRIES) {
                truncated[0] = true;
                break;
            }
            String key = entry.getKey();
            String value = entry.getValue();
            if (key.length() > MAX_KEY || value.length() > MAX_VALUE) {
                truncated[0] = true;
            }
            bounded.putIfAbsent(truncate(key, MAX_KEY), truncate(value, MAX_VALUE));
        }
        return bounded;
    }

    /** A non-blank string value, stripped; null for anything else. */
    static String text(JsonNode node) {
        if (node == null || !node.isString()) {
            return null;
        }
        String value = node.stringValue().strip();
        return value.isEmpty() ? null : value;
    }

    /** RFC 3339 time as Alertmanager writes it, at the microsecond precision PostgreSQL keeps. */
    static Instant instant(String value) {
        if (value == null || value.length() > 64) {
            return null;
        }
        try {
            Instant instant = OffsetDateTime.parse(value).toInstant().truncatedTo(ChronoUnit.MICROS);
            // Go's zero time (0001-01-01T00:00:00Z) means "not set".
            return instant.getEpochSecond() <= 0 ? null : instant;
        } catch (DateTimeParseException e) {
            return null;
        }
    }

    /** Cuts to {@code max} characters without splitting a surrogate pair. */
    static String truncate(String value, int max) {
        if (value == null || value.length() <= max) {
            return value;
        }
        int end = Character.isHighSurrogate(value.charAt(max - 1)) ? max - 1 : max;
        return value.substring(0, end);
    }
}
