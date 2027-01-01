-- ============================================================================
-- PHASE 5.7A — MIGRATION 0026: EXECUTION STATE & INTERACTIVE RESUME SUPPORT
-- ============================================================================
-- WHERE TO ADD:
--     database/migrations/0026_automations_add_execution_state_and_loops.sql
--
-- WHAT THIS CODE DOES:
--     Extends `automation_executions` so an execution can pause (`status = 'waiting'`),
--     remember non-PII conversation state across hours (such as `recipient_igsid`,
--     `follow_check_attempts`, `tracked_link_id`, `email_attempts`, and Meta's
--     live 24-hour messaging window timestamp `last_user_interaction_at`), and
--     resume cleanly when a Postback button, DM text reply, or delay timer fires!
--
-- WHY IT EXISTS:
--     1. NEVER keep a Celery worker sleeping for minutes or hours while waiting
--        for a user to tap a button, reply with their email, or click a link!
--     2. Storing `last_user_interaction_at` directly on `automation_executions`
--        lets `InstagramPolicyEvaluator` strictly enforce Meta's 24-hour Standard
--        Messaging Window before every single follow-up or email DM.
--     3. Existing `idx_automation_executions_waiting_resume` and
--        `idx_automation_executions_waiting_actor` from migration 0023 are reused!
-- ============================================================================

ALTER TABLE automation_executions
    ADD COLUMN IF NOT EXISTS state_data JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS last_user_interaction_at TIMESTAMPTZ;

ALTER TABLE automation_executions
    DROP CONSTRAINT IF EXISTS ck_automation_executions_state_data_object;

ALTER TABLE automation_executions
    ADD CONSTRAINT ck_automation_executions_state_data_object
        CHECK (jsonb_typeof(state_data) = 'object');

-- Fast lookup when resuming an execution by actor inside an active 24h window.
CREATE INDEX IF NOT EXISTS idx_automation_executions_waiting_account_actor_updated
    ON automation_executions (connected_account_id, external_actor_id, updated_at DESC)
    WHERE status = 'waiting' AND external_actor_id IS NOT NULL;

COMMENT ON COLUMN automation_executions.state_data IS
    'Non-PII runtime workflow state across WAIT/DELAY pauses (recipient_igsid, loop counters, tracked_link_id, contact_id).';
COMMENT ON COLUMN automation_executions.last_user_interaction_at IS
    'Timestamp of the user''s latest DM or postback interaction; governs Meta''s 24-hour Standard Messaging Window.';
