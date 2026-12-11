-- Remediation proposals (task 005a): actions the AI proposes for an incident, for a human to approve or
-- reject. Nothing is executed yet. The ai-agent-worker inserts proposals (in the same transaction as their
-- investigation); core-api only changes their status (PROPOSED -> APPROVED | REJECTED | EXPIRED).
-- The allowed actions and their risk levels are the catalog in RemediationAction.java and
-- agent_worker/remediation.py; tests compare both with the CHECK constraints below.
CREATE TABLE remediation_proposals (
    id                UUID          PRIMARY KEY,
    incident_id       UUID          NOT NULL,
    investigation_id  UUID          NOT NULL,
    action_type       VARCHAR(50)   NOT NULL,
    parameters        JSONB         NOT NULL,
    risk_level        VARCHAR(10)   NOT NULL,
    rationale         TEXT          NOT NULL,
    status            VARCHAR(20)   NOT NULL DEFAULT 'PROPOSED',
    decided_by        VARCHAR(100),                           -- actor from the request body (no auth yet)
    decision_reason   TEXT,
    decided_at        TIMESTAMPTZ,
    expires_at        TIMESTAMPTZ   NOT NULL,
    created_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT remediation_proposals_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    CONSTRAINT remediation_proposals_investigation_fk FOREIGN KEY (investigation_id) REFERENCES investigations (id),
    -- A retried investigation can never add the same action twice. Also the lookup index for investigation_id.
    CONSTRAINT remediation_proposals_investigation_action_key UNIQUE (investigation_id, action_type),
    CONSTRAINT remediation_proposals_action_type_check CHECK (action_type IN
        ('RESTART_SERVICE', 'SCALE_UP', 'ROLLBACK_DEPLOYMENT', 'CLEAR_CACHE', 'NOTIFY_ONCALL')),
    CONSTRAINT remediation_proposals_risk_level_check CHECK (risk_level IN ('LOW', 'MEDIUM', 'HIGH')),
    CONSTRAINT remediation_proposals_status_check CHECK (status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'EXPIRED')),
    CONSTRAINT remediation_proposals_parameters_check CHECK (jsonb_typeof(parameters) = 'object'),
    CONSTRAINT remediation_proposals_rationale_check CHECK (length(rationale) BETWEEN 1 AND 2000),
    CONSTRAINT remediation_proposals_decision_reason_check CHECK (length(decision_reason) <= 2000),
    -- Only a human decision (APPROVED / REJECTED) has an actor and a time; a rejection always has a reason.
    CONSTRAINT remediation_proposals_decision_check CHECK (
        (status IN ('APPROVED', 'REJECTED')) = (decided_by IS NOT NULL AND decided_at IS NOT NULL)),
    CONSTRAINT remediation_proposals_reject_reason_check CHECK (status <> 'REJECTED' OR decision_reason IS NOT NULL),
    CONSTRAINT remediation_proposals_expires_after_created_check CHECK (expires_at > created_at),
    CONSTRAINT remediation_proposals_updated_after_created_check CHECK (updated_at >= created_at)
);

CREATE INDEX remediation_proposals_incident_id_idx ON remediation_proposals (incident_id);

-- Append-only history of proposal events (PROPOSED, APPROVED, REJECTED, EXPIRED). The code only inserts;
-- the trigger below also refuses UPDATE and DELETE from anyone else. id is an identity column so the
-- history has a stable order even for rows written in one transaction (same created_at).
CREATE TABLE audit_logs (
    id           BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    incident_id  UUID,
    entity_type  VARCHAR(50)   NOT NULL,
    entity_id    UUID          NOT NULL,
    action       VARCHAR(50)   NOT NULL,
    actor        VARCHAR(100)  NOT NULL,
    details      JSONB         NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT audit_logs_incident_fk FOREIGN KEY (incident_id) REFERENCES incidents (id),
    CONSTRAINT audit_logs_details_check CHECK (jsonb_typeof(details) = 'object'),
    CONSTRAINT audit_logs_actor_check CHECK (length(btrim(actor)) > 0)
);

CREATE INDEX audit_logs_incident_id_idx ON audit_logs (incident_id, id);
CREATE INDEX audit_logs_entity_idx ON audit_logs (entity_type, entity_id, id);

CREATE FUNCTION audit_logs_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is append-only: % is not allowed', TG_OP USING ERRCODE = 'insufficient_privilege';
END;
$$;

CREATE TRIGGER audit_logs_append_only
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW EXECUTE FUNCTION audit_logs_append_only();
