-- ============================================================================
-- PHASE 5.7A — MIGRATION 0027: MULTI-PLATFORM CONTACTS & CAPTURED LEADS
-- ============================================================================
-- WHERE TO ADD:
--     database/migrations/0027_contacts_create_contacts_and_captures.sql
--
-- WHAT THIS CODE DOES:
--     Creates two reusable, multi-platform tables (Instagram now; WhatsApp &
--     Telegram later without any redesign!):
--       1. `contacts`: One CRM/contact row per (org, connected_account, external_user_id)
--          storing IGSID/WA_ID/TG_ID, username, collected email, follow verification
--          status, last interaction timestamp, and opt-out flag.
--       2. `contact_captures`: Idempotent audit trail linking a captured lead value
--          (e.g. `email`) to the exact `automation_id` and `execution_id` that
--          collected it!
--
-- WHY IT EXISTS:
--     1. Email Collection requires storing emails against BOTH the contact AND
--        the automation that generated the lead (Section 7 of spec).
--     2. Composite FK `(connected_account_id, org_id, platform)` makes cross-tenant
--        or cross-platform contact corruption impossible at the database level.
--     3. `UNIQUE (execution_id, field_name)` guarantees duplicate webhooks or
--        Celery retries never create duplicate lead capture rows.
-- ============================================================================

CREATE TABLE contacts (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id               UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    connected_account_id UUID NOT NULL,
    platform             VARCHAR(30) NOT NULL,

    -- Provider-scoped user ID (Instagram IGSID / WhatsApp wa_id / Telegram user_id).
    external_user_id     VARCHAR(100) NOT NULL,
    username             VARCHAR(150),
    display_name         VARCHAR(200),

    -- Normalized lowercase email address when captured via DM workflow.
    email                VARCHAR(320),
    email_captured_at    TIMESTAMPTZ,

    -- Latest officially verified follow status (never faked!).
    is_following         BOOLEAN,
    follow_checked_at    TIMESTAMPTZ,

    -- Latest inbound user message/postback timestamp (24h window reference).
    last_interacted_at   TIMESTAMPTZ,

    -- Respects customer opt-out ("stop", "unsubscribe").
    opted_out            BOOLEAN NOT NULL DEFAULT FALSE,
    opted_out_at         TIMESTAMPTZ,

    metadata             JSONB NOT NULL DEFAULT '{}'::jsonb,

    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_contacts_connected_account_scope
        FOREIGN KEY (connected_account_id, org_id, platform)
        REFERENCES connected_accounts (id, org_id, platform)
        ON DELETE RESTRICT,

    CONSTRAINT uq_contacts_org_account_external_user
        UNIQUE (org_id, connected_account_id, external_user_id),

    CONSTRAINT uq_contacts_id_org
        UNIQUE (id, org_id),

    CONSTRAINT ck_contacts_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger')),

    CONSTRAINT ck_contacts_external_user_nonempty
        CHECK (length(btrim(external_user_id)) > 0),

    CONSTRAINT ck_contacts_metadata_object
        CHECK (jsonb_typeof(metadata) = 'object')
);

CREATE INDEX idx_contacts_org_created
    ON contacts (org_id, created_at DESC);

CREATE INDEX idx_contacts_org_account_email
    ON contacts (org_id, connected_account_id)
    WHERE email IS NOT NULL;

CREATE INDEX idx_contacts_connected_account
    ON contacts (connected_account_id);

CREATE TRIGGER trg_contacts_updated_at
BEFORE UPDATE ON contacts
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE contacts IS
    'Multi-platform end-user contacts scoped per organization and connected social account.';


CREATE TABLE contact_captures (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id               UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    contact_id           UUID NOT NULL,
    automation_id        UUID NOT NULL,
    execution_id         UUID NOT NULL,
    connected_account_id UUID NOT NULL,
    platform             VARCHAR(30) NOT NULL,

    field_name           VARCHAR(60) NOT NULL,   -- e.g. 'email'
    field_value          TEXT NOT NULL,

    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_contact_captures_contact_org
        FOREIGN KEY (contact_id, org_id)
        REFERENCES contacts (id, org_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_contact_captures_execution_scope
        FOREIGN KEY (execution_id, org_id, connected_account_id)
        REFERENCES automation_executions (id, org_id, connected_account_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_contact_captures_automation_scope
        FOREIGN KEY (automation_id, org_id, connected_account_id, platform)
        REFERENCES automations (id, org_id, connected_account_id, platform)
        ON DELETE RESTRICT,

    -- Idempotency: one captured value per field per execution run.
    CONSTRAINT uq_contact_captures_execution_field
        UNIQUE (execution_id, field_name),

    CONSTRAINT ck_contact_captures_field_nonempty
        CHECK (length(btrim(field_name)) > 0 AND length(btrim(field_value)) > 0)
);

CREATE INDEX idx_contact_captures_org_automation_created
    ON contact_captures (org_id, automation_id, created_at DESC);

CREATE INDEX idx_contact_captures_contact
    ON contact_captures (contact_id, created_at DESC);

CREATE TRIGGER trg_contact_captures_updated_at
BEFORE UPDATE ON contact_captures
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE contact_captures IS
    'Idempotent audit trail of structured lead fields (e.g. email) collected by automation executions.';
