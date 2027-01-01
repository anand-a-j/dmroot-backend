-- Phase 5.7A — Idempotently upgrade seeded Instagram Comment-to-DM template catalog row to v2.

INSERT INTO automation_templates (
    platform,
    slug,
    name,
    description,
    category,
    icon,
    version,
    schema_version,
    config_schema,
    is_enabled,
    sort_order
)
VALUES (
    'instagram',
    'comment_to_dm',
    'Comment to DM',
    'Engage Instagram commenters with an interactive Opening DM, optional Follow Verification, Email Collection, Tracked Link DM, and Conditional Follow-up DM.',
    'lead_generation',
    'message-circle',
    2,
    2,
    '{
        "schema_version": 2,
        "trigger_type": "instagram.comment.created",
        "supported_actions": [
            "instagram.public_comment_reply",
            "instagram.opening_dm",
            "instagram.send_follow_prompt_dm",
            "instagram.send_link_dm",
            "instagram.send_text_dm"
        ],
        "required_capabilities": [
            "instagram.comments.receive",
            "instagram.comments.private_reply"
        ],
        "optional_capabilities": [
            "instagram.comments.public_reply",
            "instagram.media.list",
            "instagram.interactive.templates",
            "instagram.dm.send",
            "instagram.follow_gate.consented_dm"
        ]
    }'::jsonb,
    TRUE,
    10
)
ON CONFLICT (platform, slug) DO UPDATE
SET name = EXCLUDED.name,
    description = EXCLUDED.description,
    version = EXCLUDED.version,
    schema_version = EXCLUDED.schema_version,
    config_schema = EXCLUDED.config_schema,
    updated_at = NOW();
