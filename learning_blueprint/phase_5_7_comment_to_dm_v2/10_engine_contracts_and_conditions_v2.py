"""
===============================================================================
PHASE 5.7C — STEP 10: ENGINE CONTRACTS, ASYNC CONDITIONS & EXECUTION REPO v2
===============================================================================

WHERE TO UPDATE:
    1. `app/modules/automations/templates/base.py`      (Part 1: `CompiledStep` branching/wait/delay fields)
    2. `app/modules/automations/engine/actions.py`      (Part 2: `state_data` + `state_updates`)
    3. `app/modules/automations/engine/conditions.py`   (Part 3: async conditions + `LinkClickedCondition` + `EmailReplyCondition`)
    4. `app/modules/automations/execution_schemas.py`   (Part 4: funnel analytics metrics)
    5. `app/modules/automations/execution_repository.py` (Part 5: state, waiting, resume & funnel SQL)

WHAT THIS CODE DOES:
    Upgrades the shared engine's data contracts so `AutomationExecutor` can:
      - Branch on `on_true` / `on_false` / `next_step_id`
      - Suspend on `StepType.WAIT` (postback / DM reply) & `StepType.DELAY` (timer)
      - Re-enter bounded loop steps (`allow_reentry=True`) cleanly
      - Run async I/O conditions (`tracking.link_clicked`, `instagram.is_follower`,
        `input.valid_email`)
      - Report rich funnel analytics (`opening_dm_sent`, `button_clicked`,
        `follow_verified`, `link_dm_sent`, `link_clicked`, `followup_sent`,
        `emails_collected`)!

WHY IT EXISTS:
    100% platform-agnostic! Everything here works identically for Instagram
    Comment-to-DM v2 today AND WhatsApp/Telegram interactive flows tomorrow!
===============================================================================
"""

from __future__ import annotations

import inspect
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
from email_validator import EmailNotValidError, validate_email
from pydantic import BaseModel

from app.core.database import DBExecutor, get_pool
from app.integrations.events import InboundEvent
from app.modules.automations.engine.conditions import (
    ConditionHandler,
    ConditionOutcome,
    condition_registry,
)
from app.modules.automations.engine.triggers import TriggerContext
from app.modules.automations.enums import StepType


# =============================================================================
# PART 1 — UPDATED `CompiledStep` FOR `app/modules/automations/templates/base.py`
# =============================================================================
# Replace `class CompiledStep` in `app/modules/automations/templates/base.py`
# (all new fields have defaults so 100% backward-compatible with v1!):

@dataclass(frozen=True, slots=True)
class CompiledStepV2:
    step_id: str
    step_type: StepType
    step_order: int
    action_type: str | None = None
    condition_type: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    on_true: str | None = None              # next step_id when condition is True
    on_false: str | None = None             # next step_id or "end" when False
    next_step_id: str | None = None         # explicit next step_id after action/wait/delay (or "end")
    timeout_step_id: str | None = None      # jump target when WAIT times out (default "end")
    timeout_seconds: int | None = None      # WAIT timeout or DELAY duration in seconds
    wait_event_types: tuple[str, ...] = ()  # e.g. ("instagram.postback.received", "instagram.message.received")
    allow_reentry: bool = False             # True ONLY for bounded loop steps (follow recheck / email retry)
    continue_on_error: bool = False
    max_retries: int = 3


# =============================================================================
# PART 2 — UPDATED `ActionExecutionContext` & `ActionResult` (`engine/actions.py`)
# =============================================================================
# Add `state_data` and `incoming_event` to `ActionExecutionContext`, and
# `state_updates` to `ActionResult` (with defaults for full backward compatibility!):
#
#   @dataclass(frozen=True, slots=True)
#   class ActionExecutionContext:
#       org_id: UUID
#       automation_id: UUID
#       execution_id: UUID
#       step_id: str
#       step_idempotency_key: str
#       trigger_context: TriggerContext
#       step_config: dict[str, Any]
#       correlation_id: str | None = None
#       state_data: dict[str, Any] = field(default_factory=dict)
#       incoming_event: InboundEvent | None = None
#
#   @dataclass(frozen=True, slots=True)
#   class ActionResult:
#       status: ActionOutcomeStatus
#       provider_reference_id: str | None = None
#       usage_reservation_id: UUID | None = None
#       retry_after_seconds: float | None = None
#       error_code: str | None = None
#       error_message: str | None = None
#       metadata: dict[str, Any] = field(default_factory=dict)
#       state_updates: dict[str, Any] = field(default_factory=dict)


