"""SQLite persistence and JSON checkpoints for background PDF ingestion jobs."""

from datetime import date, datetime, timezone
import json
from pathlib import Path
import re
import shutil
from typing import Any

from pydantic import BaseModel

from app.core.errors import AppError
from app.db.sqlite import get_sqlite_connection

_SAFE_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

STEP_ORDER: tuple[str, ...] = (
    "UPLOADED",
    "VALIDATED",
    "EXTRACTED",
    "CHUNKED",
    "EMBEDDED",
    "GRAPHED",
    "PENDING_REVIEW",
    "ACTIVE",
)


class IngestionJobRecord(BaseModel):
    """Serializable view of a background ingestion job and version lifecycle."""

    job_id: str
    doc_id: str
    version_id: str
    title: str
    version_label: str
    category: str
    original_filename: str
    stored_filename: str
    uploaded_by: str
    status: str
    last_completed_step: str
    failed_step: str | None = None
    error_message: str | None = None
    page_count: int = 0
    ocr_pages: list[int] = []
    low_confidence_pages: list[int] = []
    needs_review: bool = False
    chunk_count: int = 0
    graph_entities_count: int = 0
    graph_relations_count: int = 0
    graph_warnings: int = 0
    graph_warning_messages: list[str] = []
    graph_chunks_done: int = 0
    graph_chunks_total: int = 0
    graph_chunks_skipped: int = 0
    effective_date: str | None = None
    academic_year: str = "ALL"
    applicable_programs: list[str] = ["ALL"]
    replaces_version_id: str | None = None
    approved_by: str | None = None
    approved_at: str | None = None
    retired_by: str | None = None
    retired_at: str | None = None
    retirement_reason: str | None = None
    reactivated_by: str | None = None
    reactivated_at: str | None = None
    reactivation_reason: str | None = None
    stop_requested: bool = False
    created_at: str
    updated_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_job(row: Any) -> IngestionJobRecord:
    return IngestionJobRecord(
        job_id=str(row["job_id"]),
        doc_id=str(row["doc_id"]),
        version_id=str(row["version_id"]),
        title=str(row["title"]),
        version_label=str(row["version_label"]),
        category=str(row["category"]),
        original_filename=str(row["original_filename"]),
        stored_filename=str(row["stored_filename"]),
        uploaded_by=str(row["uploaded_by"]),
        status=str(row["status"]),
        last_completed_step=str(row["last_completed_step"]),
        failed_step=row["failed_step"],
        error_message=row["error_message"],
        page_count=int(row["page_count"]),
        ocr_pages=[int(x) for x in json.loads(row["ocr_pages_json"])],
        low_confidence_pages=[int(x) for x in json.loads(row["low_confidence_pages_json"])],
        needs_review=bool(row["needs_review"]),
        chunk_count=int(row["chunk_count"]),
        graph_entities_count=int(row["graph_entities_count"]),
        graph_relations_count=int(row["graph_relations_count"]),
        graph_warnings=int(row["graph_warnings"]),
        graph_warning_messages=[str(x) for x in json.loads(row["graph_warnings_json"] or "[]")],
        graph_chunks_done=int(row["graph_chunks_done"]),
        graph_chunks_total=int(row["graph_chunks_total"]),
        graph_chunks_skipped=int(row["graph_chunks_skipped"]),
        effective_date=row["effective_date"],
        academic_year=str(row["academic_year"] or "ALL"),
        applicable_programs=[str(x) for x in json.loads(row["applicable_programs_json"] or '["ALL"]')],
        replaces_version_id=row["replaces_version_id"],
        approved_by=row["approved_by"],
        approved_at=row["approved_at"],
        retired_by=row["retired_by"],
        retired_at=row["retired_at"],
        retirement_reason=row["retirement_reason"],
        reactivated_by=row["reactivated_by"],
        reactivated_at=row["reactivated_at"],
        reactivation_reason=row["reactivation_reason"],
        stop_requested=bool(row["stop_requested"]) if "stop_requested" in row.keys() else False,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def create_job(
    db_path: str,
    *,
    job_id: str,
    doc_id: str,
    version_id: str,
    title: str,
    version_label: str,
    category: str,
    original_filename: str,
    stored_filename: str,
    uploaded_by: str,
    effective_date: str | None = None,
    academic_year: str = "ALL",
    applicable_programs: list[str] | None = None,
    replaces_version_id: str | None = None,
) -> IngestionJobRecord:
    """Insert a new ingestion job starting at state UPLOADED."""
    now_iso = _utc_now_iso()
    eff_date = effective_date or date.today().isoformat()
    programs_json = json.dumps(applicable_programs or ["ALL"])

    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO ingestion_jobs (
                job_id, doc_id, version_id, title, version_label, category,
                original_filename, stored_filename, uploaded_by,
                status, last_completed_step,
                effective_date, academic_year, applicable_programs_json, replaces_version_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'UPLOADED', 'UPLOADED', ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                doc_id,
                version_id,
                title,
                version_label,
                category,
                original_filename,
                stored_filename,
                uploaded_by,
                eff_date,
                academic_year,
                programs_json,
                replaces_version_id,
                now_iso,
                now_iso,
            ),
        )
        row = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    assert row is not None
    return _row_to_job(row)


