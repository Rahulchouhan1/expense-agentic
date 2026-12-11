"""Configuration for the worker and MCP Client loaded from .env.

Controls how ExpenseMCPClient (apps/worker/mcp_client.py) connects to apps/mcp/server.py
(default: stdio subprocess running `python -m apps.mcp.server`).
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import shlex
import sys
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerMCPSettings(BaseSettings):
    """MCP Client settings loaded from .env and environment variables."""

    model_config = SettingsConfigDict(env_file=Path(__file__).resolve().parents[2] / ".env", env_file_encoding="utf-8", extra="ignore")

    MCP_TRANSPORT: str = "stdio"
    MCP_SERVER_COMMAND: str = sys.executable
    MCP_SERVER_ARGS: str = "-m apps.mcp.server"
    MCP_SERVER_URL: str = "http://127.0.0.1:8002/mcp"
    MCP_CLIENT_TIMEOUT_SECONDS: float = 15

    def parsed_server_args(self) -> list[str]:
        return shlex.split(self.MCP_SERVER_ARGS)


@lru_cache(maxsize=1)
def get_worker_mcp_settings() -> WorkerMCPSettings:
    return WorkerMCPSettings()
