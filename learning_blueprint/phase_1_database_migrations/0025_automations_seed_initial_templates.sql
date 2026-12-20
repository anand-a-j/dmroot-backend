-- =============================================================================
-- LEARNING BLUEPRINT — PHASE 1, STEP 6
-- =============================================================================
-- WHERE TO ADD:
--     database/migrations/0025_automations_seed_initial_templates.sql
--
-- WHAT THIS CODE DOES:
--     Idempotently seeds the initial automation template catalog row for
--     Instagram Comment-to-DM (`platform = 'instagram'`, `slug = 'comment_to_dm'`).
--
-- WHY IT EXISTS:
--     1. `automations.template_id` has a foreign key to `automation_templates`,
--        so the template row must exist before customers can create drafts.
--     2. Uses `ON CONFLICT (platform, slug) DO NOTHING` so seeding is repeatable.
--     3. In Phase 2, Python's `TemplateRegistry` will expose the full live
--        Pydantic JSON Schema (`CommentToDmConfigV1.model_json_schema()`) and
--        capability requirements dynamically—`config_schema` here stores the
--        version-1 baseline discovery summary in PostgreSQL.
-- =============================================================================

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
    'Automatically reply to Instagram post or reel comments with an optional public comment reply and a private DM reply.',
    'lead_generation',
    'message-circle',
    1,
    1,
    '{
        "schema_version": 1,
        "trigger_type": "instagram.comment.created",
        "supported_actions": [
            "instagram.public_comment_reply",
            "instagram.private_comment_reply"
        ],
        "required_capabilities": [
            "instagram.comments.receive",
            "instagram.comments.private_reply"
        ],
        "optional_capabilities": [
            "instagram.comments.public_reply",
            "instagram.media.list"
        ]
    }'::jsonb,
    TRUE,
    10
)
ON CONFLICT (platform, slug) DO NOTHING;
