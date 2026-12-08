-- Transactional outbox: rows are written in the same transaction as the aggregate change
-- and published to Redis Streams asynchronously by OutboxPublisher.
CREATE TABLE outbox_events (
    id                 UUID          PRIMARY KEY,           -- equals the published eventId
    aggregate_type     VARCHAR(50)   NOT NULL,
    aggregate_id       UUID          NOT NULL,
    event_type         VARCHAR(100)  NOT NULL,              -- also the Redis stream key
    payload            JSONB         NOT NULL,              -- full event envelope, published verbatim
    occurred_at        TIMESTAMPTZ   NOT NULL,
    published_at       TIMESTAMPTZ,                         -- NULL until Redis acknowledged XADD
    stream_message_id  VARCHAR(64),                         -- Redis stream entry id, set on publish
    attempts           INTEGER       NOT NULL DEFAULT 0,    -- failed publish attempts
    last_error         VARCHAR(1000),
    CONSTRAINT outbox_events_published_consistency_check
        CHECK ((published_at IS NULL) = (stream_message_id IS NULL))
);

-- The publisher only ever scans unpublished rows in occurrence order.
CREATE INDEX outbox_events_unpublished_idx ON outbox_events (occurred_at, id) WHERE published_at IS NULL;
