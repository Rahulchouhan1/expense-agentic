"""FastAPI application entrypoint for the Expense Backend API (runs separately on port 8001).

Where this sits in the flow:
  Main app (:8000) -> MCP server (apps/mcp/server.py -> api_tools.py)
    -> HTTP calls to THIS app (:8001)
    -> apps/api/routes/claims.py -> services/claim_service.py -> repositories/*.py -> Opera SQL tables
Why separate? Only this service writes to the real Opera claim tables (opera_expense_claim, etc.).
"""
from __future__ import annotations

import uuid
from fastapi import FastAPI, Request

from apps.api.routes.claims import router as claims_router

app = FastAPI(title="Expense Claim API", version="0.1.0")


# Middleware stamps an X-Trace-Id header on every response so MCP calls & backend logs can be correlated
@app.middleware("http")
async def attach_trace_id(request: Request, call_next):
    trace_id = request.headers.get("X-Trace-Id") or str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Trace-Id"] = trace_id
    return response


@app.get("/health", tags=["health"])
def health_check() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(claims_router)
