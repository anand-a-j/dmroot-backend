# Phase 5.7 — Comment-to-DM v2 (Interactive Flow) Gap Analysis & Code Update Plan

> **Document Purpose**
> Compare your **target Interactive Comment-to-DM Template Workflow** against the **current DMRoot backend (Phases 0–5.5)**, verify every step against **official Meta Instagram API rules**, list **every exact change required** across database, integrations, engine, APIs, and workers, and highlight **decisions to approve before writing any Phase 5.7 code**.
>
> **Status:** Analysis & Blueprint Only — **No application code has been modified.**
> **Meta API Verification Date:** 2026-12-31

---

## 1. Executive Summary — Big Picture Comparison

Your current backend (MVP v1) runs a **1-shot linear workflow**:
> `Comment -> Conditions -> [Optional Public Reply] -> [1 Plain-Text Private Reply DM] -> Done`

Your target workflow (Phase 5.7 / v2) upgrades Comment-to-DM into a **multi-step, stateful, interactive DM conversation**:
> `Comment -> Opening DM (Interactive Button) -> User Clicks Button -> Follow Check Branch (Loop w/ Cap) -> Send Link DM (Tracked Button) -> Wait Delay -> Link-Click Branch -> [Follow-up DM] -> [Optional Email Collection] -> Done`

### The Great News About Your Existing Architecture
Because Phases 1–4 were designed cleanly, **you do NOT need to rewrite the core**:
- **Keyword Matching (`conditions.py`)**: 100% reusable — **zero changes needed**.
- **Media Picker API (`GET /connected-accounts/instagram/{id}/media`)**: ~90% ready — cursor pagination + Redis cache already exist!
- **Database `waiting` columns & indexes (`0023_automations_create_automation_executions.sql`)**: `status = 'waiting'`, `current_step_id`, `waiting_reason`, `resume_at`, `idx_automation_executions_waiting_resume`, and `idx_automation_executions_waiting_actor` **ALREADY EXIST in PostgreSQL**!
- **Billing & Entitlements (`EntitlementService`)**: `ig.accounts`, `ig.automations_active`, `ig.dm_sent` reserve/commit/release/retain — **zero billing schema changes needed**!
- **Multi-platform isolation**: Every new capability we add (`WAIT`, `DELAY`, `BRANCH`, `contacts`, `tracked_links`) will stay **platform-agnostic** so future WhatsApp & Telegram workflows reuse them too!

---

## 2. Side-by-Side Comparison: Current MVP (v1) vs. Target Workflow (Phase 5.7 / v2)

| # | Workflow Capability | Current Code (MVP v1) | Target Spec (Phase 5.7 / v2) | Gap Size |
|---|---|---|---|---|
| **1** | **Media Picker (Initial 3 + Show All paginated multi-select)** | `GET /connected-accounts/instagram/{id}/media?limit=25&after=...` with Redis cache + `media_ids` array (max 50) | Initial card shows latest 3 (`?limit=3`); Show All modal paginates (`?limit=20&after=...`), multi-select, shows thumbnail + Post/Reel type + caption preview + date | **Tiny** (minor response polish + frontend UI) |
| **2** | **Comment Keyword Matching** | `MediaScopeCondition`, `ExcludeCommentRepliesCondition`, `KeywordMatchCondition` (`exact`, `contains`, `whole_word`, emoji/Unicode-safe) | Keep unchanged! | **None (0 changes)** |
| **3** | **Public Comment Reply** | Supported (`PublicCommentReplyAction`, variants, randomize, frequency cap) | Not mentioned in new spec, **recommend keeping as optional toggle** for backward compatibility | **None (keep optional)** |
| **4** | **Opening DM (Interactive Entry Point)** | Plain-text Private Reply only (`send_private_reply(comment_id, text)`) | Interactive Opening DM with configurable text + CTA button (`postback` or `quick_reply`) that opens 2-way conversation & triggers next step | **Medium–Large** (Meta client templates + `messaging[]` webhook parser + `WAIT` step) |
| **5** | **Instagram Follow Verification + Branch + Recheck Loop** | Explicitly blocked as `UNSUPPORTED` at comment-time (Meta Error 230 without consent) | Runs **AFTER** user clicks Opening DM button (consent granted!) via `GET /{IGSID}?fields=is_user_follow_business`; branches Followed vs Not Followed; profile link + "Check Again" button; capped retries; graceful fallback | **Large** (Meta profile lookup + Button Template + Engine `BRANCH`/`WAIT` + loop cap) |
| **6** | **Send Link DM (Custom Button + Preview)** | Plain text with raw URL appended (`optional_link_url`) | Custom DM message + configurable link + CTA button (`[Get Your Resource]`) + live message preview | **Medium** (Button Template action + tracked link + preview schema/endpoint) |
| **7** | **Link-Click Tracking + Delayed Follow-up DM** | Not implemented | Track link clicks via redirect URL; wait configurable delay; if clicked -> stop follow-up; if not clicked -> send reminder DM (within 24h window!) | **Large** (New `automation_tracked_links` table + `/r/{code}` public redirect route + `DELAY` step + Beat timer job) |
| **8** | **Optional Email Collection** | Not implemented (no `contacts` table) | Send email prompt DM -> wait for user text reply -> extract & validate email -> save to contact/automation -> send confirmation DM; configurable position | **Large** (New `contacts` + `contact_captures` tables + text reply resume + email validator + leads API) |
| **9** | **Visual Builder Contract & Draft/Publish UX** | `GET /automations/templates` returns flat JSON Schema; draft/active/pause CRUD works | Block-by-block visual schema, required vs optional markers, branch visualization, message previews, pre-publish validation | **Medium** (Builder metadata contract + optional `/preview` or `/validate` endpoint) |

