"""Milestone 3 tests: versioning, go-live approval, retirement, authority policy, and conflicts."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pymupdf

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_repo import DocumentVersionRecord, RetrievedChunk
from app.main import create_app
from app.services.auth import create_or_update_admin


def _m3_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "test_m3.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        graph_extraction_enabled=False,
    )


def _auth_headers(client: TestClient, settings: Settings) -> dict[str, str]:
    create_or_update_admin(settings.sqlite_db_path, "admin_m3", "StrongPass123!")
    res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_m3", "password": "StrongPass123!"},
    )
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_authority_policies_seeded_and_configurable(tmp_path: Path) -> None:
    """Default category authority ranks are seeded and admins can update them."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    list_res = client.get("/api/v1/admin/authority-policies", headers=headers)
    assert list_res.status_code == 200
    ranks = {item["category"]: item["rank"] for item in list_res.json()["items"]}
    assert ranks["regulations"] > ranks["notice"]

    put_res = client.put(
        "/api/v1/admin/authority-policies/hostel_circular",
        headers=headers,
        json={"rank": 70, "description": "Hostel warden official circulars"},
    )
    assert put_res.status_code == 200
    assert put_res.json()["rank"] == 70
    assert put_res.json()["updated_by"] == "admin_m3"


def test_upload_records_governance_metadata_and_stays_pending_review(tmp_path: Path) -> None:
    """Uploaded PDF stores effective_date, academic_year, programs, and lands on PENDING_REVIEW."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "B.Tech 2025-26 minimum attendance is 75 percent.")
    pdf_bytes = doc.tobytes()
    doc.close()

    mock_store = AsyncMock(return_value=(False, 1))
    with (
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            data={
                "title": "Attendance Policy 2025",
                "version_label": "v2",
                "category": "attendance",
                "effective_date": "2025-08-01",
                "academic_year": "2025-26",
                "applicable_programs": "B.Tech, M.Tech",
                "replaces_version_id": "old_doc:v1",
            },
            files={"file": ("att.pdf", pdf_bytes, "application/pdf")},
        )

    assert up.status_code == 202
    job = client.get(f"/api/v1/admin/jobs/{up.json()['job_id']}", headers=headers).json()
    assert job["status"] == "PENDING_REVIEW"
    assert job["effective_date"] == "2025-08-01"
    assert job["academic_year"] == "2025-26"
    assert job["applicable_programs"] == ["B.Tech", "M.Tech"]
    assert job["replaces_version_id"] == "old_doc:v1"
    assert mock_store.await_args.kwargs["initial_status"] == "PENDING_REVIEW"


def test_approve_go_live_syncs_supersession_and_retire_updates_sqlite(tmp_path: Path) -> None:
    """Go-live approval activates new version, marks old SUPERSEDED, and retire marks RETIRED."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Updated exam rules v2 with enough text characters.")
    pdf_bytes = doc.tobytes()
    doc.close()

    with (
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=AsyncMock(return_value=(False, 1))),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            data={"title": "Exam Rules", "version_label": "v2", "replaces_version_id": "old:v1"},
            files={"file": ("exam_v2.pdf", pdf_bytes, "application/pdf")},
        )
    job_id = up.json()["job_id"]
    version_id = up.json()["version_id"]

    active_record = DocumentVersionRecord(
        doc_id=up.json()["doc_id"],
        document_name="Exam Rules",
        version_id=version_id,
        version_label="v2",
        category="general",
        status="ACTIVE",
        effective_date="2025-08-01",
        academic_year="ALL",
        applicable_programs=["ALL"],
        page_count=1,
        chunk_count=1,
        needs_review=False,
        uploaded_by="admin_m3",
        uploaded_at="2025-08-01T00:00:00Z",
        approved_by="admin_m3",
        approved_at="2025-08-01T00:05:00Z",
    )

    with patch(
        "app.api.admin_governance.approve_version_go_live",
        new=AsyncMock(return_value=active_record),
    ) as mock_approve:
        app_res = client.post(
            f"/api/v1/admin/versions/{version_id}/approve",
            headers=headers,
            json={"acknowledge_low_confidence": False},
        )

    assert app_res.status_code == 200
    assert app_res.json()["status"] == "ACTIVE"
    # Verify proposed replacement link was forwarded to the atomic go-live call.
    assert mock_approve.await_args.kwargs["supersedes_version_id"] == "old:v1"
    assert client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()["status"] == "ACTIVE"

    retired_record = DocumentVersionRecord(
        **{**active_record.__dict__, "status": "RETIRED", "retired_by": "admin_m3", "retirement_reason": "Withdrawn"}
    )
    with patch(
        "app.api.admin_governance.retire_document_version",
        new=AsyncMock(return_value=retired_record),
    ):
        ret_res = client.post(
            f"/api/v1/admin/versions/{version_id}/retire",
            headers=headers,
            json={"reason": "Withdrawn"},
        )
    assert ret_res.status_code == 200
    assert ret_res.json()["status"] == "RETIRED"
    assert client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()["status"] == "RETIRED"


