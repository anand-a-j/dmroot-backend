# Phase 5.7 — Interactive Comment-to-DM v2 Explained Simply (Plain-English Guide)

> **Who is this guide for?**
> You! This document explains the entire **Phase 5.7 Interactive Comment-to-DM workflow** in simple English: how a multi-step conversation pauses and resumes, why **Meta Policy is Priority #1** at every step, how link tracking and follow verification actually work under the hood, and which API endpoints your frontend visual builder calls.

---

## 1. Why Phase 5.7 Is a Huge Upgrade Over MVP v1

In **MVP v1** (Phase 5), Comment-to-DM was a **1-step megaphone**:
> Comment `"PRICE"` → DMRoot sends 1 plain-text DM → Done!

In **Phase 5.7 (v2)**, Comment-to-DM becomes a **smart, interactive, 2-way funnel** (just like ManyChat, built cleanly on your own multi-platform engine!):

```text
  [Stranger comments "PRICE" on your Reel]
                     |
                     v
  (Optional) Public Comment Reply ("Hey @alex, check your DMs!")
                     |
                     v
  1. OPENING DM (Private Reply with a Button: [Unlock Guide])
     --> Execution PAUSES in PostgreSQL (`status = 'waiting'`).
     --> Zero Celery workers sleep! Your server stays fast!
                     |
      [Stranger taps "Unlock Guide" in Instagram DM!]
      --> Meta sends a `messaging_postbacks` webhook!
      --> This gives DMRoot:
          (a) User Consent (unlocks Follow Verification!)
          (b) The user's IGSID
          (c) A fresh 24-hour Standard Messaging Window!
                     |
                     v
  2. FOLLOW VERIFICATION (Optional)
     Calls Meta: GET /{IGSID}?fields=is_user_follow_business
       |-- TRUE  --> Continue!
       |-- FALSE --> Sends [Visit Profile] + [I'm Following!] buttons
       |             --> PAUSES (`waiting`) until user taps "I'm Following!"
       |             --> Re-checks (capped at max 3 attempts — NO infinite loop!)
       |-- UNAVAILABLE (Meta Error 230 / restricted account)
                     --> Default: logs reason honestly & proceeds smoothly!
                     |
                     v
  3. EMAIL COLLECTION (Optional — Approved Default Position: BEFORE Link!)
     Sends: "Drop your email below to unlock your guide!"
     --> PAUSES (`waiting`) for user's DM reply!
     --> User replies: "Sure, my email is alex@gmail.com!"
     --> Extracts & validates `alex@gmail.com` -> saves in `contacts` & `contact_captures`!
     --> Sends confirmation DM! (If invalid: politely retries up to 2x; if "skip"/"stop": respects choice!)
                     |
                     v
  4. SEND LINK DM (Button Template: [Get Your Guide])
     --> Creates a unique DMRoot short link: `https://api.dmroot.com/r/x9K2mPq4R1aB`
     --> Sends Button Template DM with `[Get Your Guide]` pointing to that short link!
                     |
                     v
  5. FOLLOW-UP DM IF LINK NOT CLICKED (Optional — Max 23 Hours!)
     --> PAUSES (`status = 'waiting'`, `waiting_reason = 'delay_timer'`) for e.g. 60 minutes.
     --> If user taps `[Get Your Guide]`:
         `GET /r/x9K2mPq4R1aB` ignores Meta preview bots, records `first_clicked_at = NOW()`,
         and immediately 302-redirects to your real website!
     --> After 60 minutes, Celery Beat wakes the execution:
         - Did user click?  YES -> Stop cleanly! (Zero annoying duplicate reminder!)
         - Did user click?  NO  -> Re-checks Meta's 24h window -> Sends Follow-up Reminder DM!
                     |
                     v
               [DONE! status = 'succeeded']
