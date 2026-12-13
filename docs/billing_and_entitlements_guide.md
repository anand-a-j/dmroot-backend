# DMRoot — Subscription, Billing & Entitlement System
## Architecture, Codebase Review & Implementation Guide (MVP v2)

> A plain-language + engineering-grade blueprint aligned with the current DMRoot backend (`FastAPI` · `PostgreSQL 18` · `asyncpg` raw SQL · `Redis` · `Celery` / `Celery Beat`).
>
> Read **Sections 1–3** first to understand how the whole system fits into the existing codebase. Use **Sections 4–12** as the exact implementation reference for each phase.

---

## 1. Plain-Language Overview (How Everything Fits Together)

DMRoot separates **money & billing** from **feature access & quotas** into two distinct modules:

1. **`app/modules/billing/` (Money & Subscriptions)**
   Manages plans, multi-currency prices (INR/USD), subscriptions, upgrades, downgrades, cancellations, top-up purchases, payment providers (`mock`, `manual`, future Razorpay/Stripe/Paddle/Dodo), and billing webhooks.
2. **`app/modules/entitlements/` (Permissions & Usage Quotas)**
   Answers one question for the rest of DMRoot: *"Is organization `org_id` allowed to use feature `X`, and how much quota do they have left?"*
   No router, service, or Celery worker ever checks `if plan == "pro"` or talks to a payment provider. Everything asks `EntitlementService` using feature codes like `ig.accounts`, `ig.automations_active`, `ig.dm_sent`, `ig.remove_branding`, or future `wa.enabled`.

```mermaid
flowchart LR
    Client["Frontend / Client"] --> API["FastAPI Routers\n(/api/v1/billing, /connected-accounts, /automations)"]
    Admin["Platform Admin"] --> InternalAPI["Internal Admin Router\n(/api/v1/internal/admin/billing/assign)"]
    Gateway["Payment Gateway\n(Mock now, Razorpay/Stripe later)"] --> WebhookAPI["POST /api/v1/billing/webhooks/{provider}"]

    API --> BillingSvc["BillingService\n(Subscription State Machine)"]
    InternalAPI --> BillingSvc
    WebhookAPI --> BillingSvc
    BillingSvc --> Provider["PaymentProvider Interface\n(MockPaymentProvider / Manual)"]

    API --> EntDeps["Entitlement Dependencies\n(require_active_subscription, require_feature, require_quota)"]
    EntDeps --> EntSvc["EntitlementService\n(Resolution + Atomic Reservations)"]

    CeleryWorker["Celery Workers\n(DM Dispatch)"] --> EntSvc
    CeleryBeat["Celery Beat\n(billing_tasks.py)"] --> BillingSvc
    CeleryBeat --> EntSvc

    BillingSvc --> PG[("PostgreSQL 18\n(Single Source of Truth)")]
    EntSvc --> PG
    EntSvc <--> Redis[("Redis\n(Cache Only — Safe DB Fallback)")]
    BillingSvc -. "Invalidate cache\nafter DB commit" .-> Redis
```

### Core Guarantees

- **PostgreSQL is the single source of truth.** Redis only caches resolved entitlements (15-min TTL + immediate invalidation on state change). If Redis goes down, requests safely fall back to PostgreSQL—never granting unlimited access.
- **No check-then-increment races.** Metered usage (`ig.dm_sent`) uses atomic PostgreSQL transactions (`reserve` → send DM → `commit` or `release`). Static limits (`ig.accounts`, `ig.automations_active`) lock per `(org_id, feature_code)` inside the resource-creation transaction.
- **Channel-agnostic forever.** Adding WhatsApp or AI agents later only requires inserting new rows into `features` and `plan_entitlements`—zero schema redesign.

---

## 2. Current Codebase Review & Alignment Audit

Before implementing Phase 1, the existing codebase was audited so every new module follows DMRoot's real conventions and no pre-existing bug breaks billing integration.

### 2.1 Existing Patterns We Must Stay Aligned With

| Area | Current Codebase Pattern | How Billing/Entitlements Aligns |
|---|---|---|
| **Tenant ID** | Every tenant table uses `org_id UUID NOT NULL REFERENCES organizations(id)` (`0003`–`0006`) | Use `org_id` everywhere (note: `db_doc.md` mentions `workspace_id`, but all real migrations and code use `org_id` + `organizations`) |
| **DB Access** | `app/core/database.py`: `DBExecutor = asyncpg.Pool \| asyncpg.Connection`, `get_pool()`, `async with transaction() as conn:` | Repositories accept `db: DBExecutor`, execute parameterized raw SQL (`$1, $2...`) only; services own `transaction()` |
| **Migrations** | `database/migrate.py`: plain `.sql` files `NNNN_<module>_<description>.sql`, SHA-256 checksums, advisory lock, forward-only `up`/`status`. Highest existing: `0007` | Billing migrations start at `0008_...`; reuse `set_updated_at()` from `0001_common_create_functions.sql`; use `UUID` PKs (`DEFAULT gen_random_uuid()`), `TIMESTAMPTZ`, `VARCHAR + CHECK` |
| **Roles** | `app/core/enum/user_role.py`: `platform_admin`, `admin`, `member`; dependencies in `app/modules/auth/dependencies.py` | `member`/`admin` → `/summary`; `admin` → `/checkout`, `/downgrade`, `/cancel`; `platform_admin` → `/internal/admin/billing/assign` |
| **API Responses** | `app/core/responses.py`: `success_response(data, message)` & `error_response(...)`; `app/core/exceptions.py` (`AppException`) | Every billing/entitlement endpoint uses `success_response()` and raises `AppException` subclasses |
| **API Routing** | `app/main.py` → `app/api/router.py` (`/api/v1`) → `app/api/v1/router.py` | Mount `billing_router`, `internal_billing_router` (and existing `connected_accounts` / `webhooks` routers) in `app/api/v1/router.py` |
| **Redis** | `app/core/redis.py`: `get_redis()` (sync function returning async `redis.asyncio.Redis`), `close_redis()` | Use `get_redis()` with `try/except RedisError` fallback to PostgreSQL; call `close_redis()` in `app/main.py` lifespan shutdown |
| **Celery Workers** | `app/workers/celery_app.py` + `app/workers/runtime.py` (`run_async(coro)` on persistent per-process loop) | Create thin wrappers in `app/workers/tasks/billing_tasks.py` calling `run_async(...)` and register in `celery_app.py` |
| **Meta Error Typing** | `app/integrations/meta/errors.py` distinguishes permanent vs rate-limit vs transport/5xx errors | Maps directly to DM reservation outcomes: confirmed → `commit`, definitive failure → `release`, transport/5xx → `retain` |

