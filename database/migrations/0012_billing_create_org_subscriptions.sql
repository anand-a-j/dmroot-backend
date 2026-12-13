CREATE TABLE org_subscriptions (
    id                       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id                   UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    plan_id                  UUID NOT NULL REFERENCES plans (id) ON DELETE RESTRICT,
    plan_price_id            UUID,
    pending_plan_id          UUID REFERENCES plans (id) ON DELETE RESTRICT,
    pending_plan_price_id    UUID,
    status                   VARCHAR(20) NOT NULL,
    provider                 VARCHAR(30) NOT NULL,
    provider_subscription_id VARCHAR(255),
    currency                 VARCHAR(3) NOT NULL,
    amount                   BIGINT NOT NULL,
    current_period_start     TIMESTAMPTZ NOT NULL,
    current_period_end       TIMESTAMPTZ NOT NULL,
    cancel_at_period_end     BOOLEAN NOT NULL DEFAULT FALSE,
    canceled_at              TIMESTAMPTZ,

    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_org_subscriptions_plan_price_match
        FOREIGN KEY (plan_price_id, plan_id)
        REFERENCES plan_prices (id, plan_id)
        ON DELETE RESTRICT,

    CONSTRAINT fk_org_subscriptions_pending_plan_price_match
        FOREIGN KEY (pending_plan_price_id, pending_plan_id)
        REFERENCES plan_prices (id, plan_id)
        ON DELETE RESTRICT,

    CONSTRAINT ck_org_subscriptions_status
        CHECK (status IN ('trialing', 'active', 'past_due', 'canceled', 'expired')),

    CONSTRAINT ck_org_subscriptions_provider
        CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe')),

    CONSTRAINT ck_org_subscriptions_currency
        CHECK (currency IN ('INR', 'USD')),

    CONSTRAINT ck_org_subscriptions_amount_nonnegative
        CHECK (amount >= 0),

    CONSTRAINT ck_org_subscriptions_period_range
        CHECK (current_period_end > current_period_start),

    CONSTRAINT ck_org_subscriptions_pending_pair
        CHECK (
            (pending_plan_id IS NULL AND pending_plan_price_id IS NULL)
            OR (pending_plan_id IS NOT NULL AND pending_plan_price_id IS NOT NULL)
        ),

    CONSTRAINT ck_org_subscriptions_price_required_unless_manual
        CHECK (provider = 'manual' OR plan_price_id IS NOT NULL),

    CONSTRAINT ck_org_subscriptions_provider_sub_id_nonempty
        CHECK (provider_subscription_id IS NULL OR length(btrim(provider_subscription_id)) > 0)
);

-- At most one current subscription per organization.
CREATE UNIQUE INDEX uq_org_subscriptions_current_org
    ON org_subscriptions (org_id)
    WHERE status IN ('trialing', 'active', 'past_due');

CREATE UNIQUE INDEX uq_org_subscriptions_provider_sub_id
    ON org_subscriptions (provider, provider_subscription_id)
    WHERE provider_subscription_id IS NOT NULL;

CREATE INDEX idx_org_subscriptions_org_created
    ON org_subscriptions (org_id, created_at DESC);

CREATE INDEX idx_org_subscriptions_status_period_end
    ON org_subscriptions (status, current_period_end)
    WHERE status IN ('trialing', 'active', 'past_due');

CREATE INDEX idx_org_subscriptions_pending_changes
    ON org_subscriptions (current_period_end)
    WHERE pending_plan_id IS NOT NULL AND status IN ('trialing', 'active');

CREATE TRIGGER trg_org_subscriptions_updated_at
BEFORE UPDATE ON org_subscriptions
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE org_subscriptions IS
    'Organization subscription records including full history. Partial unique index guarantees one current subscription per org.';
