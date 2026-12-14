package com.incidentplatform.core.security;

import java.sql.ResultSet;
import java.sql.SQLException;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.UUID;
import java.util.regex.Pattern;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;
import tools.jackson.databind.json.JsonMapper;

/**
 * Creates, revokes and lists API tokens (Flyway V7). Used by the CLI only; there is no HTTP endpoint for it.
 * Every change writes an audit_logs row (entity_type API_TOKEN, entity = the token id) in the same transaction.
 * The plain token exists only in the {@link CreatedToken} returned once; the database keeps its SHA-256.
 */
@Service
public class ApiTokenService {

    public static final String AUDIT_ENTITY = "API_TOKEN";
    static final Pattern USERNAME = Pattern.compile("[a-z0-9._-]{3,64}");
    static final int MAX_NAME_LENGTH = 100;
    static final int MAX_EXPIRES_DAYS = 3650;

    private final JdbcTemplate jdbc;
    private final JsonMapper json;

    public ApiTokenService(JdbcTemplate jdbc, JsonMapper json) {
        this.jdbc = jdbc;
        this.json = json;
    }

    /** Returned once by {@link #create}; {@code token} is the only copy of the plain token. */
    public record CreatedToken(String token, UUID tokenId, String prefix, String username, ApiRole role,
            boolean userCreated, Instant expiresAt) {

        @Override
        public String toString() {  // never print the token by accident
            return "CreatedToken[" + prefix + " for " + username + " (" + role + ")]";
        }
    }

    public record TokenSummary(String prefix, String username, ApiRole role, boolean userActive, String name,
            Instant createdAt, Instant expiresAt, Instant revokedAt, Instant lastUsedAt) {
    }

    public record RevokedToken(UUID tokenId, String prefix, String username, String name) {
    }

    /**
     * Creates a token for {@code username}, creating the user with {@code role} when it does not exist yet. For an
     * existing user {@code role} may be null; when given it must equal the user's role (a token never changes a
     * user's role). An inactive user gets no token.
     */
    @Transactional
    public CreatedToken create(String username, ApiRole role, String name, Integer expiresDays, String actor) {
        String user = normalizeUsername(username);
        String tokenName = name == null ? "" : name.strip();
        if (tokenName.isEmpty() || tokenName.length() > MAX_NAME_LENGTH) {
            throw new TokenCommandException("--name is required (1.." + MAX_NAME_LENGTH + " characters)");
        }
        if (expiresDays != null && (expiresDays < 1 || expiresDays > MAX_EXPIRES_DAYS)) {
            throw new TokenCommandException("--expires-days must be between 1 and " + MAX_EXPIRES_DAYS);
        }

        boolean userCreated = false;
        List<Map<String, Object>> existing = jdbc.queryForList(
                "SELECT id, role, active FROM api_users WHERE username = ? FOR UPDATE", user);
        UUID userId;
        ApiRole userRole;
        if (existing.isEmpty()) {
            if (role == null) {
                throw new TokenCommandException("user " + user + " does not exist; --role is required to create it");
            }
            userId = UUID.randomUUID();
            int inserted = jdbc.update("""
                    INSERT INTO api_users (id, username, role) VALUES (?, ?, ?)
                    ON CONFLICT (username) DO NOTHING""", userId, user, role.name());
            if (inserted == 0) {
                throw new TokenCommandException("user " + user + " was created concurrently; run the command again");
            }
            userRole = role;
            userCreated = true;
        } else {
            Map<String, Object> row = existing.getFirst();
            userId = (UUID) row.get("id");
            userRole = ApiRole.valueOf((String) row.get("role"));
            if (role != null && role != userRole) {
                throw new TokenCommandException("user " + user + " already exists with role " + userRole
                        + "; a token cannot change it (omit --role or use --role " + userRole + ")");
            }
            if (!(Boolean) row.get("active")) {
                throw new TokenCommandException("user " + user + " is inactive");
            }
        }

        String token = ApiTokens.generate();
        String prefix = ApiTokens.prefixOf(token);
        UUID tokenId = UUID.randomUUID();
        Instant expiresAt = jdbc.queryForObject("""
                INSERT INTO api_tokens (id, user_id, name, token_hash, token_prefix, expires_at)
                VALUES (?, ?, ?, ?, ?, CASE WHEN ?::int IS NULL THEN NULL ELSE now() + make_interval(days => ?::int) END)
                RETURNING expires_at""", (rs, row) -> instant(rs, "expires_at"),
                tokenId, userId, tokenName, ApiTokens.hash(token), prefix, expiresDays, expiresDays);

        Map<String, Object> details = new LinkedHashMap<>();
        details.put("username", user);
        details.put("role", userRole.name());
        details.put("name", tokenName);
        details.put("prefix", prefix);
        details.put("expiresAt", expiresAt == null ? null : expiresAt.toString());
        details.put("userCreated", userCreated);
        audit(tokenId, "TOKEN_CREATED", actor, details);
        return new CreatedToken(token, tokenId, prefix, user, userRole, userCreated, expiresAt);
    }

