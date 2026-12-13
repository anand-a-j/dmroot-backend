CREATE TABLE topup_purchases (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id              UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    topup_product_id    UUID NOT NULL REFERENCES topup_products (id) ON DELETE RESTRICT,
    provider            VARCHAR(30) NOT NULL,
    provider_payment_id VARCHAR(255),
    idempotency_key     VARCHAR(255) NOT NULL,
    status              VARCHAR(20) NOT NULL DEFAULT 'pending',
    quantity            BIGINT NOT NULL,
    amount              BIGINT NOT NULL,
    currency            VARCHAR(3) NOT NULL,
    expires_at          TIMESTAMPTZ,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_topup_purchases_org_idempotency
        UNIQUE (org_id, idempotency_key),

    CONSTRAINT ck_topup_purchases_idempotency_nonempty
        CHECK (length(btrim(idempotency_key)) > 0),

    CONSTRAINT ck_topup_purchases_provider
        CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe')),

    CONSTRAINT ck_topup_purchases_status
        CHECK (status IN ('pending', 'paid', 'failed', 'refunded')),

    CONSTRAINT ck_topup_purchases_quantity_positive
        CHECK (quantity > 0),

    CONSTRAINT ck_topup_purchases_amount_nonnegative
        CHECK (amount >= 0),

    CONSTRAINT ck_topup_purchases_currency
        CHECK (currency IN ('INR', 'USD')),

    CONSTRAINT ck_topup_purchases_provider_payment_id_nonempty
        CHECK (provider_payment_id IS NULL OR length(btrim(provider_payment_id)) > 0)
);

CREATE UNIQUE INDEX uq_topup_purchases_provider_payment_id
    ON topup_purchases (provider, provider_payment_id)
    WHERE provider_payment_id IS NOT NULL;

CREATE INDEX idx_topup_purchases_org_status
    ON topup_purchases (org_id, status, created_at DESC);

CREATE TRIGGER trg_topup_purchases_updated_at
BEFORE UPDATE ON topup_purchases
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE topup_purchases IS
    'Individual top-up pack purchases. Each paid purchase maps 1:1 to a single add override via source_reference_id.';
