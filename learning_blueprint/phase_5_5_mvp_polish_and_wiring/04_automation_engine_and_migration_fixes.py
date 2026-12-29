"""
===============================================================================
PHASE 5.5 — STEP 4: AUTOMATION ENGINE, INSTAGRAM ACTIONS & SQL MIGRATION FIXES
===============================================================================

WHERE TO UPDATE:
    1. `app/modules/instagram/templates/comment_to_dm.py`
       - SHOWSTOPPER FIX: Line 292 `trigger_type="instagram.content.created"`
         -> MUST BE `trigger_type="instagram.comment.created"`!!
         Without this fix, `automations.trigger_type` is saved as
         `"instagram.content.created"`, which NEVER matches incoming comment
         events (`"instagram.comment.created"`)!
       - Line 294: `"comment_reply_filter"` -> `"exclude_comment_replies"`
         (matches `condition_registry`).
    2. `app/modules/automations/repository.py` & `app/modules/automations/engine/executor.py`
       - Fix `triggger_type` (triple 'g'!) -> `trigger_type` in BOTH files!
       - Fix `executor.py` line 159 (answers your `# verify here` comment!):
         `event_key = event.external_event_key or f"{event.event_type}:{event.external_event_id}"`
       - CRASH-SAFETY FIX in `executor.py` (`execute_run`):
         If a worker crashed mid-step while an ACTION row was still `status='running'`,
         do NOT blindly re-fire the external Meta API call! Mark that step
         `needs_attention` (`WORKER_CRASHED_MID_STEP`) so we never double-DM!
    3. `app/modules/instagram/actions/public_comment_reply.py`
       - Line 105: `"occured_at": event.occurred_at` -> `"occurred_at": event.occurred_at`.
       - (Answer to your `zz_todo`: YES! `client.reply_to_comment(...)` returns
         `CommentReplyResult(reply_id=..., usage_percent=...)`, so
         `reply_res.reply_id` is 100% verified and correct!)
    4. `app/modules/instagram/actions/private_comment_reply.py`
       - Right after `reservation = await entitlement_service.reserve_usage(...)`:
         add defensive check for `reservation.status is UsageEventStatus.RELEASED`
         so a released reservation can never accidentally send a DM and fail on commit!
    5. `app/modules/automations/service.py`
       - Line 99: fix missing closing quote in error string:
         `f"Template '{account.platform}/{payload.template_slug}' is currently disabled"`
    6. `database/migrations/0020_automations_prepare_shared_tables.sql`
       - Add missing `;` at the end of the first two `ALTER TABLE` statements.
       - Fix `'whatapp'` -> `'whatsapp'` in `ck_connected_accounts_platform`.

WHY IT EXISTS:
    Fixing `instagram.content.created` -> `instagram.comment.created` is the #1
    change that makes incoming Instagram comment webhooks actually trigger your
    Comment-to-DM automations!
===============================================================================
"""

from __future__ import annotations

# =============================================================================
# FIX 1 — `app/modules/instagram/templates/comment_to_dm.py` (Lines 292–297)
# =============================================================================
# CHANGE:
#         trigger_type="instagram.content.created",
#         supported_conditions=(
#             "media_scope",
#             "comment_reply_filter",
#             "keyword_match",
#         ),
#
# TO:
#         trigger_type="instagram.comment.created",
#         supported_conditions=(
#             "media_scope",
#             "exclude_comment_replies",
#             "keyword_match",
#         ),
#
# NOTE: If you already created any draft/active automations in your local DB
# before applying this fix, repair them with this one-line SQL query in psql:
#     UPDATE automations
#        SET trigger_type = 'instagram.comment.created'
#      WHERE trigger_type = 'instagram.content.created';


# =============================================================================
# FIX 2 — `app/modules/automations/repository.py` (Lines 335–356)
# =============================================================================
# Rename parameter `triggger_type` -> `trigger_type`:
#
#     async def list_active_for_account_and_trigger(
#         db: DBExecutor,
#         *,
#         org_id: UUID,
#         connected_account_id: UUID,
#         trigger_type: str,
#     ) -> list[AutomationResponse]:
#         ...
#             org_id,
#             connected_account_id,
#             trigger_type,
#         )


