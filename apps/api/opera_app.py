"""FastAPI application entrypoint for the Expense Backend API."""
from __future__ import annotations

import uuid
from fastapi import FastAPI, Request

from apps.api.routes.claims import router as claims_router

app = FastAPI(title="Expense Claim API", version="0.1.0")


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
