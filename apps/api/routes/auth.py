"""Authentication endpoints for login, logout, current profile, and active branch selection."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StrictInt

from apps.api.auth import (
    AuthenticatedUser,
    AuthenticationError,
    authenticate_user,
    clear_session_cookie,
    create_session_token,
    effective_token_ttl_seconds,
    get_current_user,
    resolve_branch_is_active,
    set_session_cookie,
)

router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=150)
    password: str = Field(..., min_length=1, max_length=256)


class ActiveBranchRequest(BaseModel):
    branch_id: StrictInt | None = Field(default=None, gt=0)


@router.post("/login", response_model=AuthenticatedUser)
async def login(body: LoginRequest, response: Response) -> AuthenticatedUser:
    try:
        user, ttl_seconds = await run_in_threadpool(authenticate_user, body.username, body.password)
    except AuthenticationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    token = create_session_token(
        user_id=user.user_id,
        role_name=user.role_name,
        ttl_seconds=ttl_seconds,
        selected_branch_id=user.selected_branch_id,
    )
    set_session_cookie(response, token, ttl_seconds)
    return user


@router.post("/logout")
def logout(response: Response) -> dict[str, bool]:
    clear_session_cookie(response)
    return {"logged_out": True}


@router.get("/me", response_model=AuthenticatedUser)
def me(user: AuthenticatedUser = Depends(get_current_user)) -> AuthenticatedUser:
    return user


@router.post("/active-branch", response_model=AuthenticatedUser)
async def set_active_branch(
    body: ActiveBranchRequest,
    response: Response,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    if user.branch_scope == "single":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is locked to your assigned branch.",
        )
    if body.branch_id is not None:
        if not user.can_access_branch(body.branch_id):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have access to the selected branch.",
            )
        if user.branch_scope == "all":
            branch = await run_in_threadpool(resolve_branch_is_active, body.branch_id)
            if branch is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active branch not found.")
    updated = user.model_copy(update={"selected_branch_id": body.branch_id})
    ttl_seconds = effective_token_ttl_seconds()
    token = create_session_token(
        user_id=updated.user_id,
        role_name=updated.role_name,
        ttl_seconds=ttl_seconds,
        selected_branch_id=updated.selected_branch_id,
    )
    set_session_cookie(response, token, ttl_seconds)
    return updated
