"""Async HTTP client and API Tool handlers calling the Expense Backend (:8001).

Called by: apps/mcp/server.py (when create_claim, get_claim_status, submit_claim, or update_claim tool runs).
Attaches X-Trace-Id and X-Internal-Token headers, and handles timeouts/retries cleanly.
"""
from __future__ import annotations

import asyncio
from datetime import date
import uuid

import httpx

from apps.api.config import get_settings
from apps.api.schemas.claims import CreateClaimRequest
from apps.mcp.schemas import ClaimMutationToolResult, ClaimStatusToolResult

_TRANSIENT_STATUS_CODES = {502, 503, 504}


class BackendAPIClient:
    """Pooled async client for Expense Backend APIs with timeouts, safe retries, and trace propagation."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float,
        transport: httpx.AsyncBaseTransport | None = None,
        max_attempts: int = 3,
    ) -> None:
        self._max_attempts = max(1, max_attempts)
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # Shared HTTP request helper: attaches trace ID & internal auth secret, retries transient 502/503/504 errors if safe
    async def _request(
        self,
        method: str,
        path: str,
        *,
        trace_id: str | None = None,
        headers: dict[str, str] | None = None,
        json_body: dict | None = None,
        retry_safe: bool = False,
    ) -> tuple[httpx.Response | None, str, tuple[str, str] | None]:
        resolved_trace = trace_id or str(uuid.uuid4())
        req_headers = {"X-Trace-Id": resolved_trace}
        internal_secret = get_settings().INTERNAL_API_SECRET
        if internal_secret and internal_secret.get_secret_value().strip():
            req_headers["X-Internal-Token"] = internal_secret.get_secret_value().strip()
        if headers:
            req_headers.update(headers)

        attempts = self._max_attempts if retry_safe else 1
        last_error: tuple[str, str] | None = None

        for attempt in range(attempts):
            try:
                resp = await self._client.request(method, path, headers=req_headers, json=json_body)
                if resp.status_code in _TRANSIENT_STATUS_CODES and attempt < attempts - 1:
                    await asyncio.sleep(0.2 * (2**attempt))
                    continue
                return resp, resolved_trace, None
            except httpx.TimeoutException:
                last_error = ("backend_timeout", f"Expense Backend timed out calling {method} {path}.")
            except httpx.ConnectError:
                last_error = ("backend_connection_failed", "Could not connect to the Expense Backend.")
            except httpx.RequestError as exc:
                last_error = ("backend_unreachable", f"Expense Backend request failed: {exc}")

            if attempt < attempts - 1:
                await asyncio.sleep(0.2 * (2**attempt))

        return None, resolved_trace, last_error

    @staticmethod
    def _extract_error(resp: httpx.Response) -> tuple[str, str]:
        code_map = {
            404: "not_found",
            409: "conflict",
            422: "validation_error",
        }
        error_code = code_map.get(resp.status_code, f"http_{resp.status_code}")
        try:
            payload = resp.json()
            detail = payload.get("detail", payload)
            return error_code, str(detail)
        except Exception:
            return error_code, resp.text or f"HTTP {resp.status_code}"

    async def get_claim_status(
        self,
        claim_id: int,
        *,
        trace_id: str | None = None,
    ) -> ClaimStatusToolResult:
        resp, resolved_trace, req_err = await self._request(
            "GET",
            f"/claims/{claim_id}/status",
            trace_id=trace_id,
            retry_safe=True,
        )
        if req_err is not None or resp is None:
            code, msg = req_err or ("unknown_error", "No response")
            return ClaimStatusToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        if resp.status_code >= 400:
            code, msg = self._extract_error(resp)
            return ClaimStatusToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        data = resp.json()
        return ClaimStatusToolResult(ok=True, trace_id=resolved_trace, **data)

    async def create_claim(
        self,
        claim: CreateClaimRequest,
        *,
        trace_id: str | None = None,
    ) -> ClaimMutationToolResult:
        resp, resolved_trace, req_err = await self._request(
            "POST",
            "/claims",
            trace_id=trace_id,
            json_body=claim.model_dump(mode="json"),
            retry_safe=False,
        )
        if req_err is not None or resp is None:
            code, msg = req_err or ("unknown_error", "No response")
            return ClaimMutationToolResult(
                ok=False,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        if resp.status_code >= 400:
            code, msg = self._extract_error(resp)
            return ClaimMutationToolResult(
                ok=False,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        data = resp.json()
        return ClaimMutationToolResult(ok=True, trace_id=resolved_trace, **data)

    async def submit_claim(
        self,
        claim_id: int,
        *,
        actor: str,
        trace_id: str | None = None,
    ) -> ClaimMutationToolResult:
        resp, resolved_trace, req_err = await self._request(
            "POST",
            f"/claims/{claim_id}/submit",
            trace_id=trace_id,
            headers={"X-Actor": actor},
            retry_safe=True,
        )
        if req_err is not None or resp is None:
            code, msg = req_err or ("unknown_error", "No response")
            return ClaimMutationToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        if resp.status_code >= 400:
            code, msg = self._extract_error(resp)
            return ClaimMutationToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        data = resp.json()
        return ClaimMutationToolResult(ok=True, trace_id=resolved_trace, **data)

    async def update_claim(
        self,
        claim_id: int,
        *,
        modified_by: str,
        bill_date: date | None = None,
        bill_number: str | None = None,
        bill_amount: float | None = None,
        remarks: str | None = None,
        trace_id: str | None = None,
    ) -> ClaimMutationToolResult:
        payload: dict = {"modified_by": modified_by}
        if bill_date is not None:
            payload["bill_date"] = bill_date.isoformat()
        if bill_number is not None:
            payload["bill_number"] = bill_number
        if bill_amount is not None:
            payload["bill_amount"] = bill_amount
        if remarks is not None:
            payload["remarks"] = remarks

        if len(payload) == 1:
            return ClaimMutationToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=trace_id,
                error_code="empty_update",
                error_message="Provide at least one field to update (bill_date, bill_number, bill_amount, or remarks).",
            )

        resp, resolved_trace, req_err = await self._request(
            "PATCH",
            f"/claims/{claim_id}",
            trace_id=trace_id,
            json_body=payload,
            retry_safe=False,
        )
        if req_err is not None or resp is None:
            code, msg = req_err or ("unknown_error", "No response")
            return ClaimMutationToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        if resp.status_code >= 400:
            code, msg = self._extract_error(resp)
            return ClaimMutationToolResult(
                ok=False,
                claim_id=claim_id,
                trace_id=resolved_trace,
                error_code=code,
                error_message=msg,
            )

        data = resp.json()
        return ClaimMutationToolResult(ok=True, trace_id=resolved_trace, **data)
