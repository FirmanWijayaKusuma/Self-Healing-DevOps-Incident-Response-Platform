package com.incidentplatform.core.aiusage;

import java.time.Duration;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.time.format.DateTimeParseException;

/**
 * Half-open time window {@code [from, to)} for usage summaries.
 *
 * <p>Both bounds are optional ISO-8601 timestamps with an offset ({@code 2026-12-10T00:00:00Z} or
 * {@code 2026-12-10T07:00:00+07:00}). Defaults: {@code to} = now, {@code from} = {@code to} minus 24 hours.
 * {@code from} must be before {@code to}, and the window may span at most 31 days.
 */
public record UsageWindow(Instant from, Instant to) {

    static final Duration DEFAULT_SPAN = Duration.ofHours(24);
    static final Duration MAX_SPAN = Duration.ofDays(31);

    public static UsageWindow resolve(String from, String to, Instant now) {
        Instant end = isBlank(to) ? now : parse("to", to);
        Instant start = isBlank(from) ? end.minus(DEFAULT_SPAN) : parse("from", from);
        if (!start.isBefore(end)) {
            throw new InvalidUsageWindowException("'from' must be before 'to'");
        }
        if (Duration.between(start, end).compareTo(MAX_SPAN) > 0) {
            throw new InvalidUsageWindowException("the time range may span at most 31 days");
        }
        return new UsageWindow(start, end);
    }

    private static Instant parse(String name, String value) {
        try {
            return OffsetDateTime.parse(value.trim()).toInstant();
        } catch (DateTimeParseException ex) {
            throw new InvalidUsageWindowException(
                    "'" + name + "' must be an ISO-8601 timestamp with offset, e.g. 2026-12-10T00:00:00Z");
        }
    }

    private static boolean isBlank(String value) {
        return value == null || value.isBlank();
    }
}
