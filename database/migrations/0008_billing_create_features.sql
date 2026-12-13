CREATE TABLE features (
    code           VARCHAR(100) PRIMARY KEY,
    name           VARCHAR(150) NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    feature_type   VARCHAR(20) NOT NULL,
    reset_interval VARCHAR(30),

    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT ck_features_code_nonempty
        CHECK (length(btrim(code)) > 0),

    CONSTRAINT ck_features_feature_type
        CHECK (feature_type IN ('boolean', 'static_limit', 'metered')),

    CONSTRAINT ck_features_reset_interval
        CHECK (reset_interval IS NULL OR reset_interval IN ('billing_cycle')),

    CONSTRAINT ck_features_reset_interval_metered_only
        CHECK (feature_type = 'metered' OR reset_interval IS NULL)
);

CREATE TRIGGER trg_features_updated_at
BEFORE UPDATE ON features
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE features IS
    'Central registry of platform capabilities (boolean flags, static limits, and metered quotas).';