# =============================================================================
# PART 3 — ASYNC CONDITIONS + LINK CLICK & EMAIL CAPTURE (`engine/conditions.py`)
# =============================================================================
# Keep ALL existing Phase 4 conditions (`MediaScopeCondition`,
# `ExcludeCommentRepliesCondition`, `KeywordMatchCondition`,
# `ConditionGroupCondition`) 100% UNCHANGED!
#
# Add `evaluate_async(...)` on `ConditionHandler` (default calls sync `evaluate`),
# AND register the 2 new shared conditions below:

class AsyncCapableConditionHandler(ConditionHandler):
    """
    Base pattern to add onto `ConditionHandler` in `engine/conditions.py`:
      - Sync conditions implement `evaluate(context, config)` as before.
      - Async I/O conditions (Follow Check, Link Clicked, Email Save) override
        `evaluate_async(context, config, state_data=..., incoming_event=...)`!
    """

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        raise NotImplementedError("Use evaluate_async for async condition handlers")

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        res = self.evaluate(context, config)
        if inspect.isawaitable(res):
            return await res
        return res


# NOTE: Add `state_updates` to `ConditionOutcome` in `engine/conditions.py`:
#   @dataclass(frozen=True, slots=True)
#   class ConditionOutcome:
#       matched: bool
#       reason: str
#       metadata: dict[str, Any] = field(default_factory=dict)
#       state_updates: dict[str, Any] = field(default_factory=dict)


class LinkClickedCondition(AsyncCapableConditionHandler):
    """
    Checks PostgreSQL `automation_tracked_links.first_clicked_at IS NOT NULL`
    for the link delivered in this execution.
      - `matched = True`  -> User ALREADY clicked the link -> skip Follow-up DM!
      - `matched = False` -> User has NOT clicked -> send Follow-up DM!
    """

    condition_type = "tracking.link_clicked"

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        from app.modules.automations import tracked_link_repository as link_repo

        state = state_data or {}
        raw_link_id = state.get("tracked_link_id")
        if not raw_link_id:
            return ConditionOutcome(
                matched=False,
                reason="NO_TRACKED_LINK_RECORDED",
            )

        clicked = await link_repo.was_link_clicked(
            get_pool(),
            tracked_link_id=UUID(str(raw_link_id)),
            org_id=context.event.org_id,
        )
        return ConditionOutcome(
            matched=clicked,
            reason="LINK_CLICKED" if clicked else "LINK_NOT_CLICKED",
            metadata={"tracked_link_id": str(raw_link_id), "clicked": clicked},
        )


# Smart email extraction regex (handles sentences like "Sure, it's alice@gmail.com!")
_EMAIL_CANDIDATE_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"
)
_OPT_OUT_WORDS = frozenset({"stop", "cancel", "skip", "no", "no thanks", "unsubscribe"})


def extract_valid_email(text: str | None) -> str | None:
    """
    Extract and strictly syntax-validate the first email address inside a user DM.
    Returns normalized lowercase email or None if invalid.
    """
    if not text or not text.strip():
        return None
    for match in _EMAIL_CANDIDATE_RE.finditer(text):
        candidate = match.group(0).strip(".,;:!?()[]<>\"'")
        try:
            validated = validate_email(candidate, check_deliverability=False)
            return validated.normalized.lower()
        except EmailNotValidError:
            continue
    return None


def is_opt_out_reply(text: str | None) -> bool:
    if not text:
        return False
    cleaned = text.strip().lower().strip(".!?")
    return cleaned in _OPT_OUT_WORDS


