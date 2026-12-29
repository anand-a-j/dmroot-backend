# DMRoot System Design — Simple Beginner's Guide

> **How to read this guide:**
> You do **not** need a computer-science degree to understand DMRoot. Everything in your backend is built from simple, logical ideas. Read this once slowly, and every folder and file in your project will suddenly click together!
> *(Tip: For a quick dictionary of words like Celery, Idempotency, Row Locks, and Webhooks, also keep [`HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md`](./HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md) handy!)*

---

## 1. What Is Actually Running When You Start DMRoot?

A common beginner mistake is thinking a backend is just **one program**.
In real production SaaS apps like DMRoot, **4 separate programs** run side-by-side and talk to each other:

```text
                    Your Frontend App / Swagger UI / Meta Servers
                                         |
                                   (HTTP / HTTPS)
                                         v
                    +----------------------------------------+
                    |  1. FastAPI Web Server (uvicorn)       |
                    |  Answers API requests in milliseconds  |
                    +-----+----------------------------+-----+
                          |                            |
                     (SQL queries)               (fast cache +
                          |                      adds jobs to queue)
                          v                            v
          +---------------------------+    +---------------------------+
          |  2. PostgreSQL Database   |    |  3. Redis Memory Store    |
          |  Permanent source of truth|    |  Cache + Rate Limits +    |
          |  (25 tables on disk)      |    |  Celery Job Queues        |
          +-------------+-------------+    +-------------+-------------+
                        ^                                ^
                        |     (picks jobs from queues    |
                        |      & reads/writes DB)        |
                        +---------------+----------------+
                                        |
                    +-------------------+--------------------+
                    |  4. Celery Background System           |
                    |  - Celery Worker (runs slow Meta jobs) |
                    |  - Celery Beat   (hourly alarm clock)  |
                    +-------------------+--------------------+
                                        |
                                   (HTTPS API)
                                        v
                          Meta / Instagram Graph API
```

### Why 4 programs instead of 1?
1. **FastAPI (`uvicorn`)** only does quick work: check who you are, read/save data, answer HTTP requests fast.
2. **PostgreSQL** keeps every important fact safely on disk (users, subscriptions, DM counts, automations, execution logs). If your laptop restarts, PostgreSQL still remembers everything.
3. **Redis** lives in RAM (memory), so it is 100x faster than disk. We use it for temporary things:
   - Caching plan limits for 15 minutes (`DB 0`)
   - Counting Instagram rate limits per second/hour (`DB 0`)
   - Storing one-time Instagram OAuth login tickets for 10 minutes (`DB 0`)
   - Holding waiting Celery jobs (`DB 1`)
   - Holding Celery job metadata (`DB 2`)
   *Golden Rule:* If Redis is wiped clean right now, DMRoot does **not** lose a single customer, subscription, or DM count — everything recovers from PostgreSQL!
4. **Celery Worker + Celery Beat**:
   - **Why can't FastAPI send the Instagram DM itself?**
     Because calling Instagram's server takes 1–5 seconds (or fails and needs a retry 60 seconds later). Meanwhile, Meta demands your webhook endpoint reply `"200 OK"` in a couple of seconds or Meta stops sending you webhooks! So FastAPI saves the webhook in PostgreSQL, drops a ticket into Redis, replies `"200 OK"` instantly, and lets **Celery Worker** do the slow Instagram API calls in the background!
   - **Celery Beat** is just an alarm clock: every few minutes or once an hour, it drops scheduled maintenance tickets (refresh expiring tokens, expire old trials, requeue stuck jobs) for the worker to pick up.

---

## 2. Why Your Code Has 5 Clean Layers (The "House Rules")

Every feature in `app/` follows the exact same 5-layer pattern so your project stays easy to read even as it grows:

```text
HTTP Request  -->  1. router.py        (The Front Desk: checks URL, JSON shape, login role)
                       |
                       v
                   2. service.py       (The Brain: business rules, transactions, limits)
                       |
              +--------+--------+
              |                 |
              v                 v
     3. repository.py     4. integrations/     (External APIs: Meta, Payment Gateways)
     (Raw SQL ONLY)          (HTTP calls only)

Background    -->  5. workers/tasks/   (Thin Celery wrappers that just call service/executor!)
```

