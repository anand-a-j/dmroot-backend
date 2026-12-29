# Phase 5.5 — Step 5: Unwanted / Dead Code & Clutter Cleanup Checklist

> **Goal:** Remove dead code, commented-out old copies, stray imports, and unused packages cleanly **without** accidentally breaking anything that tests or live features still need!

---

## 1. SAFE TO DELETE NOW — Inside `app/`

| File | Exact Lines / Item | Why It Is Unwanted |
|---|---|---|
| `app/modules/automations/capabilities.py` | Lines `81–103`: `class EiligibilityCheckResult` (`is_eligiable`) | Misspelled duplicate of `EligibilityCheckResult` right below it. Zero references anywhere. |
| `app/modules/automations/engine/triggers.py` | Line `18`: `from multiprocessing.sharedctypes import Value` | Accidental IDE auto-import. Completely unused. |
| `app/core/config.py` | Line `25`: `token_encryption_keys: SecretStr \| None = None` | Dead module-level global variable (real setting lives inside `class Settings`). |
| `app/core/redis.py` | Line `4`: `from functools import lru_cache` | Unused import. |
| `app/core/database.py` | Line `61`: `# 799: Need to verify conn.transaction()` | Verified! `async with get_pool().acquire() as conn, conn.transaction():` is valid `asyncpg`. |
| `app/integrations/instagram/client.py` | Line `14`: `timezone` in `from datetime import UTC, datetime, timedelta, timezone` | Unused import (code uses `UTC`). |
| `app/integrations/instagram/oauth.py` | Line `21`: `timezone` in `from datetime import UTC, datetime, timedelta, timezone` | Unused import (code uses `UTC`). |
| `app/modules/connected_accounts/providers/instagram/oauth_service.py` | Line `22`: `from datetime import timedelta` | Unused import. |
| `app/modules/connected_accounts/service.py` | Lines `2–3`: `from datetime import datetime` and `from typing import Any` | Unused imports. |
| `app/modules/connected_accounts/repository.py` | Lines `402–487` (`# async def insert(...)`) AND Lines `889–1119` (`# TODO: Remove code later` old file copy) | **315 lines** of commented-out legacy code. Git already preserves history if you ever want to look back! |
| `app/modules/webhooks/repository.py` | Lines `281–535` (commented-out old copy of the whole file) | **255 lines** of commented-out legacy code. Safe to delete! |
| `app/middleware/request_logging.py` | Lines `29–33`: duplicate `logger.info("HTTP request completed", ...)` | Prints a redundant line on every HTTP request right above `"GET /path 200 12.34ms"`. |
| `app/modules/instagram/trigger.py` | Already deleted in working tree (`D` in `git status`) | Replaced by `triggers.py` — just stage/commit the deletion. |

---

## 2. SAFE TO DELETE OR MOVE OUT OF REPO — Project Root Clutter

These files in the root of `dmroot-backend/` are personal notes/scratchpads, not part of the running backend:

| File | Recommendation |
|---|---|
| `zz_todo` | Delete once you finish Phase 5.5 (all 3 questions inside it are answered in Phase 5.5!). |
| `zz_rough` | Delete or move to a personal folder outside git. |
| `zz_review_code` | Delete or move to a personal notes folder (it's a nice code-review checklist you can keep in your personal notes!). |
| `project_rough context` | Delete or move to personal notes. |
| `db_doc.md` | Outdated early DB notes (before migrations `0008`–`0025`). Either archive/delete or rely on `docs/billing_and_entitlements_guide.md` + `learning_blueprint/docs/`. |

Also consider adding `learning_blueprint/` to `.dockerignore` (when you add a `Dockerfile` for production) so teaching files are never shipped inside production containers!

---

## 3. UNUSED PACKAGES IN `requirements.txt` (Clean Up Before Production!)

These packages are currently pinned in `requirements.txt` even though **zero files** in `app/` import them:

- `anthropic==1.15.0` (AI SDK — not used in MVP)
- `openai==3.35.1` (AI SDK — not used in MVP)
- `jiter==0.17.0` (dependency of `openai`)
- `docstring_parser==0.18.0` (unused)
- `httpx2==2.14.0` & `httpcore2==2.14.0` (unused; app uses `httpx==0.28.1` + `httpcore==1.0.9`)
- `opentelemetry-api==1.45.1` (unused in MVP)
- `uv==0.13.1` (dev CLI tool, not a runtime dependency)

> **Tip:** You don't have to uninstall them from your local `.venv` today, but removing them from `requirements.txt` before deploying to production will cut install time and container size significantly!

---

## 4. DO NOT DELETE YET! (Still Needed or Referenced)

| File | Why You Must Keep It For Now |
|---|---|
| `app/modules/webhooks/dm_dispatcher.py` | Even though Comment-to-DM now sends Private Replies through `PrivateCommentReplyAction`, your passing billing integration test `tests/integration/test_entitlements_and_concurrency.py` directly imports and tests `dispatch_instagram_dm` and `enforce_automation_activation_limit` from `dm_dispatcher.py`! Keep it until you refactor those tests (or reuse `dispatch_instagram_dm` in Phase 6 for 24h DMs). |
| `app/core/mappers.py` (`record_to_dict`) | Still imported by `app/modules/connected_accounts/repository.py`. Only delete `app/core/mappers.py` AFTER you replace every `record_to_dict(row)` call in `connected_accounts/repository.py` with `_row_to_account_response(row)`! |
| `docs/billing_and_entitlements_guide.md` | Keep! It is your official billing system documentation. |
