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
    )   -> list[UUID]:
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
            triggger_type=trigger.trigger_type,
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
        event_key = event.external_event_key or f"{event.event_type}:{event.external_event_id}"

        for automation in ranked:
            tpl = template_registry.find(platform=automation.platform, slug=automation.template_slug,)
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
                await self.execute_



    async def _enqueue_execution(self,execution_id: UUID) -> None:
        try:
            await run_in_threadpool(
                celery_app.send_task,
                TASK_EXECUTE_AUTOMATION,
                args=[str{execution_id}],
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
    
        


