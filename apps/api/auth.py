"""Authentication, password verification, and Opera/IAM user+branch resolution.

Where this sits in the flow:
  1) Login: routes/auth.py:/auth/login -> authenticate_user() -> checks iam_app_sign_in_policy,
     verifies Argon2 password in iam_users_password, loads roles/staff/managers/branches -> returns AuthenticatedUser.
  2) Cookie/JWT: create_session_token() + set_session_cookie() store an HttpOnly HS256 JWT in the browser.
  3) Every protected endpoint: Depends(get_current_user) extracts cookie (or Bearer header),
     verifies JWT with decode_session_token(), and re-hydrates user + branch scope via load_user_context().
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import secrets
from typing import Any, Literal

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import HTTPException, Request, Response, status
import jwt
from pydantic import BaseModel, Field

from apps.api.config import get_settings
from apps.api.database import connect

# Argon2 password verifier used against hashed passwords stored in iam_users_password
_PASSWORD_HASHER = PasswordHasher()
_JWT_ALGORITHM = "HS256"
# Random fallback secret used only in dev when AUTH_SECRET_KEY and DATABASE_URL are unset
_DEV_EPHEMERAL_SECRET = secrets.token_urlsafe(32)


class AuthenticationError(Exception):
    """Raised when login credentials or account status fail validation."""

    def __init__(self, message: str, *, status_code: int = status.HTTP_401_UNAUTHORIZED) -> None:
        self.status_code = status_code
        super().__init__(message)


# Lightweight branch object embedded in AuthenticatedUser and returned to the frontend sidebar
class BranchSummary(BaseModel):
    id: int
    name: str
    code: str | None = None


# Represents the signed-in user across all API endpoints and agent turns
class AuthenticatedUser(BaseModel):
    user_id: int
    user_name: str
    email: str | None = None
    mobile: str | None = None
    full_name: str
    role_id: int | None = None
    role_name: str
    roles: list[str] = Field(default_factory=list)
    staff_id: int | None = None
    employee_code: str | None = None
    designation: str | None = None
    branches: list[BranchSummary] = Field(default_factory=list)
    default_branch_id: int | None = None
    selected_branch_id: int | None = None
    branch_scope: Literal["single", "assigned", "all"] = "all"
    is_temporary_password: bool = False

    # Checks if this user is permitted to view/submit claims for branch_id
    def can_access_branch(self, branch_id: int) -> bool:
        if self.branch_scope == "all":
            return True
        return any(branch.id == branch_id for branch in self.branches)

    # Resolves which branch_id to use: explicit valid request > user-selected dropdown > user's single default
    def effective_branch_id(self, requested_branch_id: int | None = None) -> int | None:
        if requested_branch_id is not None and self.can_access_branch(requested_branch_id):
            return requested_branch_id
        if self.selected_branch_id is not None and self.can_access_branch(self.selected_branch_id):
            return self.selected_branch_id
        return self.default_branch_id

    # Metadata stamped onto drafts and Opera claims when creating records on behalf of this user
    def creator_fields(self) -> dict[str, Any]:
        return {
            "created_by": (self.email or "").strip() or self.user_name,
            "created_by_role": self.role_name,
            "staff_id": self.staff_id,
            "employee_name": self.full_name,
            "employee_code": self.employee_code,
            "designation": self.designation,
        }


# Returns the HMAC secret used to sign/verify session JWTs (requires AUTH_SECRET_KEY outside development)
@lru_cache(maxsize=1)
def _signing_secret() -> str:
    settings = get_settings()
    if settings.AUTH_SECRET_KEY and settings.AUTH_SECRET_KEY.get_secret_value().strip():
        return settings.AUTH_SECRET_KEY.get_secret_value().strip()
    if settings.APP_ENV != "development":
        raise RuntimeError("Set AUTH_SECRET_KEY in .env when APP_ENV is not development.")
    seed = (settings.DATABASE_URL.get_secret_value() if settings.DATABASE_URL else "") or _DEV_EPHEMERAL_SECRET
    return hashlib.sha256(f"expense-agent-dev-auth|{seed}".encode("utf-8")).hexdigest()


# Signs a short JWT storing user_id ("sub"), role, expiry, and optionally the user's selected branch
def create_session_token(
    *,
    user_id: int,
    role_name: str,
    ttl_seconds: int,
    selected_branch_id: int | None = None,
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "role": role_name,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
    }
    if selected_branch_id is not None:
        payload["branch_id"] = selected_branch_id
    return jwt.encode(payload, _signing_secret(), algorithm=_JWT_ALGORITHM)


# Verifies JWT signature & expiration; raises AuthenticationError if tampered or expired
def decode_session_token(token: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, _signing_secret(), algorithms=[_JWT_ALGORITHM])
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Session expired or invalid. Please sign in again.") from exc
    if not payload.get("sub"):
        raise AuthenticationError("Invalid session token.")
    return payload


# Writes the JWT into an HttpOnly cookie so browser JS cannot read it (XSS protection)
def set_session_cookie(response: Response, token: str, ttl_seconds: int) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.AUTH_COOKIE_NAME,
        value=token,
        max_age=ttl_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.APP_ENV != "development",
        path="/",
    )


# Clears the auth cookie on /auth/logout
def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(key=settings.AUTH_COOKIE_NAME, path="/")


def _full_name(first_name: str | None, last_name: str | None, fallback: str) -> str:
    joined = " ".join(part.strip() for part in (first_name or "", last_name or "") if part and part.strip())
    return joined or fallback


def _dedupe_roles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in rows:
        name = (row.get("role_name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        unique.append({"role_id": row.get("role_id"), "role_name": name})
    return unique


# Reads sign-in rules (web login allowed, token lifetime, lockout threshold) from iam_app_sign_in_policy
def _load_sign_in_policy(db: Any) -> dict[str, Any]:
    row = db.execute(
        """
        SELECT is_web_login_allowed, access_token_lifetime_in_seconds,
               is_user_block_enabled, max_number_of_login_attempts_allowed,
               first_time_block_interval_in_seconds
        FROM iam_app_sign_in_policy
        WHERE app_id = 1 AND COALESCE(is_active, true) = true
        ORDER BY id ASC
        LIMIT 1
        """
    ).fetchone()
    return dict(row) if row else {}


def effective_token_ttl_seconds(policy: dict[str, Any] | None = None) -> int:
    settings = get_settings()
    ttl = (policy or {}).get("access_token_lifetime_in_seconds")
    if isinstance(ttl, int) and ttl > 0:
        return ttl
    return settings.AUTH_TOKEN_TTL_SECONDS


def load_user_context(
    db: Any,
    user_id: int,
    *,
    is_temporary_password: bool | None = None,
    selected_branch_id: int | None = None,
) -> AuthenticatedUser | None:
    """Hydrate user identity, role, staff/manager metadata, and branch scope from DB.
    Flow: iam_users -> iam_user_role_mapping -> opera_staff (+ opera_branch_staff_mapping)
          OR fallback to opera_managers (+ opera_branch manager employee_code columns).
    Branch scope becomes:
      - "single" if exactly 1 branch is assigned (locked to that branch)
      - "assigned" if >1 branches are assigned (can switch between those)
      - "all" if no specific branch mapping exists (admin/finance can access all active branches)
    """
    user = db.execute(
        """
        SELECT id, user_name, first_name, last_name, email, mobile,
               is_active, is_blocked, blocked_till
        FROM iam_users
        WHERE id = %s
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if not user or user.get("is_active") is False:
        return None
    if user.get("is_blocked"):
        blocked_till = user.get("blocked_till")
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        if blocked_till is None or blocked_till > now_naive:
            return None

    if is_temporary_password is None:
        pw_row = db.execute(
            """
            SELECT is_temporary_password
            FROM iam_users_password
            WHERE user_id = %s AND COALESCE(is_active, true) = true
            ORDER BY id DESC
            LIMIT 1
            """,
            (user_id,),
        ).fetchone()
        is_temporary_password = bool(pw_row and pw_row.get("is_temporary_password"))

    role_rows = db.execute(
        """
        SELECT role_id, role_name
        FROM iam_user_role_mapping
        WHERE user_id = %s
          AND COALESCE(is_active, true) = true
          AND (app_id = 1 OR app_id IS NULL)
        ORDER BY id ASC
        """,
        (user_id,),
    ).fetchall()
    roles = _dedupe_roles(role_rows)
    primary_role_id = roles[0]["role_id"] if roles else None
    primary_role_name = roles[0]["role_name"] if roles else "employee"

    full_name = _full_name(user.get("first_name"), user.get("last_name"), user["user_name"])
    staff_id: int | None = None
    employee_code: str | None = None
    designation: str | None = None
    branches: list[BranchSummary] = []

    staff = db.execute(
        """
        SELECT id, first_name, last_name, role, staff_type, staff_code, employee_code
        FROM opera_staff
        WHERE iam_user_id = %s AND COALESCE(is_active, true) = true
        ORDER BY id DESC
        LIMIT 1
        """,
        (user_id,),
    ).fetchone()
    if staff:
        staff_id = int(staff["id"])
        full_name = _full_name(staff.get("first_name"), staff.get("last_name"), full_name)
        employee_code = (staff.get("employee_code") or staff.get("staff_code") or "").strip() or None
        designation = (staff.get("role") or staff.get("staff_type") or "").strip() or primary_role_name
        branch_rows = db.execute(
            """
            SELECT ob.id, ob.branch_name AS name, ob.branch_code AS code
            FROM opera_branch_staff_mapping bsm
            JOIN opera_branch ob ON ob.id = bsm.branch_id
            WHERE bsm.staff_id = %s
              AND COALESCE(bsm.is_active, true) = true
              AND ob.is_active IS TRUE
            ORDER BY ob.branch_name, ob.id
            """,
            (staff_id,),
        ).fetchall()
        branches = [BranchSummary(**row) for row in branch_rows]
    else:
        email = (user.get("email") or "").strip()
        manager = None
        if email:
            manager = db.execute(
                """
                SELECT id, employee_code, name, designation
                FROM opera_managers
                WHERE lower(email) = lower(%s) AND COALESCE(is_active, true) = true
                ORDER BY id DESC
                LIMIT 1
                """,
                (email,),
            ).fetchone()
        if manager:
            full_name = (manager.get("name") or "").strip() or full_name
            employee_code = (manager.get("employee_code") or "").strip() or None
            designation = (manager.get("designation") or "").strip() or primary_role_name
            if employee_code:
                branch_rows = db.execute(
                    """
                    SELECT id, branch_name AS name, branch_code AS code
                    FROM opera_branch
                    WHERE is_active IS TRUE
                      AND (
                        cluster_manager_employee_code = %s
                        OR zonal_manager_employee_code = %s
                        OR regional_manager_employee_code = %s
                        OR area_manager_employee_code = %s
                        OR senior_zonal_manager_employee_code = %s
                      )
                    ORDER BY branch_name, id
                    """,
                    (employee_code, employee_code, employee_code, employee_code, employee_code),
                ).fetchall()
                branches = [BranchSummary(**row) for row in branch_rows]
        else:
            designation = primary_role_name

    if len(branches) == 1:
        branch_scope: Literal["single", "assigned", "all"] = "single"
        default_branch_id: int | None = branches[0].id
        effective_selected = branches[0].id
    elif len(branches) > 1:
        branch_scope = "assigned"
        default_branch_id = None
        effective_selected = selected_branch_id if any(b.id == selected_branch_id for b in branches) else None
    else:
        branch_scope = "all"
        default_branch_id = None
        effective_selected = selected_branch_id

    return AuthenticatedUser(
        user_id=int(user["id"]),
        user_name=user["user_name"],
        email=(user.get("email") or "").strip() or None,
        mobile=(user.get("mobile") or "").strip() or None,
        full_name=full_name,
        role_id=primary_role_id,
        role_name=primary_role_name,
        roles=[r["role_name"] for r in roles],
        staff_id=staff_id,
        employee_code=employee_code,
        designation=designation,
        branches=branches,
        default_branch_id=default_branch_id,
        selected_branch_id=effective_selected,
        branch_scope=branch_scope,
        is_temporary_password=bool(is_temporary_password),
    )


