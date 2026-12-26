# Phase 5 — Instagram Comment-to-DM End-to-End (MVP Finish Line!)

> **Goal:** Connect the last mile between Meta's Instagram API and the shared Phase 4 Execution Engine so DMRoot's **first complete MVP workflow (Instagram Comment-to-DM)** runs end-to-end:
>   - Media Picker API (`GET /api/v1/connected-accounts/instagram/{account_id}/media`)
>   - `instagram.comment.created` trigger (with missing-`media_id` hydration)
>   - `instagram.public_comment_reply` action (reply pool + frequency guard + rate limit)
>   - `instagram.private_comment_reply` action (7-day window + rate limit + atomic `ig.dm_sent` billing reservation + commit/release/retain!)
>   - Final startup wiring in `app/main.py`, `app/workers/runtime.py`, `app/api/v1/router.py`, and `app/workers/celery_app.py`
>   - Complete **MVP Manual Testing Playbook** below!

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target Path (Add Manually Here) | Purpose |
|---|---|---|---|
| **1** | `01_integrations_events_and_parser.py` | `app/integrations/events.py` & `app/integrations/instagram/webhook_parser.py` | Emit canonical `instagram.comment.created` event type, `external_event_key`, and `media_product_type` |
| **2** | `02_instagram_client_extensions.py` | `app/integrations/instagram/client.py` | Add `reply_to_comment()`, `list_media()`, and `get_comment()` |
| **3** | `03_instagram_media_service.py` | `app/modules/instagram/media_service.py` | Fetch & cache IG posts/reels in Redis (5-min TTL) with safe DB/API fallback |
| **4** | `04_instagram_router.py` | `app/modules/instagram/router.py` | Expose `GET /api/v1/connected-accounts/instagram/{account_id}/media` |
| **5** | `05_instagram_triggers.py` | `app/modules/instagram/triggers.py` | `InstagramCommentCreatedTrigger` (specific-media ranking + missing `media_id` hydration) |
| **6** | `06_action_public_comment_reply.py` | `app/modules/instagram/actions/public_comment_reply.py` *(create empty `actions/__init__.py`)* | Public comment reply action with safe variables, frequency cap, and rate limiter |
| **7** | `07_action_private_comment_reply.py` | `app/modules/instagram/actions/private_comment_reply.py` | Private reply DM action with 7-day policy check, rate limiter, and atomic `ig.dm_sent` reservation |
| **8** | `08_instagram_bootstrap_final.py` | `app/modules/instagram/bootstrap.py` (+ 4 final startup hooks in `main.py`, `runtime.py`, `api/v1/router.py`, `celery_app.py`) | Wires the entire webhook -> engine -> Instagram pipeline together! |
| **9** | `09_test_phase_5_comment_to_dm_e2e.py` | `tests/integration/test_instagram_comment_to_dm_e2e.py` | All 15 end-to-end Comment-to-DM integration tests (Section 20)! |

---

## MVP Manual Testing Playbook (Do This Once Phase 5 Is Implemented!)

### Stage A — Local End-to-End Smoke Test (No Live Meta Account Needed Yet)

1. **Start infrastructure**:
   ```powershell
   docker compose up -d
   ```
2. **Apply all migrations (`0001`–`0025`)**:
   ```powershell
   python -m database.migrate status
   python -m database.migrate up
   ```
3. **Run the entire automated test suite** (billing + DB constraints + templates + CRUD + engine + Comment-to-DM E2E):
   ```powershell
   pytest tests -v
   ```
4. **Start FastAPI + Celery Worker + Celery Beat (3 terminals)**:
   ```powershell
   # Terminal 1 — FastAPI API server
   uvicorn app.main:app --reload --port 8000

   # Terminal 2 — Celery Worker (Windows requires -P solo)
   celery -A app.workers.celery_app worker -Q webhooks,automations,default -l info -P solo

   # Terminal 3 — Celery Beat (scheduled jobs)
   celery -A app.workers.celery_app beat -l info
   ```
5. **Walk the full Swagger flow at `http://localhost:8000/docs`**:
   1. `POST /api/v1/auth/register` -> save your `access_token` and click **Authorize** in Swagger.
   2. `GET /api/v1/billing/plans?currency=INR` -> copy a Starter `plan_price_id`.
   3. `POST /api/v1/billing/checkout` -> activates mock Starter plan (`ig.accounts=1`, `ig.automations_active=5`, `ig.dm_sent=2000`).
   4. `GET /api/v1/billing/summary` -> verify active plan & remaining quotas.
   5. `GET /api/v1/automations/templates` -> verify `instagram / comment_to_dm` JSON Schema appears!

### Stage B — Live Meta Developer Test Account Verification

Before advertising Comment-to-DM to real customers, verify against Meta's sandbox/test Instagram Professional account (using `ngrok` or a public HTTPS tunnel pointing to `localhost:8000`):

1. Configure `.env`:
   - `META_API_VERSION=v22.0` (or your Meta App's pinned Graph version)
   - `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET`, `META_WEBHOOK_VERIFY_TOKEN`, `META_OAUTH_REDIRECT_URI`
   - `TOKEN_ENCRYPTION_KEYS` (generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`)
2. Connect your test Instagram Professional account via `GET /api/v1/connected-accounts/instagram/authorize`.
3. Call `GET /api/v1/connected-accounts/instagram/{account_id}/media` -> copy a real Reel/Post `id`.
4. Create a `comment_to_dm` draft via `POST /api/v1/automations` with `keywords: ["TESTDM"]` and activate via `POST /api/v1/automations/{id}/activate`.
5. From a **second** Instagram test user account (NOT the business account itself!), comment `TESTDM` on that post.
6. Verify:
   - Public comment reply appears on Instagram.
   - Private Reply DM arrives in the commenter's Instagram inbox.
   - `GET /api/v1/automations/{id}/executions` shows `status = "succeeded"` with both `provider_reference_id`s.
   - `GET /api/v1/billing/summary` shows `ig.dm_sent.used_amount = 1`, `reserved_amount = 0`, `remaining_amount = 1999`.
   - Commenting the same comment webhook twice does NOT send a duplicate DM!
