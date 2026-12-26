# DMRoot — Next Phases & WhatsApp Business Implementation Guide

> **Purpose:** Once your **Stage 1 MVP (Instagram Comment-to-DM + Billing & Entitlements)** passes manual testing, this document shows:
> 1. What you can build next on Instagram (**Phase 6**).
> 2. **Everything required to configure and implement WhatsApp Business Cloud API (Phase 7)** — both inside the Meta Dashboard and inside DMRoot's backend, reusing 100% of your shared Automation Engine and Billing Engine!
> 3. A quick preview of Telegram Bots, AI Agents, and live Payment Gateways.
>
> **Research Date:** `2026-12-26` (verified against official Meta WhatsApp Cloud API documentation).

---

## 1. What Comes Right After MVP Manual Testing (Phase 6 — Instagram Expansion & Production Hardening)

Once Instagram Comment-to-DM works end-to-end with your test accounts, here are the highest-value next layers—**none of these require redesigning your database or rewriting the shared engine**:

| Feature | How It Plugs Into What You Already Built | Effort |
|---|---|---|
| **1. Instagram Story Reply Automation** | Update `instagram/webhook_parser.py` to parse `entry[].messaging[]` story-reply events -> register trigger `instagram.story.reply` -> add action `instagram.send_dm` (24h window) -> add `StoryReplyConfigV1` template + 1 seed row in `automation_templates`. | Small |
| **2. Instagram DM Keyword Reply** | Reuses `entry[].messaging[]`, `instagram.message.received`, existing `keyword_match` condition, and `instagram.send_dm` action -> add `DmKeywordConfigV1` template + 1 seed row. | Small |
| **3. Delays & Waiting States (Non-Blocking)** | Your `automation_executions` table **already has** `status = 'waiting'`, `waiting_reason`, `resume_at`, and both partial indexes (`idx_automation_executions_waiting_resume` & `idx_automation_executions_waiting_actor`)! Add a 5-minute Celery Beat job to resume elapsed delays and match incoming user replies. | Medium |
| **4. Two-Step Consented Follow Gate** | Built on top of `waiting` state: Step 1 sends a Private Reply with a prompt/quick-reply -> pauses in `waiting` -> Step 2 fires when the user replies (establishing Meta User Consent) -> calls `GET /{IGSID}?fields=is_user_follow_business` -> sends the gated link if `true`! | Medium |
| **5. Real Payment Gateway (Razorpay / Stripe / Paddle / Dodo)** | Implement ONE new class inheriting `PaymentProvider` in `app/integrations/payments/` (`create_checkout`, `cancel_subscription`, `verify_webhook_signature`, `parse_webhook_event`) and switch `PAYMENT_PROVIDER=...` in `.env`. Zero changes to `BillingService` or `EntitlementService`! | Medium |
| **6. Unified Inbox & Human Handoff** | Add `contacts` & `conversations` tables so human agents can view threads and toggle `human_takeover = TRUE` (which pauses automated replies for that contact). | Medium–Large |

---

## 2. WhatsApp Business Cloud API — Complete Configuration & Implementation Plan (Phase 7)

Because you built DMRoot with a **Shared Automation Core + Platform Plugins + Billing Feature Registry**, adding WhatsApp does **NOT** touch `app/modules/automations/` or `app/modules/billing/`! Even the billing feature code `wa.enabled` is **already seeded** in your `features` table (`0019_billing_seed_initial_data.sql`)!

---

### Part A — Meta Business & WhatsApp Cloud API Configuration (External Setup)

Before writing WhatsApp code, set up these items in the **Meta Developer Portal** & **Meta Business Suite**:

1. **Meta Business Portfolio & Verification**
   - Create/verify a Meta Business Account (required for production messaging limits and official Business display name).
2. **Create / Configure Meta App with "WhatsApp" Product**
   - Add the **WhatsApp** product in `developers.facebook.com`.
   - Start testing immediately using Meta's free **Test WhatsApp Business Phone Number** (allows up to 5 whitelisted test recipient numbers before App Review!).