### Why never mix these layers?
- If SQL lived inside `router.py`, your Celery workers couldn't reuse it without copy-pasting!
- If Meta HTTP calls lived inside `automations/engine/executor.py`, adding WhatsApp later would force you to rewrite the whole engine!
- Because each layer has **one clear job**, you can add a whole new platform (like WhatsApp) by adding one new folder under `integrations/` and `modules/` — without touching the core!

---

## 3. The 6 Building Blocks of DMRoot (And How They Connect)

Think of DMRoot as 6 Lego blocks snapped together:

### Block 1 — Auth & Organizations (`app/modules/auth/`, `users/`, `organizations/`)
- **Multi-Tenant Design:** Every customer company is an **Organization** (`org_id`). Users belong to an organization and have a role (`admin`, `member`, or `platform_admin` for you as the DMRoot founder!).
- **Passwords:** Never stored in plain text! Hashed with **Argon2id** (intentionally slow so hackers cannot guess passwords).
- **Login Tokens:**
  - **Access Token (JWT):** Short-lived (15 min), signed with `SECRET_KEY`. Sent in header `Authorization: Bearer <token>`. On every request, `dependencies.py` checks the user in PostgreSQL so suspended accounts are blocked immediately.
  - **Refresh Token:** Long random string stored as a SHA-256 hash in `refresh_tokens`.
- **Tenant Isolation:** The API NEVER trusts `org_id` from a customer's JSON request! It always reads `current_user.org_id` from the database, and every SQL query includes `WHERE org_id = $...`.

### Block 2 — Billing & Entitlements (`app/modules/billing/`, `entitlements/`, `integrations/payments/`)
- **The Big Idea:** Split **Money** (Billing) from **Permissions** (Entitlements)!
  - **Billing** handles plans (`starter`, `pro`, `business`), prices (INR/USD), mock/manual/future payment gateways, renewals, upgrades, downgrades, cancellations, and top-up packs.
  - **Entitlements** answers simple questions for the rest of the app:
    - *"Can this org connect another Instagram account?"* (`ig.accounts`)
    - *"Can this org activate another automation?"* (`ig.automations_active`)
    - *"Does this org have DM quota left?"* (`ig.dm_sent`)
- **Why no `if plan == "pro":` anywhere?**
  Because tomorrow you might give a VIP customer 10,000 extra DMs via an **override** or sell them a **top-up pack**, or change Starter from 2,000 to 3,000 DMs in PostgreSQL — and zero application code needs to change!
- **Speed + Accuracy:** `EntitlementService` caches resolved plan limits in Redis for 15 minutes (`org:{org_id}:entitlements`), immediately deletes that cache key whenever billing changes, and falls back to PostgreSQL if Redis is ever down.

### Block 3 — Connected Accounts & Meta OAuth (`app/modules/connected_accounts/`, `integrations/instagram/oauth.py`)
- **How connecting Instagram works safely:**
  1. Org admin calls `GET /api/v1/connected-accounts/instagram/authorize`.
  2. Backend checks the `ig.accounts` plan limit, creates a random one-time `state` ticket saved in Redis for 10 minutes (links `state -> user_id + org_id`), and returns Meta's login URL.
  3. User logs into Instagram and clicks **Allow**.
  4. Meta sends the user's browser back to `GET /api/v1/connected-accounts/instagram/callback?code=...&state=...`.
  5. Backend pops `state` from Redis (deleted immediately so it can only be used once — stops CSRF/replay attacks!), exchanges `code` for a 60-day Instagram access token, **encrypts the token using Fernet (`TOKEN_ENCRYPTION_KEYS`)**, saves it to `connected_accounts` (atomically re-checking `ig.accounts` quota!), and calls Meta's `POST /{id}/subscribed_apps` so Meta starts sending comments to your server!
- **Security Rule:** Plaintext Instagram tokens are **NEVER** stored in PostgreSQL, **NEVER** stored in Redis, **NEVER** returned in API responses, and **NEVER** logged! They are decrypted in memory for 1 millisecond only when calling Meta.

