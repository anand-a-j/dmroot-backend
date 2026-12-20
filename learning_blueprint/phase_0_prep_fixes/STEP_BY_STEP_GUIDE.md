# Phase 0 — Pre-Requisite Fixes (Existing Webhooks, Instagram Client & Routers)

> **Goal:** Fix 7 pre-existing bugs in `webhooks/`, `connected_accounts/`, `instagram/`, and `api/v1/router.py` so incoming Instagram webhooks actually reach `dispatch_inbound_event()` and outgoing Instagram calls do not crash on typos.
>
> **Important:** Apply these fixes to the real files in `app/` **in the exact order below**. None of the files in this folder are auto-wired—they are your clean reference copies.

---

## Why Phase 0 Must Come First

Before writing any automation engine code, think about how a Comment-to-DM event travels through DMRoot:

```text
Meta POST /api/v1/webhooks/instagram
  -> webhooks/router.py            (BUG #1: currently not mounted in api/v1/router.py!)
  -> webhooks/service.py           (BUG #2: opens conn.transaction() then queries get_pool() instead of conn!)
  -> webhooks/repository.py        (BUG #3: SQL typos 'processsed_at' and extra ')' in list_stale!)
  -> Celery webhooks.process_event
  -> webhooks/processing.py        (BUG #4: passes UUID to find_active_account & compares Record != "active"!)
  -> webhooks/dispatcher.py        (hands InboundEvent to the automation engine)
  -> InstagramClient / RateLimiter (BUG #5 & #6: typos 'grand_type', '__repre__', 'send meida')
```

If you skip Phase 0, **every single Instagram webhook event will return 404 or silently skip as `account_inactive`** even if your automation engine is 100% perfect.

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target File (Apply Manually Here) | What You Fix & Learn |
|---|---|---|---|
| **1** | `01_webhooks_repository.py` | `app/modules/webhooks/repository.py` | Fix `processsed_at` SQL typo, fix `list_stale` extra `)`, add `is_connected_account_active(db, account_id)` for UUID lookup |
| **2** | `02_webhooks_service.py` | `app/modules/webhooks/service.py` | Pass transaction `conn` (not `get_pool()`) into repository calls inside transactions; fix `len(row)` -> `len(rows)` in `handle_deauthorize` |
| **3** | `03_webhooks_processing.py` | `app/modules/webhooks/processing.py` | Use `repo.is_connected_account_active(db, row["connected_account_id"])`; remove duplicate `await _record(...)` call |
| **4** | `04_instagram_client_fixes.py` | `app/integrations/instagram/client.py` | Fix `__repre__` -> `__repr__` and `grand_type` -> `grant_type` (note: new Comment-to-DM methods like `reply_to_comment` and `list_media` come cleanly in Phase 5) |
| **5** | `05_instagram_rate_limiter.py` | `app/integrations/instagram/rate_limiter.py` | Fix Redis bucket names (`private_reply`, `send_media`), add `acquire_comment_reply()`, and add safe Redis fallback so a Redis hiccup never crashes workers |
| **6** | `06_connected_accounts_router.py` | `app/modules/connected_accounts/router.py` (+ tiny `list_by_org` helper noted in comments) | Uncomment & fix `response_model` mismatch with `success_response`, enforce `OrgUserDep` / `AdminUserDep`, add `GET /connected-accounts` listing |
| **7** | `07_api_v1_router.py` | `app/api/v1/router.py` | Mount `connected_accounts_router` and `webhooks_router` alongside `auth`, `billing`, and `instagram_oauth` |

---

## Verification Checklist After Applying Phase 0

Run these checks from the project root after you manually apply Steps 1–7:

1. **Verify all routes appear in OpenAPI**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   .\.venv\Scripts\python.exe -c "from app.main import app; print('\n'.join(f'{list(m.keys())} {p}' for p, m in sorted(app.openapi()['paths'].items())))"
   ```
   Confirm you now see:
   - `GET /api/v1/connected-accounts`
   - `GET /api/v1/connected-accounts/{account_id}`
   - `POST /api/v1/connected-accounts/{account_id}/disconnect`
   - `GET /api/v1/webhooks/instagram`
   - `POST /api/v1/webhooks/instagram`
   - `POST /api/v1/webhooks/meta/deauthorize`
   - `POST /api/v1/webhooks/meta/data-deletion`
   - `GET /api/v1/webhooks/meta/data-deletion/status/{code}`

2. **Re-run existing billing & entitlement test suite** (must remain 100% green):
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests -v
   ```

3. **Quick SQL sanity check on `webhooks/repository.py`**:
   In a Python snippet against `dmroot_test`, verify `list_stale()` and `is_connected_account_active()` execute without PostgreSQL syntax errors.
