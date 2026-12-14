package com.incidentplatform.core.alert;

import java.sql.Timestamp;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;
import tools.jackson.databind.json.JsonMapper;

/** {@code alert_receipts} (Flyway V9) and the ALERT rows of {@code audit_logs}. Plain JDBC, no check-then-insert. */
@Repository
public class AlertReceiptRepository {

    public static final String AUDIT_ENTITY_TYPE = "ALERT";
    public static final String AUDIT_ACTION_RESOLVED = "ALERT_RESOLVED";

    private final JdbcTemplate jdbc;
    private final JsonMapper json;

    public AlertReceiptRepository(JdbcTemplate jdbc, JsonMapper json) {
        this.jdbc = jdbc;
        this.json = json;
    }

    /** A receipt that was resolved by this call. */
    public record ResolvedReceipt(UUID id, UUID incidentId, String alertname) {
    }

    /** Marks a known episode as seen again. True if the episode has a receipt. */
    public boolean touch(String fingerprint, Instant startsAt) {
        return jdbc.update("""
                UPDATE alert_receipts SET last_seen_at = greatest(last_seen_at, now())
                WHERE fingerprint = ? AND starts_at = ?
                """, fingerprint, Timestamp.from(startsAt)) == 1;
    }

    /**
     * Claims the episode for {@code incidentId}. False if another transaction already holds it: PostgreSQL makes a
     * concurrent insert of the same key wait for the first transaction and then do nothing.
     */
    public boolean claim(String fingerprint, Instant startsAt, UUID incidentId, String alertname, String serviceName) {
        return jdbc.update("""
                INSERT INTO alert_receipts (id, fingerprint, starts_at, incident_id, alertname, service_name)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (fingerprint, starts_at) DO NOTHING
                """, UUID.randomUUID(), fingerprint, Timestamp.from(startsAt), incidentId, alertname,
                serviceName) == 1;
    }

    /**
     * FIRING → RESOLVED for the episode. Empty when there is no receipt or it is already resolved; the row lock makes
     * a concurrent second resolution see RESOLVED and change nothing.
     */
    public Optional<ResolvedReceipt> resolve(String fingerprint, Instant startsAt, Instant endsAt) {
        List<ResolvedReceipt> rows = jdbc.query("""
                UPDATE alert_receipts
                SET status = 'RESOLVED', resolved_at = ?, last_seen_at = greatest(last_seen_at, now())
                WHERE fingerprint = ? AND starts_at = ? AND status = 'FIRING'
                RETURNING id, incident_id, alertname
                """, (rs, row) -> new ResolvedReceipt(rs.getObject("id", UUID.class),
                rs.getObject("incident_id", UUID.class), rs.getString("alertname")),
                Timestamp.from(endsAt), fingerprint, Timestamp.from(startsAt));
        return rows.stream().findFirst();
    }

    public void auditResolved(ResolvedReceipt receipt, String fingerprint, Instant startsAt, Instant endsAt,
            String actor) {
        Map<String, Object> details = new LinkedHashMap<>();
        details.put("fingerprint", fingerprint);
        if (receipt.alertname() != null) {
            details.put("alertname", receipt.alertname());
        }
        details.put("startsAt", startsAt.toString());
        details.put("endsAt", endsAt.toString());
        jdbc.update("""
                INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
                VALUES (?, ?, ?, ?, ?, ?::jsonb)
                """, receipt.incidentId(), AUDIT_ENTITY_TYPE, receipt.id(), AUDIT_ACTION_RESOLVED, actor,
                json.writeValueAsString(details));
    }
}