def get_job(db_path: str, job_id: str) -> IngestionJobRecord | None:
    """Fetch a single ingestion job by ID."""
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    return _row_to_job(row) if row is not None else None


def find_existing_version_job(
    db_path: str, doc_id: str, version_label: str
) -> IngestionJobRecord | None:
    """Return an existing non-failed job for the exact SHA-256 doc_id and version_label."""
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM ingestion_jobs
            WHERE doc_id = ? AND version_label = ? AND status NOT LIKE 'FAILED(%'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (doc_id, version_label),
        ).fetchone()
    return _row_to_job(row) if row is not None else None


def find_latest_job_by_doc_id(db_path: str, doc_id: str) -> IngestionJobRecord | None:
    """Fetch the most recent ingestion job for a document SHA-256."""
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM ingestion_jobs
            WHERE doc_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (doc_id,),
        ).fetchone()
    return _row_to_job(row) if row is not None else None


def find_latest_job_by_version_id(db_path: str, version_id: str) -> IngestionJobRecord | None:
    """Fetch the most recent ingestion job for a DocumentVersion ID."""
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM ingestion_jobs
            WHERE version_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (version_id,),
        ).fetchone()
    return _row_to_job(row) if row is not None else None


def list_jobs(db_path: str, *, limit: int = 20, offset: int = 0) -> tuple[int, list[IngestionJobRecord]]:
    """Return total job count and a paginated slice sorted newest-first."""
    with get_sqlite_connection(db_path) as conn:
        total = int(conn.execute("SELECT COUNT(*) AS cnt FROM ingestion_jobs").fetchone()["cnt"])
        rows = conn.execute(
            """
            SELECT * FROM ingestion_jobs
            ORDER BY created_at DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
    return total, [_row_to_job(r) for r in rows]


def update_job_stage(
    db_path: str,
    job_id: str,
    *,
    status: str,
    last_completed_step: str,
    page_count: int | None = None,
    ocr_pages: list[int] | None = None,
    low_confidence_pages: list[int] | None = None,
    needs_review: bool | None = None,
    chunk_count: int | None = None,
    graph_entities_count: int | None = None,
    graph_relations_count: int | None = None,
    graph_warnings: int | None = None,
    graph_warning_messages: list[str] | None = None,
    graph_chunks_done: int | None = None,
    graph_chunks_total: int | None = None,
    graph_chunks_skipped: int | None = None,
) -> IngestionJobRecord:
    """Advance an ingestion job to a completed pipeline stage."""
    now_iso = _utc_now_iso()
    with get_sqlite_connection(db_path) as conn:
        current = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if current is None:
            raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")

        stop_active = bool(current["stop_requested"]) if "stop_requested" in current.keys() else False
        effective_status = "STOPPED" if stop_active else status
        effective_error = current["error_message"] if stop_active else None

        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = ?,
                last_completed_step = ?,
                failed_step = NULL,
                error_message = ?,
                page_count = COALESCE(?, page_count),
                ocr_pages_json = COALESCE(?, ocr_pages_json),
                low_confidence_pages_json = COALESCE(?, low_confidence_pages_json),
                needs_review = COALESCE(?, needs_review),
                chunk_count = COALESCE(?, chunk_count),
                graph_entities_count = COALESCE(?, graph_entities_count),
                graph_relations_count = COALESCE(?, graph_relations_count),
                graph_warnings = COALESCE(?, graph_warnings),
                graph_warnings_json = COALESCE(?, graph_warnings_json),
                graph_chunks_done = COALESCE(?, graph_chunks_done),
                graph_chunks_total = COALESCE(?, graph_chunks_total),
                graph_chunks_skipped = COALESCE(?, graph_chunks_skipped),
                updated_at = ?
            WHERE job_id = ?
            """,
            (
                effective_status,
                last_completed_step,
                effective_error,
                page_count,
                json.dumps(ocr_pages) if ocr_pages is not None else None,
                json.dumps(low_confidence_pages) if low_confidence_pages is not None else None,
                (1 if needs_review else 0) if needs_review is not None else None,
                chunk_count,
                graph_entities_count,
                graph_relations_count,
                graph_warnings,
                json.dumps(graph_warning_messages) if graph_warning_messages is not None else None,
                graph_chunks_done,
                graph_chunks_total,
                graph_chunks_skipped,
                now_iso,
                job_id,
            ),
        )
        updated = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    assert updated is not None
    return _row_to_job(updated)


