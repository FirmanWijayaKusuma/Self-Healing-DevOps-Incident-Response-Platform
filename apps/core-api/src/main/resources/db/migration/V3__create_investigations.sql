-- Investigation results written by apps/ai-agent-worker (Python) and read by core-api.
-- core-api only reads this table; the worker is the only writer.
CREATE TABLE investigations (
    id                   UUID          PRIMARY KEY,
    incident_id          UUID          NOT NULL,
    event_id             UUID          NOT NULL,              -- incident.created eventId that produced it
    status               VARCHAR(20)   NOT NULL,
    summary              TEXT          NOT NULL,
    root_cause           TEXT,
    confidence           NUMERIC(4, 3),                       -- 0.000-1.000; NULL = not assessed
    recommended_actions  JSONB         NOT NULL DEFAULT '[]'::jsonb,
    priority             VARCHAR(10),                         -- e.g. P1-P4
    category             VARCHAR(50),                         -- e.g. availability, latency
    processor_version    VARCHAR(100)  NOT NULL,
    created_at           TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT investigations_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    -- Durable idempotency guard: one investigation per event, and one per incident.
    -- Both unique constraints also serve as the lookup indexes (incident_id covers the FK).
    CONSTRAINT investigations_event_id_key UNIQUE (event_id),
    CONSTRAINT investigations_incident_id_key UNIQUE (incident_id),
    CONSTRAINT investigations_status_check CHECK (status IN ('COMPLETED', 'FAILED')),
    CONSTRAINT investigations_confidence_check CHECK (confidence IS NULL OR confidence BETWEEN 0 AND 1),
    CONSTRAINT investigations_recommended_actions_check CHECK (jsonb_typeof(recommended_actions) = 'array'),
    CONSTRAINT investigations_updated_after_created_check CHECK (updated_at >= created_at)
);
