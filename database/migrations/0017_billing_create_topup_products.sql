CREATE TABLE topup_products (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    feature_code        VARCHAR(100) NOT NULL REFERENCES features (code) ON DELETE RESTRICT,
    name                VARCHAR(150) NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    quantity            BIGINT NOT NULL,
    currency            VARCHAR(3) NOT NULL,
    amount              BIGINT NOT NULL,
    provider            VARCHAR(30) NOT NULL,
    provider_product_id VARCHAR(255),
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT ck_topup_products_name_nonempty
        CHECK (length(btrim(name)) > 0),

    CONSTRAINT ck_topup_products_quantity_positive
        CHECK (quantity > 0),

    CONSTRAINT ck_topup_products_currency
        CHECK (currency IN ('INR', 'USD')),

    CONSTRAINT ck_topup_products_amount_nonnegative
        CHECK (amount >= 0),

    CONSTRAINT ck_topup_products_provider
        CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe')),

    CONSTRAINT ck_topup_products_provider_product_id_nonempty
        CHECK (provider_product_id IS NULL OR length(btrim(provider_product_id)) > 0)
);

CREATE UNIQUE INDEX uq_topup_products_provider_product_id
    ON topup_products (provider, provider_product_id)
    WHERE provider_product_id IS NOT NULL;

CREATE INDEX idx_topup_products_feature_active
    ON topup_products (feature_code, currency, is_active);

CREATE OR REPLACE FUNCTION enforce_topup_product_metered_feature()
RETURNS TRIGGER AS $$
DECLARE
    v_feature_type VARCHAR(20);
BEGIN
    SELECT feature_type INTO v_feature_type
    FROM features
    WHERE code = NEW.feature_code;

    IF v_feature_type IS DISTINCT FROM 'metered' THEN
        RAISE EXCEPTION 'Top-up product feature_code (%) must reference a metered feature', NEW.feature_code
            USING ERRCODE = '23514';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_topup_products_metered_feature
BEFORE INSERT OR UPDATE OF feature_code ON topup_products
FOR EACH ROW
EXECUTE FUNCTION enforce_topup_product_metered_feature();

CREATE TRIGGER trg_topup_products_updated_at
BEFORE UPDATE ON topup_products
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE topup_products IS
    'Purchasable usage add-on packs for metered features.';
