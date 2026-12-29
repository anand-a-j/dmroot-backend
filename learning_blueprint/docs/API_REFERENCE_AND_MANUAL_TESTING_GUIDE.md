# DMRoot MVP — Complete API Documentation & Manual Testing Guide

> **Base URL (Local Dev):** `http://localhost:8000`
> **Interactive Swagger UI (Dev only):** `http://localhost:8000/docs`
> **Standard JSON Envelope:**
> - **Success:** `{"success": true, "message": "...", "data": ...}`
> - **Error:** `{"success": false, "message": "...", "error": {"code": "...", "details": ...}, "request_id": "..."}`
> *(Exception: Meta Webhook endpoints return plain text / exact JSON formats mandated by Meta.)*
>
> **Auth Header (for protected routes):**
> `Authorization: Bearer <access_token>`

---

## PART 1 — COMPLETE API REFERENCE (ALL 29 MVP ENDPOINTS)

### 1. System Health
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/health` | Public | Checks PostgreSQL (`SELECT 1`), Redis (`PING`), and registered template count (`200` healthy / `503` degraded). |

---

### 2. Authentication (`/api/v1/auth`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/auth/register` | Public | Creates a new Organization + Admin user + returns JWT `access_token` & `refresh_token`. |
| `POST` | `/api/v1/auth/login` | Public | Authenticates an existing user and returns fresh tokens. |
| `GET` | `/api/v1/auth/me` | Any Logged-In User | Returns current user profile, role, and `org_id`. |

**`POST /api/v1/auth/register` — Request Body**
```json
{
  "full_name": "Anand Founder",
  "email": "anand@dmroot.test",
  "password": "Password123"
}
```
*(Password rule: 6–128 chars, at least 1 letter and 1 number.)*

**`POST /api/v1/auth/login` — Request Body**
```json
{
  "email": "anand@dmroot.test",
  "password": "Password123"
}
```

---

### 3. Billing & Entitlements (`/api/v1/billing`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/billing/plans?currency=INR` | Public | Lists active public plans (`starter`, `pro`, `business`), prices (paise/cents), and entitlements. Optional `currency`: `INR` or `USD`. |
| `GET` | `/api/v1/billing/summary` | Org Member / Admin | Returns active subscription, period dates, feature limits (`ig.accounts`, `ig.automations_active`, `ig.dm_sent`), used, reserved, and remaining quota. |
| `POST` | `/api/v1/billing/checkout` | **Org Admin** | Starts subscription, immediate upgrade, or top-up purchase via configured `PAYMENT_PROVIDER` (`mock` activates immediately in dev!). |
| `POST` | `/api/v1/billing/downgrade` | **Org Admin** | Schedules a downgrade for next renewal (`pending_plan_id` / `pending_plan_price_id`). |
| `POST` | `/api/v1/billing/cancel` | **Org Admin** | Schedules cancellation at period end (`cancel_at_period_end = true`; clears pending downgrade). |
| `POST` | `/api/v1/billing/webhooks/{provider}` | Provider Signature | Receives, verifies, deduplicates, and processes payment provider webhooks. |

**`POST /api/v1/billing/checkout` — Subscription Example**
```json
{
  "checkout_type": "subscription",
  "plan_price_id": "<UUID copied from GET /api/v1/billing/plans>",
  "idempotency_key": "checkout-starter-001",
  "start_trial": false
}
```

**`POST /api/v1/billing/checkout` — Top-Up Pack Example**
```json
{
  "checkout_type": "topup",
  "topup_product_id": "<UUID from topup_products table>",
  "idempotency_key": "topup-1k-dms-001"
}
```

**`POST /api/v1/billing/downgrade` — Request Body**
```json
{
  "target_plan_price_id": "<UUID of lower-tier plan_price>"
}
```

---

### 4. Internal Superadmin Billing (`/api/v1/internal/admin/billing`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `POST` | `/api/v1/internal/admin/billing/assign` | **`platform_admin` ONLY** | Manually assign hidden/custom plans, extend periods, create `set`/`add` entitlement overrides, revoke overrides, or cancel immediately. |