def test_low_confidence_version_cannot_go_live_without_acknowledgment(tmp_path: Path) -> None:
    """Go-live blocks low-confidence OCR versions unless explicitly acknowledged."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    with patch(
        "app.api.admin_governance.approve_version_go_live",
        new=AsyncMock(
            side_effect=AppError(
                422,
                "LOW_CONFIDENCE_REVIEW_REQUIRED",
                "This version contains low-confidence OCR pages.",
            )
        ),
    ):
        res = client.post(
            "/api/v1/admin/versions/doc1:v1/approve",
            headers=headers,
            json={"acknowledge_low_confidence": False},
        )
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "LOW_CONFIDENCE_REVIEW_REQUIRED"


def test_authority_policy_precedence_prefers_regulations_over_newer_notice(tmp_path: Path) -> None:
    """Higher category rank (regulations=100) overrides conflicting lower rank (notice=50)."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    notice_chunk = RetrievedChunk(
        chunk_id="notice:v1:p1:c0:111",
        doc_id="notice1",
        document_name="Department Notice",
        version_id="notice1:v1",
        version_label="v1",
        page_number=1,
        chunk_index=0,
        text="Minimum attendance required for semester exams is 80%.",
        vector_score=0.92,
        keyword_score=3.0,
        rrf_score=0.033,
        category="notice",
        effective_date="2026-01-10",
    )
    reg_chunk = RetrievedChunk(
        chunk_id="reg:v1:p2:c0:222",
        doc_id="reg1",
        document_name="Academic Regulations",
        version_id="reg1:v1",
        version_label="v1",
        page_number=2,
        chunk_index=0,
        text="Minimum attendance required for semester exams is 75%.",
        vector_score=0.89,
        keyword_score=2.8,
        rrf_score=0.031,
        category="regulations",
        effective_date="2024-07-01",
    )

    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch(
            "app.services.qa.hybrid_search_active_chunks",
            new=AsyncMock(return_value=[notice_chunk, reg_chunk]),
        ),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(return_value="Minimum attendance required is 75% [SOURCE 1]."),
        ) as mock_chat,
    ):
        res = client.post("/api/v1/ask", json={"question": "What is the minimum attendance?"})

    assert res.status_code == 200
    body = res.json()
    assert body["conflict_detected"] is False
    assert body["citations"][0]["document_name"] == "Academic Regulations"
    # Notice chunk should have been filtered out in favor of higher-authority regulations.
    prompt_user_msg = mock_chat.await_args.args[0][1]["content"]
    assert "Academic Regulations" in prompt_user_msg
    assert "Department Notice" not in prompt_user_msg


def test_equal_authority_conflict_flags_and_returns_both_citations(tmp_path: Path) -> None:
    """When two equal-rank active sources conflict, system flags conflict and cites both."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    fee_a = RetrievedChunk(
        chunk_id="feeA:v1:p1:c0:111",
        doc_id="feeA",
        document_name="Registrar Fee Notice A",
        version_id="feeA:v1",
        version_label="v1",
        page_number=1,
        chunk_index=0,
        text="Late exam registration fee is 500 INR for all students.",
        vector_score=0.90,
        keyword_score=2.5,
        rrf_score=0.032,
        category="fee_circular",
        effective_date="2025-10-01",
    )
    fee_b = RetrievedChunk(
        chunk_id="feeB:v1:p2:c0:222",
        doc_id="feeB",
        document_name="Finance Fee Circular B",
        version_id="feeB:v1",
        version_label="v1",
        page_number=2,
        chunk_index=0,
        text="Late exam registration fee is 750 INR for all students.",
        vector_score=0.89,
        keyword_score=2.4,
        rrf_score=0.031,
        category="fee_circular",
        effective_date="2025-10-15",
    )

    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch(
            "app.services.qa.hybrid_search_active_chunks",
            new=AsyncMock(return_value=[fee_a, fee_b]),
        ),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(
                return_value=(
                    "Registrar Fee Notice A states 500 INR [SOURCE 1], while "
                    "Finance Fee Circular B states 750 INR [SOURCE 2]."
                )
            ),
        ),
    ):
        res = client.post("/api/v1/ask", json={"question": "What is the late exam fee?"})

    assert res.status_code == 200
    body = res.json()
    assert body["abstained"] is False
    assert body["conflict_detected"] is True
    assert len(body["conflict_details"]) == 2
    cited_docs = {c["document_name"] for c in body["citations"]}
    assert cited_docs == {"Registrar Fee Notice A", "Finance Fee Circular B"}


def test_question_year_extracted_and_passed_to_retrieval(tmp_path: Path) -> None:
    """Asking about a specific academic year filters retrieval to that year or ALL."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    mock_search = AsyncMock(return_value=[])
    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=mock_search),
    ):
        res = client.post(
            "/api/v1/ask",
            json={"question": "What was the attendance rule for 2023-24?"},
        )

    assert res.status_code == 200
    assert res.json()["abstained"] is True
    assert mock_search.await_args.kwargs["academic_year"] == "2023-24"