---

## 3. Official Meta Instagram API Verification & Hard Limitations

Per Section 21 of our engineering rules, every feature below was checked against official Meta Instagram Messaging & Graph API documentation (**verified 2026-12-31**).

| Feature / Meta API Capability | Official Support Status | Exact Meta Rule, Constraint & Required Compliance |
|---|---|---|
| **Private Reply (`POST /{ig-id}/messages` with `recipient.comment_id`)** | **Supported with Restrictions** | Max **1 private reply per comment**, within **7 days** of comment creation (Live video: only during live stream). If commenter doesn't follow Account A, DM lands in **Message Requests**. |
| **Interactive Buttons on Opening Private Reply (`comment_id`)** | **Needs Live Dev-Account Verification!** | Meta's official Private Replies doc guarantees `message.text`. Button Template / Generic Template (`postback`) and Quick Replies work on standard `IGSID` threads and are used on `comment_id` in many apps, **but Meta's behavior on `comment_id` varies between `instagram_login` and `unified`**. **Compliant design:** Test Button Template on `comment_id` on your live dev account first; support Quick Reply and plain-text reply prompt as automatic/configurable fallbacks! |
| **Button Template (`template_type: "button"`)** | **Officially Supported** | Max **3 buttons** per message. Button `title` max **20 characters**. Postback `payload` max **1,000 characters**. Supports `postback` and `web_url`. Works on **both mobile & desktop**. *(Recommended over Quick Replies!)* |
| **Quick Replies (`quick_replies`)** | **Supported with Restrictions** | Max **13** items, `title` max **20 chars**. Disappear after tap. **Do NOT render on Instagram Desktop web**. Instagram **disables** `user_email` and `user_phone_number` quick reply shortcuts. |
| **Webhook Events for Button Clicks & Replies** | **Officially Supported (Requires New Subscription Field!)** | Postback button taps arrive on **`messaging_postbacks`** (`entry[].messaging[].postback`). Quick reply taps and text replies arrive on **`messages`** (`entry[].messaging[].message`). **Your current `INSTAGRAM_WEBHOOK_FIELDS` only subscribes `("comments", "messages")` — MUST add `"messaging_postbacks"` both in code AND Meta App Dashboard!** |
| **Follow Verification (`GET /{IGSID}?fields=is_user_follow_business`)** | **Supported ONLY After User Consent!** | Requires `instagram_business_basic` + `instagram_business_manage_messages` (already in your scopes!). Calling before DM interaction throws **Error 230** (*"User consent is required"*). Clicking the Opening DM Postback button or replying grants consent and gives you the user's `IGSID`. **No webhook exists when a user taps Follow**, so user MUST click a *"Check Again / I'm Following"* button. |
| **24-Hour Standard Messaging Window (Follow-up DM & Email Flow)** | **Hard Meta Policy Limit!** | Once a user taps the Opening DM button or sends a DM, a **24-hour window** opens. Every new user tap/message resets the 24h clock. **Clicking a `web_url` link does NOT reset the 24h clock!** Outbound follow-up DMs past 24h fail with Error `10` / subcode `2534022` or `2018278`. **Must cap Follow-up Delay strictly below 24h (e.g., max 23 hours / 1,380 minutes)!** |
| **Link-Click Detection** | **Not Provided by Meta (Compliant Redirect Required)** | Instagram never sends a webhook when a user taps a `web_url`. **Compliant industry solution:** DMRoot generates a unique short redirect URL (`https://<api-domain>/r/{short_code}`) per execution, logs human `GET` clicks (filtering out Meta link-preview crawler bots & `HEAD` requests), and returns `302 Found` to the customer's destination URL! |
| **Email Collection in DM** | **Supported via Normal Text Reply** | Because Instagram disabled `user_email` quick replies, DMRoot asks the user to type their email, waits for the next `instagram.message.received` webhook from that `IGSID`, extracts & validates the email address, and replies with confirmation. |

> **Important Note on Meta's `facebookexternalhit` Link Preview Crawler:**
> When you send a URL inside an Instagram DM, Meta's servers sometimes send an automated preview fetch (`HEAD` or `GET` with `facebookexternalhit` / `Facebot` / `Meta-ExternalAgent` User-Agent) to generate a link preview card! If DMRoot blindly counted that bot hit as a "link click", the Follow-up DM would get falsely cancelled! Phase 5.7's redirect route **must filter out `HEAD` requests and known Meta/preview bot User-Agents** so only real human taps mark `clicked_at`!

