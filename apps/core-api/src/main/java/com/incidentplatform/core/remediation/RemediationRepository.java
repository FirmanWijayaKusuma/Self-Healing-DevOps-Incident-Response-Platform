package com.incidentplatform.core.remediation;

import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Repository;
import tools.jackson.core.type.TypeReference;
import tools.jackson.databind.json.JsonMapper;

/**
 * {@code remediation_proposals} (written by the worker) and the append-only {@code audit_logs}. Status changes
 * are conditional UPDATEs on {@code status = 'PROPOSED'}, so of two concurrent decisions only one can win.
 * Expiry is judged with the database clock ({@code now()}), the same clock that set {@code created_at}.
 * audit_logs is only ever inserted into here; V5's trigger refuses UPDATE and DELETE.
 */
@Repository
public class RemediationRepository {

    private static final TypeReference<Map<String, Object>> JSON_OBJECT = new TypeReference<>() {
    };

    private static final String SELECT_PROPOSAL = """
            SELECT id, incident_id, investigation_id, action_type, parameters::text AS parameters, risk_level,
                   rationale,
                   CASE WHEN status = 'PROPOSED' AND expires_at <= now() THEN 'EXPIRED' ELSE status END AS status,
                   decided_by, decision_reason, decided_at, expires_at, created_at, updated_at
            FROM remediation_proposals
            """;

    private final JdbcTemplate jdbc;
    private final JsonMapper json;

    public RemediationRepository(JdbcTemplate jdbc, JsonMapper json) {
        this.jdbc = jdbc;
        this.json = json;
    }

    public List<RemediationProposal> findByIncident(UUID incidentId) {
        return jdbc.query(SELECT_PROPOSAL + " WHERE incident_id = ? ORDER BY created_at, action_type",
                this::proposal, incidentId);
    }

    public Optional<RemediationProposal> findById(UUID id) {
        return jdbc.query(SELECT_PROPOSAL + " WHERE id = ?", this::proposal, id).stream().findFirst();
    }

    /** PROPOSED and not expired -> {@code decision}. Returns the number of rows changed (0 or 1). */
    public int decide(UUID id, ProposalStatus decision, String actor, String reason) {
        return jdbc.update("""
                UPDATE remediation_proposals
                SET status = ?, decided_by = ?, decision_reason = ?, decided_at = now(), updated_at = now()
                WHERE id = ? AND status = 'PROPOSED' AND expires_at > now()
                """, decision.name(), actor, reason, id);
    }

    /** PROPOSED and past expires_at -> EXPIRED. Returns the number of rows changed (0 or 1). */
    public int expire(UUID id) {
        return jdbc.update("""
                UPDATE remediation_proposals SET status = 'EXPIRED', updated_at = now()
                WHERE id = ? AND status = 'PROPOSED' AND expires_at <= now()
                """, id);
    }

    public void appendAudit(UUID incidentId, String entityType, UUID entityId, String action, String actor,
            Map<String, Object> details) {
        jdbc.update("""
                INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
                VALUES (?, ?, ?, ?, ?, ?::jsonb)
                """, incidentId, entityType, entityId, action, actor, json.writeValueAsString(details));
    }

    public List<AuditLogEntry> auditLogForIncident(UUID incidentId) {
        return jdbc.query("""
                SELECT id, incident_id, entity_type, entity_id, action, actor, details::text AS details, created_at
                FROM audit_logs WHERE incident_id = ? ORDER BY id
                """, (rs, row) -> new AuditLogEntry(rs.getLong("id"), rs.getObject("incident_id", UUID.class),
                rs.getString("entity_type"), rs.getObject("entity_id", UUID.class), rs.getString("action"),
                rs.getString("actor"), json.readValue(rs.getString("details"), JSON_OBJECT),
                instant(rs, "created_at")), incidentId);
    }

    /** The execution of a proposal (V6) and its recovery verification (V10), written by the worker; only read here. */
    public Optional<RemediationExecution> findExecution(UUID proposalId) {
        return jdbc.query("""
                SELECT e.id, e.proposal_id, e.event_id, e.status, e.executor, e.result::text AS result, e.error,
                       e.started_at, e.finished_at, e.created_at, e.updated_at,
                       v.status AS verification_status, v.checked_at AS verification_checked_at,
                       v.details::text AS verification_details
                FROM remediation_executions e
                LEFT JOIN remediation_verifications v ON v.execution_id = e.id
                WHERE e.proposal_id = ?
                """, (rs, row) -> new RemediationExecution(
                rs.getObject("id", UUID.class),
                rs.getObject("proposal_id", UUID.class),
                rs.getObject("event_id", UUID.class),
                rs.getString("status"),
                rs.getString("executor"),
                rs.getString("result") == null ? null : json.readValue(rs.getString("result"), JSON_OBJECT),
                rs.getString("error"),
                instant(rs, "started_at"),
                instant(rs, "finished_at"),
                instant(rs, "created_at"),
                instant(rs, "updated_at"),
                verification(rs)), proposalId).stream().findFirst();
    }

    private RemediationExecution.Verification verification(ResultSet rs) throws SQLException {
        String status = rs.getString("verification_status");
        return status == null ? null : new RemediationExecution.Verification(status,
                instant(rs, "verification_checked_at"),
                json.readValue(rs.getString("verification_details"), JSON_OBJECT));
    }

    private RemediationProposal proposal(ResultSet rs, int row) throws SQLException {
        return new RemediationProposal(
                rs.getObject("id", UUID.class),
                rs.getObject("incident_id", UUID.class),
                rs.getObject("investigation_id", UUID.class),
                rs.getString("action_type"),
                json.readValue(rs.getString("parameters"), JSON_OBJECT),
                rs.getString("risk_level"),
                rs.getString("rationale"),
                ProposalStatus.valueOf(rs.getString("status")),
                rs.getString("decided_by"),
                rs.getString("decision_reason"),
                instant(rs, "decided_at"),
                instant(rs, "expires_at"),
                instant(rs, "created_at"),
                instant(rs, "updated_at"));
    }

    private static Instant instant(ResultSet rs, String column) throws SQLException {
        Timestamp timestamp = rs.getTimestamp(column);
        return timestamp == null ? null : timestamp.toInstant();
    }
}