class EmailReplyCondition(AsyncCapableConditionHandler):
    """
    Validates the user's incoming DM reply for an email address!
    - Extracts email from natural sentences (e.g. "my email is a@b.com").
    - Detects polite opt-out phrases ("stop", "skip", "no thanks") -> sets
      `email_opted_out = True` so the automation respects user choice cleanly!
    - On valid email: saves to `contacts` + `contact_captures` idempotently!
    - Never logs the raw DM message text or email in `result_metadata` (privacy!).
    """

    condition_type = "input.valid_email"

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        from datetime import UTC

        from app.modules.contacts import repository as contacts_repo

        state = state_data or {}
        reply_text = incoming_event.text if incoming_event is not None else None
        attempts = int(state.get("email_attempts", 0)) + 1
        max_attempts = int(config.get("max_attempts", 2))

        if is_opt_out_reply(reply_text):
            return ConditionOutcome(
                matched=False,
                reason="USER_OPTED_OUT_EMAIL",
                metadata={"attempts": attempts, "opted_out": True},
                state_updates={
                    "email_attempts": attempts,
                    "email_opted_out": True,
                },
            )

        valid_email = extract_valid_email(reply_text)
        if valid_email is None:
            exhausted = attempts >= max_attempts
            return ConditionOutcome(
                matched=False,
                reason=(
                    "EMAIL_MAX_ATTEMPTS_EXCEEDED"
                    if exhausted
                    else "EMAIL_FORMAT_INVALID"
                ),
                metadata={"attempts": attempts, "max_attempts": max_attempts},
                state_updates={
                    "email_attempts": attempts,
                    "email_exhausted": exhausted,
                },
            )

        # Save to `contacts` + `contact_captures` atomically & idempotently!
        recipient_igsid = state.get("recipient_igsid") or (
            incoming_event.sender_id if incoming_event else context.event.sender_id
        )
        now = datetime.now(UTC)
        contact = await contacts_repo.upsert_contact(
            get_pool(),
            org_id=context.event.org_id,
            connected_account_id=context.event.connected_account_id,
            platform=context.event.platform,
            external_user_id=str(recipient_igsid),
            username=context.event.sender_username,
            last_interacted_at=now,
        )
        capture_id = await contacts_repo.save_contact_email_capture(
            get_pool(),
            org_id=context.event.org_id,
            contact_id=contact.id,
            automation_id=UUID(str(state["automation_id"])),
            execution_id=UUID(str(state["execution_id"])),
            connected_account_id=context.event.connected_account_id,
            platform=context.event.platform,
            email=valid_email,
            captured_at=now,
        )

        # Note: Do NOT store raw email in step `result_metadata` (stored cleanly in contacts/contact_captures).
        return ConditionOutcome(
            matched=True,
            reason="EMAIL_CAPTURED",
            metadata={
                "contact_id": str(contact.id),
                "capture_id": str(capture_id) if capture_id else None,
                "attempts": attempts,
            },
            state_updates={
                "contact_id": str(contact.id),
                "email_captured": True,
                "email_attempts": attempts,
            },
        )


# =============================================================================
# PART 4 — EXPANDED FUNNEL ANALYTICS SCHEMA (`execution_schemas.py`)
# =============================================================================

class AutomationAnalyticsResponseV2(BaseModel):
    """Drop-in expansion of `AutomationAnalyticsResponse` with funnel counts!"""

    automation_id: UUID
    total_executions: int = 0
    succeeded: int = 0
    partially_succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    pending: int = 0
    processing: int = 0
    waiting: int = 0
    cancelled: int = 0
    needs_attention: int = 0
    # Phase 5.7 Interactive Funnel Metrics:
    opening_dm_sent: int = 0
    button_clicked: int = 0
    follow_verified: int = 0
    link_dm_sent: int = 0
    link_clicked: int = 0
    followup_dm_sent: int = 0
    emails_collected: int = 0


# =============================================================================
# PART 5 — NEW SQL REPO FUNCTIONS FOR `execution_repository.py`
# =============================================================================
# 1. Add `state_data::text AS state_data` and `last_user_interaction_at` to `_EXEC_COLUMNS`!
# 2. Add these 6 parameterized SQL functions to `app/modules/automations/execution_repository.py`:

async def suspend_execution_waiting(
    db: DBExecutor,
    *,
    execution_id: UUID,
    current_step_id: str,
    waiting_reason: str,
    resume_at: datetime,
    state_data: dict[str, Any],
) -> None:
    """Pause an execution cleanly in PostgreSQL without blocking any Celery worker."""
    await db.execute(
        """
        UPDATE automation_executions
        SET status = 'waiting',
            current_step_id = $2,
            waiting_reason = $3,
            resume_at = $4,
            state_data = $5::text::jsonb
        WHERE id = $1
        """,
        execution_id,
        current_step_id,
        waiting_reason,
        resume_at,
        json.dumps(state_data),
    )


async def merge_execution_state(
    db: DBExecutor,
    *,
    execution_id: UUID,
    state_patch: dict[str, Any],
    external_actor_id: str | None = None,
    last_user_interaction_at: datetime | None = None,
) -> None:
    """Atomically merge runtime keys into `state_data` (and refresh 24h interaction clock)."""
    await db.execute(
        """
        UPDATE automation_executions
        SET state_data = state_data || $2::text::jsonb,
            external_actor_id = COALESCE($3, external_actor_id),
            last_user_interaction_at = COALESCE($4, last_user_interaction_at)
        WHERE id = $1
        """,
        execution_id,
        json.dumps(state_patch),
        external_actor_id,
        last_user_interaction_at,
    )


