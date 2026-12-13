CREATE TABLE plan_entitlements (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id      UUID NOT NULL REFERENCES plans (id) ON DELETE RESTRICT,
    feature_code VARCHAR(100) NOT NULL REFERENCES features (code) ON DELETE RESTRICT,
    limit_value  BIGINT,

    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_plan_entitlements_plan_feature UNIQUE (plan_id, feature_code),

    CONSTRAINT ck_plan_entitlements_limit_value
        CHECK (limit_value IS NULL OR limit_value >= 0)
);

CREATE INDEX idx_plan_entitlements_feature_code
    ON plan_entitlements (feature_code);

CREATE TRIGGER trg_plan_entitlements_updated_at
BEFORE UPDATE ON plan_entitlements
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE plan_entitlements IS
    'Default feature limits per plan. NULL = unlimited, 0 = disabled, >=1 = finite limit. Missing rows default to denied.';