def sync_version_lifecycle_in_jobs(
    db_path: str,
    *,
    version_id: str,
    status: str,
    approved_by: str | None = None,
    approved_at: str | None = None,
    superseded_version_id: str | None = None,
    retired_by: str | None = None,
    retired_at: str | None = None,
    retirement_reason: str | None = None,
    reactivated_by: str | None = None,
    reactivated_at: str | None = None,
    reactivation_reason: str | None = None,
) -> None:
    """Mirror Neo4j version approval/supersession/retirement/reactivation states into SQLite job rows."""
    now_iso = _utc_now_iso()
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = ?,
                last_completed_step = CASE WHEN ? = 'ACTIVE' THEN 'ACTIVE' ELSE last_completed_step END,
                approved_by = COALESCE(?, approved_by),
                approved_at = COALESCE(?, approved_at),
                retired_by = COALESCE(?, retired_by),
                retired_at = COALESCE(?, retired_at),
                retirement_reason = COALESCE(?, retirement_reason),
                reactivated_by = COALESCE(?, reactivated_by),
                reactivated_at = COALESCE(?, reactivated_at),
                reactivation_reason = COALESCE(?, reactivation_reason),
                updated_at = ?
            WHERE version_id = ?
            """,
            (
                status,
                status,
                approved_by,
                approved_at,
                retired_by,
                retired_at,
                retirement_reason,
                reactivated_by,
                reactivated_at,
                reactivation_reason,
                now_iso,
                version_id,
            ),
        )
        if superseded_version_id:
            conn.execute(
                """
                UPDATE ingestion_jobs
                SET status = 'SUPERSEDED',
                    updated_at = ?
                WHERE version_id = ?
                """,
                (now_iso, superseded_version_id),
            )


def update_job_version_metadata(
    db_path: str,
    *,
    version_id: str,
    document_name: str | None = None,
    category: str | None = None,
    effective_date: str | None = None,
    academic_year: str | None = None,
    applicable_programs: list[str] | None = None,
) -> None:
    """Update document title and version governance metadata in SQLite job rows."""
    now_iso = _utc_now_iso()
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET title = COALESCE(?, title),
                category = COALESCE(?, category),
                effective_date = COALESCE(?, effective_date),
                academic_year = COALESCE(?, academic_year),
                applicable_programs_json = COALESCE(?, applicable_programs_json),
                updated_at = ?
            WHERE version_id = ?
            """,
            (
                document_name,
                category,
                effective_date,
                academic_year,
                json.dumps(applicable_programs) if applicable_programs is not None else None,
                now_iso,
                version_id,
            ),
        )


def mark_job_failed(
    db_path: str,
    job_id: str,
    *,
    failed_step: str,
    error_message: str,
) -> IngestionJobRecord:
    """Record a pipeline failure at `failed_step` while preserving `last_completed_step`."""
    now_iso = _utc_now_iso()
    status_label = f"FAILED({failed_step})"
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = ?,
                failed_step = ?,
                error_message = ?,
                updated_at = ?
            WHERE job_id = ?
            """,
            (status_label, failed_step, error_message[:500], now_iso, job_id),
        )
        row = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if row is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")
    return _row_to_job(row)


def is_job_stop_requested(db_path: str, job_id: str) -> bool:
    """Return True if an administrator requested stopping this ingestion job."""
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            "SELECT stop_requested, status FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if row is None:
        return False
    return bool(row["stop_requested"]) or str(row["status"]) == "STOPPED"


def mark_job_stopped(db_path: str, job_id: str, *, message: str) -> IngestionJobRecord:
    """Mark an in-progress ingestion job STOPPED while preserving checkpoints for resume."""
    now_iso = _utc_now_iso()
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET status = 'STOPPED',
                stop_requested = 1,
                failed_step = NULL,
                error_message = ?,
                updated_at = ?
            WHERE job_id = ?
            """,
            (message[:500], now_iso, job_id),
        )
        row = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if row is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")
    return _row_to_job(row)