### 2.2 Pre-Existing Blockers & Bugs Found During Review

These existing issues directly affect billing/entitlements integration and should be fixed in a small **Phase 0 (Pre-Requisite Fixes)** or right before the phase that hits them:

#### Blockers Directly Impacting Billing & Entitlements

1. **`platform_admin` (superadmin) cannot log in or call authenticated endpoints**
   - `scripts/create_platform_admin.py` creates `platform_admin` users with `org_id = NULL`.
   - `app/modules/auth/service.py` (lines 107–108) blocks login when `user["org_id"] is None`.
   - `app/modules/auth/dependencies.py` (lines 72–73) blocks every request when `user.org_status != "active"` (which is `None` for `platform_admin` because of the `LEFT JOIN organizations`).
   - **Fix required before Phase 4**: Allow `role == UserRole.PLATFORM_ADMIN` to log in and pass `get_current_active_user` without an `org_id`, while strictly keeping `org_id` + `org_status == "active"` mandatory for `admin` and `member`. Add a helper dependency `require_org_user` that guarantees `user.org_id is not None`.
2. **Celery worker runtime startup crash & task path mismatch**
   - `app/workers/runtime.py` (line 38) calls `await core_redis.get_redis()`, but `get_redis()` is a synchronous function (`def`), which raises `TypeError` on the first worker task.
   - `app/workers/celery_app.py` (lines 29–32) includes `app.workers.tasks.webhook_tasks` and `app.workers.tasks.token_tasks`, which do not exist yet (actual files are currently at `app/modules/webhooks/webhook_tasks.py` and `app/modules/connected_accounts/token_task.py`), and `import app.workers.runtime` is commented out on line 72.
   - **Fix required before Phase 6**: Fix `runtime.py`, uncomment `import app.workers.runtime` (or wire signal safely), and align `include` paths when adding `app.workers.tasks.billing_tasks`.
3. **No `automations` module or DM dispatch worker exists yet**
   - `app/modules/webhooks/dispatcher.py` has an empty handler registry (`_handlers = []`) waiting for the future automation engine. There is no `automations` table or router yet.
   - **Impact on Phase 5**: We can wire `ig.accounts` directly into `connected_accounts`, and build clean, tested entitlement hooks (`enforce_active_automation_limit`, `dispatch_dm_with_reservation`) ready to plug straight into the automation module when it is built.
4. **Routers & lifespan not fully wired**
   - `app/api/v1/router.py` currently only includes `auth_router`. `connected_accounts/router.py` is commented out; `oauth_router.py` and `webhooks/router.py` are not yet mounted.
   - `app/main.py` `lifespan` does not call `await close_redis()` on shutdown.
5. **Missing dependencies in `requirements.txt` and `.venv`**
   - `redis`, `PyJWT`, `argon2-cffi`, `cryptography`, `email-validator`, and `pytest-asyncio` are imported by app code or needed for async tests, yet are missing from `requirements.txt` (and several are missing from `.venv`). `asyncpg` and `celery` are installed in `.venv` but missing from `requirements.txt`.

#### Other Bugs Found in Existing Instagram/Webhook Code (Fix Before/During Phase 5)

- `app/core/security.py` (line 152): `.decode("uft-8")` typo instead of `"utf-8"` breaks `decrypt_token()`.
- `app/core/mappers.py` (lines 14–18): `record_to_dict()` runs `json.loads()` on *every* `str` column, silently turning numeric strings like `"12345"` into `int` or `"true"` into `bool`. **Do not use `record_to_dict()` in billing/entitlement repositories**—parse explicit JSONB columns only!
- `app/modules/connected_accounts/providers/instagram/oauth_router.py`: imports `HTTPException` from `http.client` instead of `fastapi`, allows any member (`CurrentUserDep`) instead of `require_admin`, and raises non-`AppException` `LoginSetupUnavailable` (causes HTTP 500).
- `app/modules/connected_accounts/providers/instagram/oauth_service.py`: unbound `candidates` when `requested is not None` (lines 74–80); `json.load(raw)` instead of `json.loads(raw)` (line 130); missing `else: failed += 1` branch (lines 170–172); acquires `conn` then passes pool `db=db` (lines 206–219); `async with db:` closes the global pool during `_rollback` (line 239).
- `app/modules/connected_accounts/repository.py`: `insert_connected_account()` has a trailing comma after `status,`, passes 7 arguments for 8 placeholders, and omits `access_token_encrypted` (violates `connected_accounts_state_check`). `mark_expired()` has a trailing comma in `RETURNING {_COLUMNS},`.
- `app/modules/webhooks/service.py` & `repository.py` & `processing.py`: opens transactions on `conn` then passes `db=get_pool()`; `len(row)` instead of `len(rows)` (line 189); SQL typos `processsed_at` and extra `)` in `list_stale`; `processing.py` passes `connected_account_id` to `find_active_account` and compares a `Record` to `"active"`.

---

## 3. Target Folder & File Map

Everything follows DMRoot's existing layered structure: **Router (HTTP) → Service (Business Logic & Transactions) → Repository (Parameterized Raw SQL)**.