---

## 4. Detailed Step-by-Step Gap Analysis & Exact Code Changes Required

Below is every single layer of your current codebase, split cleanly into:
- **UNCHANGED** (keep as-is)
- **UPDATE** (targeted changes to existing files)
- **NEW** (new migrations, modules, handlers, and endpoints)

---

### A. Database Schema Changes (New Migrations `0026`–`0029`)

#### 1. `0026_automations_add_execution_state_and_loop_support.sql` (UPDATE existing tables)
- **`automation_executions`**:
  - Add `state_data JSONB NOT NULL DEFAULT '{}'::jsonb` (with `CHECK (jsonb_typeof(state_data) = 'object')`).
    *Stores non-PII runtime workflow variables across pauses/resumes:*
    - `recipient_igsid` (from Private Reply / Postback)
    - `last_user_interaction_at` (ISO timestamp governing the 24h Meta window!)
    - `waiting_for_event` (`"postback"`, `"message"`, `"delay"`, or `NULL`)
    - `expected_postback_prefix` / `expected_step_id`
    - `follow_verified` (`true` / `false` / `null`)
    - `follow_check_attempts` (`int`)
    - `tracked_link_id` (`UUID`)
    - `email_attempts` (`int`)
    - `contact_id` (`UUID`)
  - Add `last_user_interaction_at TIMESTAMPTZ` column (fast SQL check for 24h expiry without digging into JSONB).
