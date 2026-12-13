CREATE TABLE plan_prices (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id           UUID NOT NULL REFERENCES plans (id) ON DELETE RESTRICT,
    currency          VARCHAR(3) NOT NULL,
    amount            BIGINT NOT NULL,
    billing_interval  VARCHAR(20) NOT NULL,
    provider          VARCHAR(30) NOT NULL,
    provider_price_id VARCHAR(255),
    is_active         BOOLEAN NOT NULL DEFAULT TRUE,

    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_plan_prices_id_plan_id UNIQUE (id, plan_id),

    CONSTRAINT ck_plan_prices_currency
        CHECK (currency IN ('INR', 'USD')),

    CONSTRAINT ck_plan_prices_amount_nonnegative
        CHECK (amount >= 0),

    CONSTRAINT ck_plan_prices_billing_interval
        CHECK (billing_interval IN ('monthly', 'yearly', 'custom')),

    CONSTRAINT ck_plan_prices_provider
        CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe')),

    CONSTRAINT ck_plan_prices_provider_price_id_nonempty
        CHECK (provider_price_id IS NULL OR length(btrim(provider_price_id)) > 0)
);

CREATE UNIQUE INDEX uq_plan_prices_provider_price_id
    ON plan_prices (provider, provider_price_id)
    WHERE provider_price_id IS NOT NULL;

CREATE UNIQUE INDEX uq_plan_prices_active_combo
    ON plan_prices (plan_id, currency, billing_interval, provider)
    WHERE is_active = TRUE;

CREATE INDEX idx_plan_prices_plan_currency_active
    ON plan_prices (plan_id, currency, is_active);

CREATE TRIGGER trg_plan_prices_updated_at
BEFORE UPDATE ON plan_prices
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE plan_prices IS
    'Multi-currency and multi-provider pricing for plans. Amounts are stored in smallest currency units (paise/cents).';
