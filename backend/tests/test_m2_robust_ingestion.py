"""Milestone 2 tests: OCR, low-confidence flags, headers/footers, tables, duplicates, resume, reprocess."""

import asyncio
import io
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
import pymupdf

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.main import create_app
from app.services.auth import create_or_update_admin
from app.services.ocr import OcrPageResult


def _m2_settings(tmp_path: Path, confidence_threshold: float = 60.0) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "test_m2.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        chunk_size_chars=400,
        chunk_overlap_chars=50,
        max_table_chunk_chars=2500,
        ocr_dpi=200,
        ocr_confidence_threshold=confidence_threshold,
        graph_extraction_enabled=False,
    )


def _auth_headers(client: TestClient, settings: Settings) -> dict[str, str]:
    create_or_update_admin(settings.sqlite_db_path, "admin_m2", "StrongPass123!")
    res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_m2", "password": "StrongPass123!"},
    )
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def _make_mixed_digital_and_scanned_pdf() -> bytes:
    """Page 1 has selectable digital text; Page 2 is an image-only scan requiring Tesseract OCR."""
    img = Image.new("RGB", (1100, 320), "white")
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=32)
    draw.text((40, 60), "Hostel quiet hours start at 10 PM.", fill="black", font=font)
    draw.text((40, 140), "ID card replacement fee is 250 INR.", fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Page 1: Minimum attendance is 75 percent for semester exams.")
    p2 = doc.new_page()
    p2.insert_image(pymupdf.Rect(40, 60, 540, 220), stream=buf.getvalue())
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def _make_multipage_with_repeated_headers_and_table() -> bytes:
    """Create a 3-page PDF with repeated headers/footers and a structured fee table on page 2."""
    doc = pymupdf.open()
    for idx in range(1, 4):
        p = doc.new_page()
        p.insert_text((72, 50), "XYZ UNIVERSITY STUDENT HANDBOOK 2026")
        if idx == 2:
            # Draw a 2-row table in the middle of page 2.
            for y in (120, 150, 180):
                p.draw_line((72, y), (360, y))
            for x in (72, 200, 360):
                p.draw_line((x, 120), (x, 180))
            p.insert_text((80, 140), "Fee Type")
            p.insert_text((210, 140), "Amount")
            p.insert_text((80, 170), "Late Exam")
            p.insert_text((210, 170), "500 INR")
            p.insert_text((72, 240), "Additional exam rules apply to regular students.")
        else:
            p.insert_text((72, 140), f"Unique regulation body text on section {idx}.")
        p.insert_text((72, 760), f"Confidential Draft - Page {idx} of 3")
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_mixed_pdf_runs_real_tesseract_ocr_only_on_scanned_page(tmp_path: Path) -> None:
    """Digital pages skip OCR while scanned image-only pages go through real Tesseract OCR."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    pdf_bytes = _make_mixed_digital_and_scanned_pdf()
    fake_vec = [0.01] * 768
    mock_store = AsyncMock(return_value=(False, 2))

    with (
        patch(
            "app.services.ingestion_worker.embed_texts",
            new=AsyncMock(side_effect=lambda texts, _s: [fake_vec for _ in texts]),
        ),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            data={"title": "Mixed Policy Notice", "version_label": "v1", "category": "notices"},
            files={"file": ("mixed.pdf", pdf_bytes, "application/pdf")},
        )

    assert up.status_code == 202
    job_id = up.json()["job_id"]

    job_res = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert job_res.status_code == 200
    job = job_res.json()
    assert job["status"] == "PENDING_REVIEW"
    assert job["page_count"] == 2
    assert job["ocr_pages"] == [2]

    stored_chunks = mock_store.await_args.kwargs["chunks"]
    page2_text = " ".join(c.text for c in stored_chunks if c.page_number == 2)
    assert "250" in page2_text or "Hostel" in page2_text


def test_low_confidence_ocr_page_flags_needs_review(tmp_path: Path) -> None:
    """Pages whose OCR confidence falls below threshold must set needs_review=True."""
    settings = _m2_settings(tmp_path, confidence_threshold=70.0)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    pdf_bytes = _make_mixed_digital_and_scanned_pdf()
    fake_vec = [0.01] * 768

    low_conf_result = OcrPageResult(
        text="Blurry notice text 500 INR",
        mean_confidence=42.5,
        word_count=5,
        low_confidence=True,
    )

    with (
        patch("app.services.pdf_ingest.resolve_tesseract_cmd", return_value="tesseract"),
        patch("app.services.pdf_ingest.ocr_pil_image", return_value=low_conf_result),
        patch(
            "app.services.ingestion_worker.embed_texts",
            new=AsyncMock(side_effect=lambda texts, _s: [fake_vec for _ in texts]),
        ),
        patch("app.services.ingestion_worker.store_document_version", new=AsyncMock(return_value=(False, 2))),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("blurry.pdf", pdf_bytes, "application/pdf")},
        )

    assert up.status_code == 202
    job = client.get(f"/api/v1/admin/jobs/{up.json()['job_id']}", headers=headers).json()
    assert job["status"] == "PENDING_REVIEW"
    assert job["needs_review"] is True
    assert job["low_confidence_pages"] == [2]


def test_missing_tesseract_fails_cleanly_at_extracted_step(tmp_path: Path) -> None:
    """If scanned pages need OCR and Tesseract is missing, job marks FAILED(EXTRACTED)."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    pdf_bytes = _make_mixed_digital_and_scanned_pdf()
    with patch("app.services.pdf_ingest.resolve_tesseract_cmd", return_value=None):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("scan_no_ocr.pdf", pdf_bytes, "application/pdf")},
        )

    job = client.get(f"/api/v1/admin/jobs/{up.json()['job_id']}", headers=headers).json()
    assert job["status"] == "FAILED(EXTRACTED)"
    assert job["failed_step"] == "EXTRACTED"
    assert job["last_completed_step"] == "VALIDATED"
    assert "Tesseract OCR" in job["error_message"]


