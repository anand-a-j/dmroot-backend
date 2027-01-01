-- Phase 5.7A — Per-execution tracked redirect links for Meta-compliant link-click detection.

CREATE TABLE automation_tracked_links (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id               UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    automation_id        UUID NOT NULL,
    execution_id         UUID NOT NULL,
    connected_account_id UUID NOT NULL,
    platform             VARCHAR(30) NOT NULL,
    step_id              VARCHAR(100) NOT NULL,

    -- Unguessable short URL token served at GET /r/{short_code}.
    short_code           VARCHAR(32) NOT NULL,
    destination_url      TEXT NOT NULL,

    -- Populated ONLY on non-bot human GET clicks.
    first_clicked_at     TIMESTAMPTZ,
    last_clicked_at      TIMESTAMPTZ,
    click_count          INTEGER NOT NULL DEFAULT 0,

    -- Automated link-preview crawler hits (facebookexternalhit, HEAD, etc.).
    bot_hit_count        INTEGER NOT NULL DEFAULT 0,

    expires_at           TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_tracked_links_short_code
        UNIQUE (short_code),

    CONSTRAINT uq_tracked_links_execution_step
        UNIQUE (execution_id, step_id),

    CONSTRAINT fk_tracked_links_execution_scope
        FOREIGN KEY (execution_id, org_id, connected_account_id)
        REFERENCES automation_executions (id, org_id, connected_account_id)
        ON DELETE CASCADE,

    CONSTRAINT fk_tracked_links_automation_scope
        FOREIGN KEY (automation_id, org_id, connected_account_id, platform)
        REFERENCES automations (id, org_id, connected_account_id, platform)
        ON DELETE RESTRICT,

    CONSTRAINT ck_tracked_links_short_code_nonempty
        CHECK (length(btrim(short_code)) >= 6),

    CONSTRAINT ck_tracked_links_destination_http
        CHECK (destination_url ~* '^https?://'),

    CONSTRAINT ck_tracked_links_counts_nonnegative
        CHECK (click_count >= 0 AND bot_hit_count >= 0)
);

CREATE INDEX idx_tracked_links_org_automation
    ON automation_tracked_links (org_id, automation_id, created_at DESC);

CREATE INDEX idx_tracked_links_execution
    ON automation_tracked_links (execution_id);

CREATE TRIGGER trg_automation_tracked_links_updated_at
BEFORE UPDATE ON automation_tracked_links
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE automation_tracked_links IS
    'Per-execution tracked redirect URLs enabling Meta-compliant link-click detection and click-through analytics.';
