# Phase 5.7 — Interactive Comment-to-DM v2 Step-by-Step Implementation Guide

> **Goal of Phase 5.7**
> Upgrade your Comment-to-DM template into the complete, Meta-compliant interactive conversation funnel:
> **Latest-3 + Show-All Media Picker → Comment Keyword Trigger → [Optional Public Reply] → Opening DM (Interactive Button) → Consented Follow Verification (Capped Loop + Graceful Fallback) → Optional Email Collection (default: `before_link`) → Tracked Link DM → Delayed Conditional Follow-up DM (`<= 23h`) → Leads & Funnel Analytics!**

---

## Locked-In Approved Decisions (Applied Throughout All 15 Files)

1. **Opening DM Format:** Instagram Button Template (`template_type: "button"`, 1 HMAC-signed `postback` button, title `<= 20` chars) with automatic Meta compatibility fallback (`quick_reply` → `text_prompt`) inside the same billing reservation if Meta rejects templates on `comment_id`.
2. **Email Collection Position:** Optional block, default **`before_link`** (also configurable as `after_link` or `after_followup`).
3. **Follow Verification Unavailable Fallback:** Default **`proceed_anyway`** (logs `FOLLOW_CHECK_UNAVAILABLE_PROCEEDED` transparently; never fakes `is_following = True`), capped at `max_rechecks` (`1..5`, default `3`).
4. **Follow-up Delay Cap:** Strictly **`1..1,380` minutes (`<= 23 hours`)**, plus runtime `23h 55m` safety buffer inside Meta's hard 24-hour Standard Messaging Window.
5. **Billing Metering (`ig.dm_sent`):** **1 `ig.dm_sent` unit per outbound DM sent**, enforced atomically via shared `execute_metered_instagram_dm(...)`.
6. **Public Comment Reply:** Kept as an optional toggle in v2, with seamless `upgrade_config(from_version=1)` so all Phase 5 v1 automations keep working!

---

## Implementation Order (5.7A → 5.7E)

### Phase 5.7A — Database Migrations & Media Picker Polish
1. [`01_migration_0026_execution_state_and_loops.sql`](./01_migration_0026_execution_state_and_loops.sql) → `database/migrations/0026_automations_add_execution_state_and_loops.sql`
2. [`02_migration_0027_contacts_and_captures.sql`](./02_migration_0027_contacts_and_captures.sql) → `database/migrations/0027_contacts_create_contacts_and_captures.sql`
3. [`03_migration_0028_tracked_links.sql`](./03_migration_0028_tracked_links.sql) → `database/migrations/0028_automations_create_tracked_links.sql`
4. [`04_migration_0029_seed_comment_to_dm_v2.sql`](./04_migration_0029_seed_comment_to_dm_v2.sql) → `database/migrations/0029_automations_update_comment_to_dm_v2.sql`
5. Apply migrations `0026`–`0029` to PostgreSQL!
6. [`05_media_picker_polish.py`](./05_media_picker_polish.py) → update `app/modules/instagram/media_service.py`

### Phase 5.7B — Meta Interactive Client & `messaging[]` Webhook Parser
7. [`06_meta_constants_errors_and_events.py`](./06_meta_constants_errors_and_events.py) → update `app/integrations/meta/meta_constants.py`, `errors.py`, `app/integrations/events.py`
8. [`07_instagram_webhook_parser_v2.py`](./07_instagram_webhook_parser_v2.py) → update `app/integrations/instagram/webhook_parser.py`
9. [`08_instagram_client_interactive.py`](./08_instagram_client_interactive.py) → add interactive & profile methods to `app/integrations/instagram/client.py`

### Phase 5.7C — Contacts, Tracked Links & Resumable Branch/Wait/Delay Engine
10. [`09_contacts_and_tracked_links_repositories.py`](./09_contacts_and_tracked_links_repositories.py) → create `app/modules/contacts/{schemas,repository,router}.py`, `app/modules/automations/{tracked_link_repository,redirect_router}.py`, and add Meta Data Deletion cleanup in `app/modules/webhooks/service.py`
11. [`10_engine_contracts_and_conditions_v2.py`](./10_engine_contracts_and_conditions_v2.py) → update `templates/base.py`, `engine/actions.py`, `engine/conditions.py`, `execution_schemas.py`, `execution_repository.py`
12. [`11_engine_executor_resumable.py`](./11_engine_executor_resumable.py) → upgrade `engine/executor.py`, add `automations.resume_due_waiting` in `app/workers/tasks/automation_tasks.py` and 60s Beat schedule in `app/workers/celery_app.py`