### Block 4 — Templates & Automations (`app/modules/automations/`, `app/modules/instagram/`)
Understand these **3 different nouns** (this is the heart of the system design!):
1. **Template (`automation_templates`)** = The **Recipe** (built by DMRoot engineers).
   Example: `instagram / comment_to_dm`. Declares what fields are allowed (Pydantic schema), what Instagram permissions are needed, and how to compile settings into executable steps.
2. **Automation (`automations`)** = The **Customer's Saved Rule** (created by a customer from a template).
   Example: *"On my `@nike_store` account, on Reel #123, when someone comments `PRICE`, post a public reply AND send them a DM with my link."* Starts as `draft`, becomes `active` only after passing capability checks + `ig.automations_active` billing limit!
3. **Execution (`automation_executions` + `automation_step_executions`)** = **One Single Run** when a real person triggers that automation.
   Example: *"At 10:02 AM, user `1784...` commented `PRICE` on Reel #123 → Step 1 matched keyword → Step 2 posted public reply → Step 3 sent Private Reply DM → Succeeded in 840ms!"*

### Block 5 — Webhooks & Event Normalization (`app/modules/webhooks/`, `integrations/events.py`)
- Every social platform sends ugly, totally different JSON payloads.
- Our webhook pipeline turns chaos into order in 4 steps:
  1. **Verify Signature:** Checks `X-Hub-Signature-256` (HMAC-SHA256 using your App Secret). Fake requests from strangers on the internet are rejected immediately with `403`.
  2. **Save & Deduplicate:** Inserts into `webhook_events` with `UNIQUE (platform, dedupe_key)`. If Meta sends the exact same comment webhook 3 times, copies #2 and #3 are silently ignored!
  3. **Fast `200 OK`:** Enqueues `webhooks.process_event` on the `webhooks` Celery queue and immediately tells Meta `"EVENT_RECEIVED"`.
  4. **Normalize:** The worker converts Meta's raw JSON into our clean, platform-neutral `InboundEvent` object (ignoring comments posted by the business account itself!) and hands it to `AutomationExecutor`.

### Block 6 — Shared Execution Engine & Safety Nets (`app/modules/automations/engine/`)
When `AutomationExecutor` receives an `InboundEvent`:
1. **Find & Rank Active Automations:** Specific-Reel automations always beat catch-all (`all_media`) automations; higher `priority` wins ties; `stop_other_automations=True` prevents two rules from spamming the same commenter.
2. **Pre-Check Conditions:** Right Reel? Top-level comment? Matching keyword (`exact` / `contains` / `whole_word`, emoji-safe)? Non-matching comments are skipped right away so a viral Reel with 50,000 comments doesn't fill up your database!
3. **Create Idempotent Execution:** Inserts 1 row in `automation_executions` (`UNIQUE (automation_id, external_event_key)`) and enqueues `automations.execute_run` on the separate `automations` queue.
4. **Run Steps Safely:**
   - Before **every** external API call, re-checks that the automation is still `active` and the Instagram account wasn't disconnected 1 second ago.
   - **Public Reply** checks `max_replies_per_user_per_media`, picks a random variant, checks Redis rate limit, calls `POST /{comment_id}/replies`.
   - **Private Reply DM** applies **4 safety shields in exact order**:
     1. **Meta Policy Shield:** Verifies comment is within Meta's **7-day Private Reply window** and scopes are granted.
     2. **DB Uniqueness Shield:** Partial unique index `uq_step_executions_ig_private_reply_once` guarantees DMRoot can NEVER send 2 Private Replies to the same `comment_id` (Meta forbids > 1).
     3. **Redis Rate-Limit Shield:** Atomic Lua sliding-window caps sends at 90% of Meta's 750/hr limit — if busy, retries politely later instead of getting banned!
     4. **Atomic Billing Quota Shield (Hotel Deposit Pattern):**
        - **Reserve** 1 DM in PostgreSQL (`reserved_amount += 1`) before calling Meta.
        - Meta says **Success** → **Commit** (`reserved -= 1`, `used += 1`).
        - Meta says **Definitive Error** (bad permission / closed window / 429) → **Release** (`reserved -= 1`, customer pays 0!).
        - Network **Timeout / 5xx** (maybe Meta sent it, maybe not!) → **Retain** reservation & mark step `needs_attention`! Never blindly retry and spam the user twice!

