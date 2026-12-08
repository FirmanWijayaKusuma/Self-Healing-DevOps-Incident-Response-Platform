CREATE TABLE incidents (
    id            UUID         PRIMARY KEY,
    source        VARCHAR(100) NOT NULL,
    service_name  VARCHAR(200) NOT NULL,
    severity      VARCHAR(20)  NOT NULL,
    title         VARCHAR(500) NOT NULL,
    raw_payload   JSONB        NOT NULL,
    status        VARCHAR(20)  NOT NULL,
    created_at    TIMESTAMPTZ  NOT NULL,
    CONSTRAINT incidents_severity_check CHECK (severity IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')),
    CONSTRAINT incidents_status_check CHECK (status IN ('OPEN', 'ACKNOWLEDGED', 'RESOLVED'))
);