# Looks up a user by username first (case-insensitive), then falls back to unique active email
def _find_user_for_login(db: Any, identifier: str) -> dict[str, Any]:
    rows = db.execute(
        """
        SELECT id, user_name, email, is_active, is_blocked, blocked_till, incorrect_attempt_count
        FROM iam_users
        WHERE lower(user_name) = lower(%s)
        ORDER BY COALESCE(is_active, true) DESC, id ASC
        LIMIT 2
        """,
        (identifier,),
    ).fetchall()
    if not rows:
        email_rows = db.execute(
            """
            SELECT id, user_name, email, is_active, is_blocked, blocked_till, incorrect_attempt_count
            FROM iam_users
            WHERE COALESCE(is_active, true) = true
              AND email IS NOT NULL
              AND email <> ''
              AND lower(email) = lower(%s)
            ORDER BY id ASC
            LIMIT 2
            """,
            (identifier,),
        ).fetchall()
        if len(email_rows) > 1:
            raise AuthenticationError(
                "Multiple accounts use this email address. Sign in with your username instead."
            )
        rows = email_rows

    if not rows:
        raise AuthenticationError("Invalid username or password.")
    return dict(rows[0])


# Increments failed login counter in iam_users and locks account temporarily if sign-in policy threshold is hit
def _record_failed_attempt(db: Any, user: dict[str, Any], policy: dict[str, Any]) -> None:
    attempts = int(user.get("incorrect_attempt_count") or 0) + 1
    block_enabled = bool(policy.get("is_user_block_enabled"))
    max_attempts = policy.get("max_number_of_login_attempts_allowed")
    should_block = bool(block_enabled and isinstance(max_attempts, int) and max_attempts > 0 and attempts >= max_attempts)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    block_seconds = policy.get("first_time_block_interval_in_seconds")
    blocked_till = (
        now_naive + timedelta(seconds=block_seconds)
        if should_block and isinstance(block_seconds, int) and block_seconds > 0
        else None
    )
    if should_block:
        db.execute(
            """
            UPDATE iam_users
            SET incorrect_attempt_count = %s,
                is_blocked = true,
                blocked_on = %s,
                blocked_till = %s
            WHERE id = %s
            """,
            (attempts, now_naive, blocked_till, user["id"]),
        )
    else:
        db.execute(
            "UPDATE iam_users SET incorrect_attempt_count = %s WHERE id = %s",
            (attempts, user["id"]),
        )


