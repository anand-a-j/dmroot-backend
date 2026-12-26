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
| **Phase 0** | `phase_0_prep_fixes/` | Implemented | Fix pre-existing webhook & Instagram client bugs + wire routers |
| **Phase 1** | `phase_1_database_migrations/` | Implemented | Migrations `0020`–`0025` (4 shared tables, composite FKs, partial UQ, seed) |
| **Phase 2** | `phase_2_templates_and_capabilities/` | Implemented | Template registry, capabilities interface, Instagram policy & `GET /templates` |
| **Phase 3** | `phase_3_automation_crud/` | Implemented (wire router + startup hook in Phase 5) | Automation CRUD, draft/active/paused lifecycle, `ig.automations_active` limit |
| **Phase 4** | `phase_4_execution_engine/` | **Ready for review** | Shared trigger/condition/action registries, step runner, Celery task, execution history |
| **Phase 5** | `phase_5_instagram_comment_to_dm/` | **Ready for review (MVP Finish Line!)** | IG Comment-to-DM template E2E, media picker API, public + private reply actions, MVP test playbook |
| **Phase 6** | `phase_6_story_reply_and_waiting/` | Planned (see Roadmap doc) | `messaging[]` webhook parsing, `waiting` resumption, Story Reply, DM Keyword, 2-step Follow Gate |
| **Phase 7** | `phase_7_whatsapp_and_telegram/` | Planned (see Roadmap doc) | Independent WhatsApp Cloud API & Telegram platform plugins on unchanged core |

---

## Plain-English Learning Guides & Roadmaps (`docs/`)

Start here anytime you want the big picture without getting lost in code:

- **[`docs/HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md`](./docs/HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md)** — Simple English walkthrough of the entire DMRoot backend (restaurant analogy, step-by-step Instagram comment journey, beginner glossary for Celery, Redis, Tenant Isolation, Idempotency, Transactions, Locks, Reserve/Commit/Release, Webhooks, and a debugging cheat sheet).
- **[`docs/NEXT_PHASES_AND_WHATSAPP_ROADMAP.md`](./docs/NEXT_PHASES_AND_WHATSAPP_ROADMAP.md)** — What you can build after MVP testing (Phase 6 Instagram expansions) plus a complete, step-by-step guide to configuring **WhatsApp Business Cloud API** in Meta Dashboard and plugging it into DMRoot (Phase 7) without rewriting the core engine.

---

## How To Work Through Each Phase

1. Read [`docs/HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md`](./docs/HOW_EVERYTHING_WORKS_SIMPLE_GUIDE.md) first if any backend terms feel unfamiliar.
2. Open `phase_X_.../STEP_BY_STEP_GUIDE.md`.
3. Read the files in numbered order (`01_...`, `02_...`, etc.).
4. Type/apply each file to its **WHERE TO ADD** target path in the real repo.
5. Run the verification commands in `STEP_BY_STEP_GUIDE.md` (Phase 5 includes a full **MVP Manual Testing Playbook** for both local testing and live Meta test accounts!).
