"""Admin authentication, Argon2 password hashing, session management, and rate limiting."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import secrets
import time

from pwdlib import PasswordHash

from app.core.config import Settings
from app.core.errors import AppError
from app.db.sqlite import get_sqlite_connection

logger = logging.getLogger(__name__)

# Argon2id password hasher (recommended by FastAPI security docs).
_password_hasher = PasswordHash.recommended()
# Precomputed dummy hash used when a username does not exist so timing stays uniform.
_DUMMY_ARGON2_HASH = _password_hasher.hash("dummy-timing-equalizer-value")


@dataclass(frozen=True)
class AdminUser:
    """Authenticated admin identity returned to protected route handlers."""

    id: int
    username: str


def _hash_token(raw_token: str) -> str:
    """Store only SHA-256 digests of bearer tokens so DB leaks cannot hijack sessions."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_or_update_admin(db_path: str, username: str, password: str) -> AdminUser:
    """Create an admin account or rotate its password in SQLite."""
    clean_username = username.strip()
    if len(clean_username) < 3:
        raise ValueError("Username must be at least 3 characters.")
    if len(password) < 10:
        raise ValueError("Admin password must be at least 10 characters.")

    password_hash = _password_hasher.hash(password)
    now_iso = _utc_now().isoformat()

    with get_sqlite_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM admin_users WHERE username = ?",
            (clean_username,),
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE admin_users SET password_hash = ?, is_active = 1 WHERE id = ?",
                (password_hash, existing["id"]),
            )
            user_id = int(existing["id"])
        else:
            cursor = conn.execute(
                """
                INSERT INTO admin_users (username, password_hash, is_active, created_at)
                VALUES (?, ?, 1, ?)
                """,
                (clean_username, password_hash, now_iso),
            )
            assert cursor.lastrowid is not None
            user_id = int(cursor.lastrowid)

    return AdminUser(id=user_id, username=clean_username)


def _check_rate_limit(
    conn,
    *,
    client_ip: str,
    username: str,
    max_attempts: int,
    window_seconds: int,
) -> None:
    """Block brute-force login bursts per IP and per username."""
    cutoff = time.time() - window_seconds

    ip_failures = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM login_attempts
        WHERE client_ip = ? AND success = 0 AND attempted_at >= ?
        """,
        (client_ip, cutoff),
    ).fetchone()["cnt"]

    user_failures = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM login_attempts
        WHERE username = ? AND success = 0 AND attempted_at >= ?
        """,
        (username, cutoff),
    ).fetchone()["cnt"]

    if ip_failures >= max_attempts or user_failures >= max_attempts:
        logger.warning(
            "Admin login rate limit triggered",
            extra={"context": {"client_ip": client_ip}},
        )
        raise AppError(
            status_code=429,
            code="RATE_LIMIT_EXCEEDED",
            message="Too many failed login attempts. Please wait and try again.",
        )


def _record_login_attempt(
    db_path: str,
    *,
    client_ip: str,
    username: str,
    success: bool,
) -> None:
    """Persist a login attempt in its own transaction so 401 exceptions never roll it back."""
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO login_attempts (client_ip, username, attempted_at, success)
            VALUES (?, ?, ?, ?)
            """,
            (client_ip, username, time.time(), 1 if success else 0),
        )


def authenticate_admin(
    *,
    username: str,
    password: str,
    client_ip: str,
    settings: Settings,
) -> tuple[str, datetime]:
    """Verify credentials, enforce rate limiting, and issue a revocable session token."""
    clean_username = username.strip()
    now = _utc_now()

    with get_sqlite_connection(settings.sqlite_db_path) as conn:
        _check_rate_limit(
            conn,
            client_ip=client_ip,
            username=clean_username,
            max_attempts=settings.login_rate_limit_max_attempts,
            window_seconds=settings.login_rate_limit_window_seconds,
        )

        row = conn.execute(
            """
            SELECT id, username, password_hash, is_active
            FROM admin_users
            WHERE username = ?
            """,
            (clean_username,),
        ).fetchone()

    if row is None or not bool(row["is_active"]):
        # Equalize timing even for nonexistent usernames.
        _password_hasher.verify(password, _DUMMY_ARGON2_HASH)
        _record_login_attempt(
            settings.sqlite_db_path,
            client_ip=client_ip,
            username=clean_username,
            success=False,
        )
        raise AppError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid username or password.",
        )

    if not _password_hasher.verify(password, row["password_hash"]):
        _record_login_attempt(
            settings.sqlite_db_path,
            client_ip=client_ip,
            username=clean_username,
            success=False,
        )
        raise AppError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Invalid username or password.",
        )

    # Record successful login and issue an opaque bearer token.
    _record_login_attempt(
        settings.sqlite_db_path,
        client_ip=client_ip,
        username=clean_username,
        success=True,
    )
    raw_token = secrets.token_urlsafe(32)
    token_hash = _hash_token(raw_token)
    expires_at = now + timedelta(minutes=settings.admin_session_ttl_minutes)

    with get_sqlite_connection(settings.sqlite_db_path) as conn:
        conn.execute(
            """
            INSERT INTO admin_sessions (token_hash, user_id, created_at, expires_at, revoked_at)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (token_hash, int(row["id"]), now.isoformat(), expires_at.isoformat()),
        )

    logger.info(
        "Admin session issued",
        extra={"context": {"admin_user": clean_username}},
    )
    return raw_token, expires_at


def verify_session_token(db_path: str, raw_token: str) -> AdminUser:
    """Validate an opaque bearer token against active, unrevoked SQLite sessions."""
    token_hash = _hash_token(raw_token)
    now = _utc_now()

    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT s.expires_at, s.revoked_at, u.id AS user_id, u.username, u.is_active
            FROM admin_sessions s
            JOIN admin_users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (token_hash,),
        ).fetchone()

    if row is None or row["revoked_at"] is not None or not bool(row["is_active"]):
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="Invalid or revoked admin session.",
        )

    expires_at = datetime.fromisoformat(row["expires_at"])
    if expires_at <= now:
        raise AppError(
            status_code=401,
            code="SESSION_EXPIRED",
            message="Admin session has expired. Please log in again.",
        )

    return AdminUser(id=int(row["user_id"]), username=str(row["username"]))


def revoke_session_token(db_path: str, raw_token: str) -> None:
    """Revoke an active admin session immediately (server-side logout)."""
    token_hash = _hash_token(raw_token)
    now_iso = _utc_now().isoformat()

    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE admin_sessions
            SET revoked_at = ?
            WHERE token_hash = ? AND revoked_at IS NULL
            """,
            (now_iso, token_hash),
        )