def authenticate_user(identifier: str, password: str) -> tuple[AuthenticatedUser, int]:
    """Validate IAM credentials and return (AuthenticatedUser, token_ttl_seconds).
    Called by POST /auth/login (apps/api/routes/auth.py).
    """
    cleaned = identifier.strip()
    if not cleaned or not password:
        raise AuthenticationError("Username and password are required.")

    with connect() as db:
        policy = _load_sign_in_policy(db)
        if policy.get("is_web_login_allowed") is False:
            raise AuthenticationError(
                "Web login is disabled by sign-in policy.",
                status_code=status.HTTP_403_FORBIDDEN,
            )

        user = _find_user_for_login(db, cleaned)
        if user.get("is_active") is False:
            raise AuthenticationError(
                "This user account is inactive.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if user.get("is_blocked"):
            blocked_till = user.get("blocked_till")
            now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
            if blocked_till is None or blocked_till > now_naive:
                raise AuthenticationError(
                    "This user account is blocked. Contact an administrator.",
                    status_code=status.HTTP_403_FORBIDDEN,
                )

        pw_row = db.execute(
            """
            SELECT password, is_temporary_password
            FROM iam_users_password
            WHERE user_id = %s AND COALESCE(is_active, true) = true
            ORDER BY id DESC
            LIMIT 1
            """,
            (user["id"],),
        ).fetchone()
        if not pw_row or not pw_row.get("password"):
            raise AuthenticationError("Invalid username or password.")

        try:
            _PASSWORD_HASHER.verify(pw_row["password"], password)
        except (VerifyMismatchError, VerificationError, InvalidHashError) as exc:
            _record_failed_attempt(db, user, policy)
            raise AuthenticationError("Invalid username or password.") from exc

        if user.get("incorrect_attempt_count") or user.get("is_blocked"):
            db.execute(
                """
                UPDATE iam_users
                SET incorrect_attempt_count = 0,
                    is_blocked = false,
                    blocked_on = NULL,
                    blocked_till = NULL
                WHERE id = %s
                """,
                (user["id"],),
            )

        hydrated = load_user_context(
            db,
            int(user["id"]),
            is_temporary_password=bool(pw_row.get("is_temporary_password")),
        )
        if hydrated is None:
            raise AuthenticationError("User account is unavailable.", status_code=status.HTTP_403_FORBIDDEN)
        return hydrated, effective_token_ttl_seconds(policy)


# Reads the JWT from the HttpOnly session cookie first, or falls back to "Authorization: Bearer <token>"
def _extract_token(request: Request) -> str | None:
    settings = get_settings()
    cookie_token = request.cookies.get(settings.AUTH_COOKIE_NAME)
    if cookie_token:
        return cookie_token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip() or None
    return None


def get_current_user(request: Request) -> AuthenticatedUser:
    """FastAPI dependency returning the authenticated user or raising 401.
    Used via Depends(get_current_user) on protected routes in main.py and routes/auth.py.
    """
    token = _extract_token(request)
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required.")

    try:
        payload = decode_session_token(token)
        user_id = int(payload["sub"])
    except (AuthenticationError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid or expired session.") from exc

    selected_branch = payload.get("branch_id")
    selected_branch_id = int(selected_branch) if isinstance(selected_branch, int) else None

    with connect() as db:
        user = load_user_context(db, user_id, selected_branch_id=selected_branch_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User session is no longer active.")
    return user


# Checks opera_branch to verify a branch_id exists and is active (used when "all"-scope users switch branches)
def resolve_branch_is_active(branch_id: int) -> BranchSummary | None:
    with connect() as db:
        row = db.execute(
            """
            SELECT id, branch_name AS name, branch_code AS code
            FROM opera_branch
            WHERE id = %s AND is_active IS TRUE
            LIMIT 1
            """,
            (branch_id,),
        ).fetchone()
    return BranchSummary(**row) if row else None
