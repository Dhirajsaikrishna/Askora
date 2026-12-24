"""Admin authentication, Argon2 password hashing, session management, and rate limiting."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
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


def _format_wait_duration(seconds: int) -> str:
    """Format remaining lockout seconds into a readable minute/second label."""
    mins, secs = divmod(max(1, seconds), 60)
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _remaining_lockout_seconds(
    conn,
    *,
    column: str,
    value: str,
    cutoff: float,
    now_ts: float,
    max_attempts: int,
    window_seconds: int,
) -> int:
    """Return remaining lockout seconds after continuous failed attempts, or 0 if allowed."""
    # `column` is strictly an internal literal ("client_ip" or "username"), never user input.
    last_success_row = conn.execute(
        f"""
        SELECT COALESCE(MAX(attempted_at), 0.0) AS last_ok
        FROM login_attempts
        WHERE {column} = ? AND success = 1 AND attempted_at >= ?
        """,
        (value, cutoff),
    ).fetchone()
    effective_cutoff = max(cutoff, float(last_success_row["last_ok"]))

    rows = conn.execute(
        f"""
        SELECT attempted_at
        FROM login_attempts
        WHERE {column} = ? AND success = 0 AND attempted_at > ?
        ORDER BY attempted_at DESC
        LIMIT ?
        """,
        (value, effective_cutoff, max_attempts),
    ).fetchall()
    if len(rows) < max_attempts:
        return 0
    latest_fail_ts = float(rows[0]["attempted_at"])
    return max(1, math.ceil((latest_fail_ts + window_seconds) - now_ts))


def _check_rate_limit(
    conn,
    *,
    client_ip: str,
    username: str,
    max_attempts: int,
    window_seconds: int,
) -> None:
    """Block brute-force login bursts per IP and per username and return retry wait time."""
    now_ts = time.time()
    cutoff = now_ts - window_seconds

    ip_wait = _remaining_lockout_seconds(
        conn,
        column="client_ip",
        value=client_ip,
        cutoff=cutoff,
        now_ts=now_ts,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    user_wait = _remaining_lockout_seconds(
        conn,
        column="username",
        value=username,
        cutoff=cutoff,
        now_ts=now_ts,
        max_attempts=max_attempts,
        window_seconds=window_seconds,
    )
    retry_after_seconds = max(ip_wait, user_wait)

    if retry_after_seconds > 0:
        logger.warning(
            "Admin login rate limit triggered",
            extra={"context": {"client_ip": client_ip, "retry_after_seconds": retry_after_seconds}},
        )
        wait_label = _format_wait_duration(retry_after_seconds)
        raise AppError(
            status_code=429,
            code="RATE_LIMIT_EXCEEDED",
            message=f"Too many failed login attempts. Try again in {wait_label}.",
            details={"retry_after_seconds": retry_after_seconds},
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
