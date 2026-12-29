# WHAT THIS CODE DOES:
#     The heart of DMRoot's shared automation engine (`AutomationExecutor`):
#       1. `handle_inbound_event(event)`:
#          - Registered on `app/modules/webhooks/dispatcher.py` at startup!
#          - Matches active automations on `(org_id, connected_account_id, trigger_type)`.
#          - Ranks specific-media matches before catch-all (`all_media`), then `priority DESC`.
#          - Pre-evaluates leading conditions so non-matching comments don't bloat DB.
#          - Creates idempotent `automation_executions` rows (`ON CONFLICT DO NOTHING`)
#            and enqueues `automations.execute_run` on the `automations` Celery queue!
#          - Respects `stop_other_automations` so one comment doesn't spam multiple rules.
#       2. `execute_run(execution_id)`:
#          - Claims the execution, reloads automation & connected account fresh from DB.
#          - Walks `CompiledWorkflowPlan` steps in order, skipping any step already
#            marked `succeeded` or `needs_attention` (crash-safe & idempotent on retries!).
#          - Re-checks automation=active and account=active right before EVERY external action.
#          - Handles Meta's 1-private-reply-per-comment unique constraint cleanly (skips duplicate).
#          - Distinguishes `succeeded`, `partially_succeeded`, `failed`, `needs_attention`,
#            `cancelled`, and retryable rate-limit backoff (`RetryableStepError`).
#       3. `sweep_stale_executions()`:
#          - Requeues stuck `pending`/`processing` runs after worker crashes.

# WHY IT EXISTS:
#     Zero platform-specific HTTP logic lives here! Instagram Comment-to-DM,
#     future Story Reply, WhatsApp, and Telegram ALL execute through this exact
#     same battle-tested engine.


from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg
from starlette.concurrency import run_in_threadpool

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


