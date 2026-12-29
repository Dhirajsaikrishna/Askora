"""Protected admin endpoints for document version approval, retirement, and authority policy."""

from dataclasses import asdict
from pathlib import Path
import re
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field

from app.api.deps import require_admin
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_repo import (
    DocumentVersionRecord,
    approve_version_go_live,
    delete_document_version,
    get_document_version,
    list_document_versions,
    reactivate_document_version,
    retire_document_version,
    update_version_metadata_in_neo4j,
)
from app.services.auth import AdminUser
from app.services.authority import (
    AuthorityPolicyRecord,
    list_authority_policies,
    upsert_authority_policy,
)
from app.services.jobs import (
    delete_job_artifacts_dir,
    delete_jobs_by_version_id,
    delete_stored_pdf_safely,
    find_latest_job_by_version_id,
    sync_version_lifecycle_in_jobs,
    update_job_version_metadata,
)
from app.services.pdf_ingest import read_stored_pdf_bytes, validate_governance_metadata

router = APIRouter(prefix="/api/v1/admin", tags=["Admin Versioning & Authority"])

_SAFE_VERSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class VersionItem(BaseModel):
    """API schema for a stored DocumentVersion."""

    doc_id: str
    document_name: str
    version_id: str
    version_label: str
    category: str
    status: str
    effective_date: str
    academic_year: str
    applicable_programs: list[str]
    page_count: int
    chunk_count: int
    needs_review: bool
    uploaded_by: str
    uploaded_at: str
    graph_entities_count: int = 0
    graph_relations_count: int = 0
    graph_warnings: int = 0
    graph_warning_messages: list[str] = Field(default_factory=list)
    approved_by: str | None = None
    approved_at: str | None = None
    superseded_by: str | None = None
    retired_by: str | None = None
    retired_at: str | None = None
    retirement_reason: str | None = None
    reactivated_by: str | None = None
    reactivated_at: str | None = None
    reactivation_reason: str | None = None


class VersionListResponse(BaseModel):
    """Paginated list of document versions."""

    total: int
    limit: int
    offset: int
    items: list[VersionItem] = Field(default_factory=list)


class ApproveVersionRequest(BaseModel):
    """Admin confirmation payload for atomic Go-Live approval."""

    supersedes_version_id: str | None = Field(default=None, max_length=128)
    acknowledge_low_confidence: bool = False


class RetireVersionRequest(BaseModel):
    """Payload to withdraw an obsolete or erroneous version."""

    reason: str = Field(default="Withdrawn by administrator", min_length=3, max_length=240)


class ReactivateVersionRequest(BaseModel):
    """Payload to restore a RETIRED version back to ACTIVE."""

    reason: str = Field(default="Reactivated by administrator", min_length=3, max_length=240)
    acknowledge_low_confidence: bool = False


class DeleteVersionResponse(BaseModel):
    """Summary of permanent deletion across Neo4j, SQLite, checkpoints, and disk."""

    deleted_version_id: str
    deleted_chunks: int
    deleted_jobs: int
    deleted_pdfs: int


class UpdateVersionMetadataRequest(BaseModel):
    """Optional governance metadata updates for an existing version."""

    document_name: str | None = Field(default=None, min_length=1, max_length=160)
    category: str | None = Field(default=None, max_length=48)
    effective_date: str | None = Field(default=None, max_length=32)
    academic_year: str | None = Field(default=None, max_length=16)
    applicable_programs: str | None = Field(default=None, max_length=240)


class UpsertAuthorityPolicyRequest(BaseModel):
    """Admin payload to configure a category's authority rank."""

    rank: int = Field(ge=1, le=1000)
    description: str = Field(default="", max_length=240)


class AuthorityPoliciesResponse(BaseModel):
    """List of all configured authority ranks."""

    items: list[AuthorityPolicyRecord]


def _to_version_item(rec: DocumentVersionRecord) -> VersionItem:
    return VersionItem(**asdict(rec))


@router.get(
    "/versions",
    response_model=VersionListResponse,
    summary="List document versions (paginated)",
)
async def get_versions(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    status_filter: Literal["PENDING_REVIEW", "ACTIVE", "SUPERSEDED", "RETIRED"] | None = Query(
        default=None, alias="status"
    ),
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionListResponse:
    """List versions in Neo4j filtered optionally by lifecycle status."""
    total, items = await list_document_versions(
        settings=settings,
        limit=limit,
        offset=offset,
        status_filter=status_filter,
    )
    return VersionListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[_to_version_item(item) for item in items],
    )


