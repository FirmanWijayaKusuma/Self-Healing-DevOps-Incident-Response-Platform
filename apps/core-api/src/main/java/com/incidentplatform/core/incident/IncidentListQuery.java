package com.incidentplatform.core.incident;

import com.incidentplatform.core.investigation.InvestigationStatus;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.UUID;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * {@code GET /api/v1/incidents}: newest first, keyset pagination on {@code (created_at DESC, id DESC)}.
 *
 * <p>One SQL statement per page: incidents LEFT JOIN their (at most one) investigation, plus a correlated count of
 * PROPOSED proposals that have not expired (database clock), no query per item. The page is read with
 * {@code limit + 1} rows to know whether a next page exists. Index: Flyway V8.
 */
@Service
public class IncidentListQuery {

    public static final int DEFAULT_LIMIT = 20;
    public static final int MAX_LIMIT = 100;
    static final int MAX_SERVICE_NAME_LENGTH = 200;

    private static final String SELECT = """
            SELECT i.id, i.source, i.service_name, i.severity, i.title, i.created_at,
                   inv.status AS investigation_status, inv.priority, inv.category, inv.processor_version,
                   (SELECT count(*) FROM remediation_proposals p
                    WHERE p.incident_id = i.id AND p.status = 'PROPOSED' AND p.expires_at > now()) AS pending_proposals
            FROM incidents i
            LEFT JOIN investigations inv ON inv.incident_id = i.id
            """;

    private final JdbcTemplate jdbc;

    public IncidentListQuery(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    /** Filter on the investigation: COMPLETED / FAILED, or PENDING = no investigation stored yet. */
    public enum InvestigationFilter {
        COMPLETED,
        FAILED,
        PENDING
    }

    /** The validated parameters of one request. */
    public record Criteria(int limit, IncidentCursor cursor, IncidentSeverity severity, String serviceName,
            InvestigationFilter investigationStatus) {

        /** Parses the raw query parameters; anything invalid is an {@link InvalidIncidentQueryException}. */
        public static Criteria parse(String limit, String cursor, String severity, String serviceName,
                String investigationStatus) {
            return new Criteria(parseLimit(limit), cursor == null ? null : IncidentCursor.decode(cursor),
                    parseEnum(IncidentSeverity.class, "severity", severity),
                    parseServiceName(serviceName),
                    parseEnum(InvestigationFilter.class, "investigationStatus", investigationStatus));
        }

        private static int parseLimit(String value) {
            if (value == null) {
                return DEFAULT_LIMIT;
            }
            try {
                int limit = Integer.parseInt(value.strip());
                if (limit >= 1 && limit <= MAX_LIMIT) {
                    return limit;
                }
            } catch (NumberFormatException ex) {
                // reported below
            }
            throw new InvalidIncidentQueryException("limit must be a whole number from 1 to " + MAX_LIMIT);
        }

        private static String parseServiceName(String value) {
            if (value == null) {
                return null;
            }
            String name = value.strip();
            if (name.isEmpty() || name.length() > MAX_SERVICE_NAME_LENGTH) {
                throw new InvalidIncidentQueryException(
                        "serviceName must be 1 to " + MAX_SERVICE_NAME_LENGTH + " characters");
            }
            return name;
        }

        private static <E extends Enum<E>> E parseEnum(Class<E> type, String name, String value) {
            if (value == null) {
                return null;
            }
            try {
                return Enum.valueOf(type, value.strip().toUpperCase(Locale.ROOT));
            } catch (IllegalArgumentException ex) {
                List<String> allowed = new ArrayList<>();
                for (E constant : type.getEnumConstants()) {
                    allowed.add(constant.name());
                }
                throw new InvalidIncidentQueryException(name + " must be one of " + String.join(", ", allowed));
            }
        }
    }

    @Transactional(readOnly = true)
    public IncidentPage find(Criteria criteria) {
        StringBuilder sql = new StringBuilder(SELECT);
        List<String> conditions = new ArrayList<>();
        List<Object> args = new ArrayList<>();
        if (criteria.severity() != null) {
            conditions.add("i.severity = ?");
            args.add(criteria.severity().name());
        }
        if (criteria.serviceName() != null) {
            conditions.add("i.service_name = ?");
            args.add(criteria.serviceName());
        }
        if (criteria.investigationStatus() == InvestigationFilter.PENDING) {
            conditions.add("inv.id IS NULL");
        } else if (criteria.investigationStatus() != null) {
            conditions.add("inv.status = ?");
            args.add(criteria.investigationStatus().name());
        }
        if (criteria.cursor() != null) {
            conditions.add("(i.created_at, i.id) < (?, ?)");
            args.add(OffsetDateTime.ofInstant(criteria.cursor().createdAt(), ZoneOffset.UTC));
            args.add(criteria.cursor().id());
        }
        if (!conditions.isEmpty()) {
            sql.append("WHERE ").append(String.join(" AND ", conditions)).append('\n');
        }
        sql.append("ORDER BY i.created_at DESC, i.id DESC\nLIMIT ?");
        args.add(criteria.limit() + 1);

        List<IncidentPage.Item> rows = jdbc.query(sql.toString(), (rs, row) -> item(rs), args.toArray());
        if (rows.size() <= criteria.limit()) {
            return new IncidentPage(rows, null);
        }
        List<IncidentPage.Item> page = List.copyOf(rows.subList(0, criteria.limit()));
        IncidentPage.Item last = page.getLast();
        return new IncidentPage(page, new IncidentCursor(last.createdAt(), last.id()).encode());
    }

    private static IncidentPage.Item item(ResultSet rs) throws SQLException {
        String investigationStatus = rs.getString("investigation_status");
        IncidentPage.InvestigationHeadline investigation = investigationStatus == null ? null
                : new IncidentPage.InvestigationHeadline(InvestigationStatus.valueOf(investigationStatus),
                        rs.getString("priority"), rs.getString("category"), rs.getString("processor_version"));
        return new IncidentPage.Item(rs.getObject("id", UUID.class), rs.getString("source"),
                rs.getString("service_name"), IncidentSeverity.valueOf(rs.getString("severity")),
                rs.getString("title"), rs.getObject("created_at", OffsetDateTime.class).toInstant(), investigation,
                rs.getInt("pending_proposals"));
    }
}
