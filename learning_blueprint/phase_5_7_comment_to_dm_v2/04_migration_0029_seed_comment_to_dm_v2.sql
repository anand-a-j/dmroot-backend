-- ============================================================================
-- PHASE 5.7A — MIGRATION 0029: UPGRADE SEEDED COMMENT-TO-DM TEMPLATE TO v2
-- ============================================================================
-- WHERE TO ADD:
--     database/migrations/0029_automations_update_comment_to_dm_v2.sql
--
-- WHAT THIS CODE DOES:
--     Idempotently upgrades the `automation_templates` catalog row for
--     `('instagram', 'comment_to_dm')` from version 1 to version 2 (`schema_version = 2`),
--     declaring the new interactive workflow capabilities (Opening DM, consented
--     Follow Verification, Link DM, Delayed Follow-up DM, Email Collection).
--
-- WHY IT EXISTS:
--     1. New automations created in the visual builder receive `schema_version = 2`.
--     2. Existing v1 automations in `automations` stay `schema_version = 1` and
--        keep working seamlessly via `InstagramCommentToDmTemplate.upgrade_config()`!
-- ============================================================================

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