def test_explicit_null_supersedes_overrides_stale_replaces_version_id(tmp_path: Path) -> None:
    """Explicitly sending supersedes_version_id=null ignores any prior replaces_version_id."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Updated regulations v2 with sufficient content.")
    pdf_bytes = doc.tobytes()
    doc.close()

    with (
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=AsyncMock(return_value=(False, 1))),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            data={"title": "Academic Regulations", "version_label": "v2", "replaces_version_id": "old:v1"},
            files={"file": ("regs_v2.pdf", pdf_bytes, "application/pdf")},
        )
    version_id = up.json()["version_id"]

    active_record = DocumentVersionRecord(
        doc_id=up.json()["doc_id"],
        document_name="Academic Regulations",
        version_id=version_id,
        version_label="v2",
        category="general",
        status="ACTIVE",
        effective_date="2025-08-01",
        academic_year="ALL",
        applicable_programs=["ALL"],
        page_count=1,
        chunk_count=1,
        needs_review=False,
        uploaded_by="admin_m3",
        uploaded_at="2025-08-01T00:00:00Z",
        approved_by="admin_m3",
        approved_at="2025-08-01T00:05:00Z",
    )

    with patch(
        "app.api.admin_governance.approve_version_go_live",
        new=AsyncMock(return_value=active_record),
    ) as mock_approve:
        res = client.post(
            f"/api/v1/admin/versions/{version_id}/approve",
            headers=headers,
            json={"supersedes_version_id": None, "acknowledge_low_confidence": False},
        )

    assert res.status_code == 200
    assert mock_approve.await_args.kwargs["supersedes_version_id"] is None


def test_patch_version_metadata_updates_document_title_and_rejects_blank(tmp_path: Path) -> None:
    """PATCH /versions/{version_id}/metadata updates document title in Neo4j and SQLite."""
    settings = _m3_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Academic regulations content for rename check.")
    pdf_bytes = doc.tobytes()
    doc.close()

    with (
        patch("app.services.ingestion_worker.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.ingestion_worker.store_document_version", new=AsyncMock(return_value=(False, 1))),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            data={"title": "2025-2026", "version_label": "v1", "category": "regulations"},
            files={"file": ("regs.pdf", pdf_bytes, "application/pdf")},
        )
    version_id = up.json()["version_id"]
    job_id = up.json()["job_id"]

    bad_res = client.patch(
        f"/api/v1/admin/versions/{version_id}/metadata",
        headers=headers,
        json={"document_name": "   "},
    )
    assert bad_res.status_code == 422

    updated_record = DocumentVersionRecord(
        doc_id=up.json()["doc_id"],
        document_name="B.Tech Academic Regulations 2025-26",
        version_id=version_id,
        version_label="v1",
        category="regulations",
        status="ACTIVE",
        effective_date="2025-07-01",
        academic_year="2025-26",
        applicable_programs=["ALL"],
        page_count=1,
        chunk_count=1,
        needs_review=False,
        uploaded_by="admin_m3",
        uploaded_at="2025-07-01T00:00:00Z",
    )

    with patch(
        "app.api.admin_governance.update_version_metadata_in_neo4j",
        new=AsyncMock(return_value=updated_record),
    ) as mock_neo4j_update:
        ok_res = client.patch(
            f"/api/v1/admin/versions/{version_id}/metadata",
            headers=headers,
            json={"document_name": "  B.Tech Academic Regulations 2025-26  "},
        )

    assert ok_res.status_code == 200
    assert ok_res.json()["document_name"] == "B.Tech Academic Regulations 2025-26"
    assert mock_neo4j_update.await_args.kwargs["document_name"] == "B.Tech Academic Regulations 2025-26"

    job_res = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers)
    assert job_res.status_code == 200
    assert job_res.json()["title"] == "B.Tech Academic Regulations 2025-26"
