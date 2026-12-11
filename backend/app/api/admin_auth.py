"""Admin authentication endpoints (login, logout, current user)."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel

from app.api.deps import oauth2_scheme, require_admin
from app.core.config import Settings, get_settings
from app.services.auth import AdminUser, authenticate_admin, revoke_session_token

router = APIRouter(prefix="/api/v1/admin", tags=["Admin Auth"])


class TokenResponse(BaseModel):
    """Bearer token response compatible with OAuth2 / OpenAPI Authorize modal."""

    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_at: datetime


class AdminProfileResponse(BaseModel):
    """Current authenticated admin profile."""

    id: int
    username: str


class LogoutResponse(BaseModel):
    """Confirmation of server-side session revocation."""

    status: Literal["logged_out"] = "logged_out"


@router.post(
    "/login",
    response_model=TokenResponse,
    summary="Admin login",
    description="Authenticate an admin user and issue a revocable Bearer session token.",
)
def admin_login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    settings: Settings = Depends(get_settings),
) -> TokenResponse:
    """Verify admin credentials with rate limiting and return a Bearer token."""
    client_ip = request.client.host if request.client else "unknown"
    token, expires_at = authenticate_admin(
        username=form_data.username,
        password=form_data.password,
        client_ip=client_ip,
        settings=settings,
    )
    return TokenResponse(access_token=token, expires_at=expires_at)


@router.post(
    "/logout",
    response_model=LogoutResponse,
    summary="Admin logout",
    description="Revoke the current Bearer session token immediately on the server.",
)
def admin_logout(
    _admin: AdminUser = Depends(require_admin),
    token: str | None = Depends(oauth2_scheme),
    settings: Settings = Depends(get_settings),
) -> LogoutResponse:
    """Invalidate the caller's session token in SQLite."""
    if token:
        revoke_session_token(settings.sqlite_db_path, token)
    return LogoutResponse()


@router.get(
    "/me",
    response_model=AdminProfileResponse,
    summary="Current admin profile",
    description="Confirm the active admin token is valid and return the admin username.",
)
def admin_me(admin: AdminUser = Depends(require_admin)) -> AdminProfileResponse:
    """Return the authenticated admin identity."""
    return AdminProfileResponse(id=admin.id, username=admin.username)