class RetryableStepError(Exception):
    """Raised when an action step requests Celery retry with a specific countdown."""

    def __init__(self, message: str, *, retry_after_seconds: float = 30.0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(1.0, float(retry_after_seconds))


def _evaluate_leading_conditions(
    plan: CompiledWorkflowPlan,
    trigger_ctx: TriggerContext,
) -> tuple[bool, str | None]:
    """
    Fast pre-check of all CONDITION steps before creating an execution row.
    Prevents viral posts with 10,000 non-matching comments from flooding the DB.
    """
    for step in plan.steps:
        if step.step_type is not StepType.CONDITION:
            break
        assert step.condition_type is not None
        handler = condition_registry.get(step.condition_type)
        outcome = handler.evaluate(trigger_ctx, step.config)
        if not outcome.matched and step.on_false == "end":
            return False, outcome.reason
    return True, None


class AutomationExecutor:
    """Platform-agnostic event matcher & compiled workflow step runner."""

    async def handle_inbound_event(
        self,
        event: InboundEvent,
        *,
        inline_execute: bool = False,
    ) -> list[UUID]:
        """
        Entrypoint registered on `webhooks/dispatcher.py:register_event_handler`.
        Matches active automations and enqueues one Celery execution per match.

        Set `inline_execute=True` in integration tests to run steps synchronously
        without needing a live Celery worker process!
        """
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

        # Hydrate missing media_id ONLY if at least one candidate needs specific media.
        needs_hydration = event.media_id is None and any(
            c.config.get("media_scope") == "specific_media" for c in candidates
        )
        trigger_ctx = await trigger.prepare_context(
            event=event,
            account=account,
            needs_media_hydration=needs_hydration,
        )

        # Deterministic ranking: specific-media match beats catch-all, then priority DESC!
        ranked = sorted(
            candidates,
            key=lambda a: (
                0 if trigger.is_specific_match(a.config, trigger_ctx) else 1,
                -a.priority,
                a.created_at,
            ),
        )

        created_execution_ids: list[UUID] = []
        # verify here event.external_event_id or somethign else
        event_key = (
            event.external_event_key or f"{event.event_type}:{event.external_event_id}"
        )

        for automation in ranked:
            tpl = template_registry.find(
                platform=automation.platform,
                slug=automation.template_slug,
            )
            if tpl is None:
                logger.warning(
                    "automation_template_not_registered",
                    extra={
                        "automation_id": str(automation.id),
                        "template_slug": automation.template_slug,
                    },
                )
                continue

            validated = tpl.validate_config(
                raw_config=automation.config,
                schema_version=automation.schema_version,
            )
            plan = tpl.compile_plan(config=validated)

            matched, _ = _evaluate_leading_conditions(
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
                # Duplicate event delivery for this automation -> cleanly deduplicated!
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

    async def _enqueue_execution(self, execution_id: UUID) -> None:
        try:
            await run_in_threadpool(
                celery_app.send_task,
                TASK_EXECUTE_AUTOMATION,
                args=[str(execution_id)],
                queue=AUTOMATION_QUEUE,
            )
        except Exception:
            # Row remains 'pending'; `sweep_stale_executions` Beat job will recover it!
            logger.exception(
                "automation_execution_enqueue_failed",
                extra={"execution_id": str(execution_id)},
            )

    async def execute_run(
        self,
        execution_id: UUID,
        *,
        event_override: InboundEvent | None = None,
        now: datetime | None = None,
    ) -> ExecutionStatus:
        """
        Execute all compiled steps for one `automation_executions` row.
        Safe to re-run on Celery retries: already-succeeded or uncertain steps
        are never re-executed!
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

        # 2. Reconstruct normalized InboundEvent from stored webhook_events if needed.
        event = event_override or await self._load_event_from_execution(exec_row)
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

        # 3. Compile plan from the customer's validated config.
        tpl = template_registry.get(
            platform=automation.platform,
            slug=automation.template_slug,
        )
        validated = tpl.validate_config(
            raw_config=automation.config,
            schema_version=automation.schema_version,
        )
        plan = tpl.compile_plan(
            config=validated,
        )

        actions_succeeded = 0
        actions_failed = 0
        had_needs_attention = False
        last_error_code: str | None = None
        last_error_message: str | None = None

        # 4. Walk every compiled step in deterministic order!
        for step in plan.steps:
            existing_step = await exec_repo.get_step_by_execution_and_step_id(
                db=db,
                execution_id=execution_id,
                step_id=step.step_id,
            )
            if existing_step is not None:
                prev_status = StepStatus(existing_step["status"])
                # Crash-recovery idempotency: never re-run finished or uncertain steps!
                if prev_status is StepStatus.SUCCEEDED:
                    if step.step_type is StepType.ACTION:
                        actions_succeeded += 1
                    continue
                if prev_status is StepStatus.NEEDS_ATTENTION:
                    had_needs_attention = True
                    last_error_code = existing_step["error_code"]
                    last_error_message = existing_step["error_message"]
                    continue
                if prev_status is StepStatus.SKIPPED:
                    continue
                if (
                    prev_status is StepStatus.RUNNING
                    and step.step_type is StepType.ACTION
                ):
                    # Previous worker crashed AFTER starting this external API call
                    # and BEFORE recording the result. Delivery outcome is uncertain,
                    # so NEVER blindly re-send a duplicate comment reply or DM!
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
                    continue

            step_idem_key = f"exec:{execution_id}:step:{step.step_id}"
            target_id = trigger.extract_target_id(event)

            if step.step_type is StepType.CONDITION:
                should_continue = await self._run_condition_step(
                    db=db,
                    org_id=org_id,
                    execution_id=execution_id,
                    connected_account_id=connected_account_id,
                    step=step,
                    trigger_ctx=trigger_ctx,
                    target_id=target_id,
                    idempotency_key=step_idem_key,
                    now=current_time,
                )
                if not should_continue:
                    await exec_repo.update_execution_outcome(
                        db,
                        execution_id=execution_id,
                        status=ExecutionStatus.SKIPPED.value,
                        current_step_id=step.step_id,
                        completed_at=datetime.now(UTC),
                    )
                    return ExecutionStatus.SKIPPED
                continue

            if step.step_type is StepType.ACTION:
                #  Re-verify automation & account are STILL active before EVERY external call!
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

                outcome, err_code, err_msg = await self._run_action_step(
                    db=db,
                    org_id=org_id,
                    automation_id=automation_id,
                    execution_id=execution_id,
                    connected_account_id=connected_account_id,
                    step=step,
                    trigger_ctx=trigger_ctx,
                    target_id=target_id,
                    idempotency_key=step_idem_key,
                    correlation_id=exec_row["correlation_id"],
                    now=datetime.now(UTC),
                )

                if outcome is ActionOutcomeStatus.SUCCEEDED:
                    actions_succeeded += 1
                elif outcome is ActionOutcomeStatus.NEEDS_ATTENTION:
                    had_needs_attention = True
                    last_error_code = err_code
                    last_error_message = err_msg
                    if not step.continue_on_error:
                        break
                elif outcome is ActionOutcomeStatus.FAILED_PERMANENT:
                    actions_failed += 1
                    last_error_code = err_code
                    last_error_message = err_msg
                    if not step.continue_on_error:
                        break
                elif outcome is ActionOutcomeStatus.SKIPPED:
                    continue

        # 5. Compute deterministic final execution status.
        if had_needs_attention:
            final_status = ExecutionStatus.NEEDS_ATTENTION
        elif actions_succeeded > 0 and actions_failed == 0:
            final_status = ExecutionStatus.SUCCEEDED
        elif actions_succeeded > 0 and actions_failed > 0:
            final_status = ExecutionStatus.PARTIALLY_SUCCEEDED
        elif actions_failed > 0:
            final_status = ExecutionStatus.FAILED
        else:
            final_status = ExecutionStatus.SKIPPED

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
        target_id: str | None,
        idempotency_key: str,
        now: datetime,
    ) -> bool:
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
        result = handler.evaluate(trigger_ctx, step.config)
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
        return result.matched or step.on_false != "end"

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
        target_id: str | None,
        idempotency_key: str,
        correlation_id: str | None,
        now: datetime,
    ) -> tuple[ActionOutcomeStatus, str | None, str | None]:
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
            # Hard DB guard `uq_step_executions_ig_private_reply_once` prevented sending
            # a 2nd Instagram Private Reply to the same comment_id!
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
            return ActionOutcomeStatus.SKIPPED, None, None

        handler = action_registry.get(step.action_type)
        # Include retry_count in the attempt key ONLY when retrying after a cleanly released rate-limit!
        attempt_key = (
            idempotency_key
            if int(step_row["retry_count"]) == 0
            else f"{idempotency_key}:retry:{step_row['retry_count']}"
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
        )

        result = await handler.execute(ctx)

        if result.status is ActionOutcomeStatus.FAILED_RETRYABLE:
            retry_count = int(step_row["retry_count"])
            if retry_count < step.max_retries:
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
            # Exhausted retries -> treat as permanent failure.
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
        return result.status, result.error_code, result.error_message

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

    async def _load_event_from_execution(
        self,
        exec_row: asyncpg.Record,
    ) -> InboundEvent | None:
        webhook_event_id = exec_row["webhook_event_id"]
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

    async def sweep_stale_executions(
        self,
        *,
        older_than_minutes: int = 15,
        limit: int = 100,
    ) -> int:
        """Requeue executions left in pending/processing after a worker crash."""
        stale_ids = await exec_repo.list_stale_execution_ids(
            db=get_pool(),
            older_than=timedelta(minutes=older_than_minutes),
            limit=limit,
        )
        for exec_id in stale_ids:
            await self._enqueue_execution(execution_id=exec_id)
        if stale_ids:
            logger.warning(
                "automation_stale_executions_requeued",
                extra={"count": len(stale_ids)},
            )
        return len(stale_ids)


automation_executor = AutomationExecutor()
