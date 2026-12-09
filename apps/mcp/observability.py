"""Structured, hash-chained JSON audit logging and latency metrics for MCP tool calls.

Logs strictly to stderr so stdio JSON-RPC framing on stdout is never corrupted.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import logging
import sys
import threading
import time
from typing import Any
import uuid


def _build_audit_logger() -> logging.Logger:
    logger = logging.getLogger("apps.mcp.audit")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


_AUDIT_LOGGER = _build_audit_logger()
_CHAIN_LOCK = threading.Lock()
_LAST_HASH = "0" * 64


def log_tool_audit(
    *,
    tool_name: str,
    trace_id: str | None,
    duration_ms: float,
    ok: bool,
    claim_id: int | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """Emit a hash-chained structured JSON audit record for an MCP tool invocation."""
    global _LAST_HASH
    base_event = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "event": "mcp_tool_call",
        "tool_name": tool_name,
        "trace_id": trace_id or str(uuid.uuid4()),
        "claim_id": claim_id,
        "duration_ms": round(duration_ms, 2),
        "ok": ok,
        "error_code": error_code,
    }
    with _CHAIN_LOCK:
        prev_hash = _LAST_HASH
        encoded = json.dumps(base_event, sort_keys=True).encode("utf-8")
        entry_hash = hashlib.sha256(prev_hash.encode("utf-8") + b"|" + encoded).hexdigest()
        _LAST_HASH = entry_hash
        event = {**base_event, "prev_hash": prev_hash, "entry_hash": entry_hash}
    _AUDIT_LOGGER.info(json.dumps(event))
    return event


def timed_start() -> float:
    return time.perf_counter()


def elapsed_ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000.0
