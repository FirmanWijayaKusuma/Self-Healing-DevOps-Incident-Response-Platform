-- Metric evidence of an investigation (Task 010): the snapshot of the service's Prometheus metrics exactly as the
-- worker sent it to the AI, after sanitizing (apps/ai-agent-worker, metrics_enricher.py). NULL when no snapshot was
-- sent: the placeholder and the fallback, incidents from other sources, services without a query template, or metrics
-- that could not be read. Only the worker writes it; core-api reads it
-- (GET /api/v1/incidents/{id}/investigation, field "evidence").
ALTER TABLE investigations
    ADD COLUMN evidence JSONB,
    -- SQL NULL is the only "no evidence": a JSON null is refused.
    ADD CONSTRAINT investigations_evidence_check CHECK (jsonb_typeof(evidence) = 'object');