### Phase 5.7D — Meta Policy Gate v2, Interactive Actions & Comment-to-DM v2 Template
13. [`12_instagram_capabilities_and_policy_v2.py`](./12_instagram_capabilities_and_policy_v2.py) → add `username` to `AccountCapabilityContext` + `connected_accounts/repository.py:get_capability_context`, update `app/modules/instagram/{capabilities,policy}.py`
14. [`13_instagram_interactive_actions_and_conditions.py`](./13_instagram_interactive_actions_and_conditions.py) → create `app/modules/instagram/actions/{dm_billing_helper,opening_dm,send_follow_prompt_dm,send_link_dm,send_text_dm}.py`, `app/modules/instagram/conditions/follow_check.py`, and add Postback/Message triggers in `app/modules/instagram/triggers.py`
15. [`14_comment_to_dm_v2_template_and_preview.py`](./14_comment_to_dm_v2_template_and_preview.py) → update `app/modules/instagram/templates/comment_to_dm.py`, add `POST /preview` + `GET /{id}/leads` in `app/modules/automations/router.py`, update `app/modules/instagram/bootstrap.py`, mount `redirect_router` in `app/main.py` and `contacts_router` in `app/api/v1/router.py`

### Phase 5.7E — Tests & Meta Dashboard Update
16. [`15_test_phase_5_7_interactive_comment_to_dm.py`](./15_test_phase_5_7_interactive_comment_to_dm.py) → `tests/unit/test_phase_5_7_interactive_comment_to_dm.py`
17. **MANDATORY OUTSIDE-CODE META UPDATE:**
    - Open Meta App Dashboard → **Instagram → Webhooks** → toggle **`messaging_postbacks` = Subscribed** (alongside `comments` and `messages`)!
    - Reconnect your test Instagram account once (via `/connected-accounts/instagram/authorize`) so `POST /{ig-id}/subscribed_apps` subscribes `messaging_postbacks` on that account too!
    - Ensure `PUBLIC_API_BASE_URL` in `.env` is your HTTPS ngrok/production domain (required for `/r/{short_code}` tracked links!).

---

## Verification Commands (Run After Implementing!)

```powershell
# 1. Compile-check every file in app/
.\.venv\Scripts\python.exe -c "import py_compile, pathlib; [py_compile.compile(str(f), doraise=True) for f in pathlib.Path('app').rglob('*.py')]; print('All app files compile cleanly!')"

# 2. Run Phase 5.7 unit tests + existing suite
.\.venv\Scripts\python.exe -m pytest tests/unit/test_phase_5_7_interactive_comment_to_dm.py -v
.\.venv\Scripts\python.exe -m pytest -v

# 3. Verify new routes (`/r/{short_code}`, `/api/v1/contacts`, `/api/v1/automations/preview`, `/api/v1/automations/{id}/leads`)
.\.venv\Scripts\python.exe -c "
from app.main import app
from app.modules.instagram.bootstrap import register_instagram_plugin
register_instagram_plugin()
for p in sorted(app.openapi()['paths'].keys()):
    print(' ', p)
"

# 4. Verify `automations.resume_due_waiting` is registered in Celery!
.\.venv\Scripts\python.exe -c "
from app.workers.celery_app import celery_app
celery_app.loader.import_default_modules()
assert 'automations.resume_due_waiting' in celery_app.tasks
print('Celery Phase 5.7 tasks verified!')
"
```

---

## Read the Companion Plain-English Documentation!
Open [`learning_blueprint/docs/PHASE_5_7_INTERACTIVE_COMMENT_TO_DM_GUIDE.md`](../docs/PHASE_5_7_INTERACTIVE_COMMENT_TO_DM_GUIDE.md) for a beginner-friendly walkthrough of how every single block, Meta policy shield, tracked link, follow check, and email capture works together!