- **`automation_step_executions`**:
  - **Crucial Fix for Looping Steps** (e.g., user clicks *"Check Again"* 3 times on Follow Gate, or types an invalid email twice!):
    Currently `uq_step_executions_execution_step` is `UNIQUE (execution_id, step_id)`.
    - **Recommended cleanest approach (no constraint breakage!):** Keep `UNIQUE (execution_id, step_id)` and reuse the existing row via `retry_count = retry_count + 1`, storing an `attempts: [...]` summary array inside `result_metadata` — OR add `attempt_no INTEGER NOT NULL DEFAULT 1` and change the constraint to `UNIQUE (execution_id, step_id, attempt_no)`. *(See Section 6 Open Decision #3!)*

#### 2. `0027_contacts_create_contacts_and_captures.sql` (NEW shared multi-platform tables)
- **`contacts`** (reusable across Instagram, WhatsApp, Telegram!):
  - `id UUID PK`, `org_id UUID NOT NULL`, `connected_account_id UUID NOT NULL`, `platform VARCHAR(30) NOT NULL`
  - `external_user_id VARCHAR(100) NOT NULL` (IGSID / WA ID / TG user ID)
  - `username VARCHAR(150)`, `display_name VARCHAR(200)`
  - `email VARCHAR(320)` (nullable; normalized lowercase)
  - `is_following BOOLEAN` (nullable; last verified status), `follow_checked_at TIMESTAMPTZ`
  - `last_interacted_at TIMESTAMPTZ`, `opted_out BOOLEAN NOT NULL DEFAULT FALSE`
  - `metadata JSONB NOT NULL DEFAULT '{}'::jsonb`
  - `created_at`, `updated_at`
  - **Constraints:** `UNIQUE (org_id, connected_account_id, external_user_id)`, composite FK `(connected_account_id, org_id, platform) REFERENCES connected_accounts (id, org_id, platform)`.
- **`contact_captures`** (audit trail of collected emails / future lead fields per automation!):
  - `id UUID PK`, `org_id UUID NOT NULL`, `contact_id UUID NOT NULL REFERENCES contacts(id) ON DELETE CASCADE`
  - `automation_id UUID NOT NULL`, `execution_id UUID NOT NULL`
  - `field_name VARCHAR(60) NOT NULL` (e.g. `'email'`), `field_value TEXT NOT NULL`
  - `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
  - **Constraints:** `UNIQUE (execution_id, field_name)` (idempotent — duplicate webhook never saves two duplicate email captures!).
- **Meta Data Deletion Compliance:** Update `webhooks/service.py:handle_data_deletion` to delete/scrub `contacts` and `contact_captures` for that user's accounts too!

#### 3. `0028_automations_create_tracked_links.sql` (NEW shared table)
- **`automation_tracked_links`**:
  - `id UUID PK`, `org_id UUID NOT NULL`, `automation_id UUID NOT NULL`, `execution_id UUID NOT NULL`, `connected_account_id UUID NOT NULL`
  - `short_code VARCHAR(32) NOT NULL UNIQUE` (cryptographically random URL-safe token, e.g., `secrets.token_urlsafe(9)` -> 12 chars)
  - `destination_url TEXT NOT NULL` (strictly `http://` or `https://`, validated at automation save)
  - `first_clicked_at TIMESTAMPTZ` (NULL until first human click!)
  - `last_clicked_at TIMESTAMPTZ`
  - `click_count INTEGER NOT NULL DEFAULT 0 CHECK (click_count >= 0)`
  - `bot_hit_count INTEGER NOT NULL DEFAULT 0 CHECK (bot_hit_count >= 0)`
  - `expires_at TIMESTAMPTZ` (optional link expiration, e.g. 90 days; NULL = never expires)
  - `created_at`, `updated_at`
  - **Indexes:** Unique index on `short_code` (ultra-fast `GET /r/{short_code}` lookup!), index on `(org_id, automation_id)` for click-rate analytics, index on `(execution_id)`.

#### 4. `0029_automations_update_comment_to_dm_template_v2.sql` (UPDATE seed row)
- Update `automation_templates` row for `('instagram', 'comment_to_dm')`:
  - Bump `version = 2`, `schema_version = 2`, update `config_schema` metadata to reflect new supported actions & capabilities.
  - Existing v1 automations in `automations` stay `schema_version = 1` and work seamlessly via `upgrade_config()`!

---

### B. Meta / Instagram Integration Changes (`app/integrations/`)

| File | Change Type | Exact Changes Required |
|---|---|---|
| `app/integrations/meta/meta_constants.py` | **UPDATE** | 1. Update `INSTAGRAM_WEBHOOK_FIELDS = ("comments", "messages", "messaging_postbacks")`.<br>2. Add `EVENT_TYPE_POSTBACK = "postback"`.<br>3. Add button/template limits: `MAX_BUTTON_TITLE_LENGTH = 20`, `MAX_TEMPLATE_BUTTONS = 3`, `MAX_POSTBACK_PAYLOAD_LENGTH = 1000`, `MAX_FOLLOWUP_DELAY_SECONDS = 23 * 3600` (23h safety cap inside Meta's 24h window!), `ERROR_CODE_USER_CONSENT_REQUIRED = 230`. |
| `app/integrations/meta/errors.py` | **UPDATE** | Add `MetaUserConsentRequiredError(MetaApiError)` mapped to Meta Graph error code `230` (so follow-verification handles missing consent cleanly instead of treating it as a generic permission failure!). |
| `app/integrations/events.py` | **UPDATE** | Add optional fields to `InboundEvent`:<br>- `postback_payload: str | None = None`<br>- `postback_title: str | None = None`<br>- `quick_reply_payload: str | None = None`<br>- `message_id: str | None = None` |
| `app/integrations/instagram/webhook_parser.py` | **UPDATE** | 1. Update `split_instagram_payload()` to ALSO iterate `entry.get("messaging")`!<br>   - If `item.get("postback")` -> emit `RawEvent(event_type="postback", dedupe_key=f"postback:{mid or f'{sender}:{timestamp}:{payload_hash}'}", ...)`<br>   - If `item.get("message")` (and NOT `is_echo` and NOT `is_deleted`) -> emit `RawEvent(event_type="message", dedupe_key=f"message:{mid}", ...)`<br>2. Update `to_inbound_event()` to:<br>   - Handle `postback` -> canonical `event_type = "instagram.postback.received"` with `postback_payload` & `postback_title`.<br>   - Extract `message.quick_reply.payload` on `instagram.message.received`! |
| `app/integrations/instagram/client.py` | **UPDATE** | Add 4 new clean methods (reusing `graph_request`):<br>1. `send_private_reply_with_buttons(*, comment_id, text, buttons)` (Button Template on `comment_id`, with quick-reply variant `send_private_reply_with_quick_replies`).<br>2. `send_button_template(*, recipient_id, text, buttons)` (`POST /{ig-id}/messages` with `template_type: "button"`, supporting `postback` and `web_url` buttons; validates `<= 3` buttons & `<= 20` char titles!).<br>3. `send_quick_replies(*, recipient_id, text, quick_replies)` (optional alternative).<br>4. `get_user_profile(*, igsid)` (`GET /{igsid}?fields=name,username,is_user_follow_business` -> returns typed `InstagramUserProfile(igsid, name, username, is_user_follow_business)`!). |

> **Remember for Existing Connected Accounts:**
> When you add `"messaging_postbacks"` to `INSTAGRAM_WEBHOOK_FIELDS`:
> 1. You must also toggle **`messaging_postbacks` = Subscribed** in your Meta App Dashboard → Webhooks.
> 2. Any Instagram account connected *before* Phase 5.7 must either reconnect OR run a one-time helper task calling `POST /{ig-id}/subscribed_apps` with the updated fields so Meta sends postbacks for that account!

---

### C. Shared Execution Engine Upgrades (`app/modules/automations/engine/`)

This is the core engineering upgrade — and once built, **every future platform (Story Reply, WhatsApp, Telegram)** gets `BRANCH`, `WAIT`, and `DELAY` for free!

| File | Change Type | Exact Changes Required |
|---|---|---|
| `app/modules/automations/templates/base.py` | **UPDATE** | Enhance `CompiledStep` (already has `on_true`/`on_false`!):<br>- Add optional `next_step_id: str | None = None` (explicit jump target after an action/wait/delay, or `"end"`).<br>- Add optional `timeout_step_id: str | None = None` and `timeout_seconds: int | None = None` (for `WAIT` steps — e.g., if user never clicks Opening DM within 24h, cleanly expire!). |
| `app/modules/automations/engine/executor.py` | **UPDATE** | Upgrade `AutomationExecutor` from a simple linear `for step in plan.steps:` loop to a **graph-safe, resumable step-pointer runner**:<br>1. **Inbound Event Routing (Resume FIRST, Trigger NEW Second!):**<br>   - In `handle_inbound_event(event)`: if `event.event_type` is `instagram.postback.received` or `instagram.message.received`:<br>     a) If `postback_payload` / `quick_reply_payload` carries a signed execution token (`dmr:v1:<exec_id>:<step_id>:<tag>`), look up that exact `waiting` execution directly!<br>     b) Else look up the most recent `waiting` execution for `(connected_account_id, external_actor_id=event.sender_id)` (uses existing `idx_automation_executions_waiting_actor`!).<br>     c) If a waiting execution matches, update `last_user_interaction_at = NOW()`, store incoming event metadata in `state_data`, and enqueue `execute_run(execution_id)` to **resume from `current_step_id`**!<br>     d) Only if no waiting execution consumes the message do we check new triggers (prevents email replies from accidentally firing other keyword automations!).<br>2. **Step-Pointer Execution Loop (`while current_step_id != "end"` with max-step safety guard e.g. 50 steps to prevent any bug-induced infinite loop!):**<br>   - `StepType.CONDITION` / `StepType.BRANCH`: evaluates condition handler (now can be **async**, e.g. for `instagram.check_follow_status` or `link.was_clicked`!) and jumps to `step.on_true` or `step.on_false`!<br>   - `StepType.ACTION`: runs action handler; merges `result.state_updates` into `execution.state_data` (e.g., saves `recipient_igsid`, `tracked_link_id`, `contact_id`); follows `step.next_step_id` (or next sequential step)!<br>   - `StepType.WAIT`: persists `execution.status = 'waiting'`, `current_step_id = step.step_id`, `waiting_reason = ...`, `resume_at = now + timeout_seconds`, step `status = 'waiting'`, and **exits the worker immediately** (zero sleeping workers!).<br>   - `StepType.DELAY`: persists `execution.status = 'waiting'`, `current_step_id = step.next_step_id`, `waiting_reason = 'delay_timer'`, `resume_at = now + delay_seconds`, and **exits immediately**!<br>3. **Add `resume_due_waiting_executions()`**:<br>   - Called by Celery Beat every 1 minute! Queries `idx_automation_executions_waiting_resume` (`status = 'waiting' AND resume_at <= NOW()`), distinguishes `delay_timer` (advance to next step!) vs `wait_timeout` (e.g., user never clicked Opening DM -> mark execution `expired`/`succeeded`/`cancelled` cleanly!). |
| `app/modules/automations/engine/actions.py` | **UPDATE** | Add `state_data: dict[str, Any]` to `ActionExecutionContext` (read-only snapshot of execution variables) and `state_updates: dict[str, Any] = field(default_factory=dict)` to `ActionResult` (so actions can persist `recipient_igsid`, `tracked_link_id`, `follow_check_attempts`, etc. cleanly!). |
| `app/modules/automations/engine/conditions.py` | **UPDATE** | 1. Keep `MediaScopeCondition`, `ExcludeCommentRepliesCondition`, `KeywordMatchCondition`, `ConditionGroupCondition` **100% unchanged**!<br>2. Support **async** condition evaluation (or a separate `AsyncConditionHandler` base class) for I/O-backed conditions like `instagram.is_follower` (calls Meta API) and `tracking.link_clicked` (checks `automation_tracked_links.first_clicked_at IS NOT NULL`)! |
| `app/modules/automations/execution_repository.py` | **UPDATE** | Add queries for:<br>- `find_waiting_execution_by_id_or_actor(...)`<br>- `suspend_execution_waiting(execution_id, current_step_id, waiting_reason, resume_at, state_data)`<br>- `update_execution_state_data(execution_id, state_patch, last_user_interaction_at)`<br>- `list_due_waiting_executions(now, limit)`<br>- `cancel_waiting_followup_for_execution(execution_id)` (optional instant cleanup on link click!) |
| `app/workers/tasks/automation_tasks.py` & `app/workers/celery_app.py` | **UPDATE** | Add 1-minute Celery Beat job `automations.resume_due_waiting` (`schedule: 60.0`) calling `automation_executor.resume_due_waiting_executions()`. |