def test_strips_repeated_headers_footers_and_keeps_table_intact(tmp_path: Path) -> None:
    """Repeated top/bottom boilerplate is removed and tables become intact Markdown chunks."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    pdf_bytes = _make_multipage_with_repeated_headers_and_table()
    fake_vec = [0.01] * 768
    mock_store = AsyncMock(return_value=(False, 4))

    with (
        patch(
            "app.services.ingestion_worker.embed_texts",
            new=AsyncMock(side_effect=lambda texts, _s: [fake_vec for _ in texts]),
        ),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("handbook.pdf", pdf_bytes, "application/pdf")},
        )

    assert up.status_code == 202
    stored_chunks = mock_store.await_args.kwargs["chunks"]
    all_text = "\n".join(c.text for c in stored_chunks)

    # Repeated header/footer must be stripped.
    assert "XYZ UNIVERSITY STUDENT HANDBOOK 2026" not in all_text
    assert "Confidential Draft" not in all_text

    # Page 2 table must be preserved intact in Markdown pipe format.
    page2_chunks = [c.text for c in stored_chunks if c.page_number == 2]
    assert any("| Fee Type | Amount |" in text and "| Late Exam | 500 INR |" in text for text in page2_chunks)


def test_duplicate_sha256_upload_prevents_reingestion(tmp_path: Path) -> None:
    """Uploading the exact same PDF twice returns duplicate=True and preserves existing doc."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Duplicate check policy text with enough chars.")
    pdf_bytes = doc.tobytes()
    doc.close()

    fake_vec = [0.01] * 768
    mock_embed = AsyncMock(return_value=[fake_vec])
    mock_store = AsyncMock(return_value=(False, 1))

    with (
        patch("app.services.ingestion_worker.embed_texts", new=mock_embed),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        first = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("policy.pdf", pdf_bytes, "application/pdf")},
        )
        second = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("policy_copy.pdf", pdf_bytes, "application/pdf")},
        )

    assert first.status_code == 202
    assert first.json()["duplicate"] is False
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["doc_id"] == first.json()["doc_id"]
    # Embedding and Neo4j write should only have run once.
    assert mock_embed.await_count == 1
    assert mock_store.await_count == 1


