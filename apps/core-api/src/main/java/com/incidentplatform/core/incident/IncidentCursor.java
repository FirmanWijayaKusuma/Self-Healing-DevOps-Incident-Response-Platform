package com.incidentplatform.core.incident;

import java.nio.charset.StandardCharsets;
import java.time.DateTimeException;
import java.time.Instant;
import java.util.Base64;
import java.util.UUID;

/**
 * Keyset position in the incident list: the {@code (created_at, id)} of the last item of a page. Sent to clients
 * as an opaque base64url string; its content is not part of the API contract.
 */
record IncidentCursor(Instant createdAt, UUID id) {

    private static final int MAX_LENGTH = 200;
    private static final String SEPARATOR = "|";

    String encode() {
        String raw = createdAt + SEPARATOR + id;
        return Base64.getUrlEncoder().withoutPadding().encodeToString(raw.getBytes(StandardCharsets.UTF_8));
    }

    static IncidentCursor decode(String value) {
        if (value == null || value.isEmpty() || value.length() > MAX_LENGTH) {
            throw new InvalidIncidentQueryException("cursor is invalid");
        }
        try {
            String raw = new String(Base64.getUrlDecoder().decode(value), StandardCharsets.UTF_8);
            int separator = raw.indexOf(SEPARATOR);
            if (separator < 0) {
                throw new InvalidIncidentQueryException("cursor is invalid");
            }
            UUID id = UUID.fromString(raw.substring(separator + 1));
            if (!id.toString().equals(raw.substring(separator + 1))) {
                throw new InvalidIncidentQueryException("cursor is invalid");
            }
            return new IncidentCursor(Instant.parse(raw.substring(0, separator)), id);
        } catch (IllegalArgumentException | DateTimeException ex) {
            throw new InvalidIncidentQueryException("cursor is invalid");
        }
    }
}
