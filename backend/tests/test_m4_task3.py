"""Tests for Task 2 refinements and Task 3: prompt fix, label normalization, pre-filter, checkpoints, and admin graph API."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import pymupdf

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_graph import (
    GraphEntityView,
    PendingGraphRelationItem,
    VersionGraphResponse,
)
from app.db.neo4j_repo import DocumentVersionRecord
from app.main import create_app
from app.services.auth import create_or_update_admin
from app.services.graph_extract import (
    _EXTRACTION_SYSTEM_PROMPT,
    ChunkGraphExtraction,
    ExtractedEntityDraft,
    ExtractedRelationDraft,
    extract_and_validate_document_graph,
    should_extract_chunk,
    validate_and_merge_extractions,
)


def _m4_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m4_t3.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        graph_extraction_enabled=True,
    )


def _auth_headers(client: TestClient, settings: Settings) -> dict[str, str]:
    create_or_update_admin(settings.sqlite_db_path, "admin_m4", "StrongPass123!")
    res = client.post(
        "/api/v1/admin/login",
        data={"username": "admin_m4", "password": "StrongPass123!"},
    )
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_prompt_has_no_example_lists_and_echoed_values_are_dropped() -> None:
    """Extraction prompt avoids comma-separated examples and validator drops echoed values."""
    assert "B.Tech, M.Tech" not in _EXTRACTION_SYSTEM_PROMPT
    assert "500 INR" not in _EXTRACTION_SYSTEM_PROMPT
    assert "November 15" not in _EXTRACTION_SYSTEM_PROMPT

    chunk_text = "Library overdue fine is 10 INR per day for borrowed textbooks."
    ext = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Library Overdue Fine",
                summary="10 INR per day",
                key_value="10 INR",
                evidence_quote="Library overdue fine is 10 INR per day",
            ),
            ExtractedEntityDraft(
                entity_type="Program",
                name="B.Tech, M.Tech, Undergraduate, ALL",
                summary="Applies to B.Tech, M.Tech",
                key_value="",
                evidence_quote="B.Tech, M.Tech, Undergraduate, ALL",
            ),
        ],
        relations=[
            ExtractedRelationDraft(
                source_name="Library Overdue Fine",
                relation_type="APPLIES_TO",
                target_name="B.Tech, M.Tech, Undergraduate, ALL",
                evidence_quote="Library overdue fine is 10 INR per day",
            )
        ],
    )

    payload = validate_and_merge_extractions(
        chunk_extractions=[("c1", 1, chunk_text, ext)],
        doc_id="d1",
        version_id="d1:v1",
    )
    assert len(payload.entities) == 1
    assert payload.entities[0].name == "Library Overdue Fine"
    assert len(payload.relations) == 0
    assert len(payload.warnings) == 2


def test_label_consistency_normalizes_attendance_rule_across_chunks() -> None:
    """Attendance + percentage labeled 'Rule' in chunk 1 and 'AttendanceRequirement' in chunk 2 merges to ONE node."""
    ext1 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Rule",
                name="Attendance Threshold",
                summary="Students must maintain 75% attendance.",
                key_value="75%",
                evidence_quote="Students must maintain 75% attendance",
            )
        ],
        relations=[],
    )
    ext2 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="Minimum Attendance",
                summary="75% attendance is required for end-semester exams.",
                key_value="75%",
                evidence_quote="75% attendance is required for end-semester exams",
            )
        ],
        relations=[],
    )

    payload = validate_and_merge_extractions(
        chunk_extractions=[
            ("c1", 1, "Students must maintain 75% attendance.", ext1),
            ("c2", 2, "75% attendance is required for end-semester exams.", ext2),
        ],
        doc_id="d1",
        version_id="d1:v1",
    )

    assert len(payload.entities) == 1
    assert payload.entities[0].entity_type == "AttendanceRequirement"
    assert len(payload.entities[0].supported_by) == 2


def test_prefilter_skips_boilerplate_chunks_and_logs_counts(tmp_path: Path) -> None:
    """Boilerplate chunks with no digits/currency/dates/obligation cues skip Ollama calls."""
    settings = _m4_settings(tmp_path)
    assert should_extract_chunk("Table of Contents\nChapter One\nIntroduction and Foreword") is False
    assert should_extract_chunk("Students must maintain 75% attendance.") is True

    good_json = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Library Fine",
                summary="Fine is 25 INR per week.",
                key_value="25 INR",
                evidence_quote="Fine is 25 INR per week",
            )
        ],
        relations=[],
    ).model_dump_json()

    mock_chat = AsyncMock(return_value=good_json)
    with patch("app.services.graph_extract.chat_completion", new=mock_chat):
        payload = asyncio.run(
            extract_and_validate_document_graph(
                chunks=[
                    ("c1", 1, "Table of Contents\nPreface\nAcknowledgements and Vision Statement"),
                    ("c2", 2, "Fine is 25 INR per week for overdue library books."),
                ],
                doc_id="d1",
                version_id="d1:v1",
                settings=settings,
            )
        )

    assert payload.chunks_total == 2
    assert payload.chunks_skipped == 1
    assert payload.chunks_extracted == 1
    assert mock_chat.await_count == 1
    assert len(payload.entities) == 1


def test_per_chunk_checkpoint_resume_does_not_reextract_completed_chunks(tmp_path: Path) -> None:
    """When GRAPHED fails on chunk 2 with 503, /resume skips chunk 1 via graphed_chunks.json."""
    settings = _m4_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 72), "Page 1: Students must maintain 75% attendance in every course.")
    p2 = doc.new_page()
    p2.insert_text((72, 72), "Page 2: Late exam registration fee is 500 INR after deadline.")
    pdf_bytes = doc.tobytes()
    doc.close()

    c1_json = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="Minimum Attendance",
                summary="75% attendance required.",
                key_value="75%",
                evidence_quote="Students must maintain 75% attendance",
            )
        ],
        relations=[],
    ).model_dump_json()
    c2_json = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Late Exam Fee",
                summary="Late exam registration fee is 500 INR.",
                key_value="500 INR",
                evidence_quote="Late exam registration fee is 500 INR",
            )
        ],
        relations=[],
    ).model_dump_json()

    # Run 1: Chunk 1 succeeds, Chunk 2 hits Ollama 503 -> job stops at FAILED(GRAPHED).
    with (
        patch(
            "app.services.ingestion_worker.embed_texts",
            new=AsyncMock(return_value=[[0.01] * 768, [0.02] * 768]),
        ),
        patch(
            "app.services.graph_extract.chat_completion",
            new=AsyncMock(
                side_effect=[c1_json, AppError(503, "OLLAMA_UNAVAILABLE", "Ollama down")]
            ),
        ),
    ):
        up = client.post(
            "/api/v1/admin/documents/upload",
            headers=headers,
            files={"file": ("two_page.pdf", pdf_bytes, "application/pdf")},
        )

    job_id = up.json()["job_id"]
    failed_job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert failed_job["status"] == "FAILED(GRAPHED)"
    assert failed_job["last_completed_step"] == "EMBEDDED"
    assert failed_job["graph_chunks_done"] == 1
    assert failed_job["graph_chunks_total"] == 2

    # Run 2: /resume must ONLY call Ollama once (for chunk 2), reusing chunk 1 checkpoint!
    mock_chat_resume = AsyncMock(return_value=c2_json)
    mock_store = AsyncMock(return_value=(False, 2))
    with (
        patch("app.services.graph_extract.chat_completion", new=mock_chat_resume),
        patch("app.services.ingestion_worker.store_document_version", new=mock_store),
    ):
        resumed = client.post(f"/api/v1/admin/jobs/{job_id}/resume", headers=headers)

    assert resumed.status_code == 202
    assert mock_chat_resume.await_count == 1
    done_job = client.get(f"/api/v1/admin/jobs/{job_id}", headers=headers).json()
    assert done_job["status"] == "PENDING_REVIEW"
    assert done_job["graph_chunks_done"] == 2
    assert done_job["graph_chunks_total"] == 2
    assert done_job["graph_entities_count"] == 2
    assert mock_store.await_args.kwargs["graph_payload"] is not None


def test_version_detail_and_admin_graph_review_endpoints(tmp_path: Path) -> None:
    """Admin version detail exposes graph warnings/counts, and graph review endpoints show endpoints+quote."""
    settings = _m4_settings(tmp_path)
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)
    headers = _auth_headers(client, settings)

    version_rec = DocumentVersionRecord(
        doc_id="d1",
        document_name="Regulations",
        version_id="d1:v1",
        version_label="v1",
        category="regulations",
        status="PENDING_REVIEW",
        effective_date="2025-08-01",
        academic_year="2025-26",
        applicable_programs=["B.Tech"],
        page_count=2,
        chunk_count=3,
        needs_review=False,
        uploaded_by="admin_m4",
        uploaded_at="2025-08-01T00:00:00Z",
        graph_entities_count=4,
        graph_relations_count=2,
        graph_warnings=1,
        graph_warning_messages=["c2: dropped ungrounded entity"],
    )

    pending_rel = PendingGraphRelationItem(
        rel_id="rel123",
        relation_type="REQUIRES",
        source_entity_id="e1",
        source_name="Hostel Curfew",
        source_label="Rule",
        target_entity_id="e2",
        target_name="Minimum Attendance 75%",
        target_label="AttendanceRequirement",
        version_id="d1:v1",
        document_name="Regulations",
        source_chunk_id="c2",
        page_number=2,
        evidence_quote="Hostel curfew rule applies separately.",
        extraction_type="inferred",
        review_status="pending_review",
    )

    with patch(
        "app.api.admin_governance.get_document_version",
        new=AsyncMock(return_value=version_rec),
    ):
        ver_res = client.get("/api/v1/admin/versions/d1:v1", headers=headers)
    assert ver_res.status_code == 200
    assert ver_res.json()["graph_entities_count"] == 4
    assert ver_res.json()["graph_relations_count"] == 2
    assert ver_res.json()["graph_warnings"] == 1
    assert ver_res.json()["graph_warning_messages"] == ["c2: dropped ungrounded entity"]

    with patch(
        "app.api.admin_graph.list_pending_graph_relationships",
        new=AsyncMock(return_value=(1, [pending_rel])),
    ):
        pend_res = client.get("/api/v1/admin/graph/pending", headers=headers)
    assert pend_res.status_code == 200
    item = pend_res.json()["items"][0]
    assert item["source_name"] == "Hostel Curfew"
    assert item["target_name"] == "Minimum Attendance 75%"
    assert item["evidence_quote"] == "Hostel curfew rule applies separately."

    approved_rel = PendingGraphRelationItem(
        **{**pending_rel.model_dump(), "review_status": "approved"}
    )
    with patch(
        "app.api.admin_graph.review_graph_relationship",
        new=AsyncMock(return_value=approved_rel),
    ):
        rev_res = client.post(
            "/api/v1/admin/graph/relationships/rel123/review",
            headers=headers,
            json={"decision": "approved"},
        )
    assert rev_res.status_code == 200
    assert rev_res.json()["review_status"] == "approved"

    graph_view = VersionGraphResponse(
        version_id="d1:v1",
        entities=[
            GraphEntityView(
                entity_id="e2",
                entity_type="AttendanceRequirement",
                name="Minimum Attendance 75%",
                summary="75% attendance required.",
                key_value="75%",
                source_chunk_ids=["c1"],
                page_numbers=[1],
                extraction_type="extracted",
                review_status="approved",
            )
        ],
        relations=[approved_rel],
    )
    with patch(
        "app.api.admin_graph.get_version_graph_summary",
        new=AsyncMock(return_value=graph_view),
    ):
        vg_res = client.get("/api/v1/admin/versions/d1:v1/graph", headers=headers)
    assert vg_res.status_code == 200
    assert len(vg_res.json()["entities"]) == 1
