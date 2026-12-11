"""Application configuration loaded from environment variables and .env.

Used across:
  - apps/api/auth.py (AUTH_SECRET_KEY, AUTH_COOKIE_NAME, AUTH_TOKEN_TTL_SECONDS, APP_ENV)
  - apps/api/db.py (SQLAlchemy URL for the Opera backend & MCP server)
  - apps/api/routes/claims.py / claim_threads.py (INTERNAL_API_SECRET, CLAIM_TEST_CREATOR)
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from pydantic import SecretStr


class Settings(BaseSettings):
    """Engine-agnostic database and runtime settings loaded from .env / environment."""

    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[2] / ".env", env_file_encoding="utf-8", extra="ignore")

    APP_ENV: str = "development"
    CLAIM_TEST_CREATOR: str = "sandeep.pandey@bscxpress.com"
    CLAIM_TEST_CREATOR_ROLE: str = "Admin Manager"
    AUTH_SECRET_KEY: SecretStr | None = None
    AUTH_COOKIE_NAME: str = "expense_session"
    AUTH_TOKEN_TTL_SECONDS: int = 28800
    INTERNAL_API_SECRET: SecretStr | None = None

    def development_claim_creator(self) -> dict[str, str]:
        if self.APP_ENV != "development":
            return {}
        return {"created_by": self.CLAIM_TEST_CREATOR, "created_by_role": self.CLAIM_TEST_CREATOR_ROLE}

    DATABASE_URL: SecretStr | None = None
    DB_DRIVER: str = "postgresql+psycopg"
    DB_HOST: str = "127.0.0.1"
    DB_PORT: int = 5432
    DB_NAME: str = ""
    DB_USER: str = ""
    DB_PASSWORD: str = ""

    def sqlalchemy_url(self) -> URL:
        """Build a SQLAlchemy connection URL from individual DB_* variables."""
        if not self.DB_NAME or not self.DB_USER:
            if self.DATABASE_URL:
                return make_url(self.DATABASE_URL.get_secret_value()).set(drivername=self.DB_DRIVER)
            raise RuntimeError("Set DATABASE_URL or DB_NAME and DB_USER for the Opera-compatible database.")
        return URL.create(
            drivername=self.DB_DRIVER,
            username=self.DB_USER,
            password=self.DB_PASSWORD,
            host=self.DB_HOST,
            port=self.DB_PORT,
            database=self.DB_NAME,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