```

---

## 2. How "Pausing" (`WAIT` & `DELAY`) Works Without Freezing Your Server

A common beginner question: *"If we wait 60 minutes before sending a Follow-up DM, does a Celery worker sit frozen for 60 minutes?"*

**NO! Never sleep inside a worker!** If 5,000 people comment on a viral Reel, sleeping workers would crash your entire server.

Instead, DMRoot uses **PostgreSQL State Suspension**:
1. When the execution reaches `wait_opening_click`, `wait_follow_recheck`, `wait_email_reply`, or `delay_before_followup`, the executor saves:
   - `status = 'waiting'`
   - `current_step_id = 'wait_opening_click'` (exact bookmark!)
   - `resume_at = NOW + 60 minutes` (or timeout)
   - `state_data = {"recipient_igsid": "...", "tracked_link_id": "...", "follow_check_attempts": 1}`
2. The Celery worker **finishes immediately in < 50 milliseconds** and moves on to other jobs!
3. Later, ONE of two things wakes that execution up from its exact bookmark:
   - **An Instagram user interacts** (clicks a Postback button or sends a DM reply) → webhook hits FastAPI → `AutomationExecutor` finds the waiting execution (using the tamper-proof HMAC token inside the button, or the user's IGSID!) → resumes right at the next step!
   - **A timer arrives** (`resume_at <= NOW()`) → **Celery Beat** runs `automations.resume_due_waiting` every 60 seconds → wakes due delay timers (to check link clicks) or cleans up expired wait timeouts!

---

## 3. Every Meta Policy Rule We Protect Automatically (Priority #1!)

Instagram will throttle, block, or reject apps that violate its messaging policies. Phase 5.7 enforces **all 9 Meta rules automatically**:

| # | Meta Policy / Technical Limit | How DMRoot Phase 5.7 Protects You Automatically |
|---|---|---|
| **1** | **Max 1 Private Reply per comment, within 7 days** | Enforced by `InstagramPolicyEvaluator` (7-day check) + PostgreSQL partial unique index `uq_step_executions_ig_private_reply_once` (physically impossible to send 2 private replies to 1 comment!). |
| **2** | **No follow-up DMs until user replies or taps a button** | Pydantic rejects enabling Follow Check / Email / Link / Follow-up unless `opening_dm.enabled = true`. Runtime policy also blocks any 24h DM if `last_user_interaction_at` is `NULL`. |
| **3** | **24-Hour Standard Messaging Window** (and clicking a link does NOT reset it!) | Follow-up delay is strictly capped at **`1,380` minutes (23 hours)**. Right before EVERY post-opening DM, `InstagramPolicyEvaluator` checks `now - last_user_interaction_at <= 23h 55m` (5-min safety buffer!). |
| **4** | **User Consent Required for Follow Check (Error 230)** | Follow verification ONLY runs *after* the user clicks the Opening DM button (granting consent!). If Meta still returns Error 230 or omits `is_user_follow_business`, DMRoot logs `FOLLOW_CHECK_UNAVAILABLE_PROCEEDED` and proceeds smoothly instead of crashing or faking `True`! |
| **5** | **Button Template Limits (`<= 20` chars title, `<= 3` buttons, `<= 1,000` payload)** | Validated at BOTH Pydantic config save time (`CommentToDmConfigV2`) AND inside `InstagramButton.to_meta_dict()` before calling Meta! |
| **6** | **Opening DM Template Compatibility on `comment_id`** | Sends Button Template first; if Meta returns `MetaInvalidRequestError` on `comment_id`, automatically falls back to Quick Reply → Plain Text prompt inside the **same** billing quota slot! |
| **7** | **No Infinite Verification / Email Loops** | Follow re-checks capped at `max_rechecks` (`1..5`, default `3`); email retries capped at `max_attempts` (`1..3`, default `2`); hard executor cap of `30` step hops per run! |
| **8** | **Opt-Out & Meta Data Deletion Compliance** | Polite opt-out words (`"skip"`, `"stop"`, `"no thanks"`) stop prompts cleanly; `contacts.opted_out = TRUE` prevents future automated DMs; `/webhooks/meta/data-deletion` wipes `contacts` & `contact_captures`! |
| **9** | **Meta Link-Preview Bots (`facebookexternalhit`)** | `GET /r/{short_code}` filters out `HEAD` requests and Meta/social crawler User-Agents into `bot_hit_count`, so only real human clicks set `first_clicked_at` and cancel Follow-up DMs! |

---

## 4. How Billing Metering Works (`ig.dm_sent`)

Every single outbound DM (Opening DM, Follow Prompt, Email Prompt, Email Confirmation, Link DM, Follow-up DM) goes through **one shared helper** (`execute_metered_instagram_dm`):
1. Reserves **1 `ig.dm_sent`** atomically in PostgreSQL before calling Meta.
2. Meta confirms delivery → **Commits** 1 DM (`used_amount += 1`).
3. Meta definitively rejects (window closed / missing permission / 429 rate limit) → **Releases** the reservation (`used_amount` unchanged — customer is NOT charged for failed sends!).
4. Network timeout / Meta 5xx (uncertain outcome) → **Retains** reservation & marks step `needs_attention` (never blindly double-DMs the user!).

---

## 5. How Your Visual Frontend Builder Connects to These APIs

| Builder Screen / Action | Exact Backend Endpoint |
|---|---|
| **Step 1 Card — Latest 3 Posts/Reels** | `GET /api/v1/connected-accounts/instagram/{account_id}/media?limit=3` (returns `preview_image_url`, `display_type`, `caption_preview`, `timestamp`) |
| **Step 1 "Show All" Modal (Paginated Multi-Select)** | `GET /api/v1/connected-accounts/instagram/{account_id}/media?limit=20` then `?limit=20&after=<next_cursor>` while `has_more == true` |
| **Discover Template + Live Account Readiness** | `GET /api/v1/automations/templates?platform=instagram&connected_account_id={account_id}` |
| **Live Visual Preview + Pre-Publish Validation** | `POST /api/v1/automations/preview` (validates config, returns visual blocks, branches, rendered DM bubbles, and Meta policy notices before saving!) |
| **Save Draft / Edit / Publish / Pause** | `POST /api/v1/automations`, `PATCH /api/v1/automations/{id}`, `POST /api/v1/automations/{id}/activate`, `POST /api/v1/automations/{id}/pause` |
| **View Funnel Analytics** | `GET /api/v1/automations/{id}/analytics` (`opening_dm_sent`, `button_clicked`, `follow_verified`, `link_dm_sent`, `link_clicked`, `followup_dm_sent`, `emails_collected`) |
| **View Collected Emails / Leads** | `GET /api/v1/automations/{id}/leads` and `GET /api/v1/contacts?has_email=true` |
| **Tracked Link Redirect (Inside Instagram DMs)** | `GET /r/{short_code}` (automatic public redirect!) |

---

## 6. Two Outside-Code Things You Must Do Before Testing Phase 5.7 Live

1. **Subscribe `messaging_postbacks` in Meta App Dashboard:**
   Go to **Meta App Dashboard → Instagram → Webhooks** and toggle **`messaging_postbacks` = Subscribed** (right next to `comments` and `messages`), then reconnect your test Instagram account once so `subscribed_apps` registers it too!
2. **Set `PUBLIC_API_BASE_URL` in `.env`:**
   Set `PUBLIC_API_BASE_URL=https://<your-ngrok-domain>` (or your real HTTPS production domain) so Link DMs wrap your link as `https://<your-domain>/r/<short_code>` for click tracking!