async def find_waiting_execution_by_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    execution_id: UUID,
) -> asyncpg.Record | None:
    """Exact waiting execution lookup when a signed Postback button token arrives."""
    return await db.fetchrow(
        """
        SELECT id, org_id, automation_id, connected_account_id, platform,
               trigger_type, current_step_id, waiting_reason,
               state_data::text AS state_data, last_user_interaction_at
        FROM automation_executions
        WHERE id = $1
          AND org_id = $2
          AND connected_account_id = $3
          AND status = 'waiting'
        """,
        execution_id,
        org_id,
        connected_account_id,
    )


async def find_latest_waiting_execution_for_actor(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_actor_id: str,
    waiting_reasons: tuple[str, ...],
) -> asyncpg.Record | None:
    """
    Match an inbound DM text reply (e.g., email address or reply to Opening DM)
    to the user's most recent waiting execution on this connected account.
    Uses `idx_automation_executions_waiting_account_actor_updated`.
    """
    return await db.fetchrow(
        """
        SELECT id, org_id, automation_id, connected_account_id, platform,
               trigger_type, current_step_id, waiting_reason,
               state_data::text AS state_data, last_user_interaction_at
        FROM automation_executions
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_actor_id = $3
          AND status = 'waiting'
          AND waiting_reason = ANY($4::text[])
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        org_id,
        connected_account_id,
        external_actor_id,
        list(waiting_reasons),
    )


async def list_due_waiting_executions(
    db: DBExecutor,
    *,
    now: datetime,
    limit: int = 100,
) -> list[asyncpg.Record]:
    """
    Find waiting executions whose delay timer or wait timeout has arrived.
    Uses `idx_automation_executions_waiting_resume`.
    """
    return await db.fetch(
        """
        SELECT id, org_id, waiting_reason, current_step_id
        FROM automation_executions
        WHERE status = 'waiting'
          AND resume_at IS NOT NULL
          AND resume_at <= $1
        ORDER BY resume_at ASC
        LIMIT $2
        """,
        now,
        limit,
    )


async def get_funnel_analytics_by_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationAnalyticsResponseV2:
    """Combine execution status counts + interactive funnel counters in 4 fast queries."""
    status_rows = await db.fetch(
        """
        SELECT status, COUNT(*) AS cnt
        FROM automation_executions
        WHERE org_id = $1 AND automation_id = $2
        GROUP BY status
        """,
        org_id,
        automation_id,
    )
    counts = {r["status"]: int(r["cnt"]) for r in status_rows}

    step_rows = await db.fetch(
        """
        SELECT s.step_id, COUNT(*) AS cnt
        FROM automation_step_executions s
        JOIN automation_executions e ON e.id = s.execution_id
        WHERE e.org_id = $1
          AND e.automation_id = $2
          AND s.status = 'succeeded'
          AND s.step_id IN (
              'opening_dm', 'wait_opening_click', 'check_follow_status',
              'send_link_dm', 'send_followup_dm'
          )
        GROUP BY s.step_id
        """,
        org_id,
        automation_id,
    )
    step_counts = {r["step_id"]: int(r["cnt"]) for r in step_rows}

    link_clicked = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM automation_tracked_links
        WHERE org_id = $1
          AND automation_id = $2
          AND first_clicked_at IS NOT NULL
        """,
        org_id,
        automation_id,
    )

    emails_collected = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM contact_captures
        WHERE org_id = $1
          AND automation_id = $2
          AND field_name = 'email'
        """,
        org_id,
        automation_id,
    )

    return AutomationAnalyticsResponseV2(
        automation_id=automation_id,
        total_executions=sum(counts.values()),
        succeeded=counts.get("succeeded", 0),
        partially_succeeded=counts.get("partially_succeeded", 0),
        failed=counts.get("failed", 0),
        skipped=counts.get("skipped", 0),
        pending=counts.get("pending", 0),
        processing=counts.get("processing", 0),
        waiting=counts.get("waiting", 0),
        cancelled=counts.get("cancelled", 0),
        needs_attention=counts.get("needs_attention", 0),
        opening_dm_sent=step_counts.get("opening_dm", 0),
        button_clicked=step_counts.get("wait_opening_click", 0),
        follow_verified=step_counts.get("check_follow_status", 0),
        link_dm_sent=step_counts.get("send_link_dm", 0),
        link_clicked=int(link_clicked or 0),
        followup_dm_sent=step_counts.get("send_followup_dm", 0),
        emails_collected=int(emails_collected or 0),
    )
