-- Incident list (Task 007): GET /api/v1/incidents pages newest first with keyset pagination on
-- (created_at DESC, id DESC). Without an index every page would sort the whole table.
CREATE INDEX incidents_created_at_id_idx ON incidents (created_at DESC, id DESC);

-- The same order within one service (filter serviceName).
CREATE INDEX incidents_service_name_created_at_id_idx ON incidents (service_name, created_at DESC, id DESC);

-- investigations.incident_id (UNIQUE, V3) and remediation_proposals.incident_id (V5) are already indexed, so the
-- investigation join and the pending-proposal count per row use those indexes.
