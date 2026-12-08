"""Settings, read from environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_API_BASE = "https://language-tools.ec.europa.eu/etranslation/api"


class ConfigError(Exception):
    """A required setting is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    app_name: str
    password: str
    public_url: str
    secret: str
    api_tokens: tuple[str, ...]
    api_base: str = DEFAULT_API_BASE
    db_path: str = "data/relay.db"
    api_host: str = "0.0.0.0"
    api_port: int = 8795
    callback_host: str = "0.0.0.0"
    callback_port: int = 8796
    max_active: int = 40
    result_timeout: float = 3600.0
    max_attempts: int = 5
    snippet_max: int = 5000
    caller_username: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ConfigError(f"{name} is not set")
            return value

        def number(name: str, default: float, kind: type = int):
            raw = env.get(name, "").strip()
            if not raw:
                return default
            try:
                return kind(raw)
            except ValueError:
                raise ConfigError(f"{name} must be a number, got {raw!r}") from None

        tokens = tuple(t.strip() for t in required("ETR_API_TOKENS").split(",") if t.strip())
        secret = required("ETR_CALLBACK_SECRET")
        if len(secret) < 32:
            raise ConfigError("ETR_CALLBACK_SECRET must be at least 32 characters")
        public_url = required("ETR_PUBLIC_URL").rstrip("/")
        if not public_url.startswith(("https://", "http://")):
            raise ConfigError("ETR_PUBLIC_URL must start with https:// or http://")

        settings = cls(
            app_name=required("ETR_APP_NAME"),
            password=required("ETR_PASSWORD"),
            public_url=public_url,
            secret=secret,
            api_tokens=tokens,
            api_base=env.get("ETR_API_BASE", "").strip().rstrip("/") or DEFAULT_API_BASE,
            db_path=env.get("ETR_DB_PATH", "").strip() or "data/relay.db",
            api_host=env.get("ETR_API_HOST", "").strip() or "0.0.0.0",
            api_port=number("ETR_API_PORT", 8795),
            callback_host=env.get("ETR_CALLBACK_HOST", "").strip() or "0.0.0.0",
            callback_port=number("ETR_CALLBACK_PORT", 8796),
            max_active=number("ETR_MAX_ACTIVE", 40),
            result_timeout=number("ETR_RESULT_TIMEOUT", 3600.0, float),
            max_attempts=number("ETR_MAX_ATTEMPTS", 5),
            snippet_max=number("ETR_SNIPPET_MAX", 5000),
            caller_username=env.get("ETR_CALLER_USERNAME", "").strip() or None,
        )
        if settings.api_port == settings.callback_port:
            raise ConfigError("ETR_API_PORT and ETR_CALLBACK_PORT must differ")
        if not 1 <= settings.max_active <= 50:
            raise ConfigError("ETR_MAX_ACTIVE must be between 1 and 50")
        if not 1 <= settings.snippet_max <= 5000:
            raise ConfigError("ETR_SNIPPET_MAX must be between 1 and 5000")
        return settings
