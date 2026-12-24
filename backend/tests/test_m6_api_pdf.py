"""Tests for Milestone 6 Task 1: ACTIVE-only PDF viewing endpoint."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.db.neo4j_repo import DocumentVersionRecord
from app.main import create_app
from app.services.jobs import create_job


def _pdf_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m6_pdf.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
    )


def _version_rec(status: str) -> DocumentVersionRecord:
    return DocumentVersionRecord(
        doc_id="a" * 64,
        document_name="Sample Academic Regulations",
        version_id=f"{'a' * 64}:v1",
        version_label="v1",
        category="regulations",
        status=status,
        effective_date="2025-07-01",
        academic_year="2025-26",
        applicable_programs=["ALL"],
        page_count=2,
        chunk_count=2,
        needs_review=False,
        uploaded_by="admin",
        uploaded_at="2025-07-01T00:00:00+00:00",
    )


def test_active_pdf_endpoint_streams_only_active_versions(tmp_path: Path) -> None:
    """Students can open ACTIVE PDFs inline, while PENDING_REVIEW/RETIRED return 404."""
    settings = _pdf_settings(tmp_path)
    uploads = Path(settings.upload_dir)
    uploads.mkdir(parents=True, exist_ok=True)
    stored_name = "safe-test-file.pdf"
    (uploads / stored_name).write_bytes(b"%PDF-1.4\n%test\n%%EOF\n")

    doc_id = "a" * 64
    create_job(
        settings.sqlite_db_path,
        job_id="job-m6-pdf-1",
        doc_id=doc_id,
        version_id=f"{doc_id}:v1",
        title="Sample Academic Regulations",
        version_label="v1",
        category="regulations",
        original_filename="sample.pdf",
        stored_filename=stored_name,
        uploaded_by="admin",
    )

    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        with patch("app.api.qa.get_document_version", new=AsyncMock(return_value=_version_rec("PENDING_REVIEW"))):
            res_pending = client.get(f"/api/v1/documents/{doc_id}/pdf?version_label=v1")
        assert res_pending.status_code == 404
        assert res_pending.json()["error"]["code"] == "PDF_NOT_ACTIVE"

        with patch("app.api.qa.get_document_version", new=AsyncMock(return_value=_version_rec("ACTIVE"))):
            res_active = client.get(f"/api/v1/documents/{doc_id}/pdf?version_label=v1")
        assert res_active.status_code == 200
        assert res_active.headers["content-type"] == "application/pdf"
        assert res_active.headers["x-content-type-options"] == "nosniff"
        assert res_active.content.startswith(b"%PDF-1.4")