3. **WhatsApp Business Account (WABA) & Phone Number Registration**
   - For production: attach a real phone number (cannot currently be registered on the regular WhatsApp consumer/business mobile app), verify via SMS/voice call, and record:
     - **WABA ID** (`external_business_id` in `connected_accounts`)
     - **Phone Number ID** (`platform_account_id` in `connected_accounts` — this is what Meta sends in webhooks and what you post to in `POST /{phone-number-id}/messages`!)
4. **Authentication & Tokens**
   - **Self-serve SaaS onboarding (recommended for customers)**: Use **WhatsApp Embedded Signup** (Facebook Login for Business with WhatsApp config ID) so customers connect their own WABA + phone number inside DMRoot without copying tokens manually!
   - **Internal / Testing**: Create a **System User** in Meta Business Settings, assign the WABA, and generate a **Permanent System User Access Token** (encrypt with Fernet via `encrypt_token()` just like Instagram!).
5. **Required Permissions (Official Meta Docs, `2026-12-26`)**
   - `whatsapp_business_messaging` — required to send/receive messages and receive webhooks.
   - `whatsapp_business_management` — required to read WABA settings, phone numbers, and sync/create approved Message Templates.
6. **Webhook Configuration**
   - Callback URL: `https://<your-domain>/api/v1/webhooks/whatsapp`
   - Verify Token: `WHATSAPP_WEBHOOK_VERIFY_TOKEN` (in `.env`)
   - Signature header: `X-Hub-Signature-256` (signed with Meta App Secret — **reuses your existing `app/integrations/meta/signature.py:verify_signature()`!**)
   - Subscribe to webhook fields:
     - `messages` (inbound text, media, interactive button replies, location, etc.)
     - `statuses` (delivery receipts: `sent` -> `delivered` -> `read` -> `failed`)

---

### Part B — Critical Differences Between WhatsApp and Instagram (Don't Mix Them Up!)

| Rule | Instagram | WhatsApp Business Cloud API |
|---|---|---|
| **External Account ID** | Instagram Professional Account ID | **Phone Number ID** (tied to a WABA ID) |
| **Free-Form Reply Window** | 7 days (1 Private Reply per comment); 24h after user DMs | **24-Hour Customer Service Window (CSW)**: opens/resets ONLY when the user messages or calls you. Outbound business messages do NOT reset it! |
| **Messaging Outside 24h Window** | Not allowed | **ONLY via Meta-Approved Message Templates** (`MARKETING`, `UTILITY`, `AUTHENTICATION`) pre-approved in WhatsApp Manager / Templates API! |
| **Delivery Confirmation** | Immediate HTTP response from Graph API | HTTP response returns `wamid` ("accepted"), then **asynchronous `statuses` webhooks** report `sent` -> `delivered` -> `read` -> `failed` (with exact failure code)! |
| **Opt-in & Quality Rating** | N/A | Strict user opt-in required for proactive templates; Meta tracks phone number **Quality Rating** (Green/Yellow/Red) and **Messaging Tier Limits** (250 / 1k / 10k / 100k unique users per 24h). |
| **Billing Feature Codes** | `ig.accounts`, `ig.automations_active`, `ig.dm_sent` | `wa.enabled` (already seeded!) + new metered/static codes via migration: `wa.accounts`, `wa.automations_active`, `wa.messages_sent`. |

---

### Part C — Exact Backend Files to Add for WhatsApp (Zero Changes to Shared Engine!)

Notice how cleanly WhatsApp mirrors your Instagram folder structure:

