# DMRoot Automation Engine — Manual Learning Blueprint

> **Purpose of this folder (`learning_blueprint/`)**
>
> Nothing inside `learning_blueprint/` is imported or executed by the live DMRoot app.
> Every file here is a **heavily commented teaching reference** designed so you can:
> 1. Read **WHERE** the code goes, **WHAT** it does, and **WHY** it exists.
> 2. Understand the architectural, security, and concurrency reasoning behind every line.
> 3. Manually type or merge it into `app/`, `database/migrations/`, and `tests/` yourself.
> 4. Run the verification check at the end of each phase before requesting the next phase.

---

## Architecture Decisions Approved & Locked In

1. **Hybrid Template + Compiled Step Plan**: Templates store metadata in PostgreSQL and versioned Pydantic schemas in Python. Each template compiles customer config into an ordered, branch-capable `CompiledWorkflowPlan` run by one shared platform-agnostic execution engine.
2. **Reuse `webhook_events`**: Do not create a duplicate `automation_events` table. `automation_executions` references `webhook_events(id) ON DELETE SET NULL` and stores a durable non-PII `external_event_key` with `UNIQUE (automation_id, external_event_key)` so idempotency & analytics survive the 30-day PII purge.
3. **Database-Enforced Tenant & Platform Isolation**: Composite foreign keys on `automations` guarantee an automation can never attach to another organization's account or a mismatched platform/template.
4. **Multiple Automations & 1-Private-Reply Safety**: Specific-media automations outrank all-media automations, `stop_other_automations = TRUE` by default, and a partial unique index on `automation_step_executions` guarantees DMRoot never sends two Private Replies to the same Instagram `comment_id`.
5. **Follow Gate Compliance**: Instant comment-time follow checking is unsupported by Meta (requires user messaging consent first). MVP Comment-to-DM allows optional non-verified CTA text with a clear notice; real 2-step consented `is_user_follow_business` verification arrives in Phase 6.
6. **Billing & Entitlement Reuse**: Activation enforces `ig.automations_active` atomically via `enforce_automation_activation_limit`; Private Reply reserves/commits/releases `ig.dm_sent` atomically via `EntitlementService`.

---

## Phase Progress Tracker

| Phase | Folder | Status | What You Will Build |
|---|---|---|---|
| **Phase 0** | `phase_0_prep_fixes/` | Implemented (2 small fixes to apply) | Fix pre-existing webhook & Instagram client bugs + wire routers |
| **Phase 1** | `phase_1_database_migrations/` | Implemented (fix `0020` semicolons/typo) | Migrations `0020`–`0025` (4 shared tables, composite FKs, partial UQ, seed) |
| **Phase 2** | `phase_2_templates_and_capabilities/` | Ready for review | Template registry, capabilities interface, Instagram policy & `GET /templates` |
| **Phase 3** | `phase_3_automation_crud/` | Ready for review | Automation CRUD, draft/active/paused lifecycle, `ig.automations_active` limit |
| **Phase 4** | `phase_4_execution_engine/` | Next (on request) | Shared trigger/condition/action registries, step runner, Celery task, execution history |
| **Phase 5** | `phase_5_instagram_comment_to_dm/` | Pending | IG Comment-to-DM template E2E, media picker API, public + private reply actions |
| **Phase 6** | `phase_6_story_reply_and_waiting/` | Future | `messaging[]` webhook parsing, `waiting` resumption, Story Reply & 2-step Follow Gate |
| **Phase 7** | `phase_7_whatsapp_and_telegram/` | Future | Independent WhatsApp & Telegram platform plugins on unchanged core |

---

## How To Work Through Each Phase

1. Open `phase_X_.../STEP_BY_STEP_GUIDE.md` first.
2. Read the files in numbered order (`01_...`, `02_...`, etc.).
3. Type/apply each file to its **WHERE TO ADD** target path in the real repo.
4. Run the verification commands in `STEP_BY_STEP_GUIDE.md`.
5. Once everything passes, ask for the next phase!
