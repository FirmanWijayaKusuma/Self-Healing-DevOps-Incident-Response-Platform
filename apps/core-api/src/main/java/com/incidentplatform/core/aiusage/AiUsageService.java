package com.incidentplatform.core.aiusage;

import com.incidentplatform.core.aiusage.AiUsageSummary.Latency;
import com.incidentplatform.core.aiusage.AiUsageSummary.ModelUsage;
import com.incidentplatform.core.aiusage.AiUsageSummary.Tokens;
import java.math.BigDecimal;
import java.math.RoundingMode;
import java.sql.ResultSet;
import java.sql.SQLException;
import java.time.OffsetDateTime;
import java.time.ZoneOffset;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * Read-only aggregation over {@code ai_usage} (Flyway V4), written by the ai-agent-worker. Plain SQL: the
 * table is append-only telemetry, not a JPA aggregate, and core-api never writes it.
 */
@Service
public class AiUsageService {

    static final List<String> OUTCOMES = List.of("SUCCESS", "INVALID_OUTPUT", "HTTP_ERROR", "TIMEOUT");

    private static final String AGGREGATES = """
            count(*)                                                   AS requests,
            count(*) FILTER (WHERE outcome = 'SUCCESS')                AS success,
            count(*) FILTER (WHERE outcome = 'INVALID_OUTPUT')         AS invalid_output,
            count(*) FILTER (WHERE outcome = 'HTTP_ERROR')             AS http_error,
            count(*) FILTER (WHERE outcome = 'TIMEOUT')                AS timeout,
            coalesce(sum(prompt_tokens), 0)                            AS prompt_tokens,
            coalesce(sum(cached_prompt_tokens), 0)                     AS cached_prompt_tokens,
            coalesce(sum(completion_tokens), 0)                        AS completion_tokens,
            coalesce(sum(total_tokens), 0)                             AS total_tokens,
            avg(latency_ms)                                            AS avg_latency_ms,
            percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)  AS p95_latency_ms,
            sum(estimated_cost_usd)                                    AS estimated_cost_usd,
            count(estimated_cost_usd)                                  AS requests_with_cost
            """;

    private static final String TOTALS_SQL =
            "SELECT " + AGGREGATES + " FROM ai_usage WHERE created_at >= ? AND created_at < ?";

    private static final String BY_MODEL_SQL = "SELECT provider, model, " + AGGREGATES + """
             FROM ai_usage WHERE created_at >= ? AND created_at < ?
            GROUP BY provider, model
            ORDER BY count(*) DESC, provider, model
            """;

    private final JdbcTemplate jdbc;

    public AiUsageService(JdbcTemplate jdbc) {
        this.jdbc = jdbc;
    }

    @Transactional(readOnly = true)
    public AiUsageSummary summarize(UsageWindow window) {
        OffsetDateTime from = window.from().atOffset(ZoneOffset.UTC);
        OffsetDateTime to = window.to().atOffset(ZoneOffset.UTC);

        Aggregate totals = jdbc.queryForObject(TOTALS_SQL, (rs, n) -> Aggregate.of(rs), from, to);
        List<ModelUsage> byModel = jdbc.query(BY_MODEL_SQL, (rs, n) -> {
            Aggregate a = Aggregate.of(rs);
            return new ModelUsage(rs.getString("provider"), rs.getString("model"), a.requests(), a.byOutcome(),
                    a.tokens(), a.latency(), a.cost());
        }, from, to);

        return new AiUsageSummary(window.from(), window.to(), totals.requests(), totals.byOutcome(),
                totals.tokens(), totals.latency(), totals.cost(), totals.requestsWithCost(), byModel);
    }

    private record Aggregate(long requests, Map<String, Long> byOutcome, Tokens tokens, Latency latency,
            BigDecimal cost, long requestsWithCost) {

        static Aggregate of(ResultSet rs) throws SQLException {
            Map<String, Long> byOutcome = new LinkedHashMap<>();
            byOutcome.put("SUCCESS", rs.getLong("success"));
            byOutcome.put("INVALID_OUTPUT", rs.getLong("invalid_output"));
            byOutcome.put("HTTP_ERROR", rs.getLong("http_error"));
            byOutcome.put("TIMEOUT", rs.getLong("timeout"));
            Tokens tokens = new Tokens(rs.getLong("prompt_tokens"), rs.getLong("cached_prompt_tokens"),
                    rs.getLong("completion_tokens"), rs.getLong("total_tokens"));
            Latency latency = new Latency(oneDecimal(rs.getBigDecimal("avg_latency_ms")),
                    oneDecimal(rs.getBigDecimal("p95_latency_ms")));
            long withCost = rs.getLong("requests_with_cost");
            BigDecimal cost = withCost == 0 ? null : rs.getBigDecimal("estimated_cost_usd");
            return new Aggregate(rs.getLong("requests"), byOutcome, tokens, latency, cost, withCost);
        }

        private static Double oneDecimal(BigDecimal value) {
            return value == null ? null : value.setScale(1, RoundingMode.HALF_UP).doubleValue();
        }
    }
}
