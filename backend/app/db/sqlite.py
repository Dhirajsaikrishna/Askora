"""SQLite database initialization and connection helpers for admin authentication.

We use SQLite for local admin accounts, revocable login sessions, and login
rate-limiting records so admin authentication works cleanly even if Neo4j is
temporarily stopped.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

DEFAULT_AUTHORITY_POLICIES: tuple[tuple[str, int, str], ...] = (
    ("regulations", 100, "Senate / Academic Council core regulations (highest authority)"),
    ("academic_calendar", 90, "Official semester academic calendar"),
    ("exam_guidelines", 85, "Controller of Examinations rules and schedules"),
    ("attendance", 80, "Official attendance and condonation policies"),
    ("fee_circular", 75, "Finance / Registrar fee schedules and circulars"),
    ("handbook", 60, "Student handbook general guidance"),
    ("notice", 50, "Departmental or campus notices"),
    ("general", 40, "General reference PDFs (lowest default authority)"),
)


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl_type: str) -> None:
    """Idempotently add a column to an existing SQLite table during upgrades."""
    existing = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def init_sqlite_db(db_path: str) -> None:
    """Create the SQLite database file and required auth tables if absent."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS admin_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT UNIQUE NOT NULL,
                user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_admin_sessions_token_hash
                ON admin_sessions(token_hash);

            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_ip TEXT NOT NULL,
                username TEXT NOT NULL,
                attempted_at REAL NOT NULL,
                success INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time
                ON login_attempts(client_ip, attempted_at);

            CREATE INDEX IF NOT EXISTS idx_login_attempts_user_time
                ON login_attempts(username, attempted_at);

            CREATE TABLE IF NOT EXISTS ingestion_jobs (
                job_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                version_id TEXT NOT NULL,
                title TEXT NOT NULL,
                version_label TEXT NOT NULL,
                category TEXT NOT NULL,
                original_filename TEXT NOT NULL,
                stored_filename TEXT NOT NULL,
                uploaded_by TEXT NOT NULL,
                status TEXT NOT NULL,
                last_completed_step TEXT NOT NULL,
                failed_step TEXT,
                error_message TEXT,
                page_count INTEGER NOT NULL DEFAULT 0,
                ocr_pages_json TEXT NOT NULL DEFAULT '[]',
                low_confidence_pages_json TEXT NOT NULL DEFAULT '[]',
                needs_review INTEGER NOT NULL DEFAULT 0,
                chunk_count INTEGER NOT NULL DEFAULT 0,
                graph_entities_count INTEGER NOT NULL DEFAULT 0,
                graph_relations_count INTEGER NOT NULL DEFAULT 0,
                graph_warnings INTEGER NOT NULL DEFAULT 0,
                graph_warnings_json TEXT NOT NULL DEFAULT '[]',
                graph_chunks_done INTEGER NOT NULL DEFAULT 0,
                graph_chunks_total INTEGER NOT NULL DEFAULT 0,
                graph_chunks_skipped INTEGER NOT NULL DEFAULT 0,
                effective_date TEXT,
                academic_year TEXT NOT NULL DEFAULT 'ALL',
                applicable_programs_json TEXT NOT NULL DEFAULT '["ALL"]',
                replaces_version_id TEXT,
                approved_by TEXT,
                approved_at TEXT,
                retired_by TEXT,
                retired_at TEXT,
                retirement_reason TEXT,
                reactivated_by TEXT,
                reactivated_at TEXT,
                reactivation_reason TEXT,
                stop_requested INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_doc_id
                ON ingestion_jobs(doc_id);

            CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_version_id
                ON ingestion_jobs(version_id);

            CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_created_at
                ON ingestion_jobs(created_at DESC);

            CREATE TABLE IF NOT EXISTS authority_policies (
                category TEXT PRIMARY KEY,
                rank INTEGER NOT NULL,
                description TEXT NOT NULL,
                updated_by TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )

        # Upgrade existing M1/M2 SQLite files cleanly without losing data.
        _ensure_column(conn, "ingestion_jobs", "effective_date", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "academic_year", "TEXT NOT NULL DEFAULT 'ALL'")
        _ensure_column(
            conn,
            "ingestion_jobs",
            "applicable_programs_json",
            "TEXT NOT NULL DEFAULT '[\"ALL\"]'",
        )
        _ensure_column(conn, "ingestion_jobs", "replaces_version_id", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "approved_by", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "approved_at", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "retired_by", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "retired_at", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "retirement_reason", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "reactivated_by", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "reactivated_at", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "reactivation_reason", "TEXT")
        _ensure_column(conn, "ingestion_jobs", "stop_requested", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_entities_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_relations_count", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_warnings", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_warnings_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "ingestion_jobs", "graph_chunks_done", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_chunks_total", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ingestion_jobs", "graph_chunks_skipped", "INTEGER NOT NULL DEFAULT 0")

        now_iso = datetime.now(timezone.utc).isoformat()
        for category, rank, description in DEFAULT_AUTHORITY_POLICIES:
            conn.execute(
                """
                INSERT OR IGNORE INTO authority_policies (category, rank, description, updated_by, updated_at)
                VALUES (?, ?, ?, 'system', ?)
                """,
                (category, rank, description, now_iso),
            )
        conn.commit()


@contextmanager
def get_sqlite_connection(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with row dictionary access and foreign keys enabled."""
    init_sqlite_db(db_path)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