def clear_job_stop_request(db_path: str, job_id: str) -> IngestionJobRecord:
    """Clear stop_requested and reset status to last_completed_step before resuming."""
    now_iso = _utc_now_iso()
    with get_sqlite_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE ingestion_jobs
            SET stop_requested = 0,
                status = last_completed_step,
                failed_step = NULL,
                error_message = NULL,
                updated_at = ?
            WHERE job_id = ?
            """,
            (now_iso, job_id),
        )
        row = conn.execute(
            "SELECT * FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    if row is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")
    return _row_to_job(row)


def _job_artifact_path(artifacts_dir: str, job_id: str, step_name: str) -> Path:
    if not _SAFE_JOB_ID_RE.match(job_id):
        raise ValueError("Unsafe job_id for checkpoint storage.")
    base = Path(artifacts_dir).resolve()
    target = (base / job_id / f"{step_name}.json").resolve()
    if base not in target.parents:
        raise ValueError("Checkpoint path escapes artifacts directory.")
    return target


def save_step_artifact(artifacts_dir: str, job_id: str, step_name: str, payload: Any) -> None:
    """Save intermediate JSON checkpoint for a completed ingestion step."""
    path = _job_artifact_path(artifacts_dir, job_id, step_name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def load_step_artifact(artifacts_dir: str, job_id: str, step_name: str) -> Any | None:
    """Load an existing intermediate JSON checkpoint if present."""
    path = _job_artifact_path(artifacts_dir, job_id, step_name)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def delete_jobs_by_version_id(db_path: str, version_id: str) -> tuple[list[str], list[str]]:
    """Delete all ingestion_jobs rows for `version_id` and return (job_ids, orphan_pdf_filenames)."""
    with get_sqlite_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT job_id, stored_filename FROM ingestion_jobs WHERE version_id = ?",
            (version_id,),
        ).fetchall()
        if not rows:
            return [], []

        job_ids = [str(r["job_id"]) for r in rows]
        candidate_files = sorted({str(r["stored_filename"]) for r in rows if r["stored_filename"]})

        conn.execute("DELETE FROM ingestion_jobs WHERE version_id = ?", (version_id,))

        orphan_files: list[str] = []
        for filename in candidate_files:
            still_used = conn.execute(
                "SELECT 1 FROM ingestion_jobs WHERE stored_filename = ? LIMIT 1",
                (filename,),
            ).fetchone()
            if still_used is None:
                orphan_files.append(filename)
        return job_ids, orphan_files


def delete_single_job_by_id(db_path: str, job_id: str) -> tuple[str, str | None]:
    """Delete one ingestion job row, blocking removal of the sole job for an ACTIVE version.

    Returns (deleted_job_id, orphan_pdf_filename_if_unused).
    """
    with get_sqlite_connection(db_path) as conn:
        row = conn.execute(
            "SELECT job_id, version_id, status, stored_filename FROM ingestion_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")

        version_id = str(row["version_id"])
        status = str(row["status"])
        stored_filename = str(row["stored_filename"] or "")

        if status == "ACTIVE":
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ingestion_jobs WHERE version_id = ?",
                (version_id,),
            ).fetchone()
            if int(count_row["cnt"]) <= 1:
                raise AppError(
                    status_code=409,
                    code="LAST_ACTIVE_JOB_DELETE_BLOCKED",
                    message=(
                        "This is the only job record for an ACTIVE version. "
                        "Retire the version from Versions and Actions before deleting it."
                    ),
                )

        conn.execute("DELETE FROM ingestion_jobs WHERE job_id = ?", (job_id,))

        orphan_filename: str | None = None
        if stored_filename:
            still_used = conn.execute(
                "SELECT 1 FROM ingestion_jobs WHERE stored_filename = ? LIMIT 1",
                (stored_filename,),
            ).fetchone()
            if still_used is None:
                orphan_filename = stored_filename

        return str(row["job_id"]), orphan_filename


def delete_job_artifacts_dir(artifacts_dir: str, job_id: str) -> bool:
    """Safely remove saved checkpoint directory for one job ID."""
    if not _SAFE_JOB_ID_RE.match(job_id):
        return False
    base = Path(artifacts_dir).resolve()
    target = (base / job_id).resolve()
    if base not in target.parents or not target.exists():
        return False
    shutil.rmtree(target, ignore_errors=False)
    return True


def delete_stored_pdf_safely(upload_dir: str, stored_filename: str) -> bool:
    """Safely unlink one server-generated PDF file if it stays strictly inside `upload_dir`."""
    if not stored_filename or Path(stored_filename).name != stored_filename:
        return False
    if ".." in stored_filename or "/" in stored_filename or "\\" in stored_filename:
        return False
    base = Path(upload_dir).resolve()
    target = (base / stored_filename).resolve()
    if base not in target.parents or not target.is_file():
        return False
    target.unlink()
    return True
