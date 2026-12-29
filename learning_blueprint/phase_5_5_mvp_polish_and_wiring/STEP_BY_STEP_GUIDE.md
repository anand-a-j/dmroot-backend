# Phase 5.5 — MVP Polish, Missing Wiring, Bug Fixes & Cleanup Guide

> **Goal of Phase 5.5**
> Turn your completed Phase 0–5 code into a **100% runnable, bug-free, Meta-ready MVP server** so you can test every API and connect a real Instagram test account for Comment-to-DM!

During the full codebase audit, we checked all **112 Python files**, all **25 SQL migrations**, your `.env` / `.env.example`, `compose.yaml`, `requirements.txt`, FastAPI routes, and Celery task registration.

Good news: your core architecture is solid and all 112 `.py` files have **zero syntax errors**!
However, we found **11 real bugs / unwired hooks** that would stop the server from starting, break Meta OAuth, or prevent comment webhooks from firing automations — plus **6 dev/prod config improvements** and **570+ lines of dead commented-out code** to clean up.

---

## Master Bug & Wiring Checklist (Apply in Exact Order!)

| Step | Blueprint File | Target File(s) in Your Repo | What It Fixes (CRITICAL!) |
|---|---|---|---|
| **1** | [`01_env_and_config_hardening.py`](./01_env_and_config_hardening.py) | `.env`, `.env.example`, `app/core/config.py`, `app/core/logging.py`, `app/middleware/request_logging.py` | Fixes `META_API_VERSION=vXX.X` boot crash, fixes wrong `META_OAUTH_REDIRECT_URI`, adds `TOKEN_ENCRYPTION_KEYS`, adds CORS + production safety guards, activates `RedactingFilter` on logs |
| **2** | [`02_startup_and_router_wiring.py`](./02_startup_and_router_wiring.py) | `app/main.py`, `app/api/v1/router.py`, `app/workers/runtime.py`, `app/workers/celery_app.py` | Calls `register_instagram_plugin()` in FastAPI + Celery worker, adds `CORSMiddleware` + `GET /health`, mounts `instagram_router` & `automations_router`, updates Celery queue docs |
| **3** | [`03_meta_oauth_and_connected_accounts_fixes.py`](./03_meta_oauth_and_connected_accounts_fixes.py) | `app/integrations/instagram/oauth.py`, `bridge.py`, `oauth_service.py`, `connected_accounts/{repository,service,token_task}.py` | Fixes `redirect_url`→`redirect_uri`, `premissions`→`permissions`, `UnifiedLoginStrategy` indentation crash, missing `webhook_subscribed_at = NOW()`, `list_by_org` JSONB crash, Meta webhook unsubscribe on disconnect |
| **4** | [`04_automation_engine_and_migration_fixes.py`](./04_automation_engine_and_migration_fixes.py) | `comment_to_dm.py`, `automations/{repository,service}.py`, `executor.py`, `public_comment_reply.py`, `private_comment_reply.py`, `0020_*.sql` | Fixes **`instagram.content.created` → `instagram.comment.created`** showstopper, `triggger_type` typo, `external_event_key`, crash-safety on `StepStatus.RUNNING`, `occured_at` typo, `0020` SQL semicolons & `'whatsapp'` typo |
| **5** | [`05_cleanup_unwanted_code_checklist.md`](./05_cleanup_unwanted_code_checklist.md) | Dead classes, unused imports, 570+ commented lines, `zz_*` scratch files, unused `requirements.txt` packages | Removes clutter safely without breaking existing billing tests |

---

## Companion Docs to Read Next

Once you finish applying Steps 1–5 above, use these 3 beginner-friendly guides in [`learning_blueprint/docs/`](../docs/):

1. **[`SYSTEM_DESIGN_FOR_BEGINNERS.md`](../docs/SYSTEM_DESIGN_FOR_BEGINNERS.md)** — Plain-English system design walkthrough of the entire DMRoot server (every layer, every process, dev vs prod, and why each piece exists).
2. **[`META_OUTSIDE_CODE_SETUP_GUIDE.md`](../docs/META_OUTSIDE_CODE_SETUP_GUIDE.md)** — Every single click you need in Meta Developer Portal, Instagram mobile app, and ngrok to test real Instagram Comment-to-DM.
3. **[`API_REFERENCE_AND_MANUAL_TESTING_GUIDE.md`](../docs/API_REFERENCE_AND_MANUAL_TESTING_GUIDE.md)** — Full list of all 29 MVP API endpoints + copy-paste manual test commands (local mock test AND live Instagram test).

---

## Final Verification After You Apply Phase 5.5

Run these 4 checks from your project root (`dmroot-backend/`) in Windows PowerShell:

### Check 1 — Verify Settings Boot & All 29 Routes Registered
```powershell
.\.venv\Scripts\python.exe -c "
from app.main import app
from app.modules.instagram.bootstrap import register_instagram_plugin
register_instagram_plugin()
paths = sorted(app.openapi()['paths'].keys())
print('Total OpenAPI paths:', len(paths))
for p in paths:
    print(' ', p)
"
```
**Expected:** Zero errors, and you should see `/health`, `/api/v1/automations/templates`, `/api/v1/automations`, `/api/v1/automations/{automation_id}/activate`, `/api/v1/connected-accounts/instagram/{account_id}/media`, plus all Auth, Billing, Connected Accounts, and Webhooks routes!

### Check 2 — Verify All 12 Celery Tasks Register Cleanly
```powershell
.\.venv\Scripts\python.exe -c "
from app.workers.celery_app import celery_app
celery_app.loader.import_default_modules()
for t in sorted(celery_app.tasks):
    if not t.startswith('celery.'):
        print(' ', t)
"
```
**Expected:** 12 tasks including `webhooks.process_event`, `automations.execute_run`, `automations.sweep_stale_executions`, `billing.*`, and `tokens.*`.

### Check 3 — Start Your Full Local Stack (4 Terminals on Windows)
```powershell
# Terminal 1: PostgreSQL 18 + Redis 7 (Docker)
docker compose up -d
docker compose ps

# Terminal 2: FastAPI Server
.\.venv\Scripts\uvicorn.exe app.main:app --reload --host 0.0.0.0 --port 8000

# Terminal 3: Celery Worker (ALL 3 queues! Note `-P solo` on Windows!)
.\.venv\Scripts\celery.exe -A app.workers.celery_app worker -Q webhooks,automations,default -P solo -l info

# Terminal 4: Celery Beat (EXACTLY ONE instance!)
.\.venv\Scripts\celery.exe -A app.workers.celery_app beat -l info
```

### Check 4 — Hit `/health` & Open Swagger Docs
Open your browser to:
- Health Check: `http://localhost:8000/health` → expect `{"success": true, "data": {"status": "healthy", "database": "ok", "redis": "ok", ...}}`
- Interactive Swagger UI: `http://localhost:8000/docs`

### Check 5 — Run Automated Test Suite
```powershell
.\.venv\Scripts\pytest.exe -v
```
All existing billing tests AND any Phase 4/5 automation tests you added should pass cleanly!
