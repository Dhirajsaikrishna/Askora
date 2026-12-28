"""Protected admin document upload, job status, resume, and reprocessing endpoints."""

import hashlib
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Query, Response, UploadFile, status
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.services.auth import AdminUser
from app.services.ingestion_worker import request_job_stop, run_ingestion_job
from app.services.jobs import (
    IngestionJobRecord,
    clear_job_stop_request,
    create_job,
    delete_job_artifacts_dir,
    delete_single_job_by_id,
    delete_stored_pdf_safely,
    find_existing_version_job,
    find_latest_job_by_doc_id,
    get_job,
    list_jobs,
    update_job_stage,
)
from app.services.pdf_ingest import (
    read_upload_with_size_limit,
    save_pdf_safely,
    validate_governance_metadata,
    validate_pdf_bytes_and_structure,
    validate_upload_metadata,
)

router = APIRouter(prefix="/api/v1/admin", tags=["Admin Ingestion & Jobs"])


class UploadAcceptedResponse(BaseModel):
    """Response returned when a PDF upload is accepted or matched as an existing duplicate."""

    job_id: str
    doc_id: str
    version_id: str
    title: str
    version_label: str
    category: str
    status: str
    page_count: int
    duplicate: bool
    message: str


class JobListResponse(BaseModel):
    """Paginated list of background ingestion jobs."""

    total: int
    limit: int
    offset: int
    items: list[IngestionJobRecord] = Field(default_factory=list)


