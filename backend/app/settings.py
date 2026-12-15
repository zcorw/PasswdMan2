from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


AUTH_MODES = ("local", "hybrid", "oidc")


class Settings(BaseSettings):
    app_env: str = "development"
    database_url: str = "postgresql+psycopg://passwdman2:passwdman2_dev_password@localhost:5432/passwdman2"
    backend_cors_origins: str = "http://localhost:5173,http://localhost:6084"
    session_cookie_name: str = "passwdman2_session"
    session_cookie_secure: bool = False
    session_cookie_samesite: str = "lax"
    session_ttl_minutes: int = 1440
    login_max_failures: int = 5
    login_lockout_minutes: int = 15

    # Authentication mode: local (password only), hybrid (password + OIDC), oidc (OIDC only).
    auth_mode: str = "local"
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: SecretStr = SecretStr("")
    oidc_redirect_uri: str = ""
    oidc_scopes: str = "openid profile email"
    oidc_provider_name: str = "Pocket ID"
    oidc_timeout_seconds: float = 10.0
    # Local sessions created through OIDC use a shorter lifetime than password sessions.
    oidc_session_ttl_minutes: int = 480
    # Comma-separated OIDC subjects explicitly authorized to create a new local account
    # (without a vault) on first sign-in. Empty disables provisioning.
    oidc_provision_subjects: str = ""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origins(self) -> list[str]:
        if self.app_env.strip().lower() == "production":
            return []

        return [origin.strip() for origin in self.backend_cors_origins.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == "production"

    @property
    def oidc_enabled(self) -> bool:
        return self.auth_mode in ("hybrid", "oidc")

    @property
    def password_login_enabled(self) -> bool:
        return self.auth_mode in ("local", "hybrid")

    @property
    def provision_subjects(self) -> frozenset[str]:
        return frozenset(item.strip() for item in self.oidc_provision_subjects.split(",") if item.strip())

    @model_validator(mode="after")
    def validate_auth_settings(self) -> "Settings":
        self.auth_mode = self.auth_mode.strip().lower() or "local"
        if self.auth_mode not in AUTH_MODES:
            raise ValueError("AUTH_MODE must be one of: local, hybrid, oidc")

        self.oidc_issuer = self.oidc_issuer.strip().rstrip("/")
        self.oidc_client_id = self.oidc_client_id.strip()
        self.oidc_redirect_uri = self.oidc_redirect_uri.strip()
        self.oidc_provider_name = self.oidc_provider_name.strip() or "Pocket ID"
        self.oidc_scopes = " ".join(self.oidc_scopes.split()) or "openid profile email"

        if not 1 <= self.oidc_timeout_seconds <= 30:
            raise ValueError("OIDC_TIMEOUT_SECONDS must be between 1 and 30")
        if not 5 <= self.oidc_session_ttl_minutes <= 1440:
            raise ValueError("OIDC_SESSION_TTL_MINUTES must be between 5 and 1440")

        if not self.oidc_enabled:
            return self

        if not self.oidc_issuer:
            raise ValueError("OIDC_ISSUER is required when AUTH_MODE enables OIDC")
        if not self.oidc_client_id:
            raise ValueError("OIDC_CLIENT_ID is required when AUTH_MODE enables OIDC")
        if not self.oidc_client_secret.get_secret_value().strip():
            raise ValueError("OIDC_CLIENT_SECRET is required when AUTH_MODE enables OIDC")
        if not self.oidc_redirect_uri:
            raise ValueError("OIDC_REDIRECT_URI is required when AUTH_MODE enables OIDC")

        allowed_schemes = ("https",) if self.is_production else ("http", "https")
        for name, value in (("OIDC_ISSUER", self.oidc_issuer), ("OIDC_REDIRECT_URI", self.oidc_redirect_uri)):
            parsed = urlsplit(value)
            if parsed.scheme not in allowed_schemes or not parsed.netloc or parsed.query or parsed.fragment:
                raise ValueError(f"{name} must be an exact HTTP(S) URL without query or fragment")

        if "openid" not in self.oidc_scopes.split():
            raise ValueError("OIDC_SCOPES must include 'openid'")

        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
