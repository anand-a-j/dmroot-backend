-- Phase 5.7A — Execution state & interactive resume support for WAIT/DELAY/BRANCH workflows.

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
