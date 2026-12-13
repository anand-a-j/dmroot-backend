-- Initial production MVP seed data (idempotent).
-- Features, plans, multi-currency mock prices, plan entitlements, and DM top-up products.

-- 1. Features
INSERT INTO features (code, name, description, feature_type, reset_interval)
VALUES
    ('ig.accounts', 'Instagram Accounts', 'Maximum connected Instagram accounts per organization.', 'static_limit', NULL),
    ('ig.automations_active', 'Active Instagram Automations', 'Maximum concurrently active Instagram automations.', 'static_limit', NULL),
    ('ig.dm_sent', 'Instagram Automated DMs', 'Automated Instagram DMs dispatched per billing cycle.', 'metered', 'billing_cycle'),
    ('ig.remove_branding', 'Remove DMRoot Branding', 'Removes Powered by DMRoot branding from automated messages.', 'boolean', NULL),
    ('wa.enabled', 'WhatsApp Automation', 'Enables WhatsApp automation channel.', 'boolean', NULL)
ON CONFLICT (code) DO NOTHING;

-- 2. Plans
INSERT INTO plans (code, name, description, is_public, is_active)
VALUES
    ('free_trial', 'Free Trial', 'Limited trial plan to explore Instagram comment-to-DM automation.', FALSE, TRUE),
    ('starter', 'Starter', 'For solo creators starting Instagram comment-to-DM automation.', TRUE, TRUE),
    ('pro', 'Pro', 'For growing brands running multiple accounts and higher DM volume.', TRUE, TRUE),
    ('business', 'Business', 'For agencies and high-volume teams scaling automation.', TRUE, TRUE)
ON CONFLICT (code) DO NOTHING;

-- 3. Plan Prices (INR & USD monthly + yearly for mock provider; amounts in paise / cents)
INSERT INTO plan_prices (plan_id, currency, amount, billing_interval, provider, provider_price_id, is_active)
SELECT p.id, v.currency, v.amount, v.billing_interval, v.provider, v.provider_price_id, TRUE
FROM (
    VALUES
        ('free_trial', 'INR',      0, 'monthly', 'mock', 'mock_price_free_trial_inr_monthly'),
        ('free_trial', 'USD',      0, 'monthly', 'mock', 'mock_price_free_trial_usd_monthly'),
        ('starter',    'INR',  99900, 'monthly', 'mock', 'mock_price_starter_inr_monthly'),
        ('starter',    'USD',   1900, 'monthly', 'mock', 'mock_price_starter_usd_monthly'),
        ('starter',    'INR', 999000, 'yearly',  'mock', 'mock_price_starter_inr_yearly'),
        ('starter',    'USD',  19000, 'yearly',  'mock', 'mock_price_starter_usd_yearly'),
        ('pro',        'INR', 249900, 'monthly', 'mock', 'mock_price_pro_inr_monthly'),
        ('pro',        'USD',   4900, 'monthly', 'mock', 'mock_price_pro_usd_monthly'),
        ('pro',        'INR', 2499000, 'yearly', 'mock', 'mock_price_pro_inr_yearly'),
        ('pro',        'USD',  49000, 'yearly',  'mock', 'mock_price_pro_usd_yearly'),
        ('business',   'INR', 599900, 'monthly', 'mock', 'mock_price_business_inr_monthly'),
        ('business',   'USD',  11900, 'monthly', 'mock', 'mock_price_business_usd_monthly'),
        ('business',   'INR', 5999000, 'yearly', 'mock', 'mock_price_business_inr_yearly'),
        ('business',   'USD', 119000, 'yearly',  'mock', 'mock_price_business_usd_yearly')
) AS v(plan_code, currency, amount, billing_interval, provider, provider_price_id)
JOIN plans p ON p.code = v.plan_code
WHERE NOT EXISTS (
    SELECT 1
    FROM plan_prices pp
    WHERE pp.provider = v.provider
      AND pp.provider_price_id = v.provider_price_id
);

-- 4. Plan Entitlements (NULL = unlimited, 0 = disabled, >=1 = finite limit)
INSERT INTO plan_entitlements (plan_id, feature_code, limit_value)
SELECT p.id, v.feature_code, v.limit_value
FROM (
    VALUES
        -- Free Trial
        ('free_trial', 'ig.accounts',            1::BIGINT),
        ('free_trial', 'ig.automations_active',  2::BIGINT),
        ('free_trial', 'ig.dm_sent',           250::BIGINT),
        ('free_trial', 'ig.remove_branding',     0::BIGINT),
        ('free_trial', 'wa.enabled',             0::BIGINT),
        -- Starter
        ('starter',    'ig.accounts',            1::BIGINT),
        ('starter',    'ig.automations_active',  5::BIGINT),
        ('starter',    'ig.dm_sent',          2000::BIGINT),
        ('starter',    'ig.remove_branding',     0::BIGINT),
        ('starter',    'wa.enabled',             0::BIGINT),
        -- Pro
        ('pro',        'ig.accounts',            3::BIGINT),
        ('pro',        'ig.automations_active', 25::BIGINT),
        ('pro',        'ig.dm_sent',         15000::BIGINT),
        ('pro',        'ig.remove_branding',     1::BIGINT),
        ('pro',        'wa.enabled',             0::BIGINT),
        -- Business
        ('business',   'ig.accounts',           10::BIGINT),
        ('business',   'ig.automations_active',  NULL::BIGINT),
        ('business',   'ig.dm_sent',         75000::BIGINT),
        ('business',   'ig.remove_branding',     1::BIGINT),
        ('business',   'wa.enabled',             0::BIGINT)
) AS v(plan_code, feature_code, limit_value)
JOIN plans p ON p.code = v.plan_code
ON CONFLICT (plan_id, feature_code) DO NOTHING;

-- 5. Top-up Products (INR & USD for mock provider)
INSERT INTO topup_products (
    feature_code, name, description, quantity, currency, amount, provider, provider_product_id, is_active
)
SELECT v.feature_code, v.name, v.description, v.quantity, v.currency, v.amount, v.provider, v.provider_product_id, TRUE
FROM (
    VALUES
        ('ig.dm_sent', '1,000 Extra Instagram DMs', 'Adds 1,000 automated Instagram DMs for the current billing cycle.', 1000::BIGINT, 'INR', 29900::BIGINT, 'mock', 'mock_topup_ig_dm_1k_inr'),
        ('ig.dm_sent', '1,000 Extra Instagram DMs', 'Adds 1,000 automated Instagram DMs for the current billing cycle.', 1000::BIGINT, 'USD',   500::BIGINT, 'mock', 'mock_topup_ig_dm_1k_usd'),
        ('ig.dm_sent', '5,000 Extra Instagram DMs', 'Adds 5,000 automated Instagram DMs for the current billing cycle.', 5000::BIGINT, 'INR', 99900::BIGINT, 'mock', 'mock_topup_ig_dm_5k_inr'),
        ('ig.dm_sent', '5,000 Extra Instagram DMs', 'Adds 5,000 automated Instagram DMs for the current billing cycle.', 5000::BIGINT, 'USD',  1900::BIGINT, 'mock', 'mock_topup_ig_dm_5k_usd')
) AS v(feature_code, name, description, quantity, currency, amount, provider, provider_product_id)
WHERE NOT EXISTS (
    SELECT 1
    FROM topup_products tp
    WHERE tp.provider = v.provider
      AND tp.provider_product_id = v.provider_product_id
);
