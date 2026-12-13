CREATE TABLE usage_periods (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id          UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    feature_code    VARCHAR(100) NOT NULL REFERENCES features (code) ON DELETE RESTRICT,
    period_start    TIMESTAMPTZ NOT NULL,
    period_end      TIMESTAMPTZ NOT NULL,
    used_amount     BIGINT NOT NULL DEFAULT 0,
    reserved_amount BIGINT NOT NULL DEFAULT 0,

    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_usage_periods_org_feature_period
        UNIQUE (org_id, feature_code, period_start),

    CONSTRAINT ck_usage_periods_range
        CHECK (period_end > period_start),

    CONSTRAINT ck_usage_periods_used_nonnegative
        CHECK (used_amount >= 0),

    CONSTRAINT ck_usage_periods_reserved_nonnegative
        CHECK (reserved_amount >= 0)
);

CREATE INDEX idx_usage_periods_org_period
    ON usage_periods (org_id, period_start DESC);

CREATE TRIGGER trg_usage_periods_updated_at
BEFORE UPDATE ON usage_periods
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE usage_periods IS
    'Pre-aggregated metered usage and outstanding reservations per organization, feature, and billing period.';
