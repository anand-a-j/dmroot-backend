-- Tracks Meta data-deletion callbacks so the user can check status with the
-- confirmation code we return. Deliberately has no tenant FK: a deletion
-- request is about an external user, not one organization.
-- Rename XXXX to the next migration number.

CREATE TABLE data_deletion_requests (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    confirmation_code VARCHAR(64)  NOT NULL,
    platform          VARCHAR(30)  NOT NULL,
    external_user_id  VARCHAR(100) NOT NULL,
    status            VARCHAR(20)  NOT NULL DEFAULT 'pending',
    accounts_affected INTEGER      NOT NULL DEFAULT 0,
    error             TEXT,
    requested_at      TIMESTAMPTZ  NOT NULL DEFAULT now(),
    completed_at      TIMESTAMPTZ,

    CONSTRAINT data_deletion_requests_code_unique
        UNIQUE (confirmation_code),
    CONSTRAINT data_deletion_requests_status_check
        CHECK (status IN ('pending', 'completed', 'failed')),
    CONSTRAINT data_deletion_requests_accounts_check
        CHECK (accounts_affected >= 0)
);

CREATE INDEX idx_data_deletion_requests_user
    ON data_deletion_requests (platform, external_user_id);

COMMENT ON TABLE data_deletion_requests IS
    'Meta data-deletion callbacks and their outcome. Contains no customer content.';