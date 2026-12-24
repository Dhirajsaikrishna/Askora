"""Tests for Milestone 7 hardening: admin auth coverage, resource exhaustion guards, CORS, and backup scripts."""

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import pymupdf

from app.core.config import Settings, get_settings
from app.main import create_app
from app.services.auth import create_or_update_admin
from app.services.ocr import OcrPageResult


def _m7_settings(tmp_path: Path, *, max_pdf_pages: int = 250) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m7.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        max_pdf_pages=max_pdf_pages,
    )


def test_all_admin_routes_require_auth_and_set_no_store_headers(tmp_path: Path) -> None:
    """Every protected admin endpoint rejects unauthenticated callers and sets Cache-Control: no-store."""
    settings = _m7_settings(tmp_path)
    create_or_update_admin(settings.sqlite_db_path, "admin_m7", "StrongPass123!")

    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        protected_calls = [
            ("GET", "/api/v1/admin/me"),
            ("GET", "/api/v1/admin/jobs"),
            ("GET", "/api/v1/admin/versions"),
            ("GET", "/api/v1/admin/authority-policies"),
            ("GET", "/api/v1/admin/graph/pending"),
            ("POST", "/api/v1/admin/jobs/job-x/resume"),
            ("POST", "/api/v1/admin/versions/v-x/approve"),
            ("POST", "/api/v1/admin/versions/v-x/retire"),
        ]
        for method, path in protected_calls:
            res = client.request(method, path)
            assert res.status_code == 401, f"{method} {path} returned {res.status_code}"
            assert res.headers.get("cache-control") == "no-store"

        login_res = client.post(
            "/api/v1/admin/login",
            data={"username": "admin_m7", "password": "StrongPass123!"},
        )
        assert login_res.status_code == 200
        assert login_res.headers.get("cache-control") == "no-store"
        token = login_res.json()["access_token"]

        me_res = client.get(
            "/api/v1/admin/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert me_res.status_code == 200
        assert me_res.headers.get("cache-control") == "no-store"
        assert me_res.headers.get("x-content-type-options") == "nosniff"
        assert me_res.headers.get("x-frame-options") == "DENY"


def test_rejects_excessive_page_count_pdf_and_disallowed_cors_and_traversal(tmp_path: Path) -> None:
    """Rejects PDFs exceeding MAX_PDF_PAGES, blocks disallowed CORS origins, and blocks path traversal."""
    settings = _m7_settings(tmp_path, max_pdf_pages=2)
    create_or_update_admin(settings.sqlite_db_path, "admin_m7", "StrongPass123!")

    doc = pymupdf.open()
    for page_num in range(1, 5):
        page = doc.new_page()
        page.insert_text((50, 60), f"Sample line on page {page_num}")
    pdf_bytes = doc.tobytes()
    doc.close()

    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        login_res = client.post(
            "/api/v1/admin/login",
            data={"username": "admin_m7", "password": "StrongPass123!"},
        )
        token = login_res.json()["access_token"]

        up_res = client.post(
            "/api/v1/admin/documents/upload",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": ("many_pages.pdf", pdf_bytes, "application/pdf")},
        )
        assert up_res.status_code == 422
        assert up_res.json()["error"]["code"] == "TOO_MANY_PAGES"

        cors_res = client.get(
            "/health/live",
            headers={"Origin": "https://untrusted-domain.example"},
        )
        assert cors_res.status_code == 200
        assert "access-control-allow-origin" not in cors_res.headers

        trav_res = client.get("/api/v1/documents/..%5C..%5C.env/pdf?version_label=v1")
        assert trav_res.status_code in {404, 422}


def test_huge_mediabox_ocr_pixmap_caps_memory_and_no_stack_trace_on_error(tmp_path: Path) -> None:
    """OCR pixel cap prevents huge MediaBox RAM blowup and unhandled errors omit stack traces."""
    settings = _m7_settings(tmp_path)

    # Create a tiny valid PDF with an abnormally huge 6000x6000 point page (~83x83 inches).
    doc = pymupdf.open()
    doc.new_page(width=6000, height=6000)
    huge_pdf_bytes = doc.tobytes()
    doc.close()

    seen_sizes: list[tuple[int, int]] = []

    def _fake_ocr(pil_image, **_kwargs) -> OcrPageResult:
        seen_sizes.append(pil_image.size)
        return OcrPageResult(
            text="Attendance minimum is 75%",
            mean_confidence=90.0,
            word_count=4,
            low_confidence=False,
        )

    import asyncio
    from app.services.pdf_ingest import extract_document_pages

    with (
        patch("app.services.pdf_ingest.resolve_tesseract_cmd", return_value="tesseract"),
        patch("app.services.pdf_ingest.ocr_pil_image", side_effect=_fake_ocr),
    ):
        page_count, pages = asyncio.run(extract_document_pages(huge_pdf_bytes, settings))

    assert page_count == 1
    assert len(pages) == 1
    width, height = seen_sizes[0]
    assert width * height <= 16_100_000

    # Verify unhandled exception handler returns sanitized error envelope without stack trace.
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    @app.get("/_test_boom")
    def _boom():
        raise RuntimeError("sensitive internal trace details")

    with TestClient(app, raise_server_exceptions=False) as client:
        res = client.get("/_test_boom")
        assert res.status_code == 500
        body = res.json()
        assert body["error"]["code"] == "INTERNAL_SERVER_ERROR"
        assert "Traceback" not in res.text
        assert "sensitive internal trace details" not in res.text


def test_backup_and_restore_scripts_exist_with_offline_commands() -> None:
    """Offline backup and restore scripts exist and use neo4j-admin database dump/load."""
    root = Path(__file__).resolve().parents[2]
    backup_script = (root / "scripts" / "backup_neo4j.ps1").read_text(encoding="utf-8")
    restore_script = (root / "scripts" / "restore_neo4j.ps1").read_text(encoding="utf-8")

    assert "docker compose stop neo4j" in backup_script
    assert "neo4j-admin database dump neo4j" in backup_script
    assert "docker compose stop neo4j" in restore_script
    assert "neo4j-admin database load neo4j" in restore_script
