CREATE TABLE billing_webhook_events (
    id                        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    provider                  VARCHAR(30) NOT NULL,
    provider_event_id         VARCHAR(255) NOT NULL,
    event_type                VARCHAR(100) NOT NULL,
    status                    VARCHAR(20) NOT NULL DEFAULT 'received',
    payload                   JSONB NOT NULL,
    failure_reason            TEXT,
    attempt_count             INTEGER NOT NULL DEFAULT 0,
    provider_event_created_at TIMESTAMPTZ,
    processed_at              TIMESTAMPTZ,

    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_billing_webhook_events_provider_event
        UNIQUE (provider, provider_event_id),

    CONSTRAINT ck_billing_webhook_events_provider
        CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe')),

    CONSTRAINT ck_billing_webhook_events_event_id_nonempty
        CHECK (length(btrim(provider_event_id)) > 0),

    CONSTRAINT ck_billing_webhook_events_event_type_nonempty
        CHECK (length(btrim(event_type)) > 0),

    CONSTRAINT ck_billing_webhook_events_status
        CHECK (status IN ('received', 'processing', 'processed', 'failed')),

    CONSTRAINT ck_billing_webhook_events_attempt_count
        CHECK (attempt_count >= 0),

    CONSTRAINT ck_billing_webhook_events_payload_object
        CHECK (jsonb_typeof(payload) = 'object')
);

CREATE INDEX idx_billing_webhook_events_retry
    ON billing_webhook_events (updated_at)
    WHERE status IN ('received', 'failed');

CREATE INDEX idx_billing_webhook_events_provider_created
    ON billing_webhook_events (provider, provider_event_created_at DESC);

CREATE TRIGGER trg_billing_webhook_events_updated_at
BEFORE UPDATE ON billing_webhook_events
FOR EACH ROW
EXECUTE FUNCTION set_updated_at();

COMMENT ON TABLE billing_webhook_events IS
    'Normalized payment provider webhook ingestion and deduplication log. Never stores secrets or raw payment credentials.';
