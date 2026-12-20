-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 1
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0020_automations_prepare_shared_tables.sql
--
-- WHAT THIS CODE DOES:
--     1. Adds a composite UNIQUE constraint (id, org_id, platform) to
--        `connected_accounts`.
--     2. Adds a platform CHECK constraint to `connected_accounts` and expands
--        `webhook_events_platform_check` so future channels (WhatsApp,
--        Telegram, Messenger) can be added without modifying older migrations.
--
-- WHY IT EXISTS:
--     PostgreSQL requires a UNIQUE constraint on the referenced columns before
--     another table (`automations`) can create a composite FOREIGN KEY to
--     `(connected_account_id, org_id, platform)`.
--     Because `id` is already a PRIMARY KEY, `(id, org_id, platform)` is
--     guaranteed unique with zero risk of failing on existing rows, yet it
--     unlocks rock-solid DB-level tenant & platform isolation for automations!
-- =============================================================================

-- 1. Enable composite foreign keys from automations -> connected_accounts.
ALTER TABLE connected_accounts
    ADD CONSTRAINT uq_connected_accounts_id_org_platform
        UNIQUE (id, org_id, platform);

-- 2. Enforce known platforms on connected_accounts (safe for existing 'instagram' rows).
ALTER TABLE connected_accounts
    ADD CONSTRAINT ck_connected_accounts_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));

-- 3. Expand webhook_events platform check to support future multi-platform channels
--    while keeping `webhook_events` as the single shared inbound event table.
ALTER TABLE webhook_events
    DROP CONSTRAINT IF EXISTS webhook_events_platform_check;

ALTER TABLE webhook_events
    ADD CONSTRAINT webhook_events_platform_check
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));