    /** Revokes the one active token with this prefix. Fails when none or several active tokens match. */
    @Transactional
    public RevokedToken revoke(String prefix, String actor) {
        String wanted = prefix == null ? "" : prefix.strip();
        List<RevokedToken> matches = jdbc.query("""
                SELECT t.id, t.token_prefix, u.username, t.name
                FROM api_tokens t JOIN api_users u ON u.id = t.user_id
                WHERE t.token_prefix = ? AND t.revoked_at IS NULL
                FOR UPDATE OF t""", (rs, row) -> new RevokedToken(rs.getObject("id", UUID.class),
                rs.getString("token_prefix"), rs.getString("username"), rs.getString("name")), wanted);
        if (matches.isEmpty()) {
            throw new TokenCommandException("no active token with prefix " + wanted);
        }
        if (matches.size() > 1) {
            throw new TokenCommandException(matches.size() + " active tokens share the prefix " + wanted
                    + "; revoke is refused (see list-tokens)");
        }
        RevokedToken revoked = matches.getFirst();
        jdbc.update("UPDATE api_tokens SET revoked_at = now() WHERE id = ?", revoked.tokenId());
        Map<String, Object> details = new LinkedHashMap<>();
        details.put("username", revoked.username());
        details.put("name", revoked.name());
        details.put("prefix", revoked.prefix());
        audit(revoked.tokenId(), "TOKEN_REVOKED", actor, details);
        return revoked;
    }

    @Transactional(readOnly = true)
    public List<TokenSummary> list() {
        return jdbc.query("""
                SELECT t.token_prefix, u.username, u.role, u.active, t.name, t.created_at, t.expires_at,
                       t.revoked_at, t.last_used_at
                FROM api_tokens t JOIN api_users u ON u.id = t.user_id
                ORDER BY t.created_at, t.id""", (rs, row) -> new TokenSummary(rs.getString("token_prefix"),
                rs.getString("username"), ApiRole.valueOf(rs.getString("role")), rs.getBoolean("active"),
                rs.getString("name"), instant(rs, "created_at"), instant(rs, "expires_at"),
                instant(rs, "revoked_at"), instant(rs, "last_used_at")));
    }

    static String normalizeUsername(String username) {
        String user = username == null ? "" : username.strip().toLowerCase(Locale.ROOT);
        if (!USERNAME.matcher(user).matches()) {
            throw new TokenCommandException("--user must be 3..64 characters of a-z, 0-9, '.', '_', '-'");
        }
        return user;
    }

    private void audit(UUID tokenId, String action, String actor, Map<String, Object> details) {
        jdbc.update("""
                INSERT INTO audit_logs (incident_id, entity_type, entity_id, action, actor, details)
                VALUES (NULL, ?, ?, ?, ?, ?::jsonb)""",
                AUDIT_ENTITY, tokenId, action, actor, json.writeValueAsString(details));
    }

    private static Instant instant(ResultSet rs, String column) throws SQLException {
        Timestamp timestamp = rs.getTimestamp(column);
        return timestamp == null ? null : timestamp.toInstant();
    }
}
