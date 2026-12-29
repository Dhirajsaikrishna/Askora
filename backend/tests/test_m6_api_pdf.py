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


def test_admin_version_pdf_endpoint_requires_auth_and_serves_all_statuses(tmp_path: Path) -> None:
    """Admins can view the exact uploaded PDF for any status, while unauthenticated callers get 401."""
    from app.services.auth import create_or_update_admin

    settings = _pdf_settings(tmp_path)
    uploads = Path(settings.upload_dir)
    uploads.mkdir(parents=True, exist_ok=True)
    create_or_update_admin(settings.sqlite_db_path, "admin_pdf", "StrongPass123!")

    pdf_payloads = {
        "PENDING_REVIEW": b"%PDF-1.4\n%pending-review\n%%EOF\n",
        "ACTIVE": b"%PDF-1.4\n%active\n%%EOF\n",
        "SUPERSEDED": b"%PDF-1.4\n%superseded\n%%EOF\n",
        "RETIRED": b"%PDF-1.4\n%retired\n%%EOF\n",
    }
    version_ids: dict[str, str] = {}
    for idx, (status_name, payload) in enumerate(pdf_payloads.items(), start=1):
        stored_name = f"safe-admin-{idx}.pdf"
        (uploads / stored_name).write_bytes(payload)
        doc_id = f"{idx}" * 64
        version_id = f"{doc_id}:v{idx}"
        version_ids[status_name] = version_id
        create_job(
            settings.sqlite_db_path,
            job_id=f"job-admin-pdf-{idx}",
            doc_id=doc_id,
            version_id=version_id,
            title=f"Doc {status_name}",
            version_label=f"v{idx}",
            category="regulations",
            original_filename=f'weird "name"; {status_name}.pdf',
            stored_filename=stored_name,
            uploaded_by="admin_pdf",
        )
        from app.services.jobs import sync_version_lifecycle_in_jobs

        sync_version_lifecycle_in_jobs(
            settings.sqlite_db_path,
            version_id=version_id,
            status=status_name,
        )

    # Also register one version whose PDF file is missing on disk.
    missing_doc_id = "f" * 64
    missing_version_id = f"{missing_doc_id}:v1"
    create_job(
        settings.sqlite_db_path,
        job_id="job-admin-pdf-missing",
        doc_id=missing_doc_id,
        version_id=missing_version_id,
        title="Missing File Doc",
        version_label="v1",
        category="notice",
        original_filename="missing.pdf",
        stored_filename="does-not-exist.pdf",
        uploaded_by="admin_pdf",
    )

    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        # Unauthenticated request must be rejected.
        unauth = client.get(f"/api/v1/admin/versions/{version_ids['ACTIVE']}/pdf")
        assert unauth.status_code == 401
        assert unauth.json()["error"]["code"] == "UNAUTHORIZED"

        login_res = client.post(
            "/api/v1/admin/login",
            data={"username": "admin_pdf", "password": "StrongPass123!"},
        )
        assert login_res.status_code == 200
        headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}

        # Every lifecycle status returns the exact uploaded bytes inline with hardened headers.
        for status_name, expected_bytes in pdf_payloads.items():
            res = client.get(
                f"/api/v1/admin/versions/{version_ids[status_name]}/pdf",
                headers=headers,
            )
            assert res.status_code == 200
            assert res.headers["content-type"] == "application/pdf"
            assert res.headers["cache-control"] == "no-store"
            assert res.headers["x-content-type-options"] == "nosniff"
            assert res.headers["content-disposition"].startswith('inline; filename="')
            assert '"' not in res.headers["content-disposition"].split('filename="', 1)[1][:-1]
            assert res.content == expected_bytes

        # Unknown version ID returns 404.
        not_found = client.get(f"/api/v1/admin/versions/{'e' * 64}:v1/pdf", headers=headers)
        assert not_found.status_code == 404
        assert not_found.json()["error"]["code"] == "STORED_FILE_MISSING"

        # Invalid characters in version_id return 422.
        invalid = client.get("/api/v1/admin/versions/bad;id/pdf", headers=headers)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "INVALID_VERSION_ID"

        # Missing file on disk returns 404.
        missing = client.get(f"/api/v1/admin/versions/{missing_version_id}/pdf", headers=headers)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "STORED_FILE_MISSING"