# =============================================================================
# FIX 3 — `app/modules/automations/engine/executor.py` (3 targeted edits)
# =============================================================================
# (A) Line 135: fix keyword argument `triggger_type=` -> `trigger_type=`:
#
#     candidates = await auto_repo.list_active_for_account_and_trigger(
#         db=db,
#         org_id=event.org_id,
#         connected_account_id=event.connected_account_id,
#         trigger_type=trigger.trigger_type,
#     )
#
# (B) Lines 158–161: use `event.external_event_key` (namespaced like "comment:123"):
#
#     event_key = (
#         event.external_event_key or f"{event.event_type}:{event.external_event_id}"
#     )
#
# (C) Lines 353–368 inside `execute_run`: protect against worker crash mid-action!
#     REPLACE the `if existing_step is not None:` block with:
#
#             if existing_step is not None:
#                 prev_status = StepStatus(existing_step["status"])
#                 # Crash-recovery idempotency: never re-run finished or uncertain steps!
#                 if prev_status is StepStatus.SUCCEEDED:
#                     if step.step_type is StepType.ACTION:
#                         actions_succeeded += 1
#                     continue
#                 if prev_status is StepStatus.NEEDS_ATTENTION:
#                     had_needs_attention = True
#                     last_error_code = existing_step["error_code"]
#                     last_error_message = existing_step["error_message"]
#                     continue
#                 if prev_status is StepStatus.SKIPPED:
#                     continue
#                 if (
#                     prev_status is StepStatus.RUNNING
#                     and step.step_type is StepType.ACTION
#                 ):
#                     # Previous worker crashed AFTER starting this external API call
#                     # and BEFORE recording the result. Delivery outcome is uncertain,
#                     # so NEVER blindly re-send a duplicate comment reply or DM!
#                     await exec_repo.finish_step(
#                         db,
#                         step_row_id=existing_step["id"],
#                         status=StepStatus.NEEDS_ATTENTION.value,
#                         error_code="WORKER_CRASHED_MID_STEP",
#                         error_message=(
#                             "Worker stopped unexpectedly while this external action "
#                             "was in flight; delivery outcome must be verified before retry."
#                         ),
#                         completed_at=datetime.now(UTC),
#                     )
#                     had_needs_attention = True
#                     last_error_code = "WORKER_CRASHED_MID_STEP"
#                     last_error_message = (
#                         "Worker stopped mid-action; delivery outcome uncertain"
#                     )
#                     if not step.continue_on_error:
#                         break
#                     continue


# =============================================================================
# FIX 4 — `app/modules/instagram/actions/public_comment_reply.py` (Line 105)
# =============================================================================
# CHANGE:
#         event_context={
#             "comment_id": comment_id,
#             "occured_at": event.occurred_at,
#         },
# TO:
#         event_context={
#             "comment_id": comment_id,
#             "occurred_at": event.occurred_at,
#         },


# =============================================================================
# FIX 5 — `app/modules/instagram/actions/private_comment_reply.py` (After Line 212)
# =============================================================================
# Right after:
#     if reservation.reused and reservation.status is UsageEventStatus.COMMITTED:
#         return ActionResult(...)
#
# ADD this defensive guard:
#     if reservation.reused and reservation.status is UsageEventStatus.RELEASED:
#         return ActionResult(
#             status=ActionOutcomeStatus.FAILED_PERMANENT,
#             usage_reservation_id=reservation.reservation_id,
#             error_code="RESERVATION_ALREADY_RELEASED",
#             error_message="Cannot reuse a previously released DM usage reservation",
#         )


# =============================================================================
# FIX 6 — `database/migrations/0020_automations_prepare_shared_tables.sql`
# =============================================================================
FIXED_0020_SQL = """
-- 1. Enable composite foreign keys from automations -> connected_accounts.
ALTER TABLE connected_accounts
    ADD CONSTRAINT uq_connected_accounts_id_org_platform
        UNIQUE (id, org_id, platform);

-- 2. Enforce known platforms on connected_accounts (safe for existing 'instagram' rows).
ALTER TABLE connected_accounts
    ADD CONSTRAINT ck_connected_accounts_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));

-- 3. Expand webhook_events platform check to support future multi-platform channels.
ALTER TABLE webhook_events
    DROP CONSTRAINT IF EXISTS webhook_events_platform_check;

ALTER TABLE webhook_events
    ADD CONSTRAINT webhook_events_platform_check
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));
"""

# If you ALREADY applied migration 0020 to your local PostgreSQL database,
# run this safe repair SQL in psql so `'whatsapp'` is allowed later:
REPAIR_EXISTING_DB_SQL = """
ALTER TABLE connected_accounts
    DROP CONSTRAINT IF EXISTS ck_connected_accounts_platform;

ALTER TABLE connected_accounts
    ADD CONSTRAINT ck_connected_accounts_platform
        CHECK (platform IN ('instagram', 'whatsapp', 'telegram', 'messenger'));
"""