@router.post(
    "/documents/upload",
    response_model=UploadAcceptedResponse,
    summary="Upload a text or scanned PDF for background ingestion",
    description=(
        "Validates file size, real %PDF- signature, and structure; detects duplicate SHA-256 "
        "uploads; and queues resumable background extraction (with OCR fallback), chunking, "
        "embedding, and Neo4j indexing."
    ),
)
async def upload_document(
    background_tasks: BackgroundTasks,
    response: Response,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    version_label: str = Form(default="v1"),
    category: str = Form(default="general"),
    effective_date: str | None = Form(default=None),
    academic_year: str = Form(default="ALL"),
    applicable_programs: str = Form(default="ALL"),
    replaces_version_id: str | None = Form(default=None),
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> UploadAcceptedResponse:
    """Validate upload synchronously and run OCR/embedding/Neo4j steps in the background."""
    safe_original_name, doc_title, clean_version, clean_category = validate_upload_metadata(
        original_filename=file.filename,
        title=title,
        version_label=version_label,
        category=category,
    )
    clean_eff_date, clean_year, clean_programs = validate_governance_metadata(
        effective_date=effective_date,
        academic_year=academic_year,
        applicable_programs=applicable_programs,
    )
    clean_replaces = replaces_version_id.strip() if replaces_version_id and replaces_version_id.strip() else None

    max_bytes = settings.max_upload_mb * 1024 * 1024
    file_bytes = await read_upload_with_size_limit(file, max_bytes)
    page_count = validate_pdf_bytes_and_structure(file_bytes, max_pages=settings.max_pdf_pages)

    doc_id = hashlib.sha256(file_bytes).hexdigest()
    version_id = f"{doc_id}:{clean_version}"

    existing = find_existing_version_job(settings.sqlite_db_path, doc_id, clean_version)
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return UploadAcceptedResponse(
            job_id=existing.job_id,
            doc_id=existing.doc_id,
            version_id=existing.version_id,
            title=existing.title,
            version_label=existing.version_label,
            category=existing.category,
            status=existing.status,
            page_count=existing.page_count or page_count,
            duplicate=True,
            message="Duplicate upload detected (matching SHA-256). Existing version preserved.",
        )

    stored_filename = save_pdf_safely(settings.upload_dir, file_bytes)
    job_id = str(uuid.uuid4())
    create_job(
        settings.sqlite_db_path,
        job_id=job_id,
        doc_id=doc_id,
        version_id=version_id,
        title=doc_title,
        version_label=clean_version,
        category=clean_category,
        original_filename=safe_original_name,
        stored_filename=stored_filename,
        uploaded_by=admin.username,
        effective_date=clean_eff_date,
        academic_year=clean_year,
        applicable_programs=clean_programs,
        replaces_version_id=clean_replaces,
    )
    update_job_stage(
        settings.sqlite_db_path,
        job_id,
        status="VALIDATED",
        last_completed_step="VALIDATED",
        page_count=page_count,
    )

    background_tasks.add_task(run_ingestion_job, job_id, settings)
    response.status_code = status.HTTP_202_ACCEPTED
    return UploadAcceptedResponse(
        job_id=job_id,
        doc_id=doc_id,
        version_id=version_id,
        title=doc_title,
        version_label=clean_version,
        category=clean_category,
        status="VALIDATED",
        page_count=page_count,
        duplicate=False,
        message="PDF validated and queued for background ingestion.",
    )


@router.get(
    "/jobs",
    response_model=JobListResponse,
    summary="List ingestion jobs (paginated)",
)
def get_ingestion_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> JobListResponse:
    """List background ingestion jobs ordered newest-first."""
    total, items = list_jobs(settings.sqlite_db_path, limit=limit, offset=offset)
    return JobListResponse(total=total, limit=limit, offset=offset, items=items)


@router.get(
    "/jobs/{job_id}",
    response_model=IngestionJobRecord,
    summary="Get ingestion job status and OCR review flags",
)
def get_ingestion_job(
    job_id: str,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> IngestionJobRecord:
    """Inspect a specific background ingestion job's stage, OCR pages, and errors."""
    job = get_job(settings.sqlite_db_path, job_id)
    if job is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")
    return job


@router.post(
    "/jobs/{job_id}/stop",
    response_model=IngestionJobRecord,
    summary="Stop a running or queued ingestion job",
)
def stop_ingestion_job(
    job_id: str,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> IngestionJobRecord:
    """Stop an in-progress ingestion job while keeping checkpoints for later resume."""
    return request_job_stop(job_id, settings)


@router.post(
    "/jobs/{job_id}/resume",
    response_model=IngestionJobRecord,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Resume an interrupted, stopped, or failed ingestion job",
)
def resume_ingestion_job(
    job_id: str,
    background_tasks: BackgroundTasks,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> IngestionJobRecord:
    """Resume a FAILED, STOPPED, or interrupted job from its last saved step checkpoint."""
    job = get_job(settings.sqlite_db_path, job_id)
    if job is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="Ingestion job not found.")
    if job.status in {"PENDING_REVIEW", "ACTIVE", "SUPERSEDED", "RETIRED"}:
        raise AppError(
            status_code=409,
            code="JOB_ALREADY_FINISHED",
            message=f"Job already finished processing (status: {job.status}). Use reprocess if needed.",
        )

    resumed_job = clear_job_stop_request(settings.sqlite_db_path, job_id)
    background_tasks.add_task(run_ingestion_job, job_id, settings)
    return resumed_job


@router.post(
    "/documents/{doc_id}/reprocess",
    response_model=UploadAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Reprocess an existing document without duplicating Neo4j chunks",
)
def reprocess_document(
    doc_id: str,
    background_tasks: BackgroundTasks,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> UploadAcceptedResponse:
    """Create a fresh reprocessing job for a stored document using idempotent Neo4j MERGE."""
    latest = find_latest_job_by_doc_id(settings.sqlite_db_path, doc_id)
    if latest is None:
        raise AppError(
            status_code=404,
            code="DOCUMENT_NOT_FOUND",
            message="No stored document found for the specified doc_id.",
        )

    new_job_id = str(uuid.uuid4())
    create_job(
        settings.sqlite_db_path,
        job_id=new_job_id,
        doc_id=latest.doc_id,
        version_id=latest.version_id,
        title=latest.title,
        version_label=latest.version_label,
        category=latest.category,
        original_filename=latest.original_filename,
        stored_filename=latest.stored_filename,
        uploaded_by=admin.username,
        effective_date=latest.effective_date,
        academic_year=latest.academic_year,
        applicable_programs=latest.applicable_programs,
        replaces_version_id=latest.replaces_version_id,
    )
    update_job_stage(
        settings.sqlite_db_path,
        new_job_id,
        status="VALIDATED",
        last_completed_step="VALIDATED",
        page_count=latest.page_count,
    )
    background_tasks.add_task(run_ingestion_job, new_job_id, settings)
    return UploadAcceptedResponse(
        job_id=new_job_id,
        doc_id=latest.doc_id,
        version_id=latest.version_id,
        title=latest.title,
        version_label=latest.version_label,
        category=latest.category,
        status="VALIDATED",
        page_count=latest.page_count,
        duplicate=False,
        message="Reprocessing job queued from stored PDF.",
    )


class DeleteJobResponse(BaseModel):
    """Summary of deleting one ingestion job history entry."""

    deleted_job_id: str
    deleted_artifacts: bool
    deleted_pdfs: int


@router.delete(
    "/jobs/{job_id}",
    response_model=DeleteJobResponse,
    summary="Delete a single ingestion job record",
)
def delete_ingestion_job(
    job_id: str,
    confirm_delete: bool = Query(default=False),
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> DeleteJobResponse:
    """Remove one job row and its checkpoints; blocks deleting the only job for an ACTIVE version."""
    if not confirm_delete:
        raise AppError(
            status_code=422,
            code="CONFIRMATION_REQUIRED",
            message="Set confirm_delete=true to permanently delete this job record.",
        )

    deleted_job_id, orphan_pdf = delete_single_job_by_id(settings.sqlite_db_path, job_id)
    deleted_artifacts = delete_job_artifacts_dir(settings.job_artifacts_dir, deleted_job_id)

    deleted_pdfs = 0
    if orphan_pdf and delete_stored_pdf_safely(settings.upload_dir, orphan_pdf):
        deleted_pdfs = 1

    return DeleteJobResponse(
        deleted_job_id=deleted_job_id,
        deleted_artifacts=deleted_artifacts,
        deleted_pdfs=deleted_pdfs,
    )
