-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 3
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0022_automations_create_automations.sql
--
-- WHAT THIS CODE DOES:
--     Creates the `automations` table representing each customer-created
--     automation attached to ONE organization, ONE connected account, and
--     ONE template, with a versioned JSONB `config`.
--
-- WHY IT EXISTS:
--     1. Multi-account support: every row references `connected_account_id`, so
--        one organization can run completely different automations across
--        multiple Instagram, WhatsApp, or Telegram accounts.
--     2. Database-enforced security & consistency:
--        - `fk_automations_connected_account_scope` prevents attaching an
--          automation to another tenant's account or wrong platform.
--        - `fk_automations_template_platform` prevents attaching an Instagram
--          account to a WhatsApp template.
--        - `ck_automations_deleted_not_active` ensures soft-deleted rows can
--          never remain 'active' (protects both execution and billing quota counts!).
--     3. Performance:
--        - `idx_automations_active_dispatch` makes hot webhook matching fast:
--          given (connected_account_id, trigger_type), fetch only active,
--          non-deleted automations ordered by priority.
--     4. Template evolution safety:
--        - Stores `template_version` and `schema_version` alongside `config`
--          so existing customer automations remain valid when a template
--          later ships v2.
-- =============================================================================

CREATE TABLE automations (
    id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id                 UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    connected_account_id   UUID NOT NULL,
    platform               VARCHAR(30) NOT NULL,

    template_id            UUID NOT NULL,
    template_slug          VARCHAR(100) NOT NULL,
    template_version       INTEGER NOT NULL DEFAULT 1,
    schema_version         INTEGER NOT NULL DEFAULT 1,

    name                   VARCHAR(150) NOT NULL,
    description            TEXT NOT NULL DEFAULT '',
    status                 VARCHAR(20) NOT NULL DEFAULT 'draft',
    trigger_type           VARCHAR(100) NOT NULL,

    -- Deterministic ordering when multiple automations listen on the same account.
    priority               INTEGER NOT NULL DEFAULT 0,
    stop_other_automations BOOLEAN NOT NULL DEFAULT TRUE,

    -- Validated by the template's Pydantic schema (never trusted raw from frontend).
    config                 JSONB NOT NULL DEFAULT '{}'::jsonb,

    created_by_user_id     UUID REFERENCES users (id) ON DELETE SET NULL,
    activated_at           TIMESTAMPTZ,
    paused_at              TIMESTAMPTZ,

    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    deleted_at             TIMESTAMPTZ,

    -- Guarantees connected_account belongs to the SAME org_id AND platform!
    CONSTRAINT fk_automations_connected_account_scope
        FOREIGN KEY (connected_account_id, org_id, platform)
        REFERENCES connected_accounts (id, org_id, platform)
        ON DELETE RESTRICT,

    -- Guarantees template belongs to the SAME platform!
    CONSTRAINT fk_automations_template_platform
        FOREIGN KEY (template_id, platform)
        REFERENCES automation_templates (id, platform)
        ON DELETE RESTRICT,

    -- Target for composite FK on `automation_executions`.
    CONSTRAINT uq_automations_id_org_account_platform
        UNIQUE (id, org_id, connected_account_id, platform),

    CONSTRAINT ck_automations_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger')),

    CONSTRAINT ck_automations_status
        CHECK (status IN ('draft', 'active', 'paused', 'disabled', 'archived')),

    CONSTRAINT ck_automations_name_nonempty
        CHECK (length(btrim(name)) > 0),

    CONSTRAINT ck_automations_trigger_type_nonempty
        CHECK (length(btrim(trigger_type)) > 0),

    CONSTRAINT ck_automations_versions_positive
        CHECK (template_version >= 1 AND schema_version >= 1),

    CONSTRAINT ck_automations_config_object
        CHECK (jsonb_typeof(config) = 'object'),

    -- A soft-deleted automation must never be active.
    CONSTRAINT ck_automations_deleted_not_active
        CHECK (deleted_at IS NULL OR status <> 'active')
);

-- Hot path: webhook worker finds all active automations matching an account + trigger.
CREATE INDEX idx_automations_active_dispatch
    ON automations (connected_account_id, trigger_type, priority DESC, created_at ASC)
    WHERE status = 'active' AND deleted_at IS NULL;

-- Dashboard listing & atomic `ig.automations_active` static-limit counting per org/platform.
CREATE INDEX idx_automations_org_platform_status
    ON automations (org_id, platform, status)
    WHERE deleted_at IS NULL;

CREATE INDEX idx_automations_template_id
    ON automations (template_id);

CREATE TRIGGER trg_automations_updated_at
BEFORE UPDATE ON automations
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE automations IS
    'Customer-configured automations instantiated from templates, scoped to an organization and connected account.';
