-- Alertmanager receipts (task 008): one row per alert episode, i.e. per (fingerprint, starts_at). A firing
-- notification for an episode that already has a receipt only touches last_seen_at; it never creates a second
-- incident. The same fingerprint with a new starts_at is a new episode and gets a new incident.
-- Written only by core-api (POST /api/v1/alerts/alertmanager). Concurrent webhooks for the same episode are
-- serialized by the unique constraint (INSERT ... ON CONFLICT DO NOTHING), not by a check-then-insert.
CREATE TABLE alert_receipts (
    id             UUID          PRIMARY KEY,
    fingerprint    VARCHAR(128)  NOT NULL,
    starts_at      TIMESTAMPTZ   NOT NULL,
    incident_id    UUID          NOT NULL,
    alertname      VARCHAR(200),
    service_name   VARCHAR(200)  NOT NULL,
    status         VARCHAR(10)   NOT NULL DEFAULT 'FIRING',
    first_seen_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    resolved_at    TIMESTAMPTZ,
    CONSTRAINT alert_receipts_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    CONSTRAINT alert_receipts_episode_key UNIQUE (fingerprint, starts_at),
    -- One incident per episode; also the lookup index for GET /api/v1/incidents/{id}.
    CONSTRAINT alert_receipts_incident_key UNIQUE (incident_id),
    CONSTRAINT alert_receipts_status_check CHECK (status IN ('FIRING', 'RESOLVED')),
    CONSTRAINT alert_receipts_resolved_check CHECK ((status = 'RESOLVED') = (resolved_at IS NOT NULL)),
    CONSTRAINT alert_receipts_fingerprint_check CHECK (length(fingerprint) > 0),
    CONSTRAINT alert_receipts_seen_check CHECK (last_seen_at >= first_seen_at)
);
