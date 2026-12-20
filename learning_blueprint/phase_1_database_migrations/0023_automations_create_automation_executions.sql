-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 4
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0023_automations_create_automation_executions.sql
--
-- WHAT THIS CODE DOES:
--     Creates `automation_executions`, recording one execution run whenever a
--     normalized inbound event triggers a specific automation.
--
-- WHY IT EXISTS:
--     1. Execution Idempotency:
--        `UNIQUE (automation_id, external_event_key)` guarantees that duplicate
--        webhook deliveries, Celery redeliveries, or worker retries NEVER create
--        two execution runs of the same automation for the same comment/message.
--     2. Survives 30-Day Webhook PII Purge:
--        `webhook_event_id` uses `ON DELETE SET NULL` because `webhook_events`
--        holds customer comment text and is purged after 30 days. Storing the
--        non-PII `external_event_key` (e.g. `comment:17920...`) here preserves
--        both deduplication and customer analytics permanently!
--     3. Future Waiting / Delayed Flows Without Sleeping Workers:
--        `status = 'waiting'`, `waiting_reason`, `resume_at`, and the partial
--        index `idx_automation_executions_waiting_resume` let Phase 6 delays and
--        wait-for-reply flows persist state cleanly without blocking Celery.
--     4. Observability Without PII Leakage:
--        Stores IDs, statuses, timings, correlation_id, and sanitized error
--        codes—never access tokens, raw payloads, or customer message text.
-- =============================================================================

CREATE TABLE automation_executions (
    id                      UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    org_id                  UUID NOT NULL REFERENCES organizations (id) ON DELETE RESTRICT,
    automation_id           UUID NOT NULL,
    connected_account_id    UUID NOT NULL,
    webhook_event_id        UUID REFERENCES webhook_events (id) ON DELETE SET NULL,
    platform                VARCHAR(30) NOT NULL,
    trigger_type            VARCHAR(100) NOT NULL,

    -- Non-PII stable event identifier (e.g. 'comment:17920000000000001').
    external_event_key      VARCHAR(255) NOT NULL,
    -- Provider-scoped user ID (IGSID / WA ID / TG user ID) — no username/text PII.
    external_actor_id       VARCHAR(100),
    -- Provider target object ID (e.g. comment_id, message_id).
    external_target_id      VARCHAR(100),

    status                  VARCHAR(30) NOT NULL DEFAULT 'pending',
    config_snapshot_version INTEGER NOT NULL DEFAULT 1,
    current_step_id         VARCHAR(100),

    -- Used when status = 'waiting' (delays or waiting for follow-up user reply).
    waiting_reason          VARCHAR(100),
    resume_at               TIMESTAMPTZ,

    error_code              VARCHAR(100),
    error_message           TEXT,
    correlation_id          VARCHAR(100),
    attempt_count           INTEGER NOT NULL DEFAULT 0,

    started_at              TIMESTAMPTZ,
    completed_at            TIMESTAMPTZ,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Guarantees execution matches automation's exact org, account, and platform.
    CONSTRAINT fk_automation_executions_automation_scope
        FOREIGN KEY (automation_id, org_id, connected_account_id, platform)
        REFERENCES automations (id, org_id, connected_account_id, platform)
        ON DELETE RESTRICT,

    -- Target for composite FK on `automation_step_executions`.
    CONSTRAINT uq_automation_executions_id_org_account
        UNIQUE (id, org_id, connected_account_id),

    -- Core execution idempotency guard: 1 execution per (automation, event).
    CONSTRAINT uq_automation_executions_automation_event
        UNIQUE (automation_id, external_event_key),

    CONSTRAINT ck_automation_executions_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger')),

    CONSTRAINT ck_automation_executions_event_key_nonempty
        CHECK (length(btrim(external_event_key)) > 0),

    CONSTRAINT ck_automation_executions_status
        CHECK (
            status IN (
                'pending',
                'processing',
                'waiting',
                'succeeded',
                'partially_succeeded',
                'failed',
                'skipped',
                'cancelled',
                'needs_attention'
            )
        ),

    CONSTRAINT ck_automation_executions_counts_valid
        CHECK (config_snapshot_version >= 1 AND attempt_count >= 0),

    -- Waiting metadata is only populated while execution is actively waiting.
    CONSTRAINT ck_automation_executions_waiting_fields
        CHECK (status = 'waiting' OR (waiting_reason IS NULL AND resume_at IS NULL))
);

-- Customer execution history API: GET /api/v1/automations/{id}/executions
CREATE INDEX idx_automation_executions_org_automation_created
    ON automation_executions (org_id, automation_id, created_at DESC);

-- Analytics aggregation per automation (succeeded / failed / skipped / pending counts).
CREATE INDEX idx_automation_executions_org_automation_status
    ON automation_executions (org_id, automation_id, status);

-- Future Phase 6 Beat job: find waiting executions whose timer elapsed.
CREATE INDEX idx_automation_executions_waiting_resume
    ON automation_executions (resume_at)
    WHERE status = 'waiting' AND resume_at IS NOT NULL;

-- Future Phase 6 reply-matching lookup: find waiting executions for a user on an account.
CREATE INDEX idx_automation_executions_waiting_actor
    ON automation_executions (connected_account_id, external_actor_id)
    WHERE status = 'waiting' AND external_actor_id IS NOT NULL;

-- Stale execution sweeper: find executions stuck in pending/processing after worker crash.
CREATE INDEX idx_automation_executions_stale_active
    ON automation_executions (updated_at)
    WHERE status IN ('pending', 'processing');

CREATE TRIGGER trg_automation_executions_updated_at
BEFORE UPDATE ON automation_executions
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE automation_executions IS
    'One execution occurrence of an automation triggered by an inbound event. Contains no customer message text or secrets.';