```text
database/migrations/
  0008_billing_create_features.sql
  0009_billing_create_plans.sql
  0010_billing_create_plan_prices.sql
  0011_billing_create_plan_entitlements.sql
  0012_billing_create_org_subscriptions.sql
  0013_billing_create_org_entitlement_overrides.sql
  0014_billing_create_usage_periods.sql
  0015_billing_create_usage_events.sql
  0016_billing_create_billing_webhook_events.sql
  0017_billing_create_topup_products.sql
  0018_billing_create_topup_purchases.sql
  0019_billing_seed_initial_data.sql

app/
  core/
    config.py                      # Add PAYMENT_PROVIDER, BILLING_GRACE_PERIOD_DAYS, cache/retry settings
    exceptions.py                  # Add Billing/Entitlement AppException subclasses
    enum/
      billing.py                   # StrEnums: FeatureType, SubscriptionStatus, OverrideType, etc.

  integrations/
    payments/
      __init__.py
      base.py                      # Abstract PaymentProvider + NormalizedBillingEvent + CheckoutResult
      mock_provider.py             # MockPaymentProvider (PAYMENT_PROVIDER=mock)
      manual_provider.py           # ManualPaymentProvider (admin-assigned plans & overrides)
      registry.py                  # Provider factory/lookup by provider name

  modules/
    entitlements/
      __init__.py
      schemas.py                   # ResolvedEntitlement, UsageReservationResult, BillingSummaryResponse
      repository.py                # Raw SQL for subscriptions read, plan entitlements, overrides, usage_periods, usage_events
      cache.py                     # Redis org:{org_id}:entitlements read/write/invalidate with safe DB fallback
      service.py                   # EntitlementService (resolution, atomic reserve/commit/release, static limits, reconciliation)
      dependencies.py              # require_active_subscription, require_feature, require_quota

    billing/
      __init__.py
      schemas.py                   # PlanResponse, CheckoutRequest/Response, DowngradeRequest, CancelResponse, AdminAssignRequest
      repository.py                # Raw SQL for plans, prices, org_subscriptions, overrides write, webhooks, topups
      service.py                   # BillingService (centralized subscription state machine, checkout, webhooks, topups, admin assign)
      router.py                    # Public/org endpoints (/api/v1/billing/*)
      admin_router.py              # Superadmin-only endpoints (/api/v1/internal/admin/billing/*)

  workers/
    celery_app.py                  # Include billing_tasks + Beat schedule
    tasks/
      __init__.py
      billing_tasks.py             # Thin Celery wrappers calling run_async(billing/entitlement services)

tests/
  conftest.py                      # Async DB pool, transactional test cleanup, fake/real Redis helpers
  unit/                            # Resolution math, override precedence, state machine transitions, mock provider
  integration/                     # DB constraints, concurrency races, atomic reservations, reconciliation, Celery jobs
  api/                             # Endpoint contracts, RBAC, tenant isolation, webhook security, admin assignment
```

---

## 4. Database Schema Design (11 Tables)

### 4.1 Entity Relationship Diagram

```mermaid
erDiagram
    organizations ||--o{ org_subscriptions : "has history (1 current)"
    organizations ||--o{ org_entitlement_overrides : "has custom grants"
    organizations ||--o{ usage_periods : "tracks cycle totals"
    organizations ||--o{ usage_events : "records usage ledger"
    organizations ||--o{ topup_purchases : "buys packs"

    features ||--o{ plan_entitlements : "default limit per plan"
    features ||--o{ org_entitlement_overrides : "overridden per org"
    features ||--o{ usage_periods : "metered aggregate"
    features ||--o{ usage_events : "metered ledger"
    features ||--o{ topup_products : "top-up target"

    plans ||--o{ plan_prices : "multi-currency prices"
    plans ||--o{ plan_entitlements : "feature matrix"
    plans ||--o{ org_subscriptions : "current or pending plan"

    plan_prices ||--o{ org_subscriptions : "current or pending price"
    topup_products ||--o{ topup_purchases : "purchased as"
```

### 4.2 Conventions Applied Across All 11 Tables

- **IDs**: `UUID PRIMARY KEY DEFAULT gen_random_uuid()` (except `features`, whose PK is `code VARCHAR(100)`).
- **Money**: `BIGINT` stored in **smallest currency unit** (INR paise: ₹999 = `99900`; USD cents: $19 = `1900`). Never `FLOAT`.
- **Currencies**: `VARCHAR(3)` uppercase ISO-4217, `CHECK (currency IN ('INR', 'USD'))`.
- **Enums**: `VARCHAR + CHECK` constraints (matches existing migrations; avoids painful Postgres `ENUM` migrations).
- **Timestamps**: `TIMESTAMPTZ NOT NULL DEFAULT NOW()` with `BEFORE UPDATE` trigger calling `set_updated_at()`.
- **Tenant Isolation**: Every org-owned table has `org_id UUID NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT` (preserves billing history; never silently cascades away financial records) plus composite indexes starting with `org_id`.

### 4.3 Table-by-Table Specification & Integrity Constraints