**Example — Assign Manual Plan or Create Override**
```json
{
  "org_id": "<target-org-uuid>",
  "action": "assign_plan",
  "plan_code": "pro",
  "status": "active",
  "currency": "INR",
  "amount": 0,
  "reason": "VIP beta tester"
}
```
*(Other supported `action` values: `"extend_period"`, `"create_override"`, `"revoke_overrides"`, `"cancel_immediately"`.)*

---

### 5. Connected Accounts & Instagram OAuth / Media (`/api/v1/connected-accounts`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/connected-accounts?platform=instagram&include_disconnected=false` | Org Member / Admin | Lists organization's connected social accounts (never returns encrypted tokens!). |
| `GET` | `/api/v1/connected-accounts/{account_id}` | Org Member / Admin | Gets details of one connected account owned by your org. |
| `POST` | `/api/v1/connected-accounts/{account_id}/disconnect` | **Org Admin** | Best-effort unsubscribes Meta webhooks, wipes encrypted token, marks account `disconnected`. |
| `GET` | `/api/v1/connected-accounts/instagram/authorize?login_setup=instagram_login` | **Org Admin** + `ig.accounts` feature | Checks `ig.accounts` quota, creates one-time Redis state, returns `authorization_url` to open in browser! |
| `GET` | `/api/v1/connected-accounts/instagram/callback?code=...&state=...` | Public (Redis one-time state) | Meta OAuth redirect target. Exchanges token, encrypts with Fernet, saves account, subscribes webhooks, redirects browser to `FRONTEND_CONNECT_RESULT_URL`. |
| `GET` | `/api/v1/connected-accounts/instagram/{account_id}/media?limit=25&after=...&refresh=false` | Org Member / Admin | Fetches Instagram posts & reels for the UI media picker (5-minute Redis cache; pass `refresh=true` to bypass cache). |

---

### 6. Automations, Templates, Executions & Analytics (`/api/v1/automations`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/automations/templates?platform=instagram&connected_account_id=<uuid>` | Org Member / Admin | Lists enabled templates with JSON Schema, supported triggers/actions, unsupported feature notices (Follow Gate), and live account eligibility! |
| `GET` | `/api/v1/automations?platform=instagram&connected_account_id=<uuid>&status=active&limit=20&offset=0` | Org Member / Admin | Lists org's automations (paginated & filterable). |
| `POST` | `/api/v1/automations` | **Org Admin** | Validates config against template Pydantic schema and creates a `draft` automation. |
| `GET` | `/api/v1/automations/{automation_id}` | Org Member / Admin | Retrieves one automation owned by your org. |
| `PATCH` | `/api/v1/automations/{automation_id}` | **Org Admin** | Updates name, description, priority, `stop_other_automations`, or `config` (re-validates capabilities if active!). |
| `POST` | `/api/v1/automations/{automation_id}/activate` | **Org Admin** | Atomically verifies account scopes/webhook/token + enforces `ig.automations_active` billing quota + transitions `draft`/`paused` → `active`. |
| `POST` | `/api/v1/automations/{automation_id}/pause` | **Org Admin** | Pauses an active automation (`active` → `paused`). |
| `DELETE` | `/api/v1/automations/{automation_id}` | **Org Admin** | Soft-deletes (`status='archived'`, `deleted_at=NOW()`), freeing up 1 active automation quota slot! |
| `GET` | `/api/v1/automations/{automation_id}/executions?status=succeeded&limit=20&offset=0` | Org Member / Admin | Lists execution history (status, duration, error code, attempt count — zero PII!). |
| `GET` | `/api/v1/automations/{automation_id}/executions/{execution_id}` | Org Member / Admin | Full per-step breakdown (`keyword_check`, `public_comment_reply`, `private_comment_reply`, Meta message/reply IDs, billing reservation ID). |
| `GET` | `/api/v1/automations/{automation_id}/analytics` | Org Member / Admin | Aggregated counts (`total_executions`, `succeeded`, `partially_succeeded`, `failed`, `skipped`, `pending`, `needs_attention`, etc.). |

