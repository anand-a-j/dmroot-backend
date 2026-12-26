# Phase 4 — Shared Automation Execution Engine & History APIs

> **Goal:** Build the platform-agnostic **Execution Engine** that receives any normalized `InboundEvent`, matches active automations, evaluates reusable conditions (`media_scope`, `exclude_comment_replies`, `keyword_match`, `AND`/`OR`), executes compiled steps idempotently inside Celery workers, handles partial success & crash recovery, and exposes execution history + analytics APIs.
>
> **Important:** Nothing in `phase_4_execution_engine/` knows anything about Meta HTTP calls or Instagram endpoints. All Instagram-specific logic plugs cleanly into these registries in **Phase 5**!

---

## How Phase 4 Fits Into DMRoot

```text
Inbound Webhook (webhooks/processing.py)
   |
   v  dispatch_inbound_event(InboundEvent)
AutomationExecutor.handle_inbound_event()
   |-- 1. TriggerRegistry finds handler for event.event_type
   |-- 2. Loads active automations (specific-media first, then priority DESC)
   |-- 3. Pre-evaluates leading conditions (ConditionRegistry)
   |-- 4. Inserts automation_executions (ON CONFLICT DO NOTHING -> idempotent!)
   |-- 5. Enqueues Celery job `automations.execute_run(execution_id)`
   v
Celery Worker (queue = "automations")
   |-- Claims execution & reloads automation + connected account fresh from DB
   |-- Walks CompiledWorkflowPlan steps in order (skips already-succeeded steps on retry!)
   |-- Calls ActionRegistry handler for each action step
   |-- Records every step in `automation_step_executions`
   |-- Computes final status: succeeded | partially_succeeded | failed | needs_attention | cancelled
```

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target Path (Add Manually Here) | Purpose |
|---|---|---|---|
| **1** | `01_engine_triggers.py` | `app/modules/automations/engine/triggers.py` *(create empty `engine/__init__.py` first)* | `TriggerContext`, `TriggerHandler` ABC, `TriggerRegistry` |
| **2** | `02_engine_conditions.py` | `app/modules/automations/engine/conditions.py` | Reusable `media_scope`, `exclude_comment_replies`, `keyword_match`, and `condition_group` (AND/OR) |
| **3** | `03_engine_actions.py` | `app/modules/automations/engine/actions.py` | `ActionExecutionContext`, `ActionOutcomeStatus`, `ActionResult`, `ActionHandler` ABC, `ActionRegistry` |
| **4** | `04_execution_schemas.py` | `app/modules/automations/execution_schemas.py` | Response schemas for execution list, execution detail + steps, and automation analytics |
| **5** | `05_execution_repository.py` | `app/modules/automations/execution_repository.py` | Parameterized raw SQL for `automation_executions`, `automation_step_executions`, frequency cap & stale sweeper |
| **6** | `06_engine_executor.py` | `app/modules/automations/engine/executor.py` | Core `AutomationExecutor` (`handle_inbound_event`, `execute_run`, `sweep_stale_executions`) |
| **7** | `07_execution_service_and_routes.py` | Append to `app/modules/automations/service.py` & `app/modules/automations/router.py` | Adds `GET /{id}/executions`, `GET /{id}/executions/{execution_id}`, `GET /{id}/analytics` |
| **8** | `08_automation_celery_tasks.py` | `app/workers/tasks/automation_tasks.py` + update `app/workers/celery_app.py` | Thin Celery task wrappers (`automations.execute_run`, `automations.sweep_stale_executions`) |
| **9** | `09_test_phase_4_execution_engine.py` | `tests/unit/test_execution_engine_conditions_and_runner.py` | Unit tests proving keyword matching, branching, partial success, retry backoff, and uncertain outcomes |

---

## Verification Checklist After Implementing Phase 4

1. **Run Phase 4 unit tests**:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests/unit/test_execution_engine_conditions_and_runner.py -v
   ```
2. **Verify Celery registers `automations.execute_run` & `automations.sweep_stale_executions`**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   .\.venv\Scripts\python.exe -c "from app.workers.celery_app import celery_app; celery_app.loader.import_default_modules(); print([t for t in sorted(celery_app.tasks) if t.startswith('automations.')])"
   ```
3. **Verify OpenAPI includes execution history & analytics routes**:
   - `GET /api/v1/automations/{automation_id}/executions`
   - `GET /api/v1/automations/{automation_id}/executions/{execution_id}`
   - `GET /api/v1/automations/{automation_id}/analytics`