| # | Table | Key Columns | Critical Constraints & Indexes |
|---|---|---|---|
| 1 | `features` | `code` (PK), `name`, `description`, `feature_type`, `reset_interval`, `created_at`, `updated_at` | `CHECK (feature_type IN ('boolean', 'static_limit', 'metered'))`; `CHECK (reset_interval IS NULL OR reset_interval IN ('billing_cycle'))`; `CHECK (feature_type = 'metered' OR reset_interval IS NULL)` |
| 2 | `plans` | `id` (PK), `code` (UQ), `name`, `description`, `is_public`, `is_active`, `created_at`, `updated_at` | `UNIQUE (code)`; `CHECK (length(btrim(code)) > 0)`; index on `(is_public, is_active)` |
| 3 | `plan_prices` | `id` (PK), `plan_id` (FK→`plans`), `currency`, `amount`, `billing_interval`, `provider`, `provider_price_id`, `is_active`, `created_at`, `updated_at` | `CHECK (amount >= 0)`; `CHECK (currency IN ('INR', 'USD'))`; `CHECK (billing_interval IN ('monthly', 'yearly', 'custom'))`; `CHECK (provider IN ('manual', 'mock', 'razorpay', 'dodo', 'paddle', 'stripe'))`; **`UNIQUE (id, plan_id)`** (enables composite FK from `org_subscriptions`); partial unique `(provider, provider_price_id) WHERE provider_price_id IS NOT NULL`; partial unique `(plan_id, currency, billing_interval, provider) WHERE is_active = TRUE` |
| 4 | `plan_entitlements` | `id` (PK), `plan_id` (FK→`plans`), `feature_code` (FK→`features`), `limit_value` (`BIGINT` nullable), `created_at`, `updated_at` | `UNIQUE (plan_id, feature_code)`; `CHECK (limit_value IS NULL OR limit_value >= 0)` (`NULL`=unlimited, `0`=disabled, `>=1`=limit) |
| 5 | `org_subscriptions` | `id` (PK), `org_id` (FK), `plan_id` (FK), `plan_price_id` (FK nullable for manual custom), `pending_plan_id`, `pending_plan_price_id`, `status`, `provider`, `provider_subscription_id`, `currency`, `amount`, `current_period_start`, `current_period_end`, `cancel_at_period_end`, `canceled_at`, `created_at`, `updated_at` | **Partial unique `(org_id) WHERE status IN ('trialing', 'active', 'past_due')`** (only 1 current sub per org!); **`FOREIGN KEY (plan_price_id, plan_id) REFERENCES plan_prices(id, plan_id)`** + same composite FK for pending plan/price; `CHECK (current_period_end > current_period_start)`; `CHECK (amount >= 0)`; `CHECK ((pending_plan_id IS NULL) = (pending_plan_price_id IS NULL))`; `CHECK (provider = 'manual' OR plan_price_id IS NOT NULL)`; partial unique `(provider, provider_subscription_id) WHERE provider_subscription_id IS NOT NULL`; index `(status, current_period_end)` for hourly expiration job |
| 6 | `org_entitlement_overrides` | `id` (PK), `org_id` (FK), `feature_code` (FK), `override_type`, `value` (`BIGINT` nullable), `priority` (`INT DEFAULT 0`), `reason`, `source_type`, `source_reference_id`, `expires_at`, `created_at`, `updated_at` | `CHECK (override_type IN ('set', 'add'))`; `CHECK (source_type IN ('admin', 'topup', 'promotion', 'system'))`; `CHECK ((override_type = 'set' AND (value IS NULL OR value >= 0)) OR (override_type = 'add' AND value IS NOT NULL AND value > 0))`; **Partial unique `(org_id, feature_code, source_type, source_reference_id) WHERE source_type = 'topup' AND source_reference_id IS NOT NULL`** (prevents duplicate top-up grants!); index `(org_id, feature_code, expires_at)` |
| 7 | `usage_periods` | `id` (PK), `org_id` (FK), `feature_code` (FK), `period_start`, `period_end`, `used_amount`, `reserved_amount`, `created_at`, `updated_at` | `UNIQUE (org_id, feature_code, period_start)`; `CHECK (period_end > period_start)`; `CHECK (used_amount >= 0)`; `CHECK (reserved_amount >= 0)` |
| 8 | `usage_events` | `id` (PK), `org_id` (FK), `feature_code` (FK), `amount`, `idempotency_key`, `period_start`, `period_end`, `reservation_id`, `status`, `external_reference_id`, `created_at`, `updated_at` | `UNIQUE (org_id, idempotency_key)`; `CHECK (amount > 0)`; `CHECK (period_end > period_start)`; `CHECK (status IN ('reserved', 'committed', 'released'))`; indexes on `(org_id, feature_code, period_start, status)` and `(status, created_at)` for reconciliation |
| 9 | `billing_webhook_events` | `id` (PK), `provider`, `provider_event_id`, `event_type`, `status`, `payload` (`JSONB`), `failure_reason`, `attempt_count`, `provider_event_created_at`, `processed_at`, `created_at`, `updated_at` | `UNIQUE (provider, provider_event_id)`; `CHECK (status IN ('received', 'processing', 'processed', 'failed'))`; `CHECK (attempt_count >= 0)`; `CHECK (jsonb_typeof(payload) = 'object')`; partial index `(status, updated_at) WHERE status IN ('received', 'failed')` |
| 10 | `topup_products` | `id` (PK), `feature_code` (FK→`features`), `name`, `description`, `quantity`, `currency`, `amount`, `provider`, `provider_product_id`, `is_active`, `created_at`, `updated_at` | `CHECK (quantity > 0)`; `CHECK (amount >= 0)`; `CHECK (currency IN ('INR', 'USD'))`; partial unique `(provider, provider_product_id) WHERE provider_product_id IS NOT NULL`; service validates target feature has `feature_type = 'metered'` |
| 11 | `topup_purchases` | `id` (PK), `org_id` (FK), `topup_product_id` (FK→`topup_products`), `provider`, `provider_payment_id`, `idempotency_key`, `status`, `quantity`, `amount`, `currency`, `expires_at`, `created_at`, `updated_at` | `UNIQUE (org_id, idempotency_key)`; `CHECK (status IN ('pending', 'paid', 'failed', 'refunded'))`; `CHECK (quantity > 0)`; `CHECK (amount >= 0)`; partial unique `(provider, provider_payment_id) WHERE provider_payment_id IS NOT NULL`; index `(org_id, status, created_at DESC)` |

### 4.4 Initial Seed Data (`0019_billing_seed_initial_data.sql` — Idempotent)

All inserts use `ON CONFLICT DO NOTHING` so seeding is safe and repeatable.

**Features:**

| `code` | `feature_type` | `reset_interval` | Meaning |
|---|---|---|---|
| `ig.accounts` | `static_limit` | `NULL` | Max concurrently connected Instagram accounts |
| `ig.automations_active` | `static_limit` | `NULL` | Max concurrently active Instagram automations |
| `ig.dm_sent` | `metered` | `billing_cycle` | Automated DMs sent per billing cycle |
| `ig.remove_branding` | `boolean` | `NULL` | Hide "Powered by DMRoot" branding |
| `wa.enabled` | `boolean` | `NULL` | Future WhatsApp automation access |

**Recommended Initial Plans, Pricing & Matrix** *(pending your confirmation in Section 13)*:

| Feature / Price | `free_trial` (hidden/optional) | `starter` (public) | `pro` (public) | `business` (public) |
|---|---|---|---|---|
| INR Monthly (`mock`) | ₹0 (`0`) | ₹999 (`99900`) | ₹2,499 (`249900`) | ₹5,999 (`599900`) |
| USD Monthly (`mock`) | \$0 (`0`) | \$19 (`1900`) | \$49 (`4900`) | \$119 (`11900`) |
| `ig.accounts` | `1` | `1` | `3` | `10` |
| `ig.automations_active` | `2` | `5` | `25` | `NULL` (Unlimited) |
| `ig.dm_sent` | `250` | `2,000` | `15,000` | `75,000` |
| `ig.remove_branding` | `0` (Disabled) | `0` (Disabled) | `1` (Enabled) | `1` (Enabled) |
| `wa.enabled` | `0` (Disabled) | `0` (Disabled) | `0` (Disabled) | `0` (Disabled) |

