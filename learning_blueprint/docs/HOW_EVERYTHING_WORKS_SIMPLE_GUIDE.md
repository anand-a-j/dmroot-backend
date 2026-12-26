# How DMRoot Works — Simple Plain-English Guide

> **Who is this for?**
> You! If backend words like *Celery*, *Idempotency*, *Tenant Isolation*, *Row Locking*, or *Webhooks* feel confusing, read this guide from top to bottom. No complicated textbook words—just simple English and everyday examples.

---

## 1. The Restaurant Analogy (Whole System in 1 Minute)

Imagine DMRoot is a busy restaurant:

| Backend Piece | Restaurant Equivalent | What It Actually Does in DMRoot |
|---|---|---|
| **FastAPI (`router.py`)** | **The Waiter** | Takes requests from your frontend app or Meta, checks who is asking, and passes the order to the kitchen. Never cooks food itself. |
| **Service (`service.py`)** | **The Head Chef** | Holds all the business rules ("Does this customer have an active plan? Are they allowed to activate another automation?"). |
| **Repository (`repository.py`)** | **The Storeroom Clerk** | The ONLY person allowed to read or write SQL inside PostgreSQL. |
| **PostgreSQL** | **The Permanent Ledger Book** | Our single source of truth. Even if servers restart, everything saved in PostgreSQL is safe forever. |
| **Redis** | **The Fast Whiteboard** | Super-fast temporary memory used for caching plan limits (so we don't hit PostgreSQL every millisecond), rate-limiting counters, and holding Celery's job queue. If wiped, everything recovers from PostgreSQL. |
| **Celery Queue** | **The Order Ticket Rail** | Holds background jobs waiting to be done so the waiter (FastAPI) can answer `"200 OK"` right away instead of making Meta wait. |
| **Celery Worker** | **The Line Cooks** | Background processes that pick tickets off the rail and do the slow work (calling Instagram's API to post replies and send DMs). |
| **Celery Beat** | **The Kitchen Alarm Clock** | Automatically drops scheduled tickets onto the rail every few minutes or every hour (refresh tokens, expire old subscriptions, clean stuck jobs, fix usage drift). |

---

## 2. Story Time: What Happens When Someone Comments `"PRICE"` on an Instagram Reel?

Let's follow **one single comment** from start to finish!

```text
Step 1: A viewer comments "PRICE" on your customer's Instagram Reel.
   |
Step 2: Meta sends an HTTP POST ("Webhook") to your FastAPI server:
        POST /api/v1/webhooks/instagram
   |
Step 3: FastAPI checks the secret HMAC signature ("Did this REALLY come from Meta?").
        Then it saves the event into PostgreSQL (`webhook_events`) and drops
        a ticket onto the `webhooks` Celery queue, and IMMEDIATELY replies "200 OK" to Meta.
        (Why so fast? If you make Meta wait too long, Meta stops sending you webhooks!)
   |
Step 4: A Celery Worker picks up the ticket (`webhooks.process_event`):
        - Checks that the Instagram account is still active.
        - Ignores it if the comment was written by the business account itself.
        - Converts Meta's messy JSON into our clean `InboundEvent` object.
        - Hands `InboundEvent` to our shared `AutomationExecutor`.
   |
Step 5: `AutomationExecutor` checks which active automations belong to that Instagram account:
        - Sorts specific-Reel rules first, then higher priority first.
        - Checks conditions: Right Reel? Top-level comment? Does "PRICE" match the keyword?
        - If YES: saves ONE row in `automation_executions` (duplicates are blocked automatically!)
          and drops a ticket onto the `automations` Celery queue.
   |
Step 6: A Celery Worker picks up `automations.execute_run(execution_id)`:
        - Double-checks the automation wasn't paused and the account wasn't disconnected 1 second ago!
        - Runs Step A (Public Comment Reply, if turned on):
            * Checks rate limit in Redis.
            * Calls Instagram: POST /{comment_id}/replies
            * Saves Instagram's reply ID in `automation_step_executions`.
        - Runs Step B (Private Reply DM, if turned on):
            * Checks Meta's 7-day rule (comments older than 7 days cannot get a Private Reply).
            * Checks Instagram's 750/hour rate limit in Redis.
            * RESERVES 1 DM from the customer's billing quota (`ig.dm_sent`) in PostgreSQL!
            * Calls Instagram: POST /{ig_id}/messages with `comment_id`.
            * If Meta says YES -> COMMITS the 1 DM (used_amount goes up by 1).
            * If Meta says NO (definitive error) -> RELEASES the 1 DM (customer isn't charged!).
            * If the internet cuts out mid-call -> KEEPS the reservation and marks the step
              `needs_attention` (so we don't accidentally send the user 2 identical DMs!).
   |
Step 7: The customer opens the DMRoot dashboard:
        - `GET /api/v1/automations/{id}/executions` shows "Succeeded", duration, and reply IDs.
        - `GET /api/v1/billing/summary` shows 1,999 DMs left out of 2,000.
```

---

## 3. Simple Glossary of Backend Terms You See in DMRoot

### 1. Celery, Queue, Worker, and Celery Beat
- **Why do we need Celery at all?**
  Web servers (FastAPI) should reply in under 200 milliseconds. Talking to Meta's API can take 2–10 seconds (or fail and need a retry 60 seconds later). Celery moves slow work out of FastAPI into separate background processes.
- **Queue**: A waiting line inside Redis. We use **3 queues**:
  - `webhooks` (fast incoming Meta events)
  - `automations` (sending replies & DMs)
  - `default` (billing jobs & token refreshes)
  Keeping them separate means a huge flood of outgoing DMs can never block incoming webhooks!
- **Worker**: The Python process running `celery worker`. It grabs jobs off the queues and runs your Python functions. *(On Windows, we pass `-P solo` because Windows doesn't support Linux `fork()`.)*
- **Celery Beat**: A tiny scheduler process (`celery beat`). It doesn't run jobs itself—it just says *"Hey, it's the top of the hour! Put `billing.expire_subscriptions` into the queue!"* You must only ever run **ONE** Celery Beat process so jobs aren't scheduled twice.

### 2. Tenant Isolation (`org_id`)
- DMRoot is **multi-tenant**: hundreds of different companies ("organizations" / "tenants") share one database.
- **Tenant Isolation** means Company A can **NEVER** see, edit, delete, or trigger Company B's data—even if a hacker tries guessing Company B's UUID in an API request!
- How DMRoot enforces it in **3 layers**:
  1. Every API route gets `org_id` from the logged-in user's database record (`CurrentUser`), NEVER from the JSON request body.
  2. Every SQL `SELECT`, `UPDATE`, and `DELETE` includes `WHERE ... AND org_id = $2`.
  3. Composite Foreign Keys in PostgreSQL make it physically impossible to link Org B's automation to Org A's Instagram account.

### 3. Idempotency ("Doing It Twice Has the Same Result as Doing It Once")
- On the internet, things happen twice **all the time**:
  - A user double-clicks the "Pay" button.
  - Meta doesn't hear our `"200 OK"` fast enough and sends the exact same comment webhook 3 times.
  - A Celery worker crashes and retries the same job.
- **Idempotency** means our code recognizes repeats using a unique key (`idempotency_key` or `dedupe_key`) and says *"Oh, I already processed this exact request—I'll just return the original result without charging again or sending a second DM!"*
- Examples in DMRoot:
  - `webhook_events`: `UNIQUE (platform, dedupe_key)` drops duplicate Meta webhooks.
  - `automation_executions`: `UNIQUE (automation_id, external_event_key)` stops duplicate automation runs.
  - `usage_events`: `UNIQUE (org_id, idempotency_key)` stops double-counting a DM.
  - `topup_purchases`: `UNIQUE (org_id, idempotency_key)` stops double-granting extra DM packs.

### 4. Database Transaction (`BEGIN` / `COMMIT` / `ROLLBACK`)
- Think of a transaction as sealing multiple SQL changes inside one envelope: **either ALL of them succeed together, or NONE of them happen**.
- Example: When someone registers (`auth/service.py`), we create an `organization`, create a `user`, and create a `refresh_token` inside `async with transaction() as conn:`. If creating the token fails, PostgreSQL rolls back the user and organization too—no half-broken data is ever left behind!
- **Golden rule you learned in Phase 0**: Inside `async with transaction() as conn:`, ALWAYS pass `conn` (never `get_pool()`) to your repository functions!

### 5. Race Condition & Locking (`FOR UPDATE` and Advisory Locks)
- **Race condition**: Imagine a customer has **1 DM left** on their plan, and 2 people comment `"PRICE"` at the exact same millisecond. Two Celery workers run at the same time:
  - Without locking: Worker 1 checks *"1 left? Yes!"*, Worker 2 checks *"1 left? Yes!"* → BOTH send DMs → customer used 2 DMs when they only paid for 1!
- **Row Lock (`SELECT ... FOR UPDATE`)**: Worker 1 puts a temporary lock on the `usage_periods` row. Worker 2 waits politely in line for a few milliseconds until Worker 1 commits. When Worker 2's turn arrives, it sees **0 left** and stops cleanly!
- **Advisory Lock (`pg_advisory_xact_lock`)**: Used when counting rows (like *"how many active automations does this org have?"*). There's no single counter row to lock, so we grab a virtual named lock for `(org_id, "ig.automations_active")` inside the transaction. PostgreSQL unlocks it automatically the instant the transaction commits or rolls back!

### 6. Reserve → Commit / Release / Retain (The Hotel Deposit Pattern)
- Sending a DM involves an outside server (Meta) that might fail or time out.
- Just like a hotel puts a **hold (reservation)** on your credit card before handing you the room key:
  1. **Reserve**: Lock 1 DM in `reserved_amount` inside PostgreSQL *before* calling Meta.
  2. **Commit**: Meta confirms the DM was accepted → move 1 from `reserved_amount` to `used_amount`.
  3. **Release**: Meta clearly rejects it (e.g., user disabled DMs) → subtract 1 from `reserved_amount` (0 cost to customer!).
  4. **Retain (`needs_attention`)**: Network timed out—we don't know if Meta sent it or not! Keep the 1 DM in `reserved_amount` and DO NOT blindly send a second DM.

### 7. Billing vs. Entitlements
- **Billing (`app/modules/billing/`)** = *How money enters*: Plans, INR/USD prices, mock/future Razorpay/Stripe payments, renewals, cancellations, refunds.
- **Entitlements (`app/modules/entitlements/`)** = *What the org is allowed to do*: Feature limits (`ig.accounts`, `ig.automations_active`, `ig.dm_sent`, `wa.enabled`).
- **Why separate them?** Application code NEVER says `if plan == "pro"`. Instead it asks `EntitlementService`: *"Does this org have quota for `ig.dm_sent`?"* That way you can give an enterprise client custom overrides, promo top-ups, or new plans without ever editing your Instagram or WhatsApp code!

### 8. Webhook & HMAC Signature
- **Webhook**: Instead of DMRoot asking Meta every second *"Any new comments?"*, Meta sends an HTTP `POST` straight to DMRoot the moment a comment happens.
- **HMAC Signature (`X-Hub-Signature-256`)**: Anyone on the internet could send a fake `POST` to `/api/v1/webhooks/instagram`. Meta signs the exact raw request bytes using your secret `APP_SECRET`. We compute the same hash and compare with `hmac.compare_digest` (constant-time comparison that prevents timing attacks). If it doesn't match → reject with `403`!

### 9. Composite Foreign Key & Partial Unique Index
- **Composite Foreign Key**: A foreign key covering **multiple columns together** (e.g., `(connected_account_id, org_id, platform)`). It guarantees all 3 columns match one real row in `connected_accounts`—not just the ID!
- **Partial Unique Index**: A uniqueness rule that applies **only to rows matching a `WHERE` filter**!
  - Example 1 (`org_subscriptions`): `UNIQUE (org_id) WHERE status IN ('trialing', 'active', 'past_due')` → an org can have 10 historical `canceled`/`expired` subscriptions, but **at most ONE current subscription**!
  - Example 2 (`automation_step_executions`): `UNIQUE (connected_account_id, external_target_id) WHERE action_type = 'instagram.private_comment_reply' AND status IN ('running', 'succeeded', 'needs_attention')` → enforces Meta's strict **1 Private Reply per comment** rule right inside PostgreSQL!

### 10. Quick Definitions of Other Common Terms
- **Pydantic**: Validates incoming JSON (types, min/max lengths, allowed values) and blocks extra/tampered fields (`extra="forbid"`).
- **`async` / `await`**: Lets Python handle hundreds of slow network/DB calls at the same time on one thread without freezing while waiting for PostgreSQL or Meta to reply.
- **Fernet Encryption**: Symmetric encryption (`app/core/security.py`) used to scramble Instagram access tokens before saving them in PostgreSQL. Even if someone steals a database backup, they cannot read the tokens without `TOKEN_ENCRYPTION_KEYS`.
- **Rate Limiting**: Stopping your server from calling Meta too fast (e.g., Meta caps Instagram Private Replies at **750/hour** per account). We use a Redis sliding window set to 90% (675/hr) so we slow down smoothly via Celery retry instead of getting banned!
- **Soft Delete (`deleted_at`)**: Instead of running `DELETE FROM automations`, we set `deleted_at = NOW()` and `status = 'archived'`. That preserves past execution analytics and audit history safely!
- **Dead-Letter (`dead` status)**: When a webhook fails all 4 retry attempts (or hits a permanent unfixable error), we stop retrying and mark it `dead` so it doesn't loop forever wasting CPU.

---

## 4. "Where Do I Look?" Debugging Cheat Sheet

| If you want to check... | Look in this folder / file |
|---|---|
| Login, JWT tokens, user roles (`platform_admin`, `admin`, `member`) | `app/modules/auth/` |
| Plans, checkout, upgrades, downgrades, cancellations, top-ups | `app/modules/billing/` & `app/integrations/payments/` |
| Feature limits, overrides, DM quota reserve/commit/release | `app/modules/entitlements/` |
| Instagram OAuth connect, encrypted tokens, token refresh | `app/modules/connected_accounts/` |
| Incoming Meta webhooks, signature checks, event deduplication | `app/modules/webhooks/` |
| Shared automation CRUD, templates, conditions, step runner, history | `app/modules/automations/` |
| Instagram media picker, IG policy/scopes, Public & Private Reply actions | `app/modules/instagram/` & `app/integrations/instagram/` |
| Background jobs & scheduled timers | `app/workers/celery_app.py` & `app/workers/tasks/` |
| Database tables & seed data | `database/migrations/` (`0001`–`0025`) |
