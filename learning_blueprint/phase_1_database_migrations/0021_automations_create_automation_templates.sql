-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 2
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0021_automations_create_automation_templates.sql
--
-- WHAT THIS CODE DOES:
--     Creates the `automation_templates` catalog table storing metadata,
--     availability (`is_enabled`), version numbers, and frontend discovery
--     JSON Schema for every DMRoot automation blueprint.
--
-- WHY IT EXISTS:
--     Template != Automation != Execution.
--     - Storing template metadata in PostgreSQL lets us enable/disable templates,
--       sort them per platform workspace, and track schema versions cleanly.
--     - `UNIQUE (platform, slug)` lets `keyword_reply` exist independently on
--       Instagram, WhatsApp, and Telegram with different validation & execution.
--     - `UNIQUE (id, platform)` enables a composite FK from `automations` so an
--       Instagram automation can NEVER point to a WhatsApp or Telegram template.
--     - Execution code NEVER lives in this table (no eval/arbitrary DB code!).
-- =============================================================================

CREATE TABLE automation_templates (
    id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform       VARCHAR(30) NOT NULL,
    slug           VARCHAR(100) NOT NULL,
    name           VARCHAR(150) NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    category       VARCHAR(60) NOT NULL DEFAULT 'engagement',
    icon           VARCHAR(100) NOT NULL DEFAULT 'sparkles',
    version        INTEGER NOT NULL DEFAULT 1,
    schema_version INTEGER NOT NULL DEFAULT 1,
    config_schema  JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order     INTEGER NOT NULL DEFAULT 100,

    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Same conceptual slug can exist across different platforms.
    CONSTRAINT uq_automation_templates_platform_slug
        UNIQUE (platform, slug),

    -- Required target for composite FK on `automations (template_id, platform)`.
    CONSTRAINT uq_automation_templates_id_platform
        UNIQUE (id, platform),

    CONSTRAINT ck_automation_templates_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger')),

    CONSTRAINT ck_automation_templates_slug_nonempty
        CHECK (length(btrim(slug)) > 0),

    CONSTRAINT ck_automation_templates_name_nonempty
        CHECK (length(btrim(name)) > 0),

    CONSTRAINT ck_automation_templates_versions_positive
        CHECK (version >= 1 AND schema_version >= 1),

    CONSTRAINT ck_automation_templates_config_schema_object
        CHECK (jsonb_typeof(config_schema) = 'object')
);

-- Fast workspace template listing: "Show enabled templates for Instagram in display order."
CREATE INDEX idx_automation_templates_platform_enabled
    ON automation_templates (platform, is_enabled, sort_order, name);

CREATE TRIGGER trg_automation_templates_updated_at
BEFORE UPDATE ON automation_templates
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE automation_templates IS
    'Catalog of reusable platform-scoped automation blueprints. Trusted execution logic lives in Python; metadata and UI schema live here.';