Optional MVP Top-Up Products (if top-ups are enabled in MVP):
- `1,000 Extra Instagram DMs` (`ig.dm_sent`, `quantity=1000`, `INR 29900` / `USD 500`, `provider='mock'`)
- `5,000 Extra Instagram DMs` (`ig.dm_sent`, `quantity=5000`, `INR 99900` / `USD 1900`, `provider='mock'`)

---

## 5. Entitlement Engine (`app/modules/entitlements/`)

### 5.1 Five-Step Resolution Algorithm (`resolve_entitlement(org_id, feature_code)`)

```text
Step 1: Validate subscription eligibility (against PostgreSQL current subscription)
  - status == 'trialing' AND now < current_period_end                      -> ELIGIBLE
  - status == 'active'   AND now < current_period_end                      -> ELIGIBLE
  - status == 'past_due' AND now < current_period_end + grace_period_days  -> ELIGIBLE (grace)
  - Anything else (missing, expired, canceled, past grace, period ended)   -> DENIED (is_allowed=False, limit=0)

Step 2: Load base plan entitlement (plan_entitlements.limit_value)
  - Row missing  -> base = 0 (DENIED — never defaults to unlimited!)
  - Value = NULL -> base = UNLIMITED
  - Value = 0    -> base = 0 (disabled)
  - Value >= 1   -> base = N

Step 3: Apply active SET overrides (expires_at IS NULL OR expires_at > NOW())
  - Pick highest precedence: ORDER BY priority DESC, created_at DESC, id DESC LIMIT 1
  - If present: replaces base (value=NULL -> UNLIMITED, value=0 -> disabled, value=N -> N)

Step 4: Apply active ADD overrides (expires_at IS NULL OR expires_at > NOW())
  - Sum all active 'add' override values -> add_total
  - If effective is UNLIMITED -> remains UNLIMITED
  - Else -> effective = effective + add_total
    (Note: disabled base=0 + positive grant e.g. +100 -> becomes 100!)

Step 5: Attach live usage (for metered features) & return ResolvedEntitlement
  - feature_code, feature_type, is_allowed, limit, is_unlimited,
    subscription_status, period_start, period_end,
    used_amount, reserved_amount, remaining_amount
  - remaining_amount = NULL if is_unlimited else max(0, limit - used_amount - reserved_amount)
  - For boolean features: is_allowed = is_unlimited OR (limit >= 1)
```

### 5.2 Redis Caching Strategy (`org:{org_id}:entitlements`)

- **Stored in cache**: Resolved entitlement map (`limits`, `is_unlimited`, `is_allowed`), `subscription_status`, `period_start`, `period_end`, `plan_code`. *(Live `used_amount`/`reserved_amount` for metered writes is ALWAYS checked inside PostgreSQL transactions, never trusted from Redis!)*
- **TTL**: 900 seconds (15 minutes).
- **Immediate invalidation (AFTER DB commit!)** on every mutation:
  - Subscription activation, upgrade, downgrade application, renewal, cancellation, expiration, past-due transition/recovery.
  - Override creation, update, revocation, or expiration.
  - Top-up grant or refund reversal.
- **Failure safety**: Every Redis `get`/`set`/`delete` is wrapped in `try/except RedisError`. If Redis fails on read → compute directly from PostgreSQL. If Redis fails on invalidate → log warning; short TTL + PostgreSQL write-time re-verification ensures zero unauthorized consumption.

### 5.3 FastAPI Dependencies (`app/modules/entitlements/dependencies.py`)

| Dependency | Purpose | Important Caveat |
|---|---|---|
| `require_active_subscription` | Ensures `user.org_id` has an eligible (`trialing` / `active` / in-grace `past_due`) subscription | Blocks with `403` (`SUBSCRIPTION_INACTIVE`) if expired/canceled/missing |
| `require_feature(feature_code)` | Ensures feature resolves to `is_allowed == True` | Use for boolean gates (e.g., `ig.remove_branding`, `wa.enabled`) |
| `require_quota(feature_code, amount=1)` | Fast-fail pre-check that org has available quota | **Never a substitute for atomic DB enforcement!** Still enforce transactionally on writes |

---

## 6. Atomic Usage Reservation & Concurrency Design

### 6.1 Why Simple "Check → Send → Increment" Fails

If an org has **1 DM remaining** and 2 comments arrive at the same millisecond:
- Worker A reads `used=999 < 1000` (OK)
- Worker B reads `used=999 < 1000` (OK)
- Both send DMs → `used=1001` (quota breached!).

### 6.2 Atomic Reservation Flow (`ig.dm_sent`)

```mermaid
sequenceDiagram
    participant Worker as Celery Worker
    participant EntSvc as EntitlementService
    participant PG as PostgreSQL
    participant Meta as Instagram Graph API

    Worker->>EntSvc: reserve_usage(org_id, "ig.dm_sent", 1, idempotency_key)
    EntSvc->>PG: BEGIN TRANSACTION
    EntSvc->>PG: Resolve subscription & effective limit (active period)
    EntSvc->>PG: INSERT usage_periods ... ON CONFLICT DO NOTHING
    EntSvc->>PG: SELECT * FROM usage_periods WHERE ... FOR UPDATE
    EntSvc->>PG: Check usage_events for (org_id, idempotency_key)
    alt Already exists (retry)
        PG-->>EntSvc: Return existing reservation
    else New request
        EntSvc->>EntSvc: Verify used + reserved + amount <= limit
        EntSvc->>PG: INSERT usage_events (status='reserved', period_start, period_end)
        EntSvc->>PG: UPDATE usage_periods SET reserved_amount = reserved_amount + amount
        EntSvc->>PG: COMMIT
    end

    Worker->>Meta: send_private_reply() / send_message()

    alt Confirmed Success (SendResult returned)
        Worker->>EntSvc: commit_usage(reservation_id, commit_key, external_ref=message_id)
        EntSvc->>PG: TX: Lock usage_periods -> Lock usage_events -> reserved -> committed, reserved-=amt, used+=amt
    else Definitive Failure (Auth/Permission/Window/Invalid/RateLimit)
        Worker->>EntSvc: release_usage(reservation_id, release_key)
        EntSvc->>PG: TX: Lock usage_periods -> Lock usage_events -> reserved -> released, reserved-=amt
    else Uncertain Outcome (MetaTransportError / MetaTransientError 5xx)
        Note over Worker,PG: Retain status='reserved' until reconciliation resolves outcome
    end
```

