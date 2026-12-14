-- API authentication (Task 006): users and their bearer tokens. Written only by the core-api CLI
-- (create-token / revoke-token); read by the request filter. The Python worker does not use these tables.
--
-- A token is "ipt_" + 32 random bytes (SecureRandom), base64url without padding. Only its SHA-256 (hex) is
-- stored: with 256 bits of entropy a fast hash is enough (no brute force is feasible, so no bcrypt), and the
-- lookup is an exact match on the unique hash. The plain token is printed once by the CLI and never stored.
CREATE TABLE api_users (
    id          UUID          PRIMARY KEY,
    username    VARCHAR(64)   NOT NULL,
    role        VARCHAR(10)   NOT NULL,
    active      BOOLEAN       NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ   NOT NULL DEFAULT now(),
    CONSTRAINT api_users_username_key UNIQUE (username),
    CONSTRAINT api_users_username_check CHECK (username ~ '^[a-z0-9._-]{3,64}$'),
    CONSTRAINT api_users_role_check CHECK (role IN ('VIEWER', 'INGEST', 'APPROVER', 'ADMIN')),
    CONSTRAINT api_users_updated_after_created_check CHECK (updated_at >= created_at)
);

CREATE TABLE api_tokens (
    id            UUID          PRIMARY KEY,
    user_id       UUID          NOT NULL REFERENCES api_users (id),
    name          VARCHAR(100)  NOT NULL,                 -- what the token is for, e.g. "laptop"
    token_hash    CHAR(64)      NOT NULL,                 -- lowercase hex SHA-256 of the full token
    token_prefix  VARCHAR(8)    NOT NULL,                 -- first 8 characters ("ipt_" + 4), to identify it
    created_at    TIMESTAMPTZ   NOT NULL DEFAULT now(),
    expires_at    TIMESTAMPTZ,                            -- NULL = never expires
    revoked_at    TIMESTAMPTZ,                            -- NULL = not revoked
    last_used_at  TIMESTAMPTZ,                            -- updated at most once per minute per token
    CONSTRAINT api_tokens_token_hash_key UNIQUE (token_hash),
    CONSTRAINT api_tokens_token_hash_check CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT api_tokens_token_prefix_check CHECK (token_prefix ~ '^ipt_[A-Za-z0-9_-]{4}$'),
    CONSTRAINT api_tokens_name_check CHECK (length(btrim(name)) > 0),
    CONSTRAINT api_tokens_expires_after_created_check CHECK (expires_at IS NULL OR expires_at > created_at),
    CONSTRAINT api_tokens_revoked_after_created_check CHECK (revoked_at IS NULL OR revoked_at >= created_at)
);

CREATE INDEX api_tokens_user_id_idx ON api_tokens (user_id);
CREATE INDEX api_tokens_token_prefix_idx ON api_tokens (token_prefix);