```text
1. Database Migrations (Additive Only — e.g., 0026–0028):
   - 0026_whatsapp_seed_billing_features.sql
       Add features: `wa.accounts` (static_limit), `wa.automations_active` (static_limit),
       `wa.messages_sent` (metered, billing_cycle) + assign plan limits in `plan_entitlements`.
   - 0027_whatsapp_create_message_templates.sql
       Table `whatsapp_message_templates` (org_id, connected_account_id, external_template_id,
       name, language, category, status ['APPROVED','PENDING','REJECTED'], components JSONB)
       synced from Meta so customers only pick APPROVED templates!
   - 0028_whatsapp_seed_automation_templates.sql
       Seed `('whatsapp', 'welcome_message')` and `('whatsapp', 'keyword_reply')` into
       `automation_templates`.

2. Small Enum / Policy One-Liners (Existing Files):
   - `app/core/enum/platform.py`: add `WHATSAPP = "whatsapp"` to `Platform` enum.
   - `app/modules/automations/policies.py`: add `"whatsapp": "wa.automations_active"` to
     `ACTIVE_AUTOMATION_FEATURE_BY_PLATFORM`.
   - `app/core/config.py`: add `whatsapp_webhook_verify_token` & `whatsapp_embedded_signup_config_id`.

3. New WhatsApp Integration Layer (`app/integrations/whatsapp/` — HTTP Only, No Business Logic):
   - `constants.py`        Graph base URL, message limits, error codes (e.g., 131047 = outside 24h window!)
   - `client.py`           `send_text_message()`, `send_template_message()`, `send_interactive_buttons()`,
                           `list_message_templates()` — reuses `app/integrations/meta/http.py`!
   - `webhook_parser.py`   Splits `object == "whatsapp_business_account"` into normalized `InboundEvent`
                           (`event_type = "whatsapp.message.received"`) + parses `statuses` updates!
   - `rate_limiter.py`     Per-phone-number Redis sliding window (Meta Cloud API MPS throughput limits).

4. New WhatsApp Platform Module (`app/modules/whatsapp/`):
   - `capabilities.py`     `whatsapp.messages.receive`, `whatsapp.messages.send_text`,
                           `whatsapp.messages.send_template`, `whatsapp.messages.send_interactive`
   - `policy.py`           `WhatsAppPolicyEvaluator(PlatformPolicyEvaluator)`:
                           - Checks `wa.enabled` entitlement + active account + WABA permissions
                           - Checks 24-hour Customer Service Window for free-form text actions
                           - Checks `status == 'APPROVED'` for template message actions!
   - `triggers.py`         `WhatsAppMessageReceivedTrigger(TriggerHandler)`
   - `actions/send_text.py`      Reserves `wa.messages_sent` -> calls `WhatsAppClient.send_text_message()`
   - `actions/send_template.py`  Reserves `wa.messages_sent` -> calls `WhatsAppClient.send_template_message()`
   - `templates/welcome_message.py`   `WelcomeMessageConfigV1` + `compile_plan()`
   - `templates/keyword_reply.py`     `WhatsAppKeywordReplyConfigV1` + `compile_plan()` (reuses `keyword_match`!)
   - `router.py`           `GET /api/v1/whatsapp/{account_id}/message-templates` + `POST .../sync`
   - `bootstrap.py`        `register_whatsapp_plugin()` called right next to `register_instagram_plugin()`!

5. Webhook Endpoint:
   - Add `GET /api/v1/webhooks/whatsapp` (verification challenge) and
     `POST /api/v1/webhooks/whatsapp` (signature check via `verify_signature`, store in existing
     `webhook_events` table where `'whatsapp'` is ALREADY allowed by migration `0020`, enqueue!)
```

### What You Do NOT Have to Touch When Adding WhatsApp
- `app/modules/automations/engine/executor.py` — **ZERO changes!**
- `app/modules/automations/engine/conditions.py` — **ZERO changes!** (`keyword_match`, `AND`/`OR` work out of the box!)
- `app/modules/automations/repository.py`, `service.py`, `router.py` — **ZERO changes!**
- `app/modules/billing/` & `app/modules/entitlements/` — **ZERO changes!** (Just insert the new `wa.*` feature rows in SQL!)
- `connected_accounts` & `webhook_events` tables — **ZERO schema changes!** (Already prepared in migration `0020`!)

---

## 3. Beyond WhatsApp (Phase 8 Preview)

- **Telegram Bots**: Follows the exact same plugin blueprint (`app/integrations/telegram/` + `app/modules/telegram/`). Uses bot token (Fernet-encrypted in `connected_accounts`), `X-Telegram-Bot-Api-Secret-Token` webhook header verification, `telegram.command.received` & `telegram.message.received` triggers, and `telegram.send_message` action with inline keyboards.
- **AI Agent Replies**: Can be added as one new `ActionHandler` (e.g., `ai.generate_reply`) billed via a new metered feature (`ai.messages_generated`) in `features`—works across Instagram, WhatsApp, and Telegram automatically!