### 6.3 Deadlock Prevention (Strict Global Lock Order)

Whenever a transaction locks more than one row, it MUST acquire locks in this exact order:

1. Advisory lock `(org_id, feature_code)` (for static limits only)
2. `org_subscriptions`
3. `usage_periods`
4. `usage_events`
5. `topup_purchases` / `org_entitlement_overrides`

In `commit_usage(reservation_id)` and `release_usage(reservation_id)`:
- Read immutable routing fields `(org_id, feature_code, period_start)` first without locking.
- Lock `usage_periods` (`FOR UPDATE`) **first**, then lock `usage_events` (`FOR UPDATE`) **second**.
- This matches `reserve_usage`'s exact lock order → **zero deadlocks possible**.

### 6.4 Atomic Static Limit Enforcement (`ig.accounts`, `ig.automations_active`)

Inside the same `async with transaction() as conn:` that creates/activates the resource:
1. Acquire transaction-scoped advisory lock: `SELECT pg_advisory_xact_lock(hashtextextended($1, 0))` where `$1 = f"static_limit:{org_id}:{feature_code}"`.
2. Resolve entitlement from PostgreSQL (never trust cached or client-provided counts).
3. Count live rows in PostgreSQL (for `ig.accounts`: `WHERE org_id = $1 AND platform = 'instagram' AND status <> 'disconnected'`).
4. Verify `current_count + delta <= limit` (reconnecting an already-`expired` account has `delta = 0`; connecting a new or `disconnected` account has `delta = 1`).
5. Execute `INSERT` / `UPDATE` and commit (PostgreSQL releases the advisory lock automatically on commit/rollback).

> **Instagram OAuth Note**: `/connected-accounts/instagram/authorize` performs a fast-fail check so users see an immediate error before leaving for Meta, **and** `complete_connect` enforces the atomic lock + check per grant (protecting against parallel browser tabs and multi-account Meta Unified Login callbacks).

---

## 7. Billing Layer & Subscription State Machine (`app/modules/billing/`)

### 7.1 Payment Provider Abstraction (`app/integrations/payments/`)

```text
BillingService  --->  PaymentProvider (ABC in base.py)
                        ├── MockPaymentProvider    (PAYMENT_PROVIDER=mock)
                        ├── ManualPaymentProvider  (admin assignments)
                        └── Future: Razorpay / Stripe / Paddle / Dodo
```

Every provider implements:
- `create_checkout(...) -> CheckoutResult`
- `cancel_subscription(...) -> ProviderCancelResult`
- `verify_webhook_signature(raw_body, headers) -> bool`
- `parse_webhook_event(raw_body, headers) -> NormalizedBillingEvent`

Normalized internal event types:
`subscription.activated` · `subscription.renewed` · `subscription.past_due` · `subscription.halted` · `subscription.canceled` · `topup.paid` · `topup.refunded`

`MockPaymentProvider` validates authoritative prices from PostgreSQL (never trusts client amounts), simulates payment success, invokes `BillingService`'s exact state-machine transition methods (same code path future gateways will use), and returns `{"status": "activated", "bypassed": True}`.

### 7.2 Subscription State Machine (Centralized in `app/modules/billing/service.py`)

```mermaid
stateDiagram-v2
    [*] --> trialing : Trial started
    [*] --> active : Payment successful / Manual assign

    trialing --> active : Trial converted (checkout paid)
    trialing --> expired : Trial period ended

    active --> active : Renewal paid / Immediate upgrade / Cancel scheduled (flag) / Downgrade scheduled
    active --> past_due : Renewal payment failed
    active --> canceled : Period ended with cancel_at_period_end=true
    active --> expired : Period ended without renewal

    past_due --> active : Payment recovered
    past_due --> expired : Grace period expired (default 3 days)
    past_due --> canceled : Halted / canceled by provider

    canceled --> [*] : Historical record (new checkout creates new row)
    expired --> [*] : Historical record (new checkout creates new row)
```

### 7.3 Deterministic Business Rules

| Operation | MVP Rule |
|---|---|
| **Upgrade (same interval)** | Immediate: switch `plan_id`, `plan_price_id`, `amount`, `currency`; keep existing `current_period_end`; clear any `pending_plan_*`; no proration; invalidate cache |
| **Billing interval change** (e.g., monthly → yearly) | Scheduled for next renewal via `pending_plan_id` + `pending_plan_price_id` (avoids ambiguous mid-cycle dates) |
| **Downgrade** | Scheduled for next renewal (`pending_plan_id`, `pending_plan_price_id`); applied atomically at renewal if not canceled |
| **Cancellation** | Scheduled (`cancel_at_period_end = TRUE`, `canceled_at = NOW()`), keeps access until `current_period_end`; idempotent on repeated calls |
| **Cancel + Downgrade conflict** | Cancellation wins: requesting cancellation clears `pending_plan_id` & `pending_plan_price_id`. Reversing cancellation never auto-restores old downgrades |
| **Past-due grace period** | Controlled by `BILLING_GRACE_PERIOD_DAYS=3` and evaluated centrally in `EntitlementService`. After grace ends, entitlements deny paid access and hourly job transitions row to `expired` |
| **New subscription after `canceled`/`expired`** | Old row stays untouched (history preserved); new row inserted as `active` (partial unique index allows this cleanly!) |

---

## 8. Top-Up Lifecycle & Refund Policy

1. Admin calls `POST /api/v1/billing/checkout` with `checkout_type="topup"`, `topup_product_id`, and `idempotency_key`.
2. Backend validates product is active and targets a `metered` feature, fetches authoritative `quantity`/`amount`/`currency` from `topup_products`, and inserts `topup_purchases` (`status='pending'`, unique on `(org_id, idempotency_key)`).
3. Provider executes payment (`MockPaymentProvider` immediately marks paid via `BillingService.complete_topup_purchase()`).
4. Inside one PostgreSQL transaction:
   - Lock `topup_purchases` row `FOR UPDATE`.
   - Set `status = 'paid'`, `expires_at = current_subscription.current_period_end`.
   - Insert **one** `org_entitlement_overrides` row (`override_type='add'`, `value=quantity`, `source_type='topup'`, `source_reference_id=str(purchase.id)`, `expires_at=purchase.expires_at`) protected by the unique index on `(org_id, feature_code, source_type, source_reference_id)`.
