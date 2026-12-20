-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 5
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0024_automations_create_automation_step_executions.sql
--
-- WHAT THIS CODE DOES:
--     Creates `automation_step_executions`, tracking every individual step
--     (condition, branch, action, delay, wait) inside an execution run.
--
-- WHY IT EXISTS:
--     1. Partial-Success Visibility:
--        If Public Comment Reply succeeds and Private Reply fails (e.g., outside
--        7-day window or user disabled DMs), the customer & engineers see the
--        EXACT status, provider reference ID, and sanitized reason for each step.
--     2. Step Idempotency & Retry Safety:
--        `UNIQUE (execution_id, step_id)` and `UNIQUE (org_id, idempotency_key)`
--        ensure a retried worker never executes an already-succeeded step twice.
--     3. Meta 1-Private-Reply-Per-Comment Database Guard:
--        `uq_step_executions_ig_private_reply_once` makes it IMPOSSIBLE at the
--        PostgreSQL level to send two Instagram Private Replies to the same
--        `comment_id`—even if two automations matched or two workers raced!
--     4. Billing Reconciliation Link:
--        `usage_reservation_id REFERENCES usage_events(id)` links a step in
--        `needs_attention` (uncertain Meta timeout) directly to its retained
--        `ig.dm_sent` billing reservation.
-- =============================================================================

CREATE TABLE automation_step_executions (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id               UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    execution_id         UUID NOT NULL,
    connected_account_id UUID NOT NULL,

    step_id              VARCHAR(100) NOT NULL,
    step_type            VARCHAR(30) NOT NULL,
    action_type          VARCHAR(100),
    step_order           INTEGER NOT NULL,
    status               VARCHAR(30) NOT NULL DEFAULT 'pending',

    -- Target object acted upon (e.g. comment_id for instagram.private_comment_reply).
    external_target_id   VARCHAR(100),
    idempotency_key      VARCHAR(255) NOT NULL,

    -- Links metered DM actions to the billing usage_events reservation row.
    usage_reservation_id UUID REFERENCES usage_events (id) ON DELETE SET NULL,

    -- Provider-returned ID (e.g. Meta message_id or comment reply id).
    provider_reference_id VARCHAR(255),

    retry_count          INTEGER NOT NULL DEFAULT 0,
    error_code           VARCHAR(100),
    error_message        TEXT,
    -- Non-sensitive structured step output (e.g. {"matched_keyword": "price"}).
    result_metadata      JSONB NOT NULL DEFAULT '{}'::jsonb,

    started_at           TIMESTAMPTZ,
    completed_at         TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Guarantees step belongs to the execution's exact org and connected account.
    CONSTRAINT fk_step_executions_execution_scope
        FOREIGN KEY (execution_id, org_id, connected_account_id)
        REFERENCES automation_executions (id, org_id, connected_account_id)
        ON DELETE CASCADE,

    CONSTRAINT uq_step_executions_execution_step
        UNIQUE (execution_id, step_id),

    CONSTRAINT uq_step_executions_org_idempotency
        UNIQUE (org_id, idempotency_key),

    CONSTRAINT ck_step_executions_step_type
        CHECK (step_type IN ('condition', 'branch', 'action', 'delay', 'wait')),

    CONSTRAINT ck_step_executions_status
        CHECK (
            status IN (
                'pending',
                'running',
                'succeeded',
                'failed',
                'waiting',
                'skipped',
                'cancelled',
                'needs_attention'
            )
        ),

    CONSTRAINT ck_step_executions_step_id_nonempty
        CHECK (length(btrim(step_id)) > 0),

    CONSTRAINT ck_step_executions_idempotency_nonempty
        CHECK (length(btrim(idempotency_key)) > 0),

    CONSTRAINT ck_step_executions_nonnegative
        CHECK (step_order >= 0 AND retry_count >= 0),

    CONSTRAINT ck_step_executions_result_metadata_object
        CHECK (jsonb_typeof(result_metadata) = 'object')
);

-- HARD META RULE: At most ONE Instagram Private Reply per (account, comment_id).
-- Note: Failed/skipped/cancelled rows do NOT block a clean retry if appropriate,
-- whereas running, succeeded, or uncertain (needs_attention) rows strictly block duplicates!
CREATE UNIQUE INDEX uq_step_executions_ig_private_reply_once
    ON automation_step_executions (connected_account_id, external_target_id)
    WHERE action_type = 'instagram.private_comment_reply'
      AND external_target_id IS NOT NULL
      AND status IN ('running', 'succeeded', 'needs_attention');

-- Ordered step inspection for GET /api/v1/automations/{id}/executions/{execution_id}.
CREATE INDEX idx_step_executions_execution_order
    ON automation_step_executions (execution_id, step_order);

-- Operator/reconciliation queue for ambiguous deliveries (e.g. Meta timeout/5xx).
CREATE INDEX idx_step_executions_needs_attention
    ON automation_step_executions (org_id, updated_at DESC)
    WHERE status = 'needs_attention';

CREATE TRIGGER trg_automation_step_executions_updated_at
BEFORE UPDATE ON automation_step_executions
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE automation_step_executions IS
    'Per-step execution audit, retries, provider references, and billing reservation links for an automation run.';