**`POST /api/v1/automations` — Comment-to-DM Request Body Example**
```json
{
  "connected_account_id": "<your-connected-account-uuid>",
  "template_slug": "comment_to_dm",
  "name": "Reel Price Keyword DM",
  "description": "Reply publicly and DM pricing link when user comments PRICE",
  "priority": 10,
  "stop_other_automations": true,
  "config": {
    "media_scope": "specific_media",
    "media_ids": ["17999999999999999"],
    "include_comment_replies": false,
    "keyword_matching_enabled": true,
    "keywords": ["PRICE", "LINK", "🔥"],
    "match_mode": "whole_word",
    "case_sensitive": false,
    "normalize_text": true,
    "public_reply": {
      "enabled": true,
      "replies": [
        "Hey @{{commenter_username}}, check your DMs!",
        "Sent you the details right now!"
      ],
      "randomize": true,
      "max_replies_per_user_per_media": 1
    },
    "private_reply": {
      "enabled": true,
      "text": "Hey {{commenter_username}}! Thanks for commenting — here is our pricing page:",
      "optional_link_url": "https://dmroot.com/pricing",
      "follow_cta_text": "Follow us for more tips!",
      "follow_cta_unverified_acknowledged": true
    },
    "action_order": ["public_comment_reply", "private_comment_reply"],
    "continue_on_public_reply_failure": true
  }
}
```
*(Tip: To match **every** post/reel on the account instead of specific posts, set `"media_scope": "all_media"` and `"media_ids": []`!)*

---

### 7. Meta Webhooks & Compliance (`/api/v1/webhooks`)
| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/webhooks/instagram?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...` | Verify Token | Meta webhook verification handshake; echoes `hub.challenge` as plain text. |
| `POST` | `/api/v1/webhooks/instagram` | `X-Hub-Signature-256` | Receives Instagram comment webhooks, verifies HMAC signature, persists & deduplicates, enqueues Celery, returns `EVENT_RECEIVED`. |
| `POST` | `/api/v1/webhooks/meta/deauthorize` | `signed_request` | Disconnects matching IG account when user removes app in Instagram settings. |
| `POST` | `/api/v1/webhooks/meta/data-deletion` | `signed_request` | Disconnects account, scrubs profile & stored webhook PII, returns `{"url", "confirmation_code"}`. |
| `GET` | `/api/v1/webhooks/meta/data-deletion/status/{code}` | Public (Confirmation Code) | Returns status of a user's Meta data-deletion request. |

---

## PART 2 — HANDS-ON MANUAL TESTING PLAYBOOK

### Step 0 — Start All 4 Local Services (Windows PowerShell)

Open **4 separate PowerShell terminals** inside `c:\Users\anand\OneDrive\Desktop\DMRoot\dmroot-backend`:

```powershell
# Terminal 1 — PostgreSQL 18 + Redis 7
docker compose up -d
docker compose ps

# Terminal 2 — FastAPI API Server
.\.venv\Scripts\uvicorn.exe app.main:app --reload --host 0.0.0.0 --port 8000

# Terminal 3 — Celery Worker (ALL 3 queues + Windows `-P solo`!)
.\.venv\Scripts\celery.exe -A app.workers.celery_app worker -Q webhooks,automations,default -P solo -l info

# Terminal 4 — Celery Beat (scheduler)
.\.venv\Scripts\celery.exe -A app.workers.celery_app beat -l info
```

Quick health check:
```powershell
Invoke-RestMethod http://localhost:8000/health | ConvertTo-Json -Depth 5
```
Expected: `"status": "healthy"`, `"database": "ok"`, `"redis": "ok"`, `"registered_templates": 1`.

---

### Track A — Full Local API Test (Works BEFORE Meta Setup!)

Use this track to prove Auth, Billing, Templates, Automations, Quota Enforcement, and Webhook Ingestion all work on your machine!

#### 1. Register & Capture Your Access Token
```powershell
$reg = Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/v1/auth/register" `
  -ContentType "application/json" `
  -Body '{"full_name":"Test Founder","email":"founder1@dmroot.test","password":"Password123"}'

$TOKEN = $reg.data.access_token
$ORG_ID = $reg.data.user.org_id
$HEADERS = @{ Authorization = "Bearer $TOKEN" }
Write-Output "Logged in! Org ID = $ORG_ID"
```

#### 2. Verify `/auth/me` & Public Billing Plans
```powershell
Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/auth/me" | ConvertTo-Json -Depth 5

$plans = Invoke-RestMethod -Uri "http://localhost:8000/api/v1/billing/plans?currency=INR"
$starterPriceId = ($plans.data | Where-Object { $_.code -eq "starter" }).prices[0].id
Write-Output "Starter Price ID = $starterPriceId"
```