5. After commit, invalidate `org:{org_id}:entitlements` cache.

**Safe Refund Reversal Policy (`topup.refunded`)**:
- Lock `topup_purchases` row `FOR UPDATE`. If already `refunded` → idempotent no-op.
- Update `topup_purchases.status = 'refunded'`.
- Expire the linked `org_entitlement_overrides` row (`SET expires_at = NOW()`) instead of deleting it (preserves audit trail).
- Already-consumed `usage_periods.used_amount` is never decremented; `remaining_amount` simply clamps at `max(0, new_limit - used - reserved)`.
- Invalidate entitlement cache after commit.

---

## 9. Billing Webhook Processing (`POST /api/v1/billing/webhooks/{provider}`)

1. Read raw body bytes (with max payload size guard, matching `app/modules/webhooks/router.py`).
2. Look up provider in `integrations/payments/registry.py` (reject unknown provider with `400`).
3. Verify cryptographic signature using `provider.verify_webhook_signature(raw_body, headers)` (reject invalid with `403`).
4. Parse & normalize payload into `NormalizedBillingEvent`.
5. Insert into `billing_webhook_events` with `ON CONFLICT (provider, provider_event_id) DO NOTHING`:
   - If duplicate and already `processed` → return `200` idempotent ack immediately.
6. Inside a PostgreSQL transaction:
   - Lock event row (`status = 'processing'`, `attempt_count += 1`).
   - **Out-of-order guard**: Compare `provider_event_created_at` against the latest already-processed event for the same `provider_subscription_id` (plus current subscription state); ignore stale older events cleanly without overwriting newer state!
   - Dispatch to `BillingService` state machine method.
   - Mark `billing_webhook_events.status = 'processed'`, `processed_at = NOW()`.
   - Commit! *(Event is NEVER marked `processed` before the business transaction commits.)*
7. On failure: transaction rolls back, then record `status = 'failed'`, sanitized `failure_reason` (no secrets/PII) so the recovery job can retry up to `BILLING_WEBHOOK_MAX_RETRIES`.
8. After commit: invalidate `org:{org_id}:entitlements` cache.

---

## 10. API Endpoints & Security Contract

All JSON responses follow `app/core/responses.py` (`success_response` / `error_response`). `org_id` is ALWAYS derived from the authenticated `CurrentUser` (never trusted from request body/params except superadmin endpoint).

| Method & Path | Auth Role | Purpose | Key Security / Idempotency Rules |
|---|---|---|---|
| `GET /api/v1/billing/plans` | Public (or authenticated) | List public active plans, active prices & entitlements | Filter by `?currency=INR\|USD`; excludes `is_public=false` and `is_active=false` |
| `GET /api/v1/billing/summary` | `admin` or `member` (`require_org_user`) | Current plan, status, period, pending downgrade, cancel flag, limits, used/reserved/remaining | Strictly scoped to `current_user.org_id` |
| `POST /api/v1/billing/checkout` | `admin` (`require_admin`) | Start new subscription, immediate upgrade, or top-up purchase | Requires `idempotency_key`; authoritative pricing loaded from DB only; client amounts rejected/ignored |
| `POST /api/v1/billing/downgrade` | `admin` (`require_admin`) | Schedule downgrade (or interval change) for next renewal | Validates target plan+price active & distinct; handles cancel conflict |
| `POST /api/v1/billing/cancel` | `admin` (`require_admin`) | Schedule cancellation at `current_period_end` | Idempotent; clears pending downgrade; keeps access until period end |
| `POST /api/v1/billing/webhooks/{provider}` | Provider signature | Ingest & process normalized billing webhooks | Raw body signature check; `(provider, provider_event_id)` dedupe; out-of-order guard |
| `POST /api/v1/internal/admin/billing/assign` | `platform_admin` (`require_platform_admin`) | Assign manual/hidden plan, custom period/price, `set`/`add` overrides, extend, revoke | Separate router; validates target `org_id` exists; transactional; structured audit log (`dmroot.audit`); cache invalidation |

---

## 11. Celery Beat Scheduled Jobs (`app/workers/tasks/billing_tasks.py`)

All tasks are thin wrappers delegating via `run_async(...)` to services; every job is idempotent and row-locked with `FOR UPDATE SKIP LOCKED` so overlapping runs cannot double-process rows.

| Task Name | Schedule | Service Method | Behavior |
|---|---|---|---|
| `billing.expire_subscriptions` | Hourly (`minute=5`) | `billing_service.process_expirations()` | Transitions expired `trialing`→`expired`, `active` (`cancel_at_period_end=true`)→`canceled`, expired `active`→`expired`, and `past_due` past grace→`expired`; invalidates caches |
| `billing.apply_scheduled_plan_changes` | Hourly (`minute=10`) | `billing_service.apply_pending_plan_changes()` | Locks eligible subscriptions with `pending_plan_id IS NOT NULL` at period end; respects cancellation precedence; applies new plan+price & advances period; invalidates caches |
| `billing.expire_topups` | Hourly (`minute=20`) | `entitlement_service.process_expired_overrides()` | Finds newly expired `topup` overrides (`expires_at <= NOW()`) and invalidates affected org caches so Redis never lags |
| `billing.reconcile_usage` | Hourly (`minute=35`) | `entitlement_service.reconcile_usage_periods()` | Compares `usage_periods` against `SUM(usage_events)` (`committed` / `reserved`), repairs drift from PostgreSQL ledger, flags stale `reserved` events older than threshold (`billing_reservation_stale_minutes`), refreshes/invalidates caches |
| `billing.retry_failed_webhooks` | Every 10 min | `billing_service.retry_failed_webhooks()` | Claims eligible `failed` rows (`attempt_count < max_retries`) with `FOR UPDATE SKIP LOCKED`, re-runs normalized processing |

---

## 12. Recommended Phase-by-Phase Build Order

Follow this exact order (one requested phase/task at a time):