@router.get(
    "/versions/{version_id}",
    response_model=VersionItem,
    summary="Get version details including graph extraction counts and warnings",
)
async def get_version_detail(
    version_id: str,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionItem:
    """Return governance metadata, OCR review status, and graph extraction warnings before Go-Live."""
    rec = await get_document_version(settings=settings, version_id=version_id)
    return _to_version_item(rec)


@router.get(
    "/versions/{version_id}/pdf",
    summary="View the exact uploaded PDF for any document version (admin only)",
    description=(
        "Streams the stored PDF inline for authenticated administrators regardless of "
        "lifecycle status (PENDING_REVIEW, ACTIVE, SUPERSEDED, or RETIRED)."
    ),
)
def get_admin_version_pdf(
    version_id: str,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Serve the exact stored PDF bytes inline so admins can inspect uploads before or after approval."""
    clean_version_id = version_id.strip()
    if not _SAFE_VERSION_ID_RE.match(clean_version_id):
        raise AppError(
            status_code=422,
            code="INVALID_VERSION_ID",
            message="Invalid document version ID.",
        )

    job = find_latest_job_by_version_id(settings.sqlite_db_path, clean_version_id)
    if job is None:
        raise AppError(
            status_code=404,
            code="STORED_FILE_MISSING",
            message="No stored PDF found for this document version.",
        )

    pdf_bytes = read_stored_pdf_bytes(settings.upload_dir, job.stored_filename)

    # Strip path separators, quotes, and non-ASCII characters before building Content-Disposition.
    raw_name = Path(job.original_filename or "document.pdf").name
    safe_stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(raw_name).stem).strip("._") or "document"
    safe_filename = f"{safe_stem[:96]}.pdf"

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{safe_filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.patch(
    "/versions/{version_id}/metadata",
    response_model=VersionItem,
    summary="Update document title, category, effective date, academic year, or applicable programs",
)
async def patch_version_metadata(
    version_id: str,
    payload: UpdateVersionMetadataRequest,
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionItem:
    """Update governance metadata on a DocumentVersion in Neo4j and SQLite."""
    clean_title: str | None = None
    if payload.document_name is not None:
        clean_title = payload.document_name.strip()[:160]
        if not clean_title:
            raise AppError(
                status_code=422,
                code="INVALID_DOCUMENT_TITLE",
                message="document_name cannot be empty.",
            )

    clean_category = (
        payload.category.strip().lower().replace(" ", "_") if payload.category else None
    )
    clean_eff_date = None
    clean_year = None
    clean_programs = None
    if (
        payload.effective_date is not None
        or payload.academic_year is not None
        or payload.applicable_programs is not None
    ):
        eff, yr, progs = validate_governance_metadata(
            effective_date=payload.effective_date,
            academic_year=payload.academic_year or "ALL",
            applicable_programs=payload.applicable_programs or "ALL",
        )
        if payload.effective_date is not None:
            clean_eff_date = eff
        if payload.academic_year is not None:
            clean_year = yr
        if payload.applicable_programs is not None:
            clean_programs = progs

    updated = await update_version_metadata_in_neo4j(
        settings=settings,
        version_id=version_id,
        document_name=clean_title,
        category=clean_category,
        effective_date=clean_eff_date,
        academic_year=clean_year,
        applicable_programs=clean_programs,
    )
    update_job_version_metadata(
        settings.sqlite_db_path,
        version_id=version_id,
        document_name=clean_title,
        category=clean_category,
        effective_date=clean_eff_date,
        academic_year=clean_year,
        applicable_programs=clean_programs,
    )
    return _to_version_item(updated)


@router.post(
    "/versions/{version_id}/approve",
    response_model=VersionItem,
    summary="Approve a validated version to go live (atomic transaction)",
    description=(
        "Runs ONE Neo4j transaction that activates the PENDING_REVIEW version and optionally "
        "marks an admin-confirmed older version as SUPERSEDED."
    ),
)
async def approve_version(
    version_id: str,
    payload: ApproveVersionRequest,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionItem:
    """Approve and atomically publish a version to ACTIVE."""
    supersedes_id = (
        payload.supersedes_version_id.strip()
        if payload.supersedes_version_id and payload.supersedes_version_id.strip()
        else None
    )
    # Fall back to upload's proposed replacement link ONLY when the field is omitted.
    # If the client explicitly sends supersedes_version_id: null ("Do not supersede"),
    # honor that explicit choice instead of reusing a stale replaces_version_id.
    if "supersedes_version_id" not in payload.model_fields_set:
        job = find_latest_job_by_version_id(settings.sqlite_db_path, version_id)
        if job and job.replaces_version_id:
            supersedes_id = job.replaces_version_id

    activated = await approve_version_go_live(
        settings=settings,
        version_id=version_id,
        admin_username=admin.username,
        supersedes_version_id=supersedes_id,
        acknowledge_low_confidence=payload.acknowledge_low_confidence,
    )
    sync_version_lifecycle_in_jobs(
        settings.sqlite_db_path,
        version_id=version_id,
        status="ACTIVE",
        approved_by=activated.approved_by,
        approved_at=activated.approved_at,
        superseded_version_id=supersedes_id,
    )
    return _to_version_item(activated)


@router.post(
    "/versions/{version_id}/retire",
    response_model=VersionItem,
    summary="Retire / withdraw a document version",
)
async def retire_version(
    version_id: str,
    payload: RetireVersionRequest,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionItem:
    """Mark a version RETIRED so students immediately stop retrieving it."""
    retired = await retire_document_version(
        settings=settings,
        version_id=version_id,
        admin_username=admin.username,
        reason=payload.reason,
    )
    sync_version_lifecycle_in_jobs(
        settings.sqlite_db_path,
        version_id=version_id,
        status="RETIRED",
        retired_by=retired.retired_by,
        retired_at=retired.retired_at,
        retirement_reason=retired.retirement_reason,
    )
    return _to_version_item(retired)


@router.post(
    "/versions/{version_id}/reactivate",
    response_model=VersionItem,
    summary="Reactivate a RETIRED document version",
)
async def reactivate_version(
    version_id: str,
    payload: ReactivateVersionRequest,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> VersionItem:
    """Restore a RETIRED version back to ACTIVE while preserving retirement audit history."""
    reactivated = await reactivate_document_version(
        settings=settings,
        version_id=version_id,
        admin_username=admin.username,
        reason=payload.reason,
        acknowledge_low_confidence=payload.acknowledge_low_confidence,
    )
    sync_version_lifecycle_in_jobs(
        settings.sqlite_db_path,
        version_id=version_id,
        status="ACTIVE",
        approved_by=reactivated.approved_by,
        approved_at=reactivated.approved_at,
        reactivated_by=reactivated.reactivated_by,
        reactivated_at=reactivated.reactivated_at,
        reactivation_reason=reactivated.reactivation_reason,
    )
    return _to_version_item(reactivated)


@router.delete(
    "/versions/{version_id}",
    response_model=DeleteVersionResponse,
    summary="Permanently delete a non-ACTIVE document version",
)
async def delete_version(
    version_id: str,
    confirm_delete: bool = Query(default=False),
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> DeleteVersionResponse:
    """Delete a non-ACTIVE version, its chunks, version-scoped graph data, job rows, and PDF."""
    if not confirm_delete:
        raise AppError(
            status_code=422,
            code="CONFIRMATION_REQUIRED",
            message="Set confirm_delete=true to permanently delete this version.",
        )

    latest_job = find_latest_job_by_version_id(settings.sqlite_db_path, version_id)
    if latest_job is not None and latest_job.status == "ACTIVE":
        raise AppError(
            status_code=409,
            code="VERSION_ACTIVE_DELETE_BLOCKED",
            message="Retire this version before deleting it.",
        )

    deleted_chunks = await delete_document_version(settings=settings, version_id=version_id)
    deleted_job_ids, orphan_pdfs = delete_jobs_by_version_id(settings.sqlite_db_path, version_id)

    if deleted_chunks is None and not deleted_job_ids:
        raise AppError(
            status_code=404,
            code="VERSION_NOT_FOUND",
            message="Document version not found.",
        )

    for job_id in deleted_job_ids:
        delete_job_artifacts_dir(settings.job_artifacts_dir, job_id)

    deleted_pdfs = 0
    for stored_filename in orphan_pdfs:
        if delete_stored_pdf_safely(settings.upload_dir, stored_filename):
            deleted_pdfs += 1

    return DeleteVersionResponse(
        deleted_version_id=version_id,
        deleted_chunks=deleted_chunks or 0,
        deleted_jobs=len(deleted_job_ids),
        deleted_pdfs=deleted_pdfs,
    )


@router.get(
    "/authority-policies",
    response_model=AuthorityPoliciesResponse,
    summary="List configured category authority ranks",
)
def get_authority_policies(
    _admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> AuthorityPoliciesResponse:
    """View authority rank policy per document category."""
    return AuthorityPoliciesResponse(items=list_authority_policies(settings.sqlite_db_path))


@router.put(
    "/authority-policies/{category}",
    response_model=AuthorityPolicyRecord,
    summary="Create or update a category authority rank",
)
def set_authority_policy(
    category: str,
    payload: UpsertAuthorityPolicyRequest,
    admin: AdminUser = Depends(require_admin),
    settings: Settings = Depends(get_settings),
) -> AuthorityPolicyRecord:
    """Configure authority rank for a document category."""
    if not category.strip():
        raise AppError(status_code=422, code="INVALID_CATEGORY", message="Category is required.")
    return upsert_authority_policy(
        settings.sqlite_db_path,
        category=category,
        rank=payload.rank,
        description=payload.description,
        updated_by=admin.username,
    )
