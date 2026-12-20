# Phase 1 — Multi-Platform Automation Database Migrations (`0020`–`0025`)

> **Goal:** Build the shared PostgreSQL foundation for templates, customer automations, executions, and step-level tracking—with database-enforced tenant isolation, platform consistency, execution idempotency, and Meta's 1-private-reply-per-comment guard.
>
> **Important:** Copy or type these 6 `.sql` files into `database/migrations/` (preserving exact filenames so `database/migrate.py` runs them in order after `0019_billing_seed_initial_data.sql`).

---

## Mental Model: The 4 Shared Tables (+ 2 Existing Tables They Connect To)

```text
Existing Tables (Already Built):
  organizations       <-- tenant owner (org_id)
  connected_accounts  <-- one org can own MANY IG/WA/TG accounts
  webhook_events      <-- inbound platform events (purged after 30 days for PII)
  usage_events        <-- billing metered reservations (ig.dm_sent)

New Shared Automation Tables (Phase 1):
  1. automation_templates        (0021)  Blueprint catalog ("instagram / comment_to_dm")
  2. automations                 (0022)  Customer's saved config on ONE connected account
  3. automation_executions       (0023)  One run of an automation triggered by one event
  4. automation_step_executions  (0024)  Step-by-step audit, retries, provider IDs & billing links
```

### Why These 4 Database Tricks Are Worth Learning

1. **Composite Foreign Keys Prevent Impossible Bugs**:
   - `automations` has `FOREIGN KEY (connected_account_id, org_id, platform) REFERENCES connected_accounts (id, org_id, platform)`.
   - Even if a future endpoint had a bug and tried to link Org A's automation to Org B's Instagram account—or attach a WhatsApp template to an Instagram account—**PostgreSQL rejects it automatically**.
2. **Surviving the 30-Day PII Purge**:
   - `webhook_events` stores customer comment text and is deleted after 30 days.
   - `automation_executions.webhook_event_id` uses `ON DELETE SET NULL`, while `external_event_key` (`comment:<id>`) stays forever with `UNIQUE (automation_id, external_event_key)`. Result: analytics and duplicate protection survive PII cleanup!
3. **Hard Guard Against Meta's 1-Private-Reply-Per-Comment Rule**:
   - `automation_step_executions` has a partial unique index on `(connected_account_id, external_target_id)` where `action_type = 'instagram.private_comment_reply'` and `status IN ('running', 'succeeded', 'needs_attention')`.
   - Even if two overlapping automations or two racing Celery workers try to send a Private Reply to the same `comment_id`, PostgreSQL guarantees only ONE can proceed!
4. **Linking Billing Reservations to Automation Steps**:
   - `automation_step_executions.usage_reservation_id REFERENCES usage_events(id) ON DELETE SET NULL` connects uncertain DM deliveries (`needs_attention`) directly to the retained billing reservation for easy reconciliation!

---

## Step-by-Step Implementation Order

| Step | Reference File (Read Here) | Real Target Path (Add Manually Here) | Purpose |
|---|---|---|---|
| **1** | `0020_automations_prepare_shared_tables.sql` | `database/migrations/0020_automations_prepare_shared_tables.sql` | Adds composite `UNIQUE (id, org_id, platform)` on `connected_accounts` and expands `webhook_events` platform check for future channels |
| **2** | `0021_automations_create_automation_templates.sql` | `database/migrations/0021_automations_create_automation_templates.sql` | Creates `automation_templates` (`UNIQUE(platform, slug)`, `UNIQUE(id, platform)`) |
| **3** | `0022_automations_create_automations.sql` | `database/migrations/0022_automations_create_automations.sql` | Creates `automations` with tenant+platform composite FKs, soft-delete safety check, and hot active-dispatch index |
| **4** | `0023_automations_create_automation_executions.sql` | `database/migrations/0023_automations_create_automation_executions.sql` | Creates `automation_executions` with `UNIQUE(automation_id, external_event_key)`, waiting-resume index, and stale-execution sweeper index |
| **5** | `0024_automations_create_automation_step_executions.sql` | `database/migrations/0024_automations_create_automation_step_executions.sql` | Creates `automation_step_executions` with step idempotency, billing `usage_events` FK, and the 1-private-reply-per-comment partial unique index |
| **6** | `0025_automations_seed_initial_templates.sql` | `database/migrations/0025_automations_seed_initial_templates.sql` | Idempotently seeds `('instagram', 'comment_to_dm')` template metadata |
| **7** | `test_phase_1_automation_db_constraints.py` | `tests/integration/test_automation_db_constraints.py` | Integration test proving all constraints and indexes work on real PostgreSQL 18 |

---

## Verification Steps After Copying `0020`–`0025` Into `database/migrations/`

1. **Check pending migrations on your test database**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   $env:DB_NAME='dmroot_test'
   .\.venv\Scripts\python.exe -m database.migrate status
   ```
   You should see `0020` through `0025` listed as `[pending]`.

2. **Apply them**:
   ```powershell
   $env:META_API_VERSION='v22.0'
   $env:DB_NAME='dmroot_test'
   .\.venv\Scripts\python.exe -m database.migrate up
   ```

3. **Run the Phase 1 constraint tests + all existing tests**:
   ```powershell
   .\.venv\Scripts\python.exe -m pytest tests -v
   ```

Once all tests pass, let me know and we will move on to **Phase 2 (Template Registry, Capability System & Instagram Policy)**!