---

### D. Instagram Module Updates (`app/modules/instagram/`)

| File | Change Type | Exact Changes Required |
|---|---|---|
| `app/modules/instagram/capabilities.py` | **UPDATE** | Add OAuth scope mappings in `INSTAGRAM_CAPABILITY_SCOPES` for:<br>- `CAP_IG_FOLLOW_GATE_CONSENTED_DM` (`instagram_business_basic`, `instagram_business_manage_messages` / unified equivalents)<br>- `CAP_IG_INTERACTIVE_TEMPLATES` (Button Templates & Postback webhooks)<br>- Keep `CAP_IG_FOLLOW_GATE_COMMENT_TIME` as `UNSUPPORTED` (honest!), and upgrade `CAP_IG_FOLLOW_GATE_CONSENTED_DM` description to reflect Phase 5.7 support! |
| `app/modules/instagram/policy.py` | **UPDATE** | Add runtime action eligibility rules for:<br>- `instagram.send_button_template` (enforces 24h window from `last_user_interaction_at`!)<br>- `instagram.send_dm` (enforces 24h window from `last_user_interaction_at`!)<br>- `instagram.check_follow_status` (requires valid `recipient_igsid` + user interaction consent!). |
| `app/modules/instagram/media_service.py` | **UPDATE (Small Polish)** | Add convenience fields to `InstagramMediaResponseItem` for your Step 1 UI card & Show All modal:<br>- `display_type: Literal["post", "reel", "carousel", "video"]` (clean UI badge)<br>- `preview_image_url: str | None` (`thumbnail_url or media_url`)<br>- `caption_preview: str | None` (first 120 chars cleanly truncated)<br>- Add `has_more: bool` (`next_cursor is not None`) on `InstagramMediaListResponse`. |
| `app/modules/instagram/actions/opening_dm.py` | **NEW** | Sends the interactive Opening DM Private Reply (`recipient.comment_id`) with configurable text + CTA `postback` button (`dmr:v1:<exec_id>:opening_dm:start`). Enforces 7-day window + rate limiter + atomic `ig.dm_sent` quota reserve/commit/release/retain. Saves returned `recipient_id` (`IGSID`) into `state_updates`! |
| `app/modules/instagram/actions/send_link_dm.py` | **NEW** | Creates a unique `automation_tracked_links` row (when click tracking or follow-up is enabled), builds a Button Template (`[Get Your Resource]` `web_url` button pointing to `/r/{short_code}` or raw URL), enforces 24h window + rate limiter + atomic `ig.dm_sent` quota, and sends via `InstagramClient.send_button_template`. |
| `app/modules/instagram/actions/send_follow_prompt_dm.py` | **NEW** | Sends Branch B's *"Please follow us first!"* Button Template with 2 buttons:<br>1. `web_url`: `https://www.instagram.com/{account_username}/` (*"Visit Profile"*)<br>2. `postback`: `dmr:v1:<exec_id>:follow_recheck:verify` (*"I'm Following!"*)<br>Also increments `follow_check_attempts` and enforces `ig.dm_sent` quota + 24h window! |
| `app/modules/instagram/actions/send_text_dm.py` | **NEW** | Reusable standard 24h DM action used by **Follow-up Reminder DM** (with Button Template `[Get Your Resource]`!), **Email Request Prompt**, **Invalid Email Retry Prompt**, **Email Confirmation DM**, and **Follow-Check Max Retries Fallback**! Always enforces 24h window + rate limit + atomic `ig.dm_sent` quota! |
| `app/modules/instagram/conditions/follow_check.py` | **NEW** | Async condition `instagram.is_follower`: calls `InstagramClient.get_user_profile(igsid)`, persists `contacts.is_following`, handles Meta Error 230 / unavailable gracefully per `on_verification_unavailable` config, and returns `matched=True/False`! |
| `app/modules/instagram/conditions/email_capture.py` | **NEW** | Extracts & validates email from the incoming reply text using regex + `email-validator`, saves to `contacts` + `contact_captures`, handles opt-out words (`"stop"`, `"no thanks"`, `"skip"`), and enforces `max_email_attempts`! |
| `app/modules/instagram/templates/comment_to_dm.py` | **UPDATE** | Add **`CommentToDmConfigV2`** (`schema_version = 2`) with structured blocks:<br>- `media_scope`, `media_ids`, `include_comment_replies`, keyword config *(unchanged!)*<br>- `public_reply` *(optional, kept for backward compatibility!)*<br>- `opening_dm` (`enabled`, `message`, `button_text` <= 20 chars, `wait_timeout_hours`)<br>- `follow_verification` (`enabled`, `prompt_message`, `visit_profile_button_text` <= 20, `verify_button_text` <= 20, `not_following_retry_message`, `max_rechecks` 1..5, `on_verification_unavailable`)<br>- `link_dm` (`message`, `link_url`, `button_text` <= 20, `track_clicks`)<br>- `followup_dm` (`enabled`, `delay_minutes` 1..1380 [< 24h!], `message`, `button_text` <= 20)<br>- `email_collection` (`enabled`, `position`: `"before_link"` or `"after_link"` or `"after_followup"`, `prompt_message`, `invalid_email_message`, `confirmation_message`, `max_attempts` 1..3, `wait_timeout_hours`)<br>- Implement `upgrade_config(from_version=1)` so every v1 automation keeps running seamlessly!<br>- Update `compile_plan()` to emit the full branch + wait + delay step graph! |
| `app/modules/instagram/bootstrap.py` | **UPDATE** | Register the new triggers (`instagram.postback.received`, `instagram.message.received`), new async conditions (`instagram.is_follower`, `tracking.link_clicked`, `input.valid_email`), and new actions (`opening_dm`, `send_follow_prompt_dm`, `send_link_dm`, `send_text_dm`). |