---

## 4. The Full Customer Journey (Everything Working Together!)

```text
[1] Customer signs up        POST /api/v1/auth/register
       -> Creates Organization + Admin User + JWT Token

[2] Customer picks a plan    GET  /api/v1/billing/plans
                             POST /api/v1/billing/checkout (mock in dev / manual in prod MVP)
       -> Creates active org_subscription (e.g. Starter: 1 IG account, 5 automations, 2,000 DMs)

[3] Customer connects IG     GET  /api/v1/connected-accounts/instagram/authorize
       -> Browser logs into Meta -> Meta calls /callback
       -> Saves encrypted token + subscribes Meta webhooks (`webhook_subscribed_at = NOW()`)

[4] Customer picks a Reel    GET  /api/v1/connected-accounts/instagram/{account_id}/media
       -> Fetches live Reels/Posts from Meta (cached 5 min in Redis)

[5] Customer builds rule     GET  /api/v1/automations/templates?connected_account_id=...
                             POST /api/v1/automations                (saves draft)
                             POST /api/v1/automations/{id}/activate  (checks scopes + quota -> ACTIVE!)

[6] Stranger comments "PRICE" on that Reel!
       -> Meta POSTs to /api/v1/webhooks/instagram
       -> FastAPI verifies signature -> saves webhook_events -> queues `webhooks` -> replies 200 OK
       -> Celery Worker normalizes event -> matches automation -> queues `automations`
       -> Celery Worker sends Public Comment Reply + Reserves 1 DM + sends Private Reply + Commits 1 DM!

[7] Customer checks results  GET  /api/v1/automations/{id}/executions
                             GET  /api/v1/automations/{id}/analytics
                             GET  /api/v1/billing/summary   (1,999 DMs remaining!)
```

---

## 5. Development vs. Production — What Changes and Why?

| Area | Development (Your Laptop) | Production (Real Customers) |
|---|---|---|
| `APP_ENV` & `DEBUG` | `development`, `DEBUG=true` | `production`, `DEBUG=false` (enforced at boot!) |
| Swagger Docs (`/docs`) | Enabled at `http://localhost:8000/docs` | **Automatically disabled** (`docs_url=None`) so attackers can't browse your endpoints |
| Logs (`logging.py`) | Human-readable text lines | Structured **JSON logs** (for Datadog/CloudWatch) with `RedactingFilter` scrubbing tokens |
| URLs & HTTPS | `http://localhost:8000` (or `ngrok` HTTPS for Meta testing) | **Strict HTTPS required** for OAuth redirect, public API base, frontend, and CORS |
| Encryption Keys | Still needed to test IG connect (`TOKEN_ENCRYPTION_KEYS`) | **Mandatory at startup**; must never match `SECRET_KEY`; fresh keys separate from dev! |
| Billing Provider | `PAYMENT_PROVIDER=mock` (instant simulated checkout) | `PAYMENT_PROVIDER=manual` (for beta clients) or future Razorpay/Stripe; `mock` blocked by default |
| Celery Worker Pool | `-P solo` (required on Windows) | Linux containers with default `prefork` (multiple parallel worker processes) |
| Meta App Mode | **Development Mode** (only added Instagram Testers work) | **Live Mode** (requires Meta App Review + Privacy Policy + Data Deletion URL) |

---

## 6. Mental Checklist for Debugging Anything Later

When something doesn't happen as expected, trace it in this exact 4-step order:

1. **Did FastAPI receive the request?** Check your `uvicorn` terminal (every request has a `X-Request-ID` and status code).
2. **Did PostgreSQL record it?** Check `webhook_events`, `automation_executions`, `automation_step_executions`, and `usage_events`.
3. **Is Celery running ALL 3 queues?** Make sure your worker command includes `-Q webhooks,automations,default`! If you forgot `automations`, rows stay stuck in `automation_executions.status = 'pending'`.
4. **Did both FastAPI AND Celery call `register_instagram_plugin()`?** If FastAPI didn't, `/templates` returns `[]`. If Celery didn't, `webhook_events` become `processed` with zero rows in `automation_executions`!