def test_failed_job_resumes_from_saved_checkpoint_without_reextracting(tmp_path: Path) -> None:
    """If Ollama fails during EMBEDDED, resuming picks up at EMBEDDED using saved chunks."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Resumable ingestion policy text with over twenty chars.")
    pdf_bytes = doc.tobytes()
    doc.close()

    # Step 1: Upload while Ollama is down -> fails at EMBEDDED, last_completed_step == CHUNKED.
    with patch(
        "app.services.ingestion_worker.embed_texts",
        new=AsyncMock(
            side_effect=AppError(503, "OLLAMA_UNAVAILABLE", "Ollama is down")
        ),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("resume.pdf", pdf_bytes, "application/pdf")},
        )

    job_id = up.json()["job_id"]
    failed_job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert failed_job["status"] == "FAILED(EMBEDDED)"
    assert failed_job["last_completed_step"] == "CHUNKED"

    # Step 2: Ollama recovers -> call /resume; extraction must NOT run a second time.
    mock_extract = AsyncMock()
    mock_store = AsyncMock(return_value=(False, 1))
    with (
        patch("app.services.ingestion_worker.extract_document_pages", new=mock_extract),
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        resumed = client.post(f"/api/v1/admin/jobs/{job_id}/resume", headers=headers)

    assert resumed.status_code == 202
    assert mock_extract.await_count == 0
    done_job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert done_job["status"] == "PENDING_REVIEW"

    # Attempting to resume an already finished PENDING_REVIEW job must return 409.
    conflict = client.post(f"/api/v1/admin/jobs/{job_id}/resume", headers=headers)
    assert conflict.status_code == 409


def test_reprocess_and_paginated_job_listing(tmp_path: Path) -> None:
    """Admin can reprocess a stored document idempotently and list jobs with pagination."""
    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Reprocessable document text with sufficient characters.")
    pdf_bytes = doc.tobytes()
    doc.close()

    mock_store = AsyncMock(return_value=(True, 1))
    with (
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("reproc.pdf", pdf_bytes, "application/pdf")},
        )
        doc_id = up.json()["doc_id"]

        reproc = client.post(f"/api/v1/admin/documents/{doc_id}/reprocess", headers=headers)

    assert reproc.status_code == 202
    assert reproc.json()["doc_id"] == doc_id
    assert reproc.json()["job_id"] != up.json()["job_id"]

    page_res = client.get("/api/v1/admin/jobs?limit=1&offset=0", headers=headers)
    assert page_res.status_code == 200
    listing = page_res.json()
    assert listing["total"] == 2
    assert len(listing["items"]) == 1


def test_stop_running_job_cancels_cleanly_and_resumes_from_checkpoint(tmp_path: Path) -> None:
    """Admin can stop an in-progress ingestion job, see STOPPED status, and resume without re-extracting."""
    from app.services.ingestion_worker import request_job_stop, run_ingestion_job
    from app.services.jobs import create_job, update_job_stage
    from app.services.pdf_ingest import save_pdf_safely

    settings = _m2_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Cancellable ingestion policy text with enough characters.")
    pdf_bytes = doc.tobytes()
    doc.close()

    stored_name = save_pdf_safely(settings.upload_dir, pdf_bytes)
    job_id = "job_stop_test_01"
    create_job(
        settings.sqlite_db_path,
        job_id=job_id,
        doc_id="doc_stop_01",
        version_id="doc_stop_01:v1",
        title="Large Regulations",
        version_label="v1",
        category="regulations",
        original_filename="large.pdf",
        stored_filename=stored_name,
        uploaded_by="admin_m2",
    )
    update_job_stage(
        settings.sqlite_db_path,
        job_id,
        status="VALIDATED",
        last_completed_step="VALIDATED",
        page_count=1,
    )

    async def _run_and_stop() -> str:
        embed_started = asyncio.Event()
        never_finish = asyncio.Event()

        async def _slow_embed(_texts, _settings):
            embed_started.set()
            await never_finish.wait()
            return [[0.01] * 768]

        with patch("app.services.ingestion_worker.embed_texts", side_effect=_slow_embed):
            task = asyncio.create_task(run_ingestion_job(job_id, settings))
            await embed_started.wait()
            stopped_now = request_job_stop(job_id, settings)
            assert stopped_now.status == "STOPPED"
            result = await task
            return result.status

    final_status = asyncio.run(_run_and_stop())
    assert final_status == "STOPPED"

    job_after_stop = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert job_after_stop["status"] == "STOPPED"
    assert job_after_stop["last_completed_step"] == "CHUNKED"

    # Stopping an already STOPPED job returns 409 JOB_NOT_RUNNING.
    stop_again = client.post(f"/api/v1/admin/jobs/{job_id}/stop", headers=headers)
    assert stop_again.status_code == 409

    # Resuming continues from CHUNKED -> EMBEDDED -> PENDING_REVIEW without re-extracting.
    mock_extract = AsyncMock()
    mock_store = AsyncMock(return_value=(False, 1))
    with (
        patch("app.services.ingestion_worker.extract_document_pages", new=mock_extract),
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        resumed = client.post(f"/api/v1/admin/jobs/{job_id}/resume", headers=headers)

    assert resumed.status_code == 202
    assert mock_extract.await_count == 0
    done_job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert done_job["status"] == "PENDING_REVIEW"

    # Stopping a finished job returns 409.
    stop_finished = client.post(f"/api/v1/admin/jobs/{job_id}/stop", headers=headers)
    assert stop_finished.status_code == 409