| Phase | Scope | Verification Gate |
|---|---|---|
| **Phase 0** *(Prep)* | Fix `platform_admin` auth blocker, `workers/runtime.py` Redis await bug, `main.py` Redis shutdown, `config.py` billing settings, `requirements.txt` | `platform_admin` can log in; `pytest` runs cleanly; worker boots without error |
| **Phase 1** *(Database)* | Migrations `0008`–`0019` (11 tables + constraints + indexes + idempotent seed data) | `python -m database.migrate up` succeeds on fresh DB; constraint violation tests pass |
| **Phase 2** *(Entitlement Engine)* | `app/modules/entitlements/` (`repository`, `cache`, `service`, `schemas`) | Resolution, overrides, Redis fallback, atomic reservations, concurrency & static-limit tests pass |
| **Phase 3** *(Billing Foundation)* | `app/integrations/payments/` (`base`, `mock`, `manual`, `registry`) + `app/modules/billing/` (`repository`, `service`, `schemas`) | Full subscription state machine, top-up lifecycle, refund policy, webhook dedupe & ordering tests pass |
| **Phase 4** *(API Integration)* | `entitlements/dependencies.py` + `billing/router.py` + `billing/admin_router.py` + mount in `api/v1/router.py` | API tests pass for all 7 endpoints, RBAC, tenant isolation, client-manipulation blocks |
| **Phase 5** *(Instagram Integration)* | Wire `ig.accounts` into `connected_accounts` (plus fix existing OAuth bugs); expose atomic hooks for `ig.automations_active` & `ig.dm_sent` DM dispatch | Concurrent Instagram connect stops cleanly at plan limit; DM dispatch commits/releases/retains properly |
| **Phase 6** *(Scheduled Jobs)* | `app/workers/tasks/billing_tasks.py` + Beat schedule in `app/workers/celery_app.py` | All 5 jobs run idempotently against test DB state transitions |
| **Phase 7** *(Full Test Suite & Audit)* | `tests/unit/`, `tests/integration/`, `tests/api/` covering Section 13 matrix | All lifecycle, concurrency, security, tenant isolation & DB constraint tests green |

---

## 13. Decisions, Recommendations & Open Architectural Questions

### Approved Decisions (Fixed by Spec & Existing Codebase)
- Raw SQL via `asyncpg` only (`DBExecutor` + `transaction()`), no ORM, `org_id` tenant scoping.
- 11 PostgreSQL tables as authoritative source of truth; Redis (`org:{org_id}:entitlements`, 15m TTL) is cache only.
- No hardcoded plan checks anywhere; all checks go through `EntitlementService` using feature codes.
- `MockPaymentProvider` (`PAYMENT_PROVIDER=mock`) + `manual` support now; no real payment SDKs.
- Atomic PostgreSQL usage reservations for `ig.dm_sent` (`reserve` → deliver → `commit`/`release`/`retain`).
- Immediate upgrades (same interval), scheduled downgrades & interval changes, scheduled cancellations (cancellation takes precedence over pending downgrade), 3-day default `past_due` grace period.

### Recommendations (Proposed for Approval)
1. **Migration granularity**: Use 1 migration file per table (`0008`–`0018`) + `0019_billing_seed_initial_data.sql` to match existing `0002`–`0007` style.
2. **Composite FK for plan-price consistency**: Add `UNIQUE (id, plan_id)` on `plan_prices` and enforce `(plan_price_id, plan_id) -> plan_prices(id, plan_id)` (same for pending plan/price); allow `plan_price_id IS NULL` only when `provider = 'manual'` for custom enterprise deals.
3. **`usage_events` state model**: Single row per reservation transitioning `reserved -> committed | released` (updating `status` + `updated_at`, never deleting rows) so `SUM(amount)` reconciles 1:1 with `usage_periods`.
4. **Top-up refund policy**: Mark purchase `refunded` and immediately set the linked `org_entitlement_overrides.expires_at = NOW()` (never deleting rows, never driving `remaining_amount` negative).
5. **Quota / Subscription HTTP status codes**: Return `402 Payment Required` (or `403 Forbidden` with distinct error codes `SUBSCRIPTION_INACTIVE`, `FEATURE_NOT_AVAILABLE`, `QUOTA_EXCEEDED`) via new `AppException` subclasses in `app/core/exceptions.py`.
6. **Admin audit trail**: Emit structured JSON logs via dedicated `dmroot.audit` logger + record `source_reference_id = str(admin_user_id)` on admin overrides (keeping schema strictly at the 11 specified tables).

### Finalized MVP Decisions (Implemented)
1. **New organization onboarding**: `POST /api/v1/auth/register` remains cleanly decoupled from billing (new organizations start without a subscription and deny paid features until activating `free_trial` or a paid plan via `/api/v1/billing/checkout` or manual superadmin assignment).
2. **Initial seed catalog (`0019_billing_seed_initial_data.sql`)**: Seeded all 5 features, 4 plans (`free_trial` hidden + `starter`/`pro`/`business` public), INR & USD monthly + yearly `mock` prices, initial `plan_entitlements`, and 4 DM top-up products (1k & 5k DMs in INR & USD).
3. **Top-up eligibility**: Top-up purchases require an eligible `active` paid subscription and expire at `current_period_end`.
4. **HTTP status for entitlement/quota denials**: `403 Forbidden` with stable machine-readable error codes (`SUBSCRIPTION_INACTIVE`, `FEATURE_NOT_ENABLED`, `QUOTA_EXCEEDED`) via dedicated `AppException` subclasses in `app/core/exceptions.py`.
5. **Phase 0 prerequisite fixes**: Implemented alongside Phases 1–7 (`platform_admin` auth support, `workers/runtime.py` sync `get_redis()` fix, `main.py` Redis close, `security.py` UTF-8 typo fix, `config.py` billing settings, `requirements.txt` sync).
6. **Phase 5 Instagram & Automation Integration**: Wired `ig.accounts` directly into `connected_accounts` (`oauth_router.py` fast-fail + `bridge.py` transactional advisory lock) and provided tested atomic helpers in `app/modules/webhooks/dm_dispatcher.py` (`enforce_automation_activation_limit` for `ig.automations_active` and `dispatch_instagram_dm` for `ig.dm_sent` reserve → deliver → commit/release/retain).
