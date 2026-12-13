CREATE TABLE org_entitlement_overrides (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id              UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    feature_code        VARCHAR(100) NOT NULL REFERENCES features (code) ON DELETE RESTRICT,
    override_type       VARCHAR(10) NOT NULL,
    value               BIGINT,
    priority            INTEGER NOT NULL DEFAULT 0,
    reason              TEXT NOT NULL DEFAULT '',
    source_type         VARCHAR(20) NOT NULL,
    source_reference_id VARCHAR(255),
    expires_at          TIMESTAMPTZ,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT ck_org_entitlement_overrides_type
        CHECK (override_type IN ('set', 'add')),

    CONSTRAINT ck_org_entitlement_overrides_source_type
        CHECK (source_type IN ('admin', 'topup', 'promotion', 'system')),

    CONSTRAINT ck_org_entitlement_overrides_value
        CHECK (
            (override_type = 'set' AND (value IS NULL OR value >= 0))
            OR (override_type = 'add' AND value IS NOT NULL AND value > 0)
        ),

    CONSTRAINT ck_org_entitlement_overrides_source_ref_nonempty
        CHECK (source_reference_id IS NULL OR length(btrim(source_reference_id)) > 0),

    CONSTRAINT ck_org_entitlement_overrides_topup_has_ref
        CHECK (source_type <> 'topup' OR source_reference_id IS NOT NULL)
);

-- Guarantee one top-up purchase can never generate duplicate entitlement grants.
CREATE UNIQUE INDEX uq_org_entitlement_overrides_topup_grant
    ON org_entitlement_overrides (org_id, feature_code, source_type, source_reference_id)
    WHERE source_type = 'topup' AND source_reference_id IS NOT NULL;

CREATE INDEX idx_org_entitlement_overrides_org_feature
    ON org_entitlement_overrides (org_id, feature_code, expires_at);

CREATE INDEX idx_org_entitlement_overrides_expires_at
    ON org_entitlement_overrides (expires_at)
    WHERE expires_at IS NOT NULL;

CREATE TRIGGER trg_org_entitlement_overrides_updated_at
BEFORE UPDATE ON org_entitlement_overrides
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE org_entitlement_overrides IS
    'Per-organization entitlement overrides (enterprise set overrides, promotional grants, and top-up add grants).';
