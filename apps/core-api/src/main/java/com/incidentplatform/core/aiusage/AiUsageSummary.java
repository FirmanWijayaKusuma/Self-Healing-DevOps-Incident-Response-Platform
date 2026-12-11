package com.incidentplatform.core.aiusage;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import java.util.Map;

/**
 * Aggregated AI gateway usage in {@code [from, to)}.
 *
 * <p>{@code requestsByOutcome} always lists all four outcomes. Token sums count only requests for which the
 * gateway reported usage. Latencies are {@code null} without requests. {@code estimatedCostUsd} is
 * {@code null} when no request in the window has a cost estimate (prices not configured);
 * {@code requestsWithCostEstimate} tells how many requests the sum covers.
 */
public record AiUsageSummary(
        Instant from,
        Instant to,
        long totalRequests,
        Map<String, Long> requestsByOutcome,
        Tokens tokens,
        Latency latencyMs,
        BigDecimal estimatedCostUsd,
        long requestsWithCostEstimate,
        List<ModelUsage> byModel) {

    public record Tokens(long prompt, long cachedPrompt, long completion, long total) {
    }

    public record Latency(Double avg, Double p95) {
    }

    public record ModelUsage(
            String provider,
            String model,
            long requests,
            Map<String, Long> requestsByOutcome,
            Tokens tokens,
            Latency latencyMs,
            BigDecimal estimatedCostUsd) {
    }
}
