"""FastAPI routes for expense claim preview, creation, status, submit, and update.

Mounted onto apps/api/opera_app.py (port 8001) and called by apps/mcp/api_tools.py.
Every endpoint requires X-Internal-Token (if INTERNAL_API_SECRET is configured in .env).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import hmac
from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, StrictInt
from sqlalchemy.orm import Session

from apps.api.config import get_settings
from apps.api.db import get_db
from apps.api.schemas.claims import (
    ClaimResponse,
    ClaimStatusResponse,
    CreateClaimRequest,
    UpdateClaimRequest,
)
from apps.api.services import claim_service
from apps.api.services.claim_service import (
    ClaimNotFoundError,
    DuplicateClaimError,
    InvalidClaimStateError,
)
from packages.domain.rules import ClaimEvidence, preview

# Guards internal backend endpoints with a shared secret so external callers can't hit :8001 directly
def verify_internal_token(
    x_internal_token: str | None = Header(default=None, alias="X-Internal-Token"),
) -> None:
    secret = get_settings().INTERNAL_API_SECRET
    if secret and secret.get_secret_value().strip():
        expected = secret.get_secret_value().strip()
        if not x_internal_token or not hmac.compare_digest(x_internal_token, expected):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal service token.")


# Mounts all routes under /claims/* and enforces verify_internal_token on every route
router = APIRouter(prefix="/claims", tags=["claims"], dependencies=[Depends(verify_internal_token)])


class PreviewRequest(BaseModel):
    bill_date: date
    claimed_paise: StrictInt
    extracted_paise: StrictInt
    documents: frozenset[str]


@router.post("/preview")
def preview_claim(body: PreviewRequest) -> dict:
    return preview(ClaimEvidence(**body.model_dump()), datetime.now(timezone.utc).date())


@router.post("", response_model=ClaimResponse, status_code=status.HTTP_201_CREATED)
def create_claim_endpoint(
    body: CreateClaimRequest,
    db: Session = Depends(get_db),
) -> ClaimResponse:
    """Create a new expense claim with line items, attachments, and audit history."""
    try:
        return claim_service.create_claim(db, body)
    except DuplicateClaimError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": str(exc), "existing_claim_id": exc.existing_claim_id},
        ) from exc


@router.get("/{claim_id}/status", response_model=ClaimStatusResponse)
def get_claim_status_endpoint(
    claim_id: int,
    db: Session = Depends(get_db),
) -> ClaimStatusResponse:
    """Get current claim status and next approval role."""
    try:
        return claim_service.get_claim_status(db, claim_id)
    except ClaimNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{claim_id}/submit", response_model=ClaimResponse)
def submit_claim_endpoint(
    claim_id: int,
    x_actor: str = Header(default="system", alias="X-Actor"),
    db: Session = Depends(get_db),
) -> ClaimResponse:
    """Submit a draft claim for approval (idempotent if already submitted)."""
    try:
        return claim_service.submit_claim(db, claim_id, actor=x_actor)
    except ClaimNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidClaimStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.patch("/{claim_id}", response_model=ClaimResponse)
def update_claim_endpoint(
    claim_id: int,
    body: UpdateClaimRequest,
    db: Session = Depends(get_db),
) -> ClaimResponse:
    """Update editable fields on a draft or needs_fix claim."""
    try:
        return claim_service.update_claim(db, claim_id, body)
    except ClaimNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidClaimStateError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
