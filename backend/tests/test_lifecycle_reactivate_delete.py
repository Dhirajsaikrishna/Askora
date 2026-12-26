"""Tests for reactivating RETIRED versions and safely deleting non-ACTIVE versions."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_repo import DocumentVersionRecord
from app.main import create_app
from app.services.auth import create_or_update_admin
from app.services.jobs import (
    create_job,
    delete_job_artifacts_dir,
    delete_stored_pdf_safely,
    find_latest_job_by_version_id,
    save_step_artifact,
    sync_version_lifecycle_in_jobs,
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "test_lifecycle.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        graph_extraction_enabled=False,
    )


def _auth_headers(client: TestClient, settings: Settings) -> dict[str, str]:
    create_or_update_admin(settings.sqlite_db_path, "admin_lc", "StrongPass123!")
    res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_lc", "password": "StrongPass123!"},
    )
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _seed_job(
    settings: Settings,
    *,
    job_id: str,
    doc_id: str,
    version_id: str,
    version_label: str,
    stored_filename: str,
    status: str = "RETIRED",
) -> Path:
    upload_dir = Path(settings.upload_dir)
    upload_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = upload_dir / stored_filename
    pdf_path.write_bytes(b"%PDF-1.4 dummy")

    create_job(
        settings.sqlite_db_path,
        job_id=job_id,
        doc_id=doc_id,
        version_id=version_id,
        title="Sample Regulations",
        version_label=version_label,
        category="regulations",
        original_filename="sample.pdf",
        stored_filename=stored_filename,
        uploaded_by="admin_lc",
    )
    sync_version_lifecycle_in_jobs(
        settings.sqlite_db_path,
        version_id=version_id,
        status=status,
        retired_by="admin_lc" if status == "RETIRED" else None,
        retired_at="2026-01-01T00:00:00+00:00" if status == "RETIRED" else None,
        retirement_reason="Temporary hold" if status == "RETIRED" else None,
    )
    save_step_artifact(settings.job_artifacts_dir, job_id, "extracted", {"pages": []})
    return pdf_path


def test_reactivate_and_delete_require_admin_auth(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    r1 = client.post(
        "/api/v1/admin/versions/doc1:v1/reactivate",
        json={"reason": "Restoring policy"},
    )
    assert r1.status_code == 401

    r2 = client.delete("/api/v1/admin/versions/doc1:v1?confirm_delete=true")
    assert r2.status_code == 401


def test_reactivate_retired_version_restores_active_and_preserves_audit(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    _seed_job(
        settings,
        job_id="job-react-001",
        doc_id="doc-react-1",
        version_id="doc-react-1:v1",
        version_label="v1",
        stored_filename="shared_a.pdf",
        status="RETIRED",
    )

    reactivated_record = DocumentVersionRecord(
        doc_id="doc-react-1",
        document_name="Sample Regulations",
        version_id="doc-react-1:v1",
        version_label="v1",
        category="regulations",
        status="ACTIVE",
        effective_date="2025-07-01",
        academic_year="2025-26",
        applicable_programs=["B.Tech"],
        page_count=2,
        chunk_count=3,
        needs_review=False,
        uploaded_by="admin_lc",
        uploaded_at="2025-07-01T00:00:00+00:00",
        approved_by="admin_lc",
        approved_at="2026-01-02T00:00:00+00:00",
        retired_by="admin_lc",
        retired_at="2026-01-01T00:00:00+00:00",
        retirement_reason="Temporary hold",
        reactivated_by="admin_lc",
        reactivated_at="2026-01-02T00:00:00+00:00",
        reactivation_reason="Re-issued by Senate",
    )

    mock_reactivate = AsyncMock(return_value=reactivated_record)
    with patch("app.api.admin_governance.reactivate_document_version", new=mock_reactivate):
        res = client.post(
            "/api/v1/admin/versions/doc-react-1:v1/reactivate",
            headers=headers,
            json={"reason": "Re-issued by Senate", "acknowledge_low_confidence": False},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ACTIVE"
    assert body["retired_by"] == "admin_lc"
    assert body["retirement_reason"] == "Temporary hold"
    assert body["reactivated_by"] == "admin_lc"
    assert body["reactivation_reason"] == "Re-issued by Senate"

    job = find_latest_job_by_version_id(settings.sqlite_db_path, "doc-react-1:v1")
    assert job is not None
    assert job.status == "ACTIVE"
    assert job.retirement_reason == "Temporary hold"
    assert job.reactivation_reason == "Re-issued by Senate"


def test_reactivate_propagates_status_and_low_conf_errors(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    with patch(
        "app.api.admin_governance.reactivate_document_version",
        new=AsyncMock(
            side_effect=AppError(409, "INVALID_STATUS_TRANSITION", "Only RETIRED versions can be reactivated.")
        ),
    ):
        r409 = client.post(
            "/api/v1/admin/versions/doc1:v1/reactivate",
            headers=headers,
            json={"reason": "Attempt on pending"},
        )
    assert r409.status_code == 409

    with patch(
        "app.api.admin_governance.reactivate_document_version",
        new=AsyncMock(
            side_effect=AppError(422, "LOW_CONFIDENCE_REVIEW_REQUIRED", "Acknowledge OCR review.")
        ),
    ):
        r422 = client.post(
            "/api/v1/admin/versions/doc1:v1/reactivate",
            headers=headers,
            json={"reason": "Attempt without ack", "acknowledge_low_confidence": False},
        )
    assert r422.status_code == 422


def test_delete_requires_confirmation_and_blocks_active(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    pdf_path = _seed_job(
        settings,
        job_id="job-active-001",
        doc_id="doc-active-1",
        version_id="doc-active-1:v1",
        version_label="v1",
        stored_filename="active.pdf",
        status="ACTIVE",
    )

    no_confirm = client.delete("/api/v1/admin/versions/doc-active-1:v1", headers=headers)
    assert no_confirm.status_code == 422
    assert no_confirm.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    blocked = client.delete(
        "/api/v1/admin/versions/doc-active-1:v1?confirm_delete=true",
        headers=headers,
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "VERSION_ACTIVE_DELETE_BLOCKED"
    assert pdf_path.exists()
    assert find_latest_job_by_version_id(settings.sqlite_db_path, "doc-active-1:v1") is not None


def test_delete_retired_removes_job_artifacts_and_only_orphan_pdf(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    orphan_pdf = _seed_job(
        settings,
        job_id="job-del-001",
        doc_id="doc-del-1",
        version_id="doc-del-1:v1",
        version_label="v1",
        stored_filename="orphan.pdf",
        status="RETIRED",
    )
    shared_pdf = _seed_job(
        settings,
        job_id="job-del-002",
        doc_id="doc-shared-1",
        version_id="doc-shared-1:v1",
        version_label="v1",
        stored_filename="shared.pdf",
        status="RETIRED",
    )
    _seed_job(
        settings,
        job_id="job-keep-003",
        doc_id="doc-shared-1",
        version_id="doc-shared-1:v2",
        version_label="v2",
        stored_filename="shared.pdf",
        status="ACTIVE",
    )

    with patch("app.api.admin_governance.delete_document_version", new=AsyncMock(return_value=4)):
        res1 = client.delete(
            "/api/v1/admin/versions/doc-del-1:v1?confirm_delete=true",
            headers=headers,
        )
    assert res1.status_code == 200
    assert res1.json() == {
        "deleted_version_id": "doc-del-1:v1",
        "deleted_chunks": 4,
        "deleted_jobs": 1,
        "deleted_pdfs": 1,
    }
    assert not orphan_pdf.exists()
    assert not (Path(settings.job_artifacts_dir) / "job-del-001").exists()
    assert find_latest_job_by_version_id(settings.sqlite_db_path, "doc-del-1:v1") is None

    # Deleting a version that shares its PDF with another version must preserve the PDF.
    with patch("app.api.admin_governance.delete_document_version", new=AsyncMock(return_value=2)):
        res2 = client.delete(
            "/api/v1/admin/versions/doc-shared-1:v1?confirm_delete=true",
            headers=headers,
        )
    assert res2.status_code == 200
    assert res2.json()["deleted_pdfs"] == 0
    assert shared_pdf.exists()

    # Non-existent version returns 404.
    with patch("app.api.admin_governance.delete_document_version", new=AsyncMock(return_value=None)):
        res404 = client.delete(
            "/api/v1/admin/versions/missing:v9?confirm_delete=true",
            headers=headers,
        )
    assert res404.status_code == 404


def test_safe_file_deletion_blocks_path_traversal(tmp_path: Path) -> None:
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"do not touch")

    assert delete_stored_pdf_safely(str(upload_dir), "../outside.pdf") is False
    assert delete_stored_pdf_safely(str(upload_dir), r"..\outside.pdf") is False
    assert delete_stored_pdf_safely(str(upload_dir), str(outside)) is False
    assert outside.exists()

    assert delete_job_artifacts_dir(str(tmp_path / "jobs"), "../outside") is False


def test_delete_single_job_guards_sole_active_job_and_cleans_duplicates(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    # Unauthenticated call rejected
    assert client.delete("/api/v1/admin/jobs/job-dup-1?confirm_delete=true").status_code == 401

    headers = _auth_headers(client, settings)
    shared_pdf = _seed_job(
        settings,
        job_id="job-dup-1",
        doc_id="doc-dup",
        version_id="doc-dup:v1",
        version_label="v1",
        stored_filename="dup.pdf",
        status="ACTIVE",
    )

    # Confirmation required
    no_confirm = client.delete("/api/v1/admin/jobs/job-dup-1", headers=headers)
    assert no_confirm.status_code == 422
    assert no_confirm.json()["error"]["code"] == "CONFIRMATION_REQUIRED"

    # Sole ACTIVE job cannot be deleted
    sole_blocked = client.delete("/api/v1/admin/jobs/job-dup-1?confirm_delete=true", headers=headers)
    assert sole_blocked.status_code == 409
    assert sole_blocked.json()["error"]["code"] == "LAST_ACTIVE_JOB_DELETE_BLOCKED"
    assert shared_pdf.exists()

    # Add a second duplicate job row sharing the same PDF and version
    _seed_job(
        settings,
        job_id="job-dup-2",
        doc_id="doc-dup",
        version_id="doc-dup:v1",
        version_label="v1",
        stored_filename="dup.pdf",
        status="ACTIVE",
    )

    # Deleting one duplicate succeeds and preserves the shared PDF
    del_dup = client.delete("/api/v1/admin/jobs/job-dup-1?confirm_delete=true", headers=headers)
    assert del_dup.status_code == 200
    assert del_dup.json() == {
        "deleted_job_id": "job-dup-1",
        "deleted_artifacts": True,
        "deleted_pdfs": 0,
    }
    assert not (Path(settings.job_artifacts_dir) / "job-dup-1").exists()
    assert shared_pdf.exists()

    # Now the remaining single ACTIVE job is again protected
    last_blocked = client.delete("/api/v1/admin/jobs/job-dup-2?confirm_delete=true", headers=headers)
    assert last_blocked.status_code == 409

