"""Student FAQ question-answering and active PDF viewing endpoints."""

from datetime import date
import re

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, field_validator

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_repo import get_document_version
from app.services.jobs import find_latest_job_by_version_id
from app.services.pdf_ingest import read_stored_pdf_bytes
from app.services.qa import AskResponse, answer_student_question

router = APIRouter(prefix="/api/v1", tags=["Student FAQ"])

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


class AskRequest(BaseModel):
    """Input payload for student FAQ queries with optional year/program context."""

    question: str = Field(min_length=3, max_length=500)
    academic_year: str | None = Field(default=None, max_length=16)
    program: str | None = Field(default=None, max_length=32)
    as_of_date: str | None = Field(default=None, max_length=16)
    use_graph: bool = Field(
        default=True,
        description="Enable selective 1-2 hop graph context for multi-rule/exception questions.",
    )

    @field_validator("as_of_date")
    @classmethod
    def validate_as_of_date(cls, value: str | None) -> str | None:
        """Ensure optional as_of_date is a valid ISO YYYY-MM-DD date."""
        if value is None or not value.strip():
            return None
        return date.fromisoformat(value.strip()).isoformat()


@router.post(
    "/ask",
    response_model=AskResponse,
    summary="Ask a student FAQ question",
    description=(
        "Retrieves active, effective, and applicable evidence chunks from Neo4j "
        "(vector + keyword hybrid search), selectively traverses approved graph "
        "relationships on multi-rule/exception queries, applies category authority policy, "
        "flags unresolved conflicts, and returns verified citations."
    ),
)
async def ask_question(
    payload: AskRequest,
    settings: Settings = Depends(get_settings),
) -> AskResponse:
    """Answer a student question strictly from active, valid ingested PDFs."""
    return await answer_student_question(
        question=payload.question,
        settings=settings,
        academic_year=payload.academic_year,
        program=payload.program,
        as_of_date=payload.as_of_date,
        use_graph=payload.use_graph,
    )


@router.get(
    "/documents/{doc_id}/pdf",
    summary="View an ACTIVE university PDF inline for citation verification",
    description=(
        "Serves the stored PDF only when the requested document version is ACTIVE in Neo4j. "
        "PENDING_REVIEW, SUPERSEDED, and RETIRED versions return 404."
    ),
)
async def get_active_document_pdf(
    doc_id: str,
    version_label: str = Query(default="v1", min_length=1, max_length=32),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Stream an ACTIVE PDF inline so student citations can open `#page=N` directly."""
    clean_doc = doc_id.strip()
    clean_ver = version_label.strip()
    if not _SAFE_ID_RE.match(clean_doc) or not _SAFE_ID_RE.match(clean_ver):
        raise AppError(status_code=422, code="INVALID_DOCUMENT_ID", message="Invalid document or version ID.")

    version_id = f"{clean_doc}:{clean_ver}"
    version = await get_document_version(settings=settings, version_id=version_id)
    if version.status != "ACTIVE":
        raise AppError(
            status_code=404,
            code="PDF_NOT_ACTIVE",
            message="Requested document version is not active.",
        )

    job = find_latest_job_by_version_id(settings.sqlite_db_path, version_id)
    if job is None:
        raise AppError(status_code=404, code="STORED_FILE_MISSING", message="Stored PDF metadata not found.")

    pdf_bytes = read_stored_pdf_bytes(settings.upload_dir, job.stored_filename)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{clean_doc[:16]}_{clean_ver}.pdf"',
            "Cache-Control": "private, max-age=300",
        },
    )
