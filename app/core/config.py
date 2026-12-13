import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

from cryptography.fernet import Fernet
from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.integrations.meta.meta_constants import (
    DEFAULT_GRAPH_API_VERSION,
    InstagramLoginSetup,
)

# Project root directory.
BASE_DIR = Path(__file__).resolve().parents[2]

# Meta Graph API versions must follow the format vXX.X.
_GRAPH_VERSION_PATTERN = re.compile(r"v\d+\.\d+")


# Token encryption: comma-separated Fernet keys. First key encrypts,
# all keys decrypt (this is what makes rotation possible).
token_encryption_keys: SecretStr | None = None


def _secret_is_blank(value: SecretStr | None) -> bool:
    """Check whether an optional secret is missing or blank."""
    return value is None or not value.get_secret_value().strip()


def _is_valid_url(value: str, *, require_https: bool = False) -> bool:
    """Validate that a configured URL is absolute and has a hostname."""
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme in ({"https"} if require_https else {"http", "https"})
            and bool(parsed.hostname)
            and parsed.port != 0
        )
    except ValueError:
        return False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "DMRoot"
    app_env: Literal[
        "development",
        "testing",
        "production",
    ] = "development"
    debug: bool = False
    api_prefix: str = "/api/v1"
    log_level: str = "INFO"

    # Security

    # Application secret.
    # Also used for signing JWT access tokens.
    secret_key: SecretStr

    # Auth / JWT (access tokens are signed with secret_key)
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 30

    # PostgreSQL connection pool
    db_pool_min_size: int = 2
    db_pool_max_size: int = 10

    # PostgreSQL
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "dmroot"
    db_user: str = "postgres"
    db_password: SecretStr

    # Token encryption (Fernet)
    # First key encrypts; all keys decrypt.
    token_encryption_keys: SecretStr | None = None

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Celery
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # BILLING & ENTITLEMENTS
    # -------------------------------
    payment_provider: Literal[
        "mock",
        "manual",
        "razorpay",
        "dodo",
        "paddle",
        "stripe",
    ] = "mock"
    billing_grace_period_days: int = 3
    entitlement_cache_ttl_seconds: int = 900
    billing_reservation_stale_minutes: int = 30
    billing_webhook_max_retries: int = 5
    billing_trial_days: int = 14
    billing_webhook_secret: SecretStr | None = None

    # META / INSTAGRAM INTEGRATION
    # -------------------------------

    # Meta application credentials.
    meta_app_id: str = ""

    meta_app_secret: SecretStr | None = None

    # Facebook Login for Business configuration ID.
    meta_unified_login_config_id: str = ""

    # Instagram Login
    instagram_app_id: str = ""

    instagram_app_secret: SecretStr | None = None

    # OAuth configuration

    # OAuth callback URL registered with Meta.
    meta_oauth_redirect_uri: str = ""

    # Select which authentication methods are enabled.
    #
    # Supported values:
    #   unified
    #   instagram_login
    #
    # Both can be enabled:
    #   unified,instagram_login
    meta_enabled_login_setups: str = "unified,instagram_login"

    # Webhook configuration

    # Used to verify incoming Meta webhook subscriptions.
    meta_webhook_verify_token: SecretStr | None = None

    # Meta API configuration

    meta_api_version: str = DEFAULT_GRAPH_API_VERSION

    # Frontend / Public API URLs
    # --------------------------------------------------------

    # Browser destination after OAuth callback.
    frontend_connect_result_url: str = "http://localhost:3000/connected-accounts"

    # Public HTTPS API base URL.
    # Used when constructing externally accessible URLs,
    # such as Meta data-deletion callback/status URLs.
    #
    # If empty, request-based URL resolution can be used.
    public_api_base_url: str = ""

    @property
    def database_dsn(self) -> str:
        """
        Build PostgreSQL connection DSN.

        URL-encode credentials to safely handle special
        characters in usernames and passwords.
        """
        user = quote(self.db_user, safe="")
        password = quote(self.db_password.get_secret_value(), safe="")
        return (
            f"postgresql://{user}:{password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    @property
    def token_encryption_key_list(self) -> list[str]:
        """
        Return configured Fernet keys.

        Keys are comma-separated in the environment file.
        """
        if self.token_encryption_keys is None:
            return []
        raw = self.token_encryption_keys.get_secret_value()
        return [k.strip() for k in raw.split(",") if k.strip()]

    @model_validator(mode="after")
    def validate_token_encryption_keys(self) -> "Settings":
        keys = self.token_encryption_key_list
        if not keys:
            if self.app_env != "development":
                raise ValueError(
                    "TOKEN_ENCRYPTION_KEYS must be set outside development"
                )
            return self
        jwt_secret = self.secret_key.get_secret_value()
        for key in keys:
            if key == jwt_secret:
                raise ValueError("TOKEN_ENCRYPTION_KEYS must not reuse SECRET_KEY")
            try:
                Fernet(key)
            except (ValueError, TypeError):
                raise ValueError(
                    "TOKEN_ENCRYPTION_KEYS contains an invalid Fernet key"
                ) from None
        return self

    @property
    def enabled_login_setups(self) -> list[InstagramLoginSetup]:
        """
        Parse configured Meta login methods.

        Duplicate values are automatically removed.
        Invalid values are rejected during startup validation.
        """
        names = [
            value.strip().lower()
            for value in self.meta_enabled_login_setups.split(",")
            if value.strip()
        ]

        return [InstagramLoginSetup(name) for name in dict.fromkeys(names)]

    # META CONFIGURATION HELPERS

    def missing_login_setup_settings(
        self,
        setup: InstagramLoginSetup,
    ) -> list[str]:
        """
        Return missing environment variable names for a
        particular Meta login setup.

        Never returns actual secret values.

        Empty list means the required configuration exists.
        """
        missing: list[str] = []

        # Shared OAuth and webhook configuration.
        if not self.meta_oauth_redirect_uri.strip():
            missing.append("META_OAUTH_REDIRECT_URI")

        if _secret_is_blank(self.meta_webhook_verify_token):
            missing.append("META_WEBHOOK_VERIFY_TOKEN")

        # Unified Login requirements.
        if setup is InstagramLoginSetup.UNIFIED:
            if not self.meta_app_id.strip():
                missing.append("META_APP_ID")

            if _secret_is_blank(self.meta_app_secret):
                missing.append("META_APP_SECRET")

            if not self.meta_unified_login_config_id.strip():
                missing.append("META_UNIFIED_LOGIN_CONFIG_ID")

        # Instagram Login requirements.
        elif setup is InstagramLoginSetup.INSTAGRAM_LOGIN:
            if not self.instagram_app_id.strip():
                missing.append("INSTAGRAM_APP_ID")

            if _secret_is_blank(self.instagram_app_secret):
                missing.append("INSTAGRAM_APP_SECRET")

        return missing

    @model_validator(mode="after")
    def validate_meta_settings(self) -> "Settings":
        """
        Validate Meta integration configuration.

        Development and testing:
            Meta credentials are optional.

        Production:
            Every enabled login setup must have its required
            credentials and configuration.
        """

        # ----------------------------------------------------
        # Graph API version validation
        # ----------------------------------------------------

        if not _GRAPH_VERSION_PATTERN.fullmatch(self.meta_api_version):
            raise ValueError("META_API_VERSION must follow the format 'v27.0'")

        # ----------------------------------------------------
        # Enabled login setup validation
        # ----------------------------------------------------

        try:
            setups = self.enabled_login_setups

        except ValueError:
            allowed = ", ".join(setup.value for setup in InstagramLoginSetup)

            raise ValueError(
                f"META_ENABLED_LOGIN_SETUPS may only contain: {allowed}"
            ) from None

        # ----------------------------------------------------
        # Non-production environments
        # ----------------------------------------------------

        # Allow development and testing to start without
        # configuring Meta application credentials.
        if self.app_env != "production":
            return self

        # ----------------------------------------------------
        # Production validation
        # ----------------------------------------------------

        if not setups:
            raise ValueError(
                "META_ENABLED_LOGIN_SETUPS must enable at least one login setup"
            )

        # Validate credentials for every enabled login setup.
        for setup in setups:
            missing = self.missing_login_setup_settings(setup)

            if missing:
                raise ValueError(
                    f"Login setup '{setup.value}' is enabled "
                    f"but missing: {', '.join(missing)}"
                )

        # ----------------------------------------------------
        # OAuth redirect URI validation
        # ----------------------------------------------------

        if not _is_valid_url(
            self.meta_oauth_redirect_uri,
            require_https=True,
        ):
            raise ValueError(
                "META_OAUTH_REDIRECT_URI must be a valid HTTPS URL in production"
            )

        # ----------------------------------------------------
        # Frontend URL validation
        # ----------------------------------------------------

        if not _is_valid_url(
            self.frontend_connect_result_url,
            require_https=True,
        ):
            raise ValueError(
                "FRONTEND_CONNECT_RESULT_URL must be a valid HTTPS URL in production"
            )

        # ----------------------------------------------------
        # Public API URL validation
        # ----------------------------------------------------

        if self.public_api_base_url and not _is_valid_url(
            self.public_api_base_url,
            require_https=True,
        ):
            raise ValueError(
                "PUBLIC_API_BASE_URL must be a valid HTTPS URL in production"
            )

        return self

    @model_validator(mode="after")
    def validate_billing_settings(self) -> "Settings":
        if self.billing_grace_period_days < 0:
            raise ValueError("BILLING_GRACE_PERIOD_DAYS must be >= 0")
        if self.entitlement_cache_ttl_seconds <= 0:
            raise ValueError("ENTITLEMENT_CACHE_TTL_SECONDS must be > 0")
        if self.billing_reservation_stale_minutes <= 0:
            raise ValueError("BILLING_RESERVATION_STALE_MINUTES must be > 0")
        if self.billing_webhook_max_retries < 1:
            raise ValueError("BILLING_WEBHOOK_MAX_RETRIES must be >= 1")
        if self.billing_trial_days < 1:
            raise ValueError("BILLING_TRIAL_DAYS must be >= 1")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # pyright: ignore[reportCallIssue]


settings = get_settings()
