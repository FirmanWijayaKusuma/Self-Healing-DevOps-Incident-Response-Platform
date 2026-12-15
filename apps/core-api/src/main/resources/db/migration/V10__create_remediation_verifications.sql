-- Recovery verification of executed restarts (Task 009): did the alert that opened the incident resolve after a
-- RESTART_SERVICE execution succeeded? "The action ran" (remediation_executions) and "the service recovered" are
-- different facts, so they live in different rows.
--
-- Written only by the worker (apps/ai-agent-worker): the row is inserted in the same transaction that marks the
-- execution SUCCEEDED; the verifier loop moves PENDING to RECOVERED or NOT_RECOVERED by looking at
-- alert_receipts (V9). core-api only reads it (GET /api/v1/remediations/{id}/execution, field "verification").
CREATE TABLE remediation_verifications (
    id            UUID          PRIMARY KEY,
    execution_id  UUID          NOT NULL,
    incident_id   UUID          NOT NULL,
    -- NOT_APPLICABLE: the incident has no alert receipt, so there is no signal to verify against.
    status        VARCHAR(20)   NOT NULL DEFAULT 'PENDING',
    deadline_at   TIMESTAMPTZ   NOT NULL,                  -- without meaning for NOT_APPLICABLE
    checked_at    TIMESTAMPTZ,                             -- when the verifier decided
    details       JSONB         NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT remediation_verifications_execution_fk
        FOREIGN KEY (execution_id) REFERENCES remediation_executions (id),
    CONSTRAINT remediation_verifications_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    CONSTRAINT remediation_verifications_execution_key UNIQUE (execution_id),
    CONSTRAINT remediation_verifications_status_check
        CHECK (status IN ('PENDING', 'RECOVERED', 'NOT_RECOVERED', 'NOT_APPLICABLE')),
    CONSTRAINT remediation_verifications_checked_check
        CHECK ((status IN ('RECOVERED', 'NOT_RECOVERED')) = (checked_at IS NOT NULL)),
    CONSTRAINT remediation_verifications_details_check CHECK (jsonb_typeof(details) = 'object'),
    CONSTRAINT remediation_verifications_updated_after_created_check CHECK (updated_at >= created_at)
);

CREATE INDEX remediation_verifications_incident_id_idx ON remediation_verifications (incident_id);
-- The verifier's query: open verifications, oldest deadline first. Final rows leave the index.
CREATE INDEX remediation_verifications_pending_idx ON remediation_verifications (deadline_at)
    WHERE status = 'PENDING';
