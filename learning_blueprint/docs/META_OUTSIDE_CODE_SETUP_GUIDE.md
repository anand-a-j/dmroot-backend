# Meta / Instagram Outside-Code Configuration Guide (MVP Comment-to-DM)

> **What this guide covers:**
> Everything you must click, toggle, and configure **OUTSIDE Python code** (in Instagram, ngrok, and the Meta Developer Portal) to test **real** Instagram OAuth, Media Picker, Public Comment Replies, and Private Reply DMs end-to-end!
>
> **Recommended MVP Login Setup:** Start with **Instagram API with Instagram Login (`instagram_login`)**!
> *Why?* Unlike Facebook Login for Business (`unified`), **Instagram Login does NOT require linking a Facebook Page or configuring Business Manager** — it is 5x faster to set up and test!

---

## 0. Before You Start — What Accounts You Need

You need **TWO separate Instagram accounts** to test Comment-to-DM properly:

1. **Account A (The Business / Creator Account you connect to DMRoot):**
   - Must be an **Instagram Professional account** (**Business** or **Creator** — personal accounts CANNOT connect to the Instagram API!).
   - Must have at least **1 public Post or Reel** with comments enabled.
2. **Account B (The "Stranger / Tester" Account that posts comments):**
   - Can be any second Instagram account (personal or professional).
   - **CRITICAL:** Never test Comment-to-DM by commenting from Account A onto its own Reel! Your backend (`webhook_parser.py`) intentionally ignores comments made by the connected business account itself (`own_activity`), so you don't create infinite reply loops!

---

## 1. Prepare Instagram Account A (Inside the Instagram Mobile App!)

Do these **two mandatory settings** on Account A **before** touching Meta Developer Portal:

### A. Switch to a Professional Account (if not already)
1. Open Instagram app logged into **Account A**.
2. Go to **Profile → Menu (☰) → Account type and tools → Switch to professional account**.
3. Pick **Creator** or **Business** and finish the quick setup.

### B. Turn ON "Allow Access to Messages" (**#1 Forgotten Setting!**)
1. Open Instagram app logged into **Account A**.
2. Go to **Profile → Menu (☰) → Messages and story replies → Message controls**.
3. Scroll to **Connected tools** → turn **ON** **"Allow access to messages"**.
   - *What happens if you forget this?* Meta rejects every Private Reply DM with **Error Code `200`, Subcode `2534041` (`MetaOwnerDisabledError`)**!

---

## 2. Expose Your Local Server Over HTTPS (`ngrok`)

Meta **strictly refuses `http://localhost:8000`** for both OAuth redirects and Webhooks. Your local FastAPI server needs a temporary public `https://` URL pointing to port `8000`.

