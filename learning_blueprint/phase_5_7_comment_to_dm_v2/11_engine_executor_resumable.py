"""
===============================================================================
PHASE 5.7C — STEP 11: RESUMABLE BRANCH / WAIT / DELAY AUTOMATION EXECUTOR
===============================================================================

WHERE TO UPDATE:
    1. `app/modules/automations/engine/executor.py`      (Drop-in upgrade!)
    2. `app/workers/tasks/automation_tasks.py`           (Add `resume_due_waiting` task)
    3. `app/workers/celery_app.py`                       (Add 60s Beat schedule entry)

WHAT THIS CODE DOES:
    Upgrades `AutomationExecutor` from a simple linear loop into a full
    production-grade, resumable, crash-safe workflow engine supporting:
      1. **Signed Postback Tokens** (`build_postback_token` / `verify_postback_token`):
         HMAC-SHA256 signed payloads (`dmr:v1:<exec_id>:<step_id>:<tag>:<mac>`)
         so nobody can forge a postback payload to hijack another user's run!
      2. **Resume-First Inbound Routing** (`handle_inbound_event`):
         When a Postback button tap or DM text reply arrives:
           - Checks waiting executions FIRST (exact signed token OR latest
             waiting execution for `(org_id, connected_account_id, sender_id)`).
           - Refreshes `last_user_interaction_at = NOW()` (Meta's 24h window!).
           - Stores safe resume metadata (`resume_event_type`, `resume_payload`,
             `resume_webhook_event_id`) and immediately enqueues `execute_run`!
           - Never accidentally fires unrelated keyword automations while a
             user is answering an Email Collection prompt!
      3. **Step-Pointer Execution Loop (`while current_step_id != "end"`)**:
         - Handles `CONDITION`, `BRANCH`, `ACTION`, `WAIT`, `DELAY`!
         - Supports bounded loops (`allow_reentry=True`) for Follow Verification
           re-checks & Email validation retries, capped by `MAX_STEP_HOPS = 30`
           so a broken config can NEVER spin infinitely!
         - Preserves Phase 4/5 crash safety: `StepStatus.RUNNING` on an action
           step marks `NEEDS_ATTENTION` (`WORKER_CRASHED_MID_STEP`) instead of
           blindly sending duplicate DMs!
         - Preserves Meta's 1-Private-Reply-per-comment DB uniqueness guard!
      4. **Timer & Timeout Recovery (`resume_due_waiting_executions`)**:
         - Runs every 60 seconds via Celery Beat.
         - Distinguishes `waiting_reason == "delay_timer"` (advance to
           `check_link_clicked`!) vs `wait_interaction` timeout (if user never
           clicked Opening DM or never replied with email -> expire cleanly!).

WHY IT EXISTS:
    Zero platform-specific HTTP code lives here! Instagram Comment-to-DM v2,
    future Story Reply, WhatsApp interactive flows, and Telegram bots ALL run
    on this exact same resumable engine!
===============================================================================
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_pool
from app.core.enum.platform import PlatformAccountStatus
from app.integrations.events import InboundEvent
from app.integrations.instagram.webhook_parser import to_inbound_event
from app.modules.automations import execution_repository as exec_repo
from app.modules.automations import repository as auto_repo
from app.modules.automations.capabilities import AccountCapabilityContext
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionOutcomeStatus,
    action_registry,
)
from app.modules.automations.engine.conditions import condition_registry
from app.modules.automations.engine.triggers import TriggerContext, trigger_registry
from app.modules.automations.enums import (
    AutomationStatus,
    ExecutionStatus,
    StepStatus,
    StepType,
)
from app.modules.automations.templates.base import CompiledStep, CompiledWorkflowPlan
from app.modules.automations.templates.registry import template_registry
from app.modules.connected_accounts import repository as accounts_repo
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

AUTOMATION_QUEUE = "automations"
TASK_EXECUTE_AUTOMATION = "automations.execute_run"
TASK_RESUME_DUE_WAITING = "automations.resume_due_waiting"

# Hard safety cap preventing any graph bug from looping forever inside one worker run.
_MAX_STEP_HOPS_PER_RUN = 30

# Waiting reasons that can be woken by an inbound user interaction:
_INTERACTION_WAIT_REASONS = (
    "wait_opening_click",
    "wait_follow_recheck",
    "wait_email_reply",
    "wait_user_reply",
)
_DELAY_WAIT_REASON = "delay_timer"


class RetryableStepError(Exception):
    """Raised when an action step requests Celery retry with a specific countdown."""

    def __init__(self, message: str, *, retry_after_seconds: float = 30.0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1.0, float(retry_after_seconds))


# =============================================================================
# SIGNED POSTBACK PAYLOAD TOKENS (Tamper-Proof & Well Under Meta's 1,000-Char Cap!)
# =============================================================================

def _postback_mac(body: str) -> str:
    secret = settings.secret_key.get_secret_value().encode("utf-8")
    return hmac.new(secret, body.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def build_postback_token(*, execution_id: UUID, step_id: str, tag: str) -> str:
    """
    Build a compact HMAC-signed postback payload (~70 chars, Meta cap = 1,000).
    Format: `dmr:v1:<execution_id>:<step_id>:<tag>:<mac16>`
    """
    body = f"dmr:v1:{execution_id}:{step_id}:{tag}"
    return f"{body}:{_postback_mac(body)}"


def verify_postback_token(payload: str | None) -> tuple[UUID, str, str] | None:
    """Verify signature and return `(execution_id, step_id, tag)` or None."""
    if not payload or not payload.startswith("dmr:v1:"):
        return None
    parts = payload.split(":")
    if len(parts) != 6:
        return None
    _, _, raw_exec_id, step_id, tag, provided_mac = parts
    body = f"dmr:v1:{raw_exec_id}:{step_id}:{tag}"
    expected = _postback_mac(body)
    if not hmac.compare_digest(expected, provided_mac):
        return None
    try:
        return UUID(raw_exec_id), step_id, tag
    except ValueError:
        return None


def _parse_state_data(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            return loaded if isinstance(loaded, dict) else {}
        except ValueError:
            return {}
    return {}


def _next_sequential_step_id(plan: CompiledWorkflowPlan, current: CompiledStep) -> str:
    """Find the step immediately following `current` in `plan.steps`, or 'end'."""
    for idx, step in enumerate(plan.steps):
        if step.step_id == current.step_id:
            if idx + 1 < len(plan.steps):
                return plan.steps[idx + 1].step_id
            return "end"
    return "end"


async def _evaluate_leading_conditions(
    plan: CompiledWorkflowPlan,
    trigger_ctx: TriggerContext,
) -> tuple[bool, str | None]:
    """
    Fast pre-check of leading pure trigger conditions (media_scope, reply filter,
    keyword_match) BEFORE creating a DB row, so viral posts don't bloat PostgreSQL.
    """
    for step in plan.steps:
        if step.step_type is not StepType.CONDITION:
            break
        assert step.condition_type is not None
        handler = condition_registry.get(step.condition_type)
        # Only pre-evaluate synchronous pure conditions (never external I/O!).
        outcome = handler.evaluate(trigger_ctx, step.config)
        if not outcome.matched and step.on_false == "end":
            return False, outcome.reason
    return True, None


class AutomationExecutorV2:
    """
    Platform-agnostic, crash-safe, resumable workflow executor supporting
    sequential actions, conditional branches, bounded loops, WAIT steps, and
    DELAY timers!
    """

    async def handle_inbound_event(
        self,
        event: InboundEvent,
        *,
        inline_execute: bool = False,
    ) -> list[UUID]:
        """
        Registered on `webhooks/dispatcher.py:register_event_handler`.
        Order of priority:
          1. If event is a Postback or DM Message, check if it resumes a `waiting`
             execution FIRST (and refresh Meta's 24h interaction clock!).
          2. Otherwise, match active automations for `event.event_type`!
        """
        if event.event_type in (
            "instagram.postback.received",
            "instagram.message.received",
        ):
            resumed_id = await self._try_resume_waiting_execution(
                event=event,
                inline_execute=inline_execute,
            )
            if resumed_id is not None:
                return [resumed_id]

        # Normal new-trigger matching (e.g. `instagram.comment.created`)
        trigger = trigger_registry.find(event.event_type)
        if trigger is None or not trigger.matches_event(event):
            return []

        db = get_pool()
        acc_row = await accounts_repo.get_capability_context(
            db=db,
            org_id=event.org_id,
            account_id=event.connected_account_id,
        )
        if acc_row is None:
            return []
        account = AccountCapabilityContext.from_record(acc_row)
        if account.status != PlatformAccountStatus.ACTIVE.value:
            return []

        candidates = await auto_repo.list_active_for_account_and_trigger(
            db=db,
            org_id=event.org_id,
            connected_account_id=event.connected_account_id,
            trigger_type=trigger.trigger_type,
        )
        if not candidates:
            return []

        needs_hydration = event.media_id is None and any(
            c.config.get("media_scope") == "specific_media" for c in candidates
        )
        trigger_ctx = await trigger.prepare_context(
            event=event,
            account=account,
            needs_media_hydration=needs_hydration,
        )

        ranked = sorted(
            candidates,
            key=lambda a: (
                0 if trigger.is_specific_match(a.config, trigger_ctx) else 1,
                -a.priority,
                a.created_at,
            ),
        )

        created_execution_ids: list[UUID] = []
        event_key = (
            event.external_event_key or f"{event.event_type}:{event.external_event_id}"
        )

        for automation in ranked:
            tpl = template_registry.find(
                platform=automation.platform,
                slug=automation.template_slug,
            )
            if tpl is None:
                continue

            validated = tpl.validate_config(
                raw_config=automation.config,
                schema_version=automation.schema_version,
            )
            plan = tpl.compile_plan(config=validated)

            matched, _ = await _evaluate_leading_conditions(
                plan=plan,
                trigger_ctx=trigger_ctx,
            )
            if not matched:
                continue

            execution_id = await exec_repo.create_execution_idempotent(
                db,
                org_id=automation.org_id,
                automation_id=automation.id,
                connected_account_id=automation.connected_account_id,
                webhook_event_id=event.webhook_event_id,
                platform=automation.platform,
                trigger_type=trigger.trigger_type,
                external_event_key=event_key,
                external_actor_id=event.sender_id,
                external_target_id=trigger.extract_target_id(event),
                config_snapshot_version=automation.schema_version,
                correlation_id=str(event.webhook_event_id),
            )
            if execution_id is None:
                continue

            created_execution_ids.append(execution_id)

            if inline_execute:
                await self.execute_run(
                    execution_id=execution_id,
                    event_override=event,
                )
            else:
                await self._enqueue_execution(execution_id=execution_id)

            if automation.stop_other_automations:
                break

        return created_execution_ids

    async def _try_resume_waiting_execution(
        self,
        *,
        event: InboundEvent,
        inline_execute: bool,
    ) -> UUID | None:
        """Match an inbound Postback or DM Message to a paused `waiting` execution."""
        db = get_pool()
        waiting_row = None

        # 1. Highest-precision lookup: verified HMAC postback or quick-reply token!
        token_raw = event.postback_payload or event.quick_reply_payload
        parsed_token = verify_postback_token(token_raw)
        if parsed_token is not None:
            target_exec_id, token_step_id, token_tag = parsed_token
            candidate = await exec_repo.find_waiting_execution_by_id(
                db,
                org_id=event.org_id,
                connected_account_id=event.connected_account_id,
                execution_id=target_exec_id,
            )
            if candidate is not None:
                waiting_row = candidate
        else:
            token_step_id = None
            token_tag = None

        # 2. Fallback lookup: user typed a text reply (e.g. email address or "Yes!")
        if waiting_row is None and event.sender_id:
            waiting_row = await exec_repo.find_latest_waiting_execution_for_actor(
                db,
                org_id=event.org_id,
                connected_account_id=event.connected_account_id,
                external_actor_id=event.sender_id,
                waiting_reasons=_INTERACTION_WAIT_REASONS,
            )

        if waiting_row is None:
            return None

        execution_id: UUID = waiting_row["id"]
        interaction_time = event.occurred_at or datetime.now(UTC)

        # Persist fresh IGSID + 24h interaction clock + incoming webhook reference!
        state_patch: dict[str, Any] = {
            "resume_trigger": "interaction",
            "resume_event_type": event.event_type,
            "resume_webhook_event_id": str(event.webhook_event_id),
            "last_user_interaction_at": interaction_time.isoformat(),
        }
        if event.sender_id:
            state_patch["recipient_igsid"] = event.sender_id
        if token_tag:
            state_patch["resume_postback_tag"] = token_tag
        if token_step_id:
            state_patch["resume_postback_step_id"] = token_step_id

        await exec_repo.merge_execution_state(
            db,
            execution_id=execution_id,
            state_patch=state_patch,
            external_actor_id=event.sender_id,
            last_user_interaction_at=interaction_time,
        )

        if inline_execute:
            await self.execute_run(
                execution_id=execution_id,
                incoming_event_override=event,
            )
        else:
            await self._enqueue_execution(execution_id=execution_id)

        return execution_id

    async def _enqueue_execution(self, execution_id: UUID) -> None:
        try:
            await run_in_threadpool(
                celery_app.send_task,
                TASK_EXECUTE_AUTOMATION,
                args=[str(execution_id)],
                queue=AUTOMATION_QUEUE,
            )
        except Exception:
            logger.exception(
                "automation_execution_enqueue_failed",
                extra={"execution_id": str(execution_id)},
            )

    async def execute_run(
        self,
        execution_id: UUID,
        *,
        event_override: InboundEvent | None = None,
        incoming_event_override: InboundEvent | None = None,
        now: datetime | None = None,
    ) -> ExecutionStatus:
        """
        Run or resume one `automation_executions` row using a step-pointer loop.
        Supports:
          - Fresh runs starting at `plan.steps[0]`
          - Resumed runs continuing from `exec_row["current_step_id"]`
          - Branching (`on_true` / `on_false`), bounded loops (`allow_reentry`),
            `WAIT` (suspends cleanly), and `DELAY` (suspends until `resume_at`)!
        """
        current_time = now or datetime.now(UTC)
        db = get_pool()

        exec_row = await exec_repo.claim_execution_for_run(
            db=db,
            execution_id=execution_id,
            now=current_time,
        )
        if exec_row is None:
            return ExecutionStatus.SKIPPED

        org_id: UUID = exec_row["org_id"]
        automation_id: UUID = exec_row["automation_id"]
        connected_account_id: UUID = exec_row["connected_account_id"]
        state_data = _parse_state_data(exec_row.get("state_data"))
        state_data["execution_id"] = str(execution_id)
        state_data["automation_id"] = str(automation_id)
        if exec_row.get("last_user_interaction_at") is not None:
            state_data["last_user_interaction_at"] = exec_row[
                "last_user_interaction_at"
            ].isoformat()

        # 1. Reload automation & connected account fresh from PostgreSQL.
        automation = await auto_repo.get_by_id(
            db=db,
            org_id=org_id,
            automation_id=automation_id,
        )
        if automation is None or automation.status is not AutomationStatus.ACTIVE:
            await exec_repo.update_execution_outcome(
                db=db,
                execution_id=execution_id,
                status=ExecutionStatus.CANCELLED.value,
                error_code="AUTOMATION_NOT_ACTIVE",
                error_message="Automation was paused or deleted before execution",
                completed_at=current_time,
            )
            return ExecutionStatus.CANCELLED

        acc_row = await accounts_repo.get_capability_context(
            db=db,
            org_id=org_id,
            account_id=connected_account_id,
        )
        if acc_row is None or acc_row["status"] != PlatformAccountStatus.ACTIVE.value:
            await exec_repo.update_execution_outcome(
                db=db,
                execution_id=execution_id,
                status=ExecutionStatus.CANCELLED.value,
                error_code="ACCOUNT_NOT_ACTIVE",
                error_message="Connected account is no longer active",
                completed_at=current_time,
            )
            return ExecutionStatus.CANCELLED

        account = AccountCapabilityContext.from_record(acc_row)

        # 2. Load originating comment event + any incoming resume event (postback/DM).
        event = event_override or await self._load_event_by_webhook_id(
            exec_row["webhook_event_id"]
        )
        if event is None:
            await exec_repo.update_execution_outcome(
                db,
                execution_id=execution_id,
                status=ExecutionStatus.FAILED.value,
                error_code="EVENT_PAYLOAD_UNAVAILABLE",
                error_message="Source webhook event is no longer available",
                completed_at=current_time,
            )
            return ExecutionStatus.FAILED

        incoming_event = incoming_event_override
        if incoming_event is None and state_data.get("resume_webhook_event_id"):
            incoming_event = await self._load_event_by_webhook_id(
                UUID(str(state_data["resume_webhook_event_id"]))
            )

        trigger = trigger_registry.find(exec_row["trigger_type"])
        if trigger is None:
            await exec_repo.update_execution_outcome(
                db=db,
                execution_id=execution_id,
                status=ExecutionStatus.FAILED.value,
                error_code="TRIGGER_NOT_REGISTERED",
                error_message=f"Trigger '{exec_row['trigger_type']}' is not registered",
                completed_at=current_time,
            )
            return ExecutionStatus.FAILED

        needs_hydration = event.media_id is None and (
            automation.config.get("media_scope") == "specific_media"
        )
        trigger_ctx = await trigger.prepare_context(
            event=event,
            account=account,
            needs_media_hydration=needs_hydration,
        )

        # 3. Compile plan (automatically upgrades v1 configs -> v2 if needed!).
        tpl = template_registry.get(
            platform=automation.platform,
            slug=automation.template_slug,
        )
        validated = tpl.validate_config(
            raw_config=automation.config,
            schema_version=automation.schema_version,
        )
        plan = tpl.compile_plan(config=validated)
        if not plan.steps:
            await exec_repo.update_execution_outcome(
                db,
                execution_id=execution_id,
                status=ExecutionStatus.SKIPPED.value,
                completed_at=current_time,
            )
            return ExecutionStatus.SKIPPED

        # 4. Determine where to start/resume!
        current_step_id: str = exec_row["current_step_id"] or plan.steps[0].step_id
        resume_trigger = state_data.pop("resume_trigger", None)
        if resume_trigger is not None:
            # Consume the resume trigger so it's only processed once!
            await exec_repo.merge_execution_state(
                db,
                execution_id=execution_id,
                state_patch={"resume_trigger": None},
            )

        actions_succeeded = 0
        actions_failed = 0
        had_needs_attention = False
        last_error_code: str | None = None
        last_error_message: str | None = None
        hops = 0

        # 5. Step-pointer execution loop!
        while current_step_id and current_step_id != "end":
            hops += 1
            if hops > _MAX_STEP_HOPS_PER_RUN:
                logger.error(
                    "automation_max_step_hops_exceeded",
                    extra={"execution_id": str(execution_id), "hops": hops},
                )
                await exec_repo.update_execution_outcome(
                    db,
                    execution_id=execution_id,
                    status=ExecutionStatus.FAILED.value,
                    current_step_id=current_step_id,
                    error_code="MAX_STEP_HOPS_EXCEEDED",
                    error_message="Execution halted to prevent an infinite workflow loop",
                    completed_at=datetime.now(UTC),
                )
                return ExecutionStatus.FAILED

            step = plan.step_by_id(current_step_id)
            if step is None:
                break

            existing_step = await exec_repo.get_step_by_execution_and_step_id(
                db=db,
                execution_id=execution_id,
                step_id=step.step_id,
            )

            # ---- A) WAIT step (Wait for Postback Button Click or DM Text Reply) ----
            if step.step_type is StepType.WAIT:
                is_resuming_here = (
                    existing_step is not None
                    and StepStatus(existing_step["status"]) is StepStatus.WAITING
                )
                if is_resuming_here and resume_trigger == "interaction":
                    # User clicked button / replied! Mark WAIT succeeded & advance!
                    await exec_repo.finish_step(
                        db,
                        step_row_id=existing_step["id"],
                        status=StepStatus.SUCCEEDED.value,
                        result_metadata={
                            "resumed_by": state_data.get("resume_event_type"),
                            "postback_tag": state_data.get("resume_postback_tag"),
                        },
                        completed_at=datetime.now(UTC),
                    )
                    resume_trigger = None
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue

                if is_resuming_here and resume_trigger == "timeout":
                    # User never responded before timeout -> expire gracefully!
                    await exec_repo.finish_step(
                        db,
                        step_row_id=existing_step["id"],
                        status=StepStatus.SKIPPED.value,
                        error_code="WAIT_TIMEOUT",
                        error_message="User did not interact before the wait window expired",
                        completed_at=datetime.now(UTC),
                    )
                    resume_trigger = None
                    current_step_id = step.timeout_step_id or "end"
                    continue

                # Entering WAIT for the first time (or re-entering on a loop retry):
                # Suspend execution cleanly and exit worker immediately!
                timeout_secs = int(step.timeout_seconds or (23 * 3600))
                resume_at = datetime.now(UTC) + timedelta(seconds=timeout_secs)
                waiting_reason = str(
                    step.config.get("waiting_reason") or step.step_id
                )
                step_row = await exec_repo.start_or_retry_step(
                    db,
                    org_id=org_id,
                    execution_id=execution_id,
                    connected_account_id=connected_account_id,
                    step_id=step.step_id,
                    step_type=step.step_type.value,
                    action_type=None,
                    step_order=step.step_order,
                    external_target_id=trigger.extract_target_id(event),
                    idempotency_key=f"exec:{execution_id}:step:{step.step_id}",
                    now=datetime.now(UTC),
                )
                await exec_repo.finish_step(
                    db,
                    step_row_id=step_row["id"],
                    status=StepStatus.WAITING.value,
                    result_metadata={
                        "waiting_reason": waiting_reason,
                        "resume_at": resume_at.isoformat(),
                    },
                )
                await exec_repo.suspend_execution_waiting(
                    db,
                    execution_id=execution_id,
                    current_step_id=step.step_id,
                    waiting_reason=waiting_reason,
                    resume_at=resume_at,
                    state_data=state_data,
                )
                return ExecutionStatus.WAITING

            # ---- B) DELAY step (Timed pause, e.g. Follow-up DM wait) ----
            if step.step_type is StepType.DELAY:
                is_resuming_delay = (
                    existing_step is not None
                    and StepStatus(existing_step["status"]) is StepStatus.WAITING
                )
                if is_resuming_delay and resume_trigger == "timer":
                    await exec_repo.finish_step(
                        db,
                        step_row_id=existing_step["id"],
                        status=StepStatus.SUCCEEDED.value,
                        result_metadata={"resumed_at": datetime.now(UTC).isoformat()},
                        completed_at=datetime.now(UTC),
                    )
                    resume_trigger = None
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue

                delay_secs = max(60, int(step.timeout_seconds or 300))
                resume_at = datetime.now(UTC) + timedelta(seconds=delay_secs)
                step_row = await exec_repo.start_or_retry_step(
                    db,
                    org_id=org_id,
                    execution_id=execution_id,
                    connected_account_id=connected_account_id,
                    step_id=step.step_id,
                    step_type=step.step_type.value,
                    action_type=None,
                    step_order=step.step_order,
                    external_target_id=trigger.extract_target_id(event),
                    idempotency_key=f"exec:{execution_id}:step:{step.step_id}",
                    now=datetime.now(UTC),
                )
                await exec_repo.finish_step(
                    db,
                    step_row_id=step_row["id"],
                    status=StepStatus.WAITING.value,
                    result_metadata={
                        "delay_seconds": delay_secs,
                        "resume_at": resume_at.isoformat(),
                    },
                )
                await exec_repo.suspend_execution_waiting(
                    db,
                    execution_id=execution_id,
                    current_step_id=step.step_id,
                    waiting_reason=_DELAY_WAIT_REASON,
                    resume_at=resume_at,
                    state_data=state_data,
                )
                return ExecutionStatus.WAITING

            # ---- C) Crash-recovery & Idempotency Guard for non-looping steps ----
            if existing_step is not None and not getattr(step, "allow_reentry", False):
                prev_status = StepStatus(existing_step["status"])
                if prev_status is StepStatus.SUCCEEDED:
                    if step.step_type is StepType.ACTION:
                        actions_succeeded += 1
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue
                if prev_status is StepStatus.NEEDS_ATTENTION:
                    had_needs_attention = True
                    last_error_code = existing_step["error_code"]
                    last_error_message = existing_step["error_message"]
                    if not step.continue_on_error:
                        break
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue
                if prev_status is StepStatus.SKIPPED:
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue
                if (
                    prev_status is StepStatus.RUNNING
                    and step.step_type is StepType.ACTION
                ):
                    await exec_repo.finish_step(
                        db,
                        step_row_id=existing_step["id"],
                        status=StepStatus.NEEDS_ATTENTION.value,
                        error_code="WORKER_CRASHED_MID_STEP",
                        error_message=(
                            "Worker stopped unexpectedly while this external action "
                            "was in flight; delivery outcome must be verified before retry."
                        ),
                        completed_at=datetime.now(UTC),
                    )
                    had_needs_attention = True
                    last_error_code = "WORKER_CRASHED_MID_STEP"
                    last_error_message = (
                        "Worker stopped mid-action; delivery outcome uncertain"
                    )
                    if not step.continue_on_error:
                        break
                    current_step_id = step.next_step_id or _next_sequential_step_id(
                        plan, step
                    )
                    continue

            # Also protect looping ACTION steps if previous worker died mid-call!
            if (
                existing_step is not None
                and getattr(step, "allow_reentry", False)
                and step.step_type is StepType.ACTION
                and StepStatus(existing_step["status"]) is StepStatus.RUNNING
            ):
                await exec_repo.finish_step(
                    db,
                    step_row_id=existing_step["id"],
                    status=StepStatus.NEEDS_ATTENTION.value,
                    error_code="WORKER_CRASHED_MID_STEP",
                    error_message="Worker stopped mid-action; delivery outcome uncertain",
                    completed_at=datetime.now(UTC),
                )
                had_needs_attention = True
                break

            step_idem_key = f"exec:{execution_id}:step:{step.step_id}"
            target_id = trigger.extract_target_id(event)

            # ---- D) CONDITION or BRANCH step ----
            if step.step_type in (StepType.CONDITION, StepType.BRANCH):
                outcome = await self._run_condition_step(
                    db=db,
                    org_id=org_id,
                    execution_id=execution_id,
                    connected_account_id=connected_account_id,
                    step=step,
                    trigger_ctx=trigger_ctx,
                    state_data=state_data,
                    incoming_event=incoming_event,
                    target_id=target_id,
                    idempotency_key=step_idem_key,
                    now=datetime.now(UTC),
                )
                extra_state = getattr(outcome, "state_updates", None) or {}
                if extra_state:
                    state_data.update(extra_state)
                    await exec_repo.merge_execution_state(
                        db,
                        execution_id=execution_id,
                        state_patch=extra_state,
                    )

                if outcome.matched:
                    current_step_id = step.on_true or _next_sequential_step_id(
                        plan, step
                    )
                else:
                    # Check special exhaustion / opt-out overrides in step config!
                    if (
                        state_data.get("email_opted_out")
                        or state_data.get("email_exhausted")
                    ) and step.config.get("on_exhausted"):
                        current_step_id = str(step.config["on_exhausted"])
                    elif (
                        int(state_data.get("follow_check_attempts", 0))
                        >= int(step.config.get("max_rechecks", 999))
                        and step.config.get("on_exhausted")
                    ):
                        current_step_id = str(step.config["on_exhausted"])
                    else:
                        current_step_id = step.on_false or "end"
                continue

            # ---- E) ACTION step ----
            if step.step_type is StepType.ACTION:
                still_active = await self._verify_still_active(
                    db=db,
                    org_id=org_id,
                    automation_id=automation_id,
                    connected_account_id=connected_account_id,
                )
                if not still_active:
                    await exec_repo.update_execution_outcome(
                        db,
                        execution_id=execution_id,
                        status=ExecutionStatus.CANCELLED.value,
                        current_step_id=step.step_id,
                        error_code="CANCELLED_MID_RUN",
                        error_message="Automation was paused or account disconnected during execution",
                        completed_at=datetime.now(UTC),
                    )
                    return ExecutionStatus.CANCELLED

                outcome_status, err_code, err_msg, state_updates = (
                    await self._run_action_step(
                        db=db,
                        org_id=org_id,
                        automation_id=automation_id,
                        execution_id=execution_id,
                        connected_account_id=connected_account_id,
                        step=step,
                        trigger_ctx=trigger_ctx,
                        state_data=state_data,
                        incoming_event=incoming_event,
                        target_id=target_id,
                        idempotency_key=step_idem_key,
                        correlation_id=exec_row["correlation_id"],
                        now=datetime.now(UTC),
                    )
                )

                if state_updates:
                    state_data.update(state_updates)
                    await exec_repo.merge_execution_state(
                        db,
                        execution_id=execution_id,
                        state_patch=state_updates,
                        external_actor_id=state_updates.get("recipient_igsid"),
                    )

                if outcome_status is ActionOutcomeStatus.SUCCEEDED:
                    actions_succeeded += 1
                elif outcome_status is ActionOutcomeStatus.NEEDS_ATTENTION:
                    had_needs_attention = True
                    last_error_code = err_code
                    last_error_message = err_msg
                    if not step.continue_on_error:
                        break
                elif outcome_status is ActionOutcomeStatus.FAILED_PERMANENT:
                    actions_failed += 1
                    last_error_code = err_code
                    last_error_message = err_msg
                    if not step.continue_on_error:
                        break

                current_step_id = step.next_step_id or _next_sequential_step_id(
                    plan, step
                )

        # 6. Compute deterministic final execution status.
        if had_needs_attention:
            final_status = ExecutionStatus.NEEDS_ATTENTION
        elif actions_succeeded > 0 and actions_failed == 0:
            final_status = ExecutionStatus.SUCCEEDED
        elif actions_succeeded > 0 and actions_failed > 0:
            final_status = ExecutionStatus.PARTIALLY_SUCCEEDED
        elif actions_failed > 0:
            final_status = ExecutionStatus.FAILED
        else:
            # If earlier runs already sent Opening DM and later timed out, count as succeeded/skipped
            prior_ok = await db.fetchval(
                """
                SELECT COUNT(*) FROM automation_step_executions
                WHERE execution_id = $1 AND step_type = 'action' AND status = 'succeeded'
                """,
                execution_id,
            )
            final_status = (
                ExecutionStatus.SUCCEEDED
                if int(prior_ok or 0) > 0
                else ExecutionStatus.SKIPPED
            )

        await exec_repo.update_execution_outcome(
            db,
            execution_id=execution_id,
            status=final_status.value,
            error_code=last_error_code,
            error_message=last_error_message,
            completed_at=datetime.now(UTC),
        )
        return final_status

    async def _run_condition_step(
        self,
        *,
        db,
        org_id: UUID,
        execution_id: UUID,
        connected_account_id: UUID,
        step: CompiledStep,
        trigger_ctx: TriggerContext,
        state_data: dict[str, Any],
        incoming_event: InboundEvent | None,
        target_id: str | None,
        idempotency_key: str,
        now: datetime,
    ):
        assert step.condition_type is not None
        step_row = await exec_repo.start_or_retry_step(
            db,
            org_id=org_id,
            execution_id=execution_id,
            connected_account_id=connected_account_id,
            step_id=step.step_id,
            step_type=step.step_type.value,
            action_type=None,
            step_order=step.step_order,
            external_target_id=target_id,
            idempotency_key=idempotency_key,
            now=now,
        )
        handler = condition_registry.get(step.condition_type)
        if hasattr(handler, "evaluate_async"):
            result = await handler.evaluate_async(
                trigger_ctx,
                step.config,
                state_data=state_data,
                incoming_event=incoming_event,
            )
        else:
            res = handler.evaluate(trigger_ctx, step.config)
            result = await res if inspect.isawaitable(res) else res

        await exec_repo.finish_step(
            db,
            step_row_id=step_row["id"],
            status=(
                StepStatus.SUCCEEDED.value
                if result.matched
                else StepStatus.SKIPPED.value
            ),
            error_code=None if result.matched else result.reason,
            result_metadata=result.metadata,
            completed_at=datetime.now(UTC),
        )
        return result

    async def _run_action_step(
        self,
        *,
        db,
        org_id: UUID,
        automation_id: UUID,
        execution_id: UUID,
        connected_account_id: UUID,
        step: CompiledStep,
        trigger_ctx: TriggerContext,
        state_data: dict[str, Any],
        incoming_event: InboundEvent | None,
        target_id: str | None,
        idempotency_key: str,
        correlation_id: str | None,
        now: datetime,
    ) -> tuple[ActionOutcomeStatus, str | None, str | None, dict[str, Any]]:
        assert step.action_type is not None
        try:
            step_row = await exec_repo.start_or_retry_step(
                db,
                org_id=org_id,
                execution_id=execution_id,
                connected_account_id=connected_account_id,
                step_id=step.step_id,
                step_type=step.step_type.value,
                action_type=step.action_type,
                step_order=step.step_order,
                external_target_id=target_id,
                idempotency_key=idempotency_key,
                now=now,
            )
        except asyncpg.UniqueViolationError:
            await exec_repo.record_skipped_step(
                db,
                org_id=org_id,
                execution_id=execution_id,
                connected_account_id=connected_account_id,
                step_id=step.step_id,
                step_type=step.step_type.value,
                action_type=step.action_type,
                step_order=step.step_order,
                external_target_id=target_id,
                idempotency_key=f"{idempotency_key}:dup_guard",
                reason_code="PRIVATE_REPLY_ALREADY_SENT",
                reason_message="A private reply was already sent or is in progress for this comment",
                metadata={"comment_id": target_id},
                now=now,
            )
            return ActionOutcomeStatus.SKIPPED, None, None, {}

        handler = action_registry.get(step.action_type)
        retry_num = int(step_row["retry_count"])
        attempt_key = (
            idempotency_key
            if retry_num == 0
            else f"{idempotency_key}:iter:{retry_num}"
        )
        ctx = ActionExecutionContext(
            org_id=org_id,
            automation_id=automation_id,
            execution_id=execution_id,
            step_id=step.step_id,
            step_idempotency_key=attempt_key,
            trigger_context=trigger_ctx,
            step_config=step.config,
            correlation_id=correlation_id,
            state_data=dict(state_data),
            incoming_event=incoming_event,
        )

        result = await handler.execute(ctx)

        if result.status is ActionOutcomeStatus.FAILED_RETRYABLE:
            if retry_num < step.max_retries:
                await exec_repo.finish_step(
                    db,
                    step_row_id=step_row["id"],
                    status=StepStatus.PENDING.value,
                    usage_reservation_id=result.usage_reservation_id,
                    error_code=result.error_code,
                    error_message=result.error_message,
                    result_metadata=result.metadata,
                )
                raise RetryableStepError(
                    result.error_message or "Retryable step error",
                    retry_after_seconds=result.retry_after_seconds or 30.0,
                )
            await exec_repo.finish_step(
                db,
                step_row_id=step_row["id"],
                status=StepStatus.FAILED.value,
                usage_reservation_id=result.usage_reservation_id,
                error_code=result.error_code or "MAX_RETRIES_EXCEEDED",
                error_message=result.error_message,
                result_metadata=result.metadata,
                completed_at=datetime.now(UTC),
            )
            return (
                ActionOutcomeStatus.FAILED_PERMANENT,
                result.error_code or "MAX_RETRIES_EXCEEDED",
                result.error_message,
                {},
            )

        db_step_status = {
            ActionOutcomeStatus.SUCCEEDED: StepStatus.SUCCEEDED.value,
            ActionOutcomeStatus.SKIPPED: StepStatus.SKIPPED.value,
            ActionOutcomeStatus.FAILED_PERMANENT: StepStatus.FAILED.value,
            ActionOutcomeStatus.NEEDS_ATTENTION: StepStatus.NEEDS_ATTENTION.value,
        }[result.status]

        await exec_repo.finish_step(
            db,
            step_row_id=step_row["id"],
            status=db_step_status,
            provider_reference_id=result.provider_reference_id,
            usage_reservation_id=result.usage_reservation_id,
            error_code=result.error_code,
            error_message=result.error_message,
            result_metadata=result.metadata,
            completed_at=datetime.now(UTC),
        )
        return (
            result.status,
            result.error_code,
            result.error_message,
            dict(getattr(result, "state_updates", None) or {}),
        )

    async def _verify_still_active(
        self,
        db,
        *,
        org_id: UUID,
        automation_id: UUID,
        connected_account_id: UUID,
    ) -> bool:
        auto = await auto_repo.get_by_id(db, org_id=org_id, automation_id=automation_id)
        if auto is None or auto.status is not AutomationStatus.ACTIVE:
            return False
        acc = await accounts_repo.get_capability_context(
            db, org_id=org_id, account_id=connected_account_id
        )
        return acc is not None and acc["status"] == PlatformAccountStatus.ACTIVE.value

    async def _load_event_by_webhook_id(
        self,
        webhook_event_id: UUID | None,
    ) -> InboundEvent | None:
        if webhook_event_id is None:
            return None
        wh_row = await exec_repo.get_webhook_event_payload(
            get_pool(),
            webhook_event_id=webhook_event_id,
        )
        if wh_row is None:
            return None
        payload = json.loads(wh_row["payload"])
        if wh_row["platform"] == "instagram":
            return to_inbound_event(
                event_type=wh_row["event_type"],
                external_account_id=str(payload.get("entry_id", "")),
                external_event_id=wh_row["dedupe_key"].split(":", 1)[-1],
                payload=payload,
                org_id=wh_row["org_id"],
                connected_account_id=wh_row["connected_account_id"],
                webhook_event_id=wh_row["id"],
            )
        return None

    async def resume_due_waiting_executions(
        self,
        *,
        now: datetime | None = None,
        limit: int = 100,
        inline_execute: bool = False,
    ) -> int:
        """
        1-minute Celery Beat job! Wakes executions whose:
          - `delay_timer` elapsed (e.g., Follow-up DM delay -> check link clicked!)
          - `wait_*` timeout elapsed (e.g., user never clicked Opening DM -> expire cleanly!)
        """
        current_time = now or datetime.now(UTC)
        db = get_pool()
        due_rows = await exec_repo.list_due_waiting_executions(
            db,
            now=current_time,
            limit=limit,
        )
        for row in due_rows:
            exec_id: UUID = row["id"]
            trigger_kind = (
                "timer" if row["waiting_reason"] == _DELAY_WAIT_REASON else "timeout"
            )
            await exec_repo.merge_execution_state(
                db,
                execution_id=exec_id,
                state_patch={"resume_trigger": trigger_kind},
            )
            if inline_execute:
                await self.execute_run(execution_id=exec_id, now=current_time)
            else:
                await self._enqueue_execution(execution_id=exec_id)

        if due_rows:
            logger.info(
                "automation_due_waiting_resumed",
                extra={"count": len(due_rows)},
            )
        return len(due_rows)

    async def sweep_stale_executions(
        self,
        *,
        older_than_minutes: int = 15,
        limit: int = 100,
    ) -> int:
        stale_ids = await exec_repo.list_stale_execution_ids(
            db=get_pool(),
            older_than=timedelta(minutes=older_than_minutes),
            limit=limit,
        )
        for exec_id in stale_ids:
            await self._enqueue_execution(execution_id=exec_id)
        return len(stale_ids)


# =============================================================================
# PART 2 — ADD TO `app/workers/tasks/automation_tasks.py` & `celery_app.py`
# =============================================================================
# In `app/workers/tasks/automation_tasks.py`:
#
#   @celery_app.task(
#       name="automations.resume_due_waiting",
#       max_retries=0,
#       time_limit=120,
#   )
#   def resume_due_waiting() -> int:
#       """Periodic Beat job waking due delay timers & expired wait steps."""
#       return run_async(automation_executor.resume_due_waiting_executions())
#
# In `app/workers/celery_app.py` inside `beat_schedule`:
#
#   "automations-resume-due-waiting": {
#       "task": "automations.resume_due_waiting",
#       "schedule": 60.0,  # Every 60 seconds
#   },
