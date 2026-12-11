"""FastAPI dependency helpers for server-side admin authorization."""

from fastapi import Depends
from fastapi.security import OAuth2PasswordBearer

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.services.auth import AdminUser, verify_session_token

# Enables the Swagger UI "Authorize" button on /docs for admin endpoints.
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/admin/login", auto_error=False)


def require_admin(
    token: str | None = Depends(oauth2_scheme),
    settings: Settings = Depends(get_settings),
) -> AdminUser:
    """Enforce server-side admin authentication on every protected admin route."""
    if not token:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Admin authentication is required.",
        )
    return verify_session_token(settings.sqlite_db_path, token)
