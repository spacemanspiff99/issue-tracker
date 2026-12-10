from __future__ import annotations

from functools import lru_cache
from os import getenv

from pydantic import BaseModel

DEFAULT_SECRET_KEY = "dev-secret-change-me"


def secret_is_default(secret: str | None) -> bool:
    """True when APP_SECRET_KEY is unset, empty or the committed default (ADR 0204 §7)."""
    return not secret or secret == DEFAULT_SECRET_KEY


class Settings(BaseModel):
    database_url: str = "sqlite+pysqlite:///:memory:"
    app_secret_key: str = DEFAULT_SECRET_KEY
    app_base_url: str = "http://localhost:8000"
    admin_username: str = "admin"
    admin_initial_password: str | None = None
    session_cookie_secure: bool = False
    mcp_enabled: bool = True
    app_environment: str = "development"
    log_level: str = "INFO"
    log_format: str = "json"
    # Full commit SHA of a pinned deploy (set by the deploy script); None for a dev checkout.
    deployed_sha: str | None = None


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


@lru_cache
def get_settings() -> Settings:
    return Settings(
        database_url=getenv("DATABASE_URL", Settings().database_url),
        app_secret_key=getenv("APP_SECRET_KEY", Settings().app_secret_key),
        app_base_url=getenv("APP_BASE_URL", Settings().app_base_url),
        admin_username=getenv("ADMIN_USERNAME", Settings().admin_username),
        admin_initial_password=getenv("ADMIN_INITIAL_PASSWORD") or None,
        session_cookie_secure=_as_bool(getenv("SESSION_COOKIE_SECURE"), False),
        mcp_enabled=_as_bool(getenv("MCP_ENABLED"), True),
        app_environment=getenv("APP_ENVIRONMENT", Settings().app_environment),
        log_level=getenv("LOG_LEVEL", Settings().log_level),
        log_format=getenv("LOG_FORMAT", Settings().log_format),
        deployed_sha=getenv("DEPLOYED_SHA") or None,
    )
