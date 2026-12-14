-- Executions of APPROVED remediation proposals (Task 005b). Written only by the worker's remediation executor
-- (apps/ai-agent-worker), read by core-api (GET /api/v1/remediations/{id}/execution).
--
-- One row per proposal, ever: the executor claims a proposal by inserting its RUNNING row (UNIQUE proposal_id)
-- BEFORE it runs the action, so a duplicate or redelivered remediation.approved event can never run the action
-- twice. A RUNNING row found later (the worker died mid-execution) is closed as FAILED, never re-run.
CREATE TABLE remediation_executions (
    id           UUID          PRIMARY KEY,
    proposal_id  UUID          NOT NULL REFERENCES remediation_proposals (id),
    event_id     UUID          NOT NULL,                  -- eventId of the remediation.approved event that claimed it
    status       VARCHAR(10)   NOT NULL DEFAULT 'RUNNING',
    executor     VARCHAR(50)   NOT NULL,                  -- executor version, e.g. simulated-v1
    result       JSONB,                                   -- executor output, SUCCEEDED only
    error        TEXT,                                    -- FAILED only
    started_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    finished_at  TIMESTAMPTZ,                             -- NULL while RUNNING
    created_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT remediation_executions_proposal_id_key UNIQUE (proposal_id),
    CONSTRAINT remediation_executions_event_id_key UNIQUE (event_id),
    CONSTRAINT remediation_executions_status_check CHECK (status IN ('RUNNING', 'SUCCEEDED', 'FAILED')),
    CONSTRAINT remediation_executions_executor_check CHECK (length(btrim(executor)) > 0),
    CONSTRAINT remediation_executions_finished_check CHECK ((status = 'RUNNING') = (finished_at IS NULL)),
    CONSTRAINT remediation_executions_result_check
        CHECK (result IS NULL OR (status = 'SUCCEEDED' AND jsonb_typeof(result) = 'object')),
    CONSTRAINT remediation_executions_succeeded_check CHECK (status <> 'SUCCEEDED' OR result IS NOT NULL),
    CONSTRAINT remediation_executions_error_check
        CHECK ((status = 'FAILED') = (error IS NOT NULL) AND (error IS NULL OR length(error) BETWEEN 1 AND 2000)),
    CONSTRAINT remediation_executions_finished_after_started_check
        CHECK (finished_at IS NULL OR finished_at >= started_at),
    CONSTRAINT remediation_executions_updated_after_created_check CHECK (updated_at >= created_at)
);
