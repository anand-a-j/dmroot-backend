"""
===============================================================================
PHASE 5.5 — STEP 1: ENVIRONMENT (.env / Production) & CONFIG / LOGGING HARDENING
===============================================================================

WHERE TO ADD / UPDATE:
    1. `.env` (your local development environment file — NEVER commit to git!)
    2. `.env.example` (safe committed template with zero real secrets)
    3. `app/core/config.py` (remove dead module global, add CORS + prod guards)
    4. `app/core/logging.py` (attach `RedactingFilter` + honor `settings.log_level`)
    5. `app/middleware/request_logging.py` (remove duplicate log line)

WHAT THIS CODE DOES:
    - Fixes THREE things currently blocking server boot & Instagram OAuth in `.env`:
        1. `META_API_VERSION=vXX.X` -> crashes `Settings()` at startup!
           Must be a real Graph API version like `v22.0` (or the exact version
           shown in your Meta App Dashboard -> Settings -> Advanced).
        2. `META_OAUTH_REDIRECT_URI` currently points to
           `/api/v1/integrations/meta/callback`, which DOES NOT EXIST (404)!
           Real route is `/api/v1/connected-accounts/instagram/callback`.
        3. `TOKEN_ENCRYPTION_KEYS` is missing from `.env` -> connecting any
           Instagram account crashes with `TokenEncryptionError`!
    - Adds `CORS_ALLOWED_ORIGINS` so a frontend app (`localhost:3000` in dev,
      `https://app.yourdomain.com` in prod) can talk to FastAPI safely.
    - Adds production safety guards in `Settings`:
        * Rejects `DEBUG=true` when `APP_ENV=production`.
        * Rejects weak or placeholder `SECRET_KEY` (< 32 chars) in production.
        * Blocks `PAYMENT_PROVIDER=mock` in production UNLESS you explicitly set
          `ALLOW_MOCK_PAYMENTS_IN_PRODUCTION=true` (for closed beta/staging MVP).
        * Rejects wildcard `*` CORS origins in production.
    - Attaches `RedactingFilter` in `app/core/logging.py` (it was already written
      but never attached to the handler, so tokens weren't being scrubbed!).

WHY IT EXISTS:
    Dev and Production have totally different safety needs:
      - In **development**, you want fast boot without needing Meta credentials
        yet, Swagger UI enabled at `/docs`, mock billing enabled, and HTTP
        localhost allowed.
      - In **production**, you want FastAPI to FAIL FAST at startup if any
        secret is weak, `DEBUG=true`, HTTPS is missing, or a required Meta key
        is forgotten!
===============================================================================
"""

from __future__ import annotations

# =============================================================================
# PART A — GENERATE YOUR LOCAL FERNET KEY & RANDOM SECRETS (RUN IN POWERSHELL)
# =============================================================================
# Run these two one-liners in PowerShell to generate strong local secrets:
#
#   # 1. Generate a valid Fernet key for TOKEN_ENCRYPTION_KEYS:
#   .\.venv\Scripts\python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
#
#   # 2. Generate a random 48-char token for SECRET_KEY or META_WEBHOOK_VERIFY_TOKEN:
#   .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(36))"
#


