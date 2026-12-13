CREATE TABLE usage_events (
    id                    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    feature_code          VARCHAR(100) NOT NULL REFERENCES features (code) ON DELETE RESTRICT,
    amount                BIGINT NOT NULL,
    idempotency_key       VARCHAR(255) NOT NULL,
    period_start          TIMESTAMPTZ NOT NULL,
    period_end            TIMESTAMPTZ NOT NULL,
    reservation_id        UUID,
    status                VARCHAR(20) NOT NULL,
    external_reference_id VARCHAR(255),

    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_usage_events_org_idempotency
        UNIQUE (org_id, idempotency_key),

    CONSTRAINT ck_usage_events_amount_positive
        CHECK (amount > 0),

    CONSTRAINT ck_usage_events_idempotency_nonempty
        CHECK (length(btrim(idempotency_key)) > 0),

    CONSTRAINT ck_usage_events_period_range
        CHECK (period_end > period_start),

    CONSTRAINT ck_usage_events_status
        CHECK (status IN ('reserved', 'committed', 'released'))
);

CREATE INDEX idx_usage_events_org_feature_period_status
    ON usage_events (org_id, feature_code, period_start, status);

CREATE INDEX idx_usage_events_reservation_id
    ON usage_events (reservation_id)
    WHERE reservation_id IS NOT NULL;

CREATE INDEX idx_usage_events_stale_reserved
    ON usage_events (created_at)
    WHERE status = 'reserved';

CREATE TRIGGER trg_usage_events_updated_at
BEFORE UPDATE ON usage_events
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE usage_events IS
    'Audit and idempotency ledger for metered usage reservations, commits, and releases. Rows are never silently deleted.';
