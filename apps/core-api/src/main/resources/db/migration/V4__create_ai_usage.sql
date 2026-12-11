-- One row per request the ai-agent-worker sends to the LiteLLM gateway (successful, invalid or failed),
-- for token, latency and cost monitoring. Written by the worker (best effort), read by core-api
-- (GET /api/v1/ai-usage/summary). Holds no prompt, answer, payload or key.
CREATE TABLE ai_usage (
    id                    UUID           PRIMARY KEY,
    event_id              UUID           NOT NULL,              -- incident.created eventId being investigated
    incident_id           UUID           NOT NULL,
    provider              VARCHAR(50)    NOT NULL,              -- e.g. deepseek, gemini
    model                 VARCHAR(100)   NOT NULL,              -- model ID without provider, e.g. deepseek-flash
    outcome               VARCHAR(20)    NOT NULL,
    http_status           INT,                                  -- NULL: no HTTP response (timeout, connection error)
    prompt_tokens         INT,                                  -- NULL: not reported by the gateway
    completion_tokens     INT,
    total_tokens          INT,
    cached_prompt_tokens  INT,                                  -- prompt tokens served from the provider's cache
    latency_ms            INT            NOT NULL,
    estimated_cost_usd    NUMERIC(12, 6),                       -- NULL: prices not configured or tokens unknown
    created_at            TIMESTAMPTZ    NOT NULL DEFAULT now(),
    CONSTRAINT ai_usage_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    CONSTRAINT ai_usage_outcome_check
        CHECK (outcome IN ('SUCCESS', 'INVALID_OUTPUT', 'HTTP_ERROR', 'TIMEOUT')),
    CONSTRAINT ai_usage_http_status_check CHECK (http_status IS NULL OR http_status BETWEEN 100 AND 599),
    CONSTRAINT ai_usage_tokens_check CHECK (
        (prompt_tokens IS NULL OR prompt_tokens >= 0)
        AND (completion_tokens IS NULL OR completion_tokens >= 0)
        AND (total_tokens IS NULL OR total_tokens >= 0)
        AND (cached_prompt_tokens IS NULL OR cached_prompt_tokens >= 0)),
    CONSTRAINT ai_usage_latency_check CHECK (latency_ms >= 0),
    CONSTRAINT ai_usage_cost_check CHECK (estimated_cost_usd IS NULL OR estimated_cost_usd >= 0)
);

-- Summaries filter by time window; the FK lookup and per-incident queries use incident_id.
CREATE INDEX ai_usage_created_at_idx ON ai_usage (created_at);
CREATE INDEX ai_usage_incident_id_idx ON ai_usage (incident_id);
