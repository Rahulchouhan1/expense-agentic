"""MCP configuration and read/write database sessions."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, URL, make_url
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker

from apps.api.config import Settings


class MCPSettings(Settings):
    """MCP settings extending shared database settings from .env."""

    DATABASE_URL: SecretStr | None = None
    MCP_SERVER_NAME: str = "expense-mcp"
    MCP_TRANSPORT: str = "stdio"
    MCP_AUTHORIZED_CLAIM_ID: int | None = None

    def sqlalchemy_url(self) -> URL:
        if self.DATABASE_URL and not self.DB_NAME:
            url = make_url(self.DATABASE_URL.get_secret_value())
            return url.set(drivername="postgresql+psycopg")
        return super().sqlalchemy_url()


@lru_cache(maxsize=1)
def get_mcp_settings() -> MCPSettings:
    return MCPSettings()


@lru_cache(maxsize=1)
def get_read_only_engine() -> Engine:
    settings = get_mcp_settings()
    url = settings.sqlalchemy_url()
    connect_args = (
        {"options": "-c default_transaction_read_only=on"}
        if url.get_backend_name() == "postgresql"
        else {}
    )
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


@lru_cache(maxsize=1)
def get_read_only_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_read_only_engine(), autoflush=False, autocommit=False)


@contextmanager
def get_read_only_session() -> Generator[Session, None, None]:
    """Yield a read-only SQLAlchemy session that always rolls back on exit."""
    session = get_read_only_session_factory()()
    try:
        if session.bind and session.bind.dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        yield session
    finally:
        session.rollback()
        session.close()


@lru_cache(maxsize=1)
def get_write_session_factory() -> sessionmaker[Session]:
    engine = create_engine(get_mcp_settings().sqlalchemy_url(), pool_pre_ping=True)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)


@contextmanager
def get_write_session() -> Generator[Session, None, None]:
    """Commit successful operations and roll back failures."""
    session = get_write_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
