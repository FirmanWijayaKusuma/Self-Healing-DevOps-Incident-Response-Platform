package com.incidentplatform.core.security;

import java.sql.Timestamp;
import java.time.Duration;
import java.time.Instant;
import java.util.Optional;
import java.util.UUID;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.dao.DataAccessException;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;

/**
 * Looks a token up by its SHA-256 in api_tokens (Flyway V7). Validity (not revoked, not expired, user active) is
 * judged in the same query with the database clock, so every invalid case looks the same: no row.
 *
 * <p>{@code last_used_at} is written at most once per minute per token: the query returns the stored value and
 * the database time, and the UPDATE is only issued when the stored value is older than a minute. The UPDATE's own
 * condition keeps concurrent requests from writing twice within the minute.
 */
@Component
class DatabaseApiTokenAuthenticator implements ApiTokenAuthenticator {

    static final Duration LAST_USED_RESOLUTION = Duration.ofMinutes(1);

    private static final Logger log = LoggerFactory.getLogger(DatabaseApiTokenAuthenticator.class);

    private static final String FIND_VALID = """
            SELECT t.id AS token_id, t.last_used_at, now() AS db_now, u.id AS user_id, u.username, u.role
            FROM api_tokens t JOIN api_users u ON u.id = t.user_id
            WHERE t.token_hash = ?
              AND t.revoked_at IS NULL
              AND (t.expires_at IS NULL OR t.expires_at > now())
              AND u.active
            """;

    private static final String TOUCH = """
            UPDATE api_tokens SET last_used_at = now()
            WHERE id = ? AND (last_used_at IS NULL OR last_used_at <= now() - interval '1 minute')
            """;

    private final JdbcTemplate jdbc;

    DatabaseApiTokenAuthenticator(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    @Override
    public Optional<ApiPrincipal> authenticate(String token) {
        if (!ApiTokens.looksLikeToken(token)) {
            return Optional.empty();
        }
        Optional<Match> match = jdbc.query(FIND_VALID, (rs, row) -> new Match(
                new ApiPrincipal(rs.getObject("user_id", UUID.class), rs.getString("username"),
                        ApiRole.valueOf(rs.getString("role")), rs.getObject("token_id", UUID.class)),
                needsTouch(instant(rs.getTimestamp("last_used_at")), instant(rs.getTimestamp("db_now")))),
                ApiTokens.hash(token)).stream().findFirst();
        match.filter(Match::stale).ifPresent(found -> touch(found.principal().tokenId()));
        return match.map(Match::principal);
    }

    private record Match(ApiPrincipal principal, boolean stale) {
    }

    /** True when {@code lastUsed} is unset or at least a minute before {@code now}. */
    static boolean needsTouch(Instant lastUsed, Instant now) {
        return lastUsed == null || !lastUsed.isAfter(now.minus(LAST_USED_RESOLUTION));
    }

    private void touch(UUID tokenId) {
        try {
            jdbc.update(TOUCH, tokenId);
        } catch (DataAccessException ex) {
            // Bookkeeping only: the request is still authenticated. The message never contains the token.
            log.warn("could not update last_used_at of API token {}: {}", tokenId, ex.getClass().getSimpleName());
        }
    }

    private static Instant instant(Timestamp timestamp) {
        return timestamp == null ? null : timestamp.toInstant();
    }
}