---

### E. New Modules & API Endpoints Required

| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| `GET` | `/r/{short_code}` *(mounted at root, outside `/api/v1` for clean short DM URLs!)* | Public | **Tracked Link Redirect:** Filters out `HEAD` & Meta preview bots; records `first_clicked_at` / `click_count` on `automation_tracked_links`; returns `302 Found` to `destination_url` with `Cache-Control: no-store`! |
| `POST` | `/api/v1/automations/preview` *(or `/validate`)* | Org Admin / Member | Validates a draft Comment-to-DM v2 config **without saving** and returns: (1) field validation errors, (2) visual workflow graph/blocks for the builder UI, and (3) rendered sample DM previews for Opening DM, Follow Prompt, Link DM, Follow-up DM, and Email Prompt! |
| `GET` | `/api/v1/contacts` | Org Member / Admin | Lists captured contacts for the organization (filterable by `platform`, `has_email=true`, `connected_account_id`, `automation_id`, paginated). |
| `GET` | `/api/v1/automations/{automation_id}/leads` | Org Member / Admin | Lists emails captured specifically by one automation (plus link-click count & click-through rate in `/analytics`!). |
| **UPDATE** | `GET /api/v1/automations/{automation_id}/analytics` | Org Member / Admin | Extend `AutomationAnalyticsResponse` with funnel metrics: `opening_dm_sent`, `button_clicked`, `follow_verified`, `link_dm_sent`, `link_clicked`, `followup_sent`, `emails_collected`! |

