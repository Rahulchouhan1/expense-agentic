"""PostgreSQL connection helper using psycopg3 (used for drafts, chat threads, and IAM auth tables).

Where this sits in the flow:
  - Used by auth.py, claim_drafts.py, claim_threads.py, agent_turn.py
  - Reads DATABASE_URL from OS env or root .env
  - Translates missing/invalid config or missing tables into DatabaseUnavailable (HTTP 503 in main.py)
"""
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg.rows import DictRow, dict_row

ENV_FILE = Path(__file__).resolve().parents[2] / ".env"


class DatabaseUnavailable(RuntimeError):
    pass


# Context manager that opens a short-lived PostgreSQL connection returning dict rows
@contextmanager
def connect() -> Iterator[psycopg.Connection[DictRow]]:
    url = os.getenv("DATABASE_URL") or dotenv_values(ENV_FILE).get("DATABASE_URL")
    if not url:
        raise DatabaseUnavailable("Set DATABASE_URL in the project .env to save claim drafts.")

    try:
        psycopg.conninfo.conninfo_to_dict(url)
    except psycopg.ProgrammingError as exc:
        raise DatabaseUnavailable(
            "DATABASE_URL in the project .env is invalid. Set a PostgreSQL connection URI."
        ) from exc

    try:
        with psycopg.connect(url, connect_timeout=5, row_factory=dict_row) as connection:
            yield connection
    except psycopg.Error as exc:
        if exc.sqlstate == "42P01":
            raise DatabaseUnavailable("Run apps/api/migrations/001_claim_drafts.sql in PostgreSQL before saving claim drafts.") from exc
        raise DatabaseUnavailable("The claim database is unavailable. Check the connection and try again.") from exc