# =============================================================================
# PART B — CLEAN `.env` TEMPLATE FOR LOCAL DEVELOPMENT (merge into your `.env`)
# =============================================================================
DEV_ENV_TEMPLATE = r"""
# -----------------------------------------------------------------------------
# APPLICATION (LOCAL DEVELOPMENT)
# -----------------------------------------------------------------------------
APP_NAME=DMRoot
APP_ENV=development
DEBUG=true
API_PREFIX=/api/v1
LOG_LEVEL=INFO

# Comma-separated frontend origins allowed by browser CORS
CORS_ALLOWED_ORIGINS=http://localhost:3000,http://127.0.0.1:3000

# -----------------------------------------------------------------------------
# SECURITY
# -----------------------------------------------------------------------------
# Generate with: python -c "import secrets; print(secrets.token_urlsafe(36))"
SECRET_KEY=replace-with-a-48-char-random-secret-key

# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# MUST be different from SECRET_KEY! Comma-separated list supports key rotation.
TOKEN_ENCRYPTION_KEYS=replace-with-generated-fernet-key=

# -----------------------------------------------------------------------------
# POSTGRESQL (Matches compose.yaml port 55432 on localhost!)
# -----------------------------------------------------------------------------
DB_HOST=localhost
DB_PORT=55432
DB_NAME=dmroot
DB_USER=postgres
DB_PASSWORD=your-local-password

# -----------------------------------------------------------------------------
# REDIS & CELERY (Separate Redis DB numbers: 0=cache, 1=broker, 2=results)
# -----------------------------------------------------------------------------
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/1
CELERY_RESULT_BACKEND=redis://localhost:6379/2

# -----------------------------------------------------------------------------
# BILLING & ENTITLEMENTS (MVP)
# -----------------------------------------------------------------------------
PAYMENT_PROVIDER=mock
ALLOW_MOCK_PAYMENTS_IN_PRODUCTION=false
BILLING_GRACE_PERIOD_DAYS=3
ENTITLEMENT_CACHE_TTL_SECONDS=900
BILLING_RESERVATION_STALE_MINUTES=30
BILLING_WEBHOOK_MAX_RETRIES=5
BILLING_TRIAL_DAYS=14
BILLING_WEBHOOK_SECRET=dev-billing-webhook-secret

# -----------------------------------------------------------------------------
# META / INSTAGRAM INTEGRATION
# -----------------------------------------------------------------------------
# Start with `instagram_login` ONLY for simplest MVP setup (no Facebook Page needed!).
# Change to `unified,instagram_login` only if you also configure Facebook Login for Business.
META_ENABLED_LOGIN_SETUPS=instagram_login

# Must match `vXX.X` format! Check your Meta App Dashboard -> Settings -> Advanced.
META_API_VERSION=v22.0

# Fill these when you start live Meta testing (see META_OUTSIDE_CODE_SETUP_GUIDE.md):
INSTAGRAM_APP_ID=
INSTAGRAM_APP_SECRET=

# Only needed if `unified` is included in META_ENABLED_LOGIN_SETUPS:
META_APP_ID=
META_APP_SECRET=
META_UNIFIED_LOGIN_CONFIG_ID=

# Any random secret string you choose — paste the EXACT SAME string in Meta Dashboard Webhooks!
META_WEBHOOK_VERIFY_TOKEN=dmroot-dev-verify-token-change-me

# IMPORTANT: Exact callback route is `/api/v1/connected-accounts/instagram/callback`!
# When testing with Meta via ngrok, replace `http://localhost:8000` with your `https://xxxx.ngrok-free.app` URL!
META_OAUTH_REDIRECT_URI=http://localhost:8000/api/v1/connected-accounts/instagram/callback
PUBLIC_API_BASE_URL=http://localhost:8000
FRONTEND_CONNECT_RESULT_URL=http://localhost:3000/connected-accounts
"""


# =============================================================================
# PART C — PRODUCTION `.env` CHECKLIST (WHAT CHANGES IN PRODUCTION!)
# =============================================================================
PROD_ENV_TEMPLATE = r"""
# -----------------------------------------------------------------------------
# PRODUCTION ENVIRONMENT CHECKLIST (NEVER USE DEV VALUES IN PROD!)
# -----------------------------------------------------------------------------
APP_NAME=DMRoot
APP_ENV=production
DEBUG=false                                       # MUST be false in production!
API_PREFIX=/api/v1
LOG_LEVEL=INFO

# Exact HTTPS frontend origin(s) — NO wildcards (`*`) allowed in production!
CORS_ALLOWED_ORIGINS=https://app.yourdomain.com

# Strong unique secrets (>= 32 chars, generated freshly for production!)
SECRET_KEY=<generate-new-64-char-prod-secret>
TOKEN_ENCRYPTION_KEYS=<generate-new-prod-fernet-key>

# Managed PostgreSQL + Redis (with TLS / password in prod, e.g. rediss://...)
DB_HOST=<your-prod-postgres-host>
DB_PORT=5432
DB_NAME=dmroot_prod
DB_USER=<your-prod-db-user>
DB_PASSWORD=<strong-prod-db-password>
REDIS_URL=rediss://:<redis-password>@<redis-host>:6379/0
CELERY_BROKER_URL=rediss://:<redis-password>@<redis-host>:6379/1
CELERY_RESULT_BACKEND=rediss://:<redis-password>@<redis-host>:6379/2

# Billing in prod:
# Use `manual` for closed MVP clients assigned via /internal/admin/billing/assign,
# OR switch to `razorpay`/`stripe`/`paddle`/`dodo` once payment gateway is integrated.
PAYMENT_PROVIDER=manual
ALLOW_MOCK_PAYMENTS_IN_PRODUCTION=false
BILLING_WEBHOOK_SECRET=<strong-random-secret>

# Meta / Instagram in prod (ALL URLs MUST be HTTPS!):
META_ENABLED_LOGIN_SETUPS=instagram_login
META_API_VERSION=v22.0
INSTAGRAM_APP_ID=<your-live-instagram-app-id>
INSTAGRAM_APP_SECRET=<your-live-instagram-app-secret>
META_WEBHOOK_VERIFY_TOKEN=<strong-random-verify-token>
META_OAUTH_REDIRECT_URI=https://api.yourdomain.com/api/v1/connected-accounts/instagram/callback
PUBLIC_API_BASE_URL=https://api.yourdomain.com
FRONTEND_CONNECT_RESULT_URL=https://app.yourdomain.com/connected-accounts
"""