#### 3. Activate Starter Plan via Mock Checkout & Check Billing Summary
```powershell
Invoke-RestMethod -Method Post -Headers $HEADERS -Uri "http://localhost:8000/api/v1/billing/checkout" `
  -ContentType "application/json" `
  -Body (@{
    checkout_type = "subscription"
    plan_price_id = $starterPriceId
    idempotency_key = "manual-test-starter-001"
  } | ConvertTo-Json) | ConvertTo-Json -Depth 5

Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/billing/summary" | ConvertTo-Json -Depth 6
```
Expected: `status = "active"`, `ig.accounts limit = 1`, `ig.automations_active limit = 5`, `ig.dm_sent limit = 2000`, `remaining_amount = 2000`!

#### 4. List Templates & Inspect JSON Schema
```powershell
Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/automations/templates?platform=instagram" | ConvertTo-Json -Depth 8
```
Expected: Returns `comment_to_dm`, including `config_json_schema` and the explicit `unsupported` notice for `instagram.follow_gate.comment_time`!

#### 5. Test Meta Webhook Handshake (`GET /api/v1/webhooks/instagram`)
Replace `<YOUR_VERIFY_TOKEN>` with your `.env` `META_WEBHOOK_VERIFY_TOKEN`:
```powershell
Invoke-RestMethod "http://localhost:8000/api/v1/webhooks/instagram?hub.mode=subscribe&hub.verify_token=<YOUR_VERIFY_TOKEN>&hub.challenge=hello_meta_123"
```
Expected output: `hello_meta_123`!
*(And try passing a wrong token — expected `403 Verification failed`!)*

#### 6. Test Security & Validation Rules (Negative Tests!)
- Call `/api/v1/billing/summary` **without** `$HEADERS` → expect `401 UNAUTHORIZED`.
- Call `POST /api/v1/internal/admin/billing/assign` with a normal org admin token → expect `403 FORBIDDEN`.
- Try creating a Comment-to-DM automation with `"follow_cta_text": "Follow me!"` and `"follow_cta_unverified_acknowledged": false` → expect `400 Invalid automation configuration`!
- Try creating an automation with `"optional_link_url": "javascript:alert(1)"` → expect `400`!
- Try creating an automation with an unknown variable `"Hi {{secret_token}}"` → expect `400`!

---

### Track B — Live Real Instagram Comment-to-DM Test (With Meta + ngrok!)

Complete [`META_OUTSIDE_CODE_SETUP_GUIDE.md`](./META_OUTSIDE_CODE_SETUP_GUIDE.md) first, make sure ngrok + all 4 terminals are running, and then run this real E2E test:

#### 1. Get the Real Instagram OAuth URL
```powershell
$authRes = Invoke-RestMethod -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/connected-accounts/instagram/authorize?login_setup=instagram_login"
$authRes.data.authorization_url
```
Copy that URL and paste it into your browser!
- Log in as **Account A** (your Instagram Professional Tester account).
- Leave **all 3 permissions checked** and click **Allow**.
- Meta redirects to `/api/v1/connected-accounts/instagram/callback`, which encrypts & stores the token, subscribes webhooks, and redirects your browser to `http://localhost:3000/connected-accounts?status=success&connected=1`!
*(Even if you don't have a frontend running on port 3000 yet, just look at the browser address bar — seeing `?status=success&connected=1` confirms OAuth succeeded 100%!)*

#### 2. Verify Connected Account & Fetch Live Posts/Reels!
```powershell
$accounts = Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/connected-accounts"
$ACCOUNT_ID = $accounts.data[0].id
Write-Output "Connected IG Account UUID = $ACCOUNT_ID (@$($accounts.data[0].username))"

# Fetch real Reels & Posts from Instagram!
$media = Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/connected-accounts/instagram/$ACCOUNT_ID/media?limit=10"
$media.data.items | Select-Object id, media_product_type, caption | Format-Table
$MEDIA_ID = $media.data.items[0].id
```
*(Run `/media` a second time right away — check `$media.data.cached` is now `true` from Redis!)*

#### 3. Check Live Template Eligibility for That Connected Account
```powershell
Invoke-RestMethod -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/automations/templates?connected_account_id=$ACCOUNT_ID" | ConvertTo-Json -Depth 6
```
Expected: `account_eligibility.is_eligible = true` and `missing_permissions = []`!

#### 4. Create & Activate Your Live Comment-to-DM Automation!
```powershell
$autoBody = @{
  connected_account_id = $ACCOUNT_ID
  template_slug = "comment_to_dm"
  name = "Live Reel Test - PRICE"
  priority = 10
  stop_other_automations = $true
  config = @{
    media_scope = "specific_media"
    media_ids = @($MEDIA_ID)
    include_comment_replies = $false
    keyword_matching_enabled = $true
    keywords = @("PRICE", "INFO")
    match_mode = "whole_word"
    case_sensitive = $false
    normalize_text = $true
    public_reply = @{
      enabled = $true
      replies = @("Hey @{{commenter_username}}, check your DMs!")
      randomize = $false
      max_replies_per_user_per_media = 1
    }
    private_reply = @{
      enabled = $true
      text = "Hi {{commenter_username}}! Here are the details you asked for:"
      optional_link_url = "https://example.com/pricing"
    }
    action_order = @("public_comment_reply", "private_comment_reply")
    continue_on_public_reply_failure = $true
  }
} | ConvertTo-Json -Depth 10

$created = Invoke-RestMethod -Method Post -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/automations" -ContentType "application/json" -Body $autoBody
$AUTO_ID = $created.data.id
Write-Output "Created draft automation: $AUTO_ID"

# ACTIVATE IT!
Invoke-RestMethod -Method Post -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/automations/$AUTO_ID/activate" | ConvertTo-Json -Depth 6
```

#### 5. THE MOMENT OF TRUTH — Comment `"PRICE"` From Account B!
1. Open Instagram on your phone/browser logged in as **Account B** (NOT Account A!).
2. Open the exact Post/Reel (`$MEDIA_ID`) on Account A.
3. Post a comment: **`PRICE please!`**
4. Watch **all 3 places** at the same time:
   - **ngrok inspector** (`http://127.0.0.1:4040`): sees `POST /api/v1/webhooks/instagram -> 200 OK`.
   - **Celery Worker terminal**: runs `webhooks.process_event` → enqueues & runs `automations.execute_run` → `succeeded`!
   - **Instagram app (Account B)**:
     - A public reply *"Hey @accountB, check your DMs!"* appears under your comment!
     - A Private Reply DM *"Hi accountB! Here are the details you asked for: https://example.com/pricing"* lands in Account B's Inbox!

#### 6. Inspect Execution Detail, Analytics & Billing Usage!
```powershell
# List executions
$execs = Invoke-RestMethod -Headers $HEADERS -Uri "http://localhost:8000/api/v1/automations/$AUTO_ID/executions"
$EXEC_ID = $execs.data.items[0].id

# Drill into every step (keyword_check -> public_comment_reply -> private_comment_reply)
Invoke-RestMethod -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/automations/$AUTO_ID/executions/$EXEC_ID" | ConvertTo-Json -Depth 6

# Check analytics counters
Invoke-RestMethod -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/automations/$AUTO_ID/analytics" | ConvertTo-Json -Depth 5

# Check Billing Summary — verify ig.dm_sent used_amount = 1, remaining_amount = 1999!
Invoke-RestMethod -Headers $HEADERS `
  -Uri "http://localhost:8000/api/v1/billing/summary" | ConvertTo-Json -Depth 6
```

#### 7. Bonus Edge-Case Tests to Try Live!
- **Non-matching comment:** Comment `"Nice video!"` from Account B → verify NO reply, NO DM, `used_amount` stays `1`!
- **Own comment:** Comment `"PRICE"` from **Account A** → verify ignored (`webhook_events.status = 'skipped'`, `last_error = 'own_activity'`)!
- **Pause test:** Call `POST /api/v1/automations/$AUTO_ID/pause`, comment `"PRICE"` from Account B → verify NO reply/DM fires!
- **Disconnect test:** Call `POST /api/v1/connected-accounts/$ACCOUNT_ID/disconnect` → verify account becomes `disconnected` and Meta webhooks are unsubscribed!