---

## 5. Exact Compiled Workflow Graph (How Phase 5.7 Runs End-to-End)

```text
[Trigger: instagram.comment.created]
   |
   +--> (1) media_scope_check         (if specific_media)       --false--> END
   +--> (2) comment_reply_filter      (if top-level only)       --false--> END
   +--> (3) keyword_check             (unchanged engine!)       --false--> END
   +--> (4) public_comment_reply      (optional, if enabled)
   +--> (5) send_opening_dm           (Private Reply + Button; saves IGSID)
   +--> (6) wait_opening_click        (status='waiting', waits for Postback; timeout=24h)
             |
             | [User clicks Opening DM button -> Postback webhook arrives!]
             | [Updates last_user_interaction_at -> 24h window OPEN + Consent GRANTED!]
             v
   +--> (7) check_follow_status       (if follow_verification.enabled)
             |-- TRUE (or unavailable+fallback) ----------------------------------+
             |-- FALSE (attempts < max_rechecks):                                 |
             |      +--> (7b) send_follow_prompt_dm (Visit Profile + Check Again) |
             |      +--> (7c) wait_follow_recheck   (waits for Postback) ---------+---> loops back to (7)!
             |-- FALSE (attempts >= max_rechecks):                                |
                    +--> (7d) send_max_retry_msg --> END                          |
                                                                                  v
   +--> (8) [Optional: email_collection IF position == "before_link"]
   +--> (9) send_link_dm              (Creates /r/{short_code}, sends Button Template)
             |
             +--> (10) delay_before_followup  (if followup_dm.enabled; status='waiting', resume_at=NOW+delay)
                        | [Celery Beat wakes execution after delay]
                        v
             +--> (11) check_link_clicked     (SQL check: first_clicked_at IS NOT NULL)
                        |-- CLICKED     --> skip follow-up -> (13)
                        |-- NOT CLICKED --> (12) send_followup_dm (re-checks 24h window!) -> (13)
                                                                                              |
   +--> (13) [Optional: email_collection IF position == "after_link" / "after_followup"] <---+
             |  +--> send_email_prompt_dm
             |  +--> wait_email_reply (waits for user DM text; timeout=min(configured, remaining 24h))
             |  +--> validate_and_save_email
             |        |-- VALID   --> save to contacts + contact_captures --> send_confirmation_dm --> END
             |        |-- INVALID (< max_attempts) --> send_retry_prompt --> wait_email_reply
             |        |-- OPT-OUT or MAX ATTEMPTS  --> END cleanly
             v
           [END: status = 'succeeded']
```

---

## 6. Important Architectural & Product Decisions — Please Review & Approve Before Coding!

Before we write any Phase 5.7 blueprint code, please confirm your preference on these **6 key decisions**:

### Decision 1 — Opening DM Button Format (Meta Compatibility Check!)
- **Recommendation:** Use **Instagram Button Template** (`template_type: "button"` with 1 `postback` button, title <= 20 chars) for Opening DM, Follow Prompt, and Link DM because it works on **both mobile & desktop** and stays permanently visible in the DM bubble.
- **Action before Phase 5.7B:** When you do your Phase 5.5 live Meta test, we will run ONE quick test call sending a Button Template via `recipient: {"comment_id": ...}` to confirm your Meta App + `instagram_login` accepts it (and if Meta restricts `comment_id` to plain text/quick reply on your app, we seamlessly support Quick Reply / plain-text fallback!).

### Decision 2 — Where Should Optional Email Collection Run?
Look closely at Section 8 of your spec:
- If `Link Clicked -> End Automation` happens *before* Email Collection, then users who click your link will **never** be asked for their email!
- **Recommendation:** Allow `email_collection.position` to be chosen by the creator:
  1. **`before_link`** *(Recommended default for lead generation!)*: Comment → Opening DM → Follow Check → Collect Email → Send Link!
  2. **`after_link`** *(Best for low-friction delivery)*: Send Link → ask for email right after (regardless of click, or after follow-up).
  3. **`after_followup_only`**: Only ask users who completed the follow-up branch.

