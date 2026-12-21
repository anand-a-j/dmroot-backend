-- WHAT THIS CODE DOES:
--     1. Adds a composite UNIQUE constraint (id, org_id, platform) to
--        `connected_accounts`.
--     2. Adds a platform CHECK constraint to `connected_accounts` and expands
--        `webhook_events_platform_check` so future channels (WhatsApp,
--        Telegram, Messenger) can be added without modifying older migrations.


-- 1. Enable composite foreign keys from automations -> connected_accounts.
ALTER TABLE connected_accounts
    ADD CONSTRAINT uq_connected_accounts_id_org_platform
        UNIQUE (id, org_id, platform)


-- 2. Enforce known platforms on connected_accounts (safe for existing 'instagram' rows).
ALTER TABLE connected_accounts
    ADD CONSTRAINT ck_connected_accounts_platform
        CHECK (platform IN ('instagram', 'whatapp', 'telegram', 'messenger'))


-- 3. Expand webhook_events platform check to support future multi-platform channels
--    while keeping `webhook_events` as the single shared inbound event table.
ALTER TABLE webhook_events
    DROP CONSTRAINT IF EXISTS webhook_events_platform_check;


ALTER TABLE webhook_events
    ADD CONSTRAINT webhook_events_platform_check
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));
