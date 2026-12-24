"""Tests for SQLite admin auth, Argon2 hashing, session revocation, expiry, and rate limiting."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.db.sqlite import get_sqlite_connection
from app.main import create_app
from app.services.auth import _hash_token, create_or_update_admin


def _auth_settings(tmp_path: Path, max_attempts: int = 3) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "test_auth.db"),
        upload_dir=str(tmp_path / "uploads"),
        neo4j_password="test-only-local-password",
        login_rate_limit_max_attempts=max_attempts,
        login_rate_limit_window_seconds=120,
        admin_session_ttl_minutes=60,
    )


def test_upload_requires_admin_authentication(tmp_path: Path) -> None:
    """Admin upload endpoint must reject unauthenticated requests with 401."""
    settings = _auth_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    response = client.post(
        "/api/v1/admin/documents/upload",
        files={"file": ("doc.pdf", b"%PDF-1.7\n...", "application/pdf")},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


def test_login_me_and_logout_revocation(tmp_path: Path) -> None:
    """Admin login issues a token that works on /me and stops working immediately after /logout."""
    settings = _auth_settings(tmp_path)
    create_or_update_admin(settings.sqlite_db_path, "admin_user", "StrongPass123!")

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    login_res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_user", "password": "StrongPass123!"},
    )
    assert login_res.status_code == 200
    token = login_res.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    me_res = client.get("/api/v1/admin/me", headers=headers)
    assert me_res.status_code == 200
    assert me_res.json()["username"] == "admin_user"

    logout_res = client.post("/api/v1/admin/logout", headers=headers)
    assert logout_res.status_code == 200
    assert logout_res.json() == {"status": "logged_out"}

    # Reusing the revoked token must fail immediately.
    reused_res = client.get("/api/v1/admin/me", headers=headers)
    assert reused_res.status_code == 401
    assert reused_res.json()["error"]["code"] == "UNAUTHORIZED"


def test_expired_session_is_rejected(tmp_path: Path) -> None:
    """Expired session tokens must return 401 SESSION_EXPIRED."""
    settings = _auth_settings(tmp_path)
    create_or_update_admin(settings.sqlite_db_path, "admin_user", "StrongPass123!")

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    login_res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_user", "password": "StrongPass123!"},
    )
    token = login_res.json()["access_token"]

    # Force expires_at into the past in SQLite.
    expired_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with get_sqlite_connection(settings.sqlite_db_path) as conn:
        conn.execute(
            "UPDATE admin_sessions SET expires_at = ? WHERE token_hash = ?",
            (expired_iso, _hash_token(token)),
        )

    me_res = client.get(
        "/api/v1/admin/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert me_res.status_code == 401
    assert me_res.json()["error"]["code"] == "SESSION_EXPIRED"


def test_login_rate_limiting_blocks_brute_force(tmp_path: Path) -> None:
    """Repeated continuous failed logins must trigger 429 RATE_LIMIT_EXCEEDED for 2 mins."""
    settings = _auth_settings(tmp_path, max_attempts=5)
    create_or_update_admin(settings.sqlite_db_path, "admin_user", "StrongPass123!")

    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    # 2 failures followed by a successful login must reset the continuous failure streak.
    for _ in range(2):
        assert (
            client.post(
                "/api/v1/admin/login",
                data={"username": "admin_user", "password": "WrongPassword99"},
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/api/v1/admin/login",
            data={"username": "admin_user", "password": "StrongPass123!"},
        ).status_code
        == 200
    )

    # 5 continuous wrong attempts trigger the 120s rate limit on the next attempt.
    for _ in range(5):
        bad_res = client.post(
            "/api/v1/admin/login",
            data={"username": "admin_user", "password": "WrongPassword99"},
        )
        assert bad_res.status_code == 401

    blocked_res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_user", "password": "StrongPass123!"},
    )
    assert blocked_res.status_code == 429
    err = blocked_res.json()["error"]
    assert err["code"] == "RATE_LIMIT_EXCEEDED"
    assert "Try again in" in err["message"]
    retry_secs = err["details"]["retry_after_seconds"]
    assert isinstance(retry_secs, int)
    assert 1 <= retry_secs <= 120