### Decision 3 — Follow Verification Unavailable Fallback
When `GET /{IGSID}?fields=is_user_follow_business` fails (e.g., Meta Error 230, user privacy restriction, or Meta transient error):
- **Option A (Recommended default):** `on_verification_unavailable = "proceed_anyway"` — log `FOLLOW_CHECK_UNAVAILABLE` on the step and deliver the link so a legitimate commenter isn't stuck forever because of a Meta API glitch.
- **Option B (Strict):** `on_verification_unavailable = "stop_with_message"` — send a polite message and stop.
- Let creators choose per automation (defaulting to Option A)!

### Decision 4 — Follow-up Delay Maximum Cap
Because Meta's 24-hour messaging window **does not reset on link clicks**:
- **Recommendation:** Enforce `delay_minutes` between **`1` minute and `1,380` minutes (23 hours)** in Pydantic validation, and always verify `now - last_user_interaction_at < 24h` right before sending! (Also explain this clearly in the UI tooltip.)

### Decision 5 — Billing Metering (`ig.dm_sent`) for Multi-DM Conversations
In Phase 5.7, one comment can trigger 2–5 outbound DMs (Opening DM + Follow Prompt + Link DM + Follow-up DM + Email Prompt/Confirmation).
- **Option A (Recommended):** Count **1 `ig.dm_sent` unit per outbound DM sent** (matches the feature name literally, protects your Meta rate limits & API costs, and reuses `EntitlementService.reserve_usage` identically across every DM action).
- **Option B:** Count 1 unit per triggered execution (risks abuse if a user loops 5+ DMs on a cheap plan).

### Decision 6 — Keep Public Comment Reply in v2?
- **Recommendation:** **Yes — keep `public_reply` as an optional toggle (default `enabled = False` or `True`) in `CommentToDmConfigV2`!** That way Phase 5 v1 automations upgrade cleanly with zero lost functionality, and creators still get the huge Instagram algorithm boost from public comment replies!

---

## 7. Recommended Implementation Plan for Phase 5.7 (Incremental Sub-Phases!)

Do **NOT** build all of Phase 5.7 in one giant jump. Once your Phase 5.5 MVP server passes live Meta testing and you approve the 6 decisions above, we will deliver Phase 5.7 as **5 small, testable learning blueprints**:

| Sub-Phase | Scope | What You Can Test Immediately After |
|---|---|---|
| **Phase 5.7A — Database & Media Polish** | Migrations `0026`–`0029` (`state_data`, `contacts`, `contact_captures`, `automation_tracked_links`, template v2 seed) + small Media Picker response polish (`preview_image_url`, `display_type`, `has_more`) | Run migrations, inspect constraints, test `GET /media?limit=3` + `?limit=20&after=...` |
| **Phase 5.7B — Meta Messaging & Interactive Client** | Subscribe `messaging_postbacks`, parse `entry[].messaging[]` (`postback`, `quick_reply`, `message`), add `send_button_template`, `send_private_reply_with_buttons`, and `get_user_profile` (`is_user_follow_business`) | Unit-test webhook parser + live test 1 Button Template & 1 `is_user_follow_business` call on your Meta dev account! |
| **Phase 5.7C — Resumable Branch/Wait/Delay Engine** | Upgrade `AutomationExecutor` to step-pointer runner with `BRANCH`, `WAIT`, `DELAY`, `state_data`, inbound postback/message resumption, and 1-min Celery Beat timer (`automations.resume_due_waiting`) | Run unit & integration tests proving pause → postback resume, delay timer resume, and crash safety! |
| **Phase 5.7D — Comment-to-DM v2 Template, Actions & Redirect Tracker** | `CommentToDmConfigV2` + `upgrade_config(v1->v2)`, `opening_dm`, `follow_check` (capped loop), `send_link_dm`, `GET /r/{short_code}` (bot-filtered redirect), `followup_dm`, `email_collection` + `GET /contacts` & `/leads` + expanded `/analytics` | Full end-to-end interactive test: Comment → Opening Button → Follow Check → Link Button → Click/No-Click Follow-up → Email Capture! |
| **Phase 5.7E — Visual Builder Preview API & E2E Tests** | `POST /api/v1/automations/preview` (live message previews + visual node/edge graph + pre-publish validation), Meta Data Deletion update for `contacts`, full E2E & security test suite | Complete frontend-ready visual builder contract + full automated test coverage! |

---

## 8. Suggested Next Order of Action

1. **First:** Finish booting your **Phase 5.5 MVP** and run **1 live Meta Comment-to-DM test** (also testing whether Meta accepts a Button Template on `comment_id` with your `instagram_login` app!).
2. **Second:** Review the **6 Decisions in Section 6** above and tell me your choices (or any tweaks to the flow).
3. **Third:** Ask for **Phase 5.7A** when ready — and we will build it cleanly inside `learning_blueprint/phase_5_7_comment_to_dm_v2/`!