### Option A — ngrok (Recommended for Local Testing)
1. Create a free account at [https://ngrok.com](https://ngrok.com) and install ngrok on Windows (`winget install ngrok.ngrok` or download `.exe`).
2. Authenticate once with your free authtoken:
   ```powershell
   ngrok config add-authtoken <YOUR_NGROK_AUTHTOKEN>
   ```
3. Start your tunnel (keep this terminal open while testing!):
   ```powershell
   ngrok http 8000
   ```
4. Copy the **Forwarding HTTPS URL**, e.g.:
   ```text
   https://abcd-1234.ngrok-free.app
   ```
   *(Tip: ngrok gives you a free static domain in your ngrok dashboard! Claim it once so your URL never changes every time you restart ngrok — otherwise you have to update Meta Dashboard + `.env` on every restart!)*

> **Verify the tunnel works:** With `uvicorn` running on port `8000`, open `https://<your-ngrok-domain>/health` in your browser. You should see `{"success": true, ...}`!

---

## 3. Create & Configure Your Meta App (`developers.facebook.com`)

### Step 3.1 — Create the App
1. Go to [https://developers.facebook.com/apps/](https://developers.facebook.com/apps/) and click **Create App**.
2. Enter App Name (e.g., `DMRoot Dev`) and your contact email.
3. Under **Use cases**, select **Other** (or **Manage messaging & content on Instagram** if shown in the new wizard) → choose **Business** app type → click **Create App**.
4. Inside the App Dashboard, find **Instagram** in the products list and click **Set up**.

### Step 3.2 — Configure "API Setup with Instagram Login"
In the left sidebar, go to **Instagram → API setup with Instagram login**:

1. **Copy your Instagram App ID & Instagram App Secret** (click *Show*):
   - **CRITICAL WARNING:** Do **NOT** copy the top-level Facebook App ID/Secret from *App Settings → Basic*! For `instagram_login`, Meta gives you a **separate Instagram App ID and Instagram App Secret** specifically inside **Instagram → API setup with Instagram login**!
   - Save them for `.env`:
     - `INSTAGRAM_APP_ID=<Instagram App ID>`
     - `INSTAGRAM_APP_SECRET=<Instagram App Secret>`
2. **Add OAuth Redirect URI** (under *Set up Instagram business login* → *Business login settings*):
   - Paste your **exact** callback URL (check every character — no trailing slash!):
     ```text
     https://<your-ngrok-domain>/api/v1/connected-accounts/instagram/callback
     ```
   - Also paste your **Deauthorize Callback URL** and **Data Deletion Request URL**:
     ```text
     Deauthorize URL:   https://<your-ngrok-domain>/api/v1/webhooks/meta/deauthorize
     Data Deletion URL: https://<your-ngrok-domain>/api/v1/webhooks/meta/data-deletion
     ```
   - Click **Save**.
3. **Check your Graph API Version:**
   - Go to **App Settings → Advanced** and note the **API Version** (e.g., `v22.0`). Put that exact value in `.env` as `META_API_VERSION=v22.0`.

---

## 4. Add Instagram Tester & Accept the Invite (**#2 Most Forgotten Step!**)

While your Meta App is in **Development Mode**, Instagram will **block** OAuth login for any account that is not listed as an **Instagram Tester**!

1. In Meta App Dashboard left sidebar, go to **App roles → Roles**.
2. Scroll to **Instagram Testers** → click **Add People** → select **Instagram Tester** → type **Account A's Instagram username** → Submit.
   - *(Tip: Add **Account B** as an Instagram Tester too if you want webhooks from Account B's comments to work reliably in Dev Mode!)*
3. **NOW ACCEPT THE INVITE (REQUIRED!):**
   - Open a browser logged into **Account A** at [https://www.instagram.com/accounts/manage_access/](https://www.instagram.com/accounts/manage_access/) (or Instagram → Settings → Website permissions → Apps and websites).
   - Click the **Tester Invites** tab.
   - Click **Accept** next to your `DMRoot Dev` app!
   - *(Repeat for Account B if you added Account B as a tester.)*

---

## 5. Configure Webhooks in Meta Dashboard

Before clicking *Verify and Save* in Meta Dashboard:
- Make sure your `.env` has `META_WEBHOOK_VERIFY_TOKEN=<your-chosen-secret>` (for example `dmroot-dev-verify-2026`).
- Make sure `uvicorn` AND `ngrok` are BOTH running right now!

Now in Meta App Dashboard → **Instagram → API setup with Instagram login** → **Configure webhooks** (or left sidebar **Webhooks** → select **Instagram** object):

1. Click **Edit subscription** / **Configure webhooks**.
2. Fill in:
   - **Callback URL:**
     ```text
     https://<your-ngrok-domain>/api/v1/webhooks/instagram
     ```
   - **Verify Token:**
     Paste the **exact same string** you put in `META_WEBHOOK_VERIFY_TOKEN` in `.env`!
3. Click **Verify and Save**.
   - Watch your `uvicorn` terminal! You should immediately see:
     `GET /api/v1/webhooks/instagram 200`!
   - If you get `403`, your verify token in `.env` doesn't match (or you forgot to restart `uvicorn` after editing `.env`).
4. **Subscribe to Webhook Fields:**
   On the same Webhooks table, toggle **Subscribe** ON for:
   - `comments` *(REQUIRED for Comment-to-DM!)*
   - `messages` *(Recommended now; required for Phase 6 Story Reply / DM Keyword)*
5. *(Optional quick sanity test)* Click **Test** next to `comments` in Meta Dashboard!
   - Meta sends a dummy signed POST to `/api/v1/webhooks/instagram`.
   - Look at your `uvicorn` logs: you should see `POST /api/v1/webhooks/instagram 200` (and `unknown_account=1` because Meta's dummy test `entry.id` isn't a connected account yet — that confirms signature verification passed!).

---

## 6. Put Everything Into Your `.env` & Restart Servers

Update these exact keys in your local `.env`:

```env
META_ENABLED_LOGIN_SETUPS=instagram_login
META_API_VERSION=v22.0

INSTAGRAM_APP_ID=<from Instagram -> API setup with Instagram login>
INSTAGRAM_APP_SECRET=<from Instagram -> API setup with Instagram login>

META_WEBHOOK_VERIFY_TOKEN=<exact string you pasted in Meta Webhooks>
META_OAUTH_REDIRECT_URI=https://<your-ngrok-domain>/api/v1/connected-accounts/instagram/callback
PUBLIC_API_BASE_URL=https://<your-ngrok-domain>
FRONTEND_CONNECT_RESULT_URL=http://localhost:3000/connected-accounts
```

**CRITICAL:** Stop and restart **BOTH** `uvicorn` AND your `celery worker` after changing `.env`! Both processes only read `.env` once when they boot.

> **Important Note About Signing Secrets (`X-Hub-Signature-256`):**
> Your `webhooks/service.py` checks BOTH `INSTAGRAM_APP_SECRET` and `META_APP_SECRET` when verifying webhook signatures. In some Meta apps, Instagram webhooks are signed with the **Main Meta App Secret** (*App Settings → Basic*), while Instagram Login OAuth uses the **Instagram App Secret**!
> **Pro Tip:** Also copy your main Meta App Secret (*App Settings → Basic → App Secret*) into `META_APP_SECRET` in `.env`! Because `META_ENABLED_LOGIN_SETUPS=instagram_login` only enables Instagram Login for OAuth, adding `META_APP_SECRET` won't force Unified Login, **AND** it guarantees webhook signature verification succeeds regardless of which secret Meta signs the webhook with!

---

## 7. Top 10 Live Meta Errors & How to Fix Them Fast

| Symptom / Error | Exact Cause | Instant Fix |
|---|---|---|
| OAuth screen shows *"Invalid redirect_uri"* | URL in `.env` doesn't match Meta Dashboard character-for-character, OR `oauth.py` still had `"redirect_url"` typo | Apply Phase 5.5 Step 3 (`redirect_uri`), ensure no trailing `/`, and match ngrok HTTPS URL in both places |
| Callback redirects with `?status=error&reason=missing_permissions` | `oauth.py` had `"premissions"` typo, OR you unchecked a permission box on Instagram's consent screen | Apply Phase 5.5 Step 3 (`permissions`) and re-run OAuth leaving all 3 checkboxes ticked |
| Callback redirects with `?status=error&reason=store_failed` | `TOKEN_ENCRYPTION_KEYS` is empty in `.env` | Generate a Fernet key (Phase 5.5 Step 1), add to `.env`, restart uvicorn |
| Callback redirects with `?status=error&reason=webhook_subscription_failed` | Instagram account is not Professional, or Meta rejected `POST /{id}/subscribed_apps` | Confirm Account A is Business/Creator and Tester Invite was accepted |
| `POST /automations/{id}/activate` fails with `WEBHOOK_NOT_SUBSCRIBED` | `connected_accounts/repository.py` didn't set `webhook_subscribed_at = NOW()` in `set_auth_details` | Apply Phase 5.5 Step 3 and reconnect the account |
| You post a comment on your Reel, but **NO webhook arrives** at all | (1) Commented from Account A itself? (2) ngrok died? (3) Didn't subscribe `comments` field in Meta Dashboard? (4) Account A wasn't connected after subscribing? | Comment from **Account B**, check `http://127.0.0.1:4040` (ngrok web inspector!) to see if Meta sent the POST |
| Webhook returns `403 Invalid signature` | Meta signed webhook with Main App Secret instead of Instagram App Secret | Add Main App Secret (*App Settings → Basic*) to `META_APP_SECRET` in `.env` and restart uvicorn |
| Webhook hits `200`, marked `processed`, but **no execution row created** | (1) `worker/runtime.py` missing `register_instagram_plugin()`, OR (2) `comment_to_dm.py` had `instagram.content.created` typo, OR (3) Comment came from Account A (`skipped / own_activity`) | Apply Phase 5.5 Steps 2 & 4, restart Celery worker, comment from Account B |
| Private Reply fails with `META_OWNER_DISABLED_DMS` (`subcode=2534041`) | Account A disabled "Allow access to messages" in Instagram app | Turn ON *Allow access to messages* (Section 1.B above) |
| Private Reply fails with `PRIVATE_REPLY_WINDOW_EXPIRED` or `MetaWindowClosedError` | Comment is older than 7 days, or a Private Reply was already sent to that exact comment | Post a brand-new comment from Account B |

---

## 8. Moving From Dev Mode to Production ("Live Mode") Later

When you are ready to onboard real paying customers (not just Instagram Testers):

1. **Deploy behind a permanent HTTPS domain** (e.g., `https://api.yourdomain.com`) and update all URLs in Meta Dashboard + production `.env`.
2. **Publish a Privacy Policy URL & Terms URL** on your website and add them under **App Settings → Basic**.
3. **Complete Meta Business Verification** (submit your business legal documents in Meta Business Suite).
4. **Submit App Review** in Meta Dashboard → **App Review → Permissions and Features** for:
   - `instagram_business_basic`
   - `instagram_business_manage_comments`
   - `instagram_business_manage_messages`
   Meta reviewers will ask for a **short screen recording** showing your frontend connecting Instagram, configuring a Comment-to-DM rule, and a test comment triggering the reply/DM.
5. **Switch App Toggle from Development → Live**!
