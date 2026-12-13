-- Inbound platform events (Instagram now; WhatsApp/Telegram later).
-- One row per event. (platform, dedupe_key) gives idempotency against
-- duplicate webhook deliveries. Rename XXXX to the next migration number.
--
-- Events are only stored for ACTIVE connected accounts, so every row has a
-- tenant (org_id). Payloads contain customer text and usernames:
-- they are purged by a scheduled job and deleted on data-deletion requests.

CREATE TABLE webhook_events (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    platform             VARCHAR(30)  NOT NULL,
    org_id      UUID         NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    connected_account_id UUID         NOT NULL REFERENCES connected_accounts (id) ON DELETE CASCADE,
    event_type           VARCHAR(50)  NOT NULL,
    dedupe_key           TEXT         NOT NULL,
    payload              JSONB        NOT NULL,
    status               VARCHAR(20)  NOT NULL DEFAULT 'received',
    attempts             INTEGER      NOT NULL DEFAULT 0,
    last_error           TEXT,
    locked_at            TIMESTAMPTZ,
    received_at          TIMESTAMPTZ  NOT NULL DEFAULT now(),
    processed_at         TIMESTAMPTZ,
    created_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at           TIMESTAMPTZ  NOT NULL DEFAULT now(),

    CONSTRAINT webhook_events_platform_check
        CHECK (platform IN ('instagram')),
    CONSTRAINT webhook_events_status_check
        CHECK (status IN ('received', 'processing', 'processed', 'skipped', 'failed', 'dead')),
    CONSTRAINT webhook_events_attempts_check
        CHECK (attempts >= 0),
    CONSTRAINT webhook_events_dedupe_unique
        UNIQUE (platform, dedupe_key)
);

-- Sweeper: events that still need (re)processing.
CREATE INDEX idx_webhook_events_pending
    ON webhook_events (received_at)
    WHERE status IN ('received', 'failed');

CREATE INDEX idx_webhook_events_org_received
    ON webhook_events (org_id, received_at DESC);

CREATE INDEX idx_webhook_events_account
    ON webhook_events (connected_account_id);

-- Retention purge.
CREATE INDEX idx_webhook_events_received_at
    ON webhook_events (received_at);

COMMENT ON TABLE webhook_events IS
    'Inbound platform events for audit, idempotency and background processing.';
COMMENT ON COLUMN webhook_events.dedupe_key IS
    'Stable per-platform ID, e.g. comment:<comment_id> or message:<mid>.';
COMMENT ON COLUMN webhook_events.payload IS
    'Single event extracted from the webhook. Contains customer PII.';
COMMENT ON COLUMN webhook_events.locked_at IS
    'Processing lease start; a stale lease lets another worker take over.';