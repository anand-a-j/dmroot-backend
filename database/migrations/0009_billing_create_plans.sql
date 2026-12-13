CREATE TABLE plans (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    code        VARCHAR(100) NOT NULL,
    name        VARCHAR(150) NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    is_public   BOOLEAN NOT NULL DEFAULT TRUE,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,

    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_plans_code UNIQUE (code),

    CONSTRAINT ck_plans_code_nonempty
        CHECK (length(btrim(code)) > 0),

    CONSTRAINT ck_plans_name_nonempty
        CHECK (length(btrim(name)) > 0)
);

CREATE INDEX idx_plans_public_active
    ON plans (is_public, is_active);

CREATE TRIGGER trg_plans_updated_at
BEFORE UPDATE ON plans
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE plans IS
    'Logical subscription tiers. Pricing lives in plan_prices; feature limits live in plan_entitlements.';
