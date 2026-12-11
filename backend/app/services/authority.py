"""Admin-configurable document category authority policies stored in SQLite.

The newest upload never automatically overrides older institutional rules.
Instead, each document carries a category (mapped to an authority rank here),
an effective date, and applicable years/programs.
"""

from datetime import datetime, timezone
import re

from pydantic import BaseModel, Field

from app.core.errors import AppError
from app.db.sqlite import get_sqlite_connection

_CATEGORY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


class AuthorityPolicyRecord(BaseModel):
    """Authority rank configuration for a document category."""

    category: str
    rank: int = Field(ge=1, le=1000)
    description: str
    updated_by: str
    updated_at: str


def list_authority_policies(db_path: str) -> list[AuthorityPolicyRecord]:
    """Return all configured category authority policies sorted highest-rank first."""
    with get_sqlite_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT category, rank, description, updated_by, updated_at
            FROM authority_policies
            ORDER BY rank DESC, category ASC
            """
        ).fetchall()
    return [
        AuthorityPolicyRecord(
            category=str(r["category"]),
            rank=int(r["rank"]),
            description=str(r["description"]),
            updated_by=str(r["updated_by"]),
            updated_at=str(r["updated_at"]),
        )
        for r in rows
    ]


def get_category_rank_map(db_path: str) -> dict[str, int]:
    """Return a `{category: rank}` lookup dictionary for QA authority resolution."""
    policies = list_authority_policies(db_path)
    return {p.category.lower(): p.rank for p in policies}


def upsert_authority_policy(
    db_path: str,
    *,
    category: str,
    rank: int,
    description: str,
    updated_by: str,
) -> AuthorityPolicyRecord:
    """Create or update a category authority rank."""
    clean_cat = category.strip().lower().replace(" ", "_")
    if not _CATEGORY_NAME_RE.match(clean_cat):
        raise AppError(
            status_code=422,
            code="INVALID_CATEGORY",
            message="Category must contain only letters, digits, '_' or '-' (max 48 chars).",
        )
    clean_desc = description.strip()[:240] or f"Authority policy for {clean_cat}"
    now_iso = datetime.now(timezone.utc).isoformat()

    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO authority_policies (category, rank, description, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(category) DO UPDATE SET
                rank = excluded.rank,
                description = excluded.description,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (clean_cat, int(rank), clean_desc, updated_by, now_iso),
        )
        row = conn.execute(
            "SELECT * FROM authority_policies WHERE category = ?",
            (clean_cat,),
        ).fetchone()
    assert row is not None
    return AuthorityPolicyRecord(
        category=str(row["category"]),
        rank=int(row["rank"]),
        description=str(row["description"]),
        updated_by=str(row["updated_by"]),
        updated_at=str(row["updated_at"]),
    )