# =============================================================================
# PART D — DIFFS TO APPLY IN `app/core/config.py`
# =============================================================================
# 1. DELETE the dead module-level line 25 at the top of `app/core/config.py`:
#        token_encryption_keys: SecretStr | None = None   <-- REMOVE THIS UNUSED GLOBAL!
#
# 2. ADD these two settings fields inside `class Settings(BaseSettings):`:
#
#    cors_allowed_origins: str = "http://localhost:3000,http://127.0.0.1:3000"
#    allow_mock_payments_in_production: bool = False
#
# 3. ADD this property inside `class Settings`:
#
#    @property
#    def cors_origin_list(self) -> list[str]:
#        """Parse comma-separated allowed browser origins for CORSMiddleware."""
#        return [
#            origin.strip().rstrip("/")
#            for origin in self.cors_allowed_origins.split(",")
#            if origin.strip()
#        ]
#
# 4. ADD this model validator inside `class Settings` (right after `validate_billing_settings`):
#
#    @model_validator(mode="after")
#    def validate_production_safety(self) -> "Settings":
#        """
#        Fail fast at boot if dangerous development settings are accidentally
#        left enabled when APP_ENV=production.
#        """
#        if self.app_env != "production":
#            return self
#
#        if self.debug:
#            raise ValueError("DEBUG must be false when APP_ENV=production")
#
#        secret_val = self.secret_key.get_secret_value().strip()
#        if len(secret_val) < 32 or "replace-with" in secret_val.lower():
#            raise ValueError(
#                "SECRET_KEY must be a strong random secret (>= 32 chars) in production"
#            )
#
#        if (
#            self.payment_provider == "mock"
#            and not self.allow_mock_payments_in_production
#        ):
#            raise ValueError(
#                "PAYMENT_PROVIDER='mock' is blocked in production. Use 'manual' "
#                "or a real gateway, or set ALLOW_MOCK_PAYMENTS_IN_PRODUCTION=true "
#                "only for closed staging tests."
#            )
#
#        for origin in self.cors_origin_list:
#            if origin == "*":
#                raise ValueError(
#                    "CORS_ALLOWED_ORIGINS must not contain '*' in production"
#                )
#            if not _is_valid_url(origin, require_https=True):
#                raise ValueError(
#                    f"CORS origin '{origin}' must be a valid HTTPS URL in production"
#                )
#
#        return self
#
# 5. Also fix the slightly confusing error message in `validate_meta_settings`:
#    Change:
#        raise ValueError("META_API_VERSION must follow the format 'v27.0'")
#    To:
#        raise ValueError("META_API_VERSION must follow the format 'v22.0' (e.g. v22.0)")
#
#    And update `app/integrations/meta/meta_constants.py` line 33:
#        DEFAULT_GRAPH_API_VERSION: Final[str] = "v22.0"
#    (Always match the Graph API version shown in your Meta App Dashboard!)


# =============================================================================
# PART E — FIX `app/core/logging.py` (ACTIVATE RedactingFilter + LOG LEVEL!)
# =============================================================================
# Currently `RedactingFilter` is defined in `app/core/logging.py`, but NEVER
# attached to `handler`! And `settings.log_level` is ignored!
#
# Replace `setup_logging` in `app/core/logging.py` with:

import logging
import sys


def setup_logging_reference(environment: str = "development", log_level: str = "INFO") -> None:
    """
    Reference replacement for `setup_logging` in `app/core/logging.py`.
    NOTE: Keep `RedactingFilter` and `JSONFormatter` above it in `app/core/logging.py`.
    """
    from app.core.logging import JSONFormatter, RedactingFilter

    handler = logging.StreamHandler(sys.stdout)
    # CRITICAL FIX: Actually attach RedactingFilter so tokens/Bearer headers
    # are scrubbed from every log line and traceback!
    handler.addFilter(RedactingFilter())

    if environment == "production":
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)

    resolved_level = getattr(logging, log_level.upper(), logging.INFO)
    root_logger.setLevel(resolved_level)

    # Keep noisy third-party libraries quiet (and never let httpx log URL query tokens).
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    logging.getLogger("asyncpg").setLevel(logging.WARNING)
    logging.getLogger("redis").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# =============================================================================
# PART F — CLEAN UP DUPLICATE LOG LINE IN `app/middleware/request_logging.py`
# =============================================================================
# Currently lines 28–42 of `app/middleware/request_logging.py` log TWO separate
# INFO lines for every single HTTP request (`"HTTP request completed"` AND
# `"GET /path 200 12.34ms"`). Delete the first `"HTTP request completed"` call
# so every HTTP request produces ONE clean log line!
