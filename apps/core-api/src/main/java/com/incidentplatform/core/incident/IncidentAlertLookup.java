package com.incidentplatform.core.incident;

import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.Optional;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;

/** Reads the alert receipt of an incident (unique per incident, Flyway V9). */
@Component
public class IncidentAlertLookup {

    private final JdbcTemplate jdbc;

    public IncidentAlertLookup(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    public Optional<IncidentAlert> forIncident(UUID incidentId) {
        return jdbc.query("""
                SELECT status, alertname, fingerprint, starts_at, last_seen_at, resolved_at
                FROM alert_receipts WHERE incident_id = ?
                """, (rs, row) -> new IncidentAlert(rs.getString("status"), rs.getString("alertname"),
                rs.getString("fingerprint"), instant(rs, "starts_at"), instant(rs, "last_seen_at"),
                instant(rs, "resolved_at")), incidentId).stream().findFirst();
    }

    private static Instant instant(ResultSet rs, String column) throws SQLException {
        Timestamp value = rs.getTimestamp(column);
        return value == null ? null : value.toInstant();
    }
}
