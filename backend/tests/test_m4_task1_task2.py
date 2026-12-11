"""Tests for Milestone 4 Tasks 1 & 2: schema/job updates, entity resolution, validation, cross-chunk rules."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.config import Settings
from app.core.errors import AppError
from app.services.graph_extract import (
    ChunkGraphExtraction,
    DocumentGraphPayload,
    ExtractedEntityDraft,
    ExtractedRelationDraft,
    extract_and_validate_document_graph,
    validate_and_merge_extractions,
)
from app.services.jobs import STEP_ORDER, create_job, get_job, update_job_stage


def _t_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m4_t12.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
    )


def test_step_order_and_sqlite_graph_metrics_persistence(tmp_path: Path) -> None:
    """STEP_ORDER includes GRAPHED before PENDING_REVIEW and SQLite saves graph metrics/warnings."""
    assert STEP_ORDER.index("EMBEDDED") < STEP_ORDER.index("GRAPHED") < STEP_ORDER.index("PENDING_REVIEW")

    settings = _t_settings(tmp_path)
    create_job(
        settings.sqlite_db_path,
        job_id="job-m4-1234",
        doc_id="doc-sha",
        version_id="doc-sha:v1",
        title="Test Doc",
        version_label="v1",
        category="regulations",
        original_filename="test.pdf",
        stored_filename="uuid.pdf",
        uploaded_by="admin",
    )
    update_job_stage(
        settings.sqlite_db_path,
        "job-m4-1234",
        status="GRAPHED",
        last_completed_step="GRAPHED",
        graph_entities_count=4,
        graph_relations_count=3,
        graph_warnings=1,
        graph_warning_messages=["chunk1: invalid JSON"],
    )
    loaded = get_job(settings.sqlite_db_path, "job-m4-1234")
    assert loaded is not None
    assert loaded.status == "GRAPHED"
    assert loaded.graph_entities_count == 4
    assert loaded.graph_relations_count == 3
    assert loaded.graph_warnings == 1
    assert loaded.graph_warning_messages == ["chunk1: invalid JSON"]


def test_same_attendance_rule_across_two_chunks_merges_into_one_node_with_two_supported_by() -> None:
    """Same 75% attendance rule extracted from 2 chunks must become 1 node with 2 SUPPORTED_BY refs."""
    c1_text = "Students must maintain a minimum of 75% attendance in each registered course."
    c2_text = "To appear for semester exams, the 75% attendance requirement is mandatory for BTech."

    ext1 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="Minimum Attendance Requirement",
                summary="Students must maintain 75% attendance per course.",
                key_value="75%",
                evidence_quote="minimum of 75% attendance in each registered course",
            )
        ],
        relations=[],
    )
    ext2 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="75% Attendance Rule",
                summary="75% attendance requirement is mandatory for semester exams.",
                key_value="75%",
                evidence_quote="75% attendance requirement is mandatory for BTech",
            ),
            ExtractedEntityDraft(
                entity_type="Program",
                name="BTech",
                summary="Undergraduate BTech program",
                key_value="BTech",
                evidence_quote="mandatory for BTech",
            ),
        ],
        relations=[
            ExtractedRelationDraft(
                source_name="75% Attendance Rule",
                relation_type="APPLIES_TO",
                target_name="BTech",
                evidence_quote="75% attendance requirement is mandatory for BTech",
            )
        ],
    )

    payload = validate_and_merge_extractions(
        chunk_extractions=[
            ("doc1:v1:p1:c0:aaa", 1, c1_text, ext1),
            ("doc1:v1:p3:c1:bbb", 3, c2_text, ext2),
        ],
        doc_id="doc1",
        version_id="doc1:v1",
    )

    att_nodes = [e for e in payload.entities if e.entity_type == "AttendanceRequirement"]
    assert len(att_nodes) == 1
    assert len(att_nodes[0].supported_by) == 2
    assert {ref.chunk_id for ref in att_nodes[0].supported_by} == {
        "doc1:v1:p1:c0:aaa",
        "doc1:v1:p3:c1:bbb",
    }
    assert [ref.page_number for ref in att_nodes[0].supported_by] == [1, 3]

    prog_nodes = [e for e in payload.entities if e.entity_type == "Program"]
    assert len(prog_nodes) == 1
    assert prog_nodes[0].entity_id == "program:b-tech"


def test_validator_drops_hallucinated_numbers_and_ungrounded_quotes() -> None:
    """Entities with invented numbers or fabricated quotes must be dropped with warnings."""
    chunk_text = "Students must maintain 75% attendance. Late registration fee is 500 INR."
    ext = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="Fake Attendance",
                summary="Requires 90% attendance.",
                key_value="90%",
                evidence_quote="Students must maintain 75% attendance",
            ),
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Hallucinated Hostel Fine",
                summary="Fine is 500 INR.",
                key_value="500 INR",
                evidence_quote="This sentence does not appear anywhere in the PDF",
            ),
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Late Registration Fee",
                summary="Late registration fee is 500 INR.",
                key_value="500 INR",
                evidence_quote="Late registration fee is 500 INR",
            ),
        ],
        relations=[],
    )

    payload = validate_and_merge_extractions(
        chunk_extractions=[("c1", 1, chunk_text, ext)],
        doc_id="d1",
        version_id="d1:v1",
    )

    assert len(payload.entities) == 1
    assert payload.entities[0].name == "Late Registration Fee"
    assert len(payload.warnings) == 2


def test_cross_chunk_relationship_classification_extracted_vs_inferred() -> None:
    """Cross-chunk edge is 'extracted' when quote grounds both endpoints, else 'inferred'."""
    c1_text = "Minimum attendance required is 75% for semester examinations."
    c2_text = (
        "Medical Condonation allows students with 65% to 74% attendance to bypass the 75% attendance rule. "
        "Hostel curfew rule also applies separately."
    )

    ext1 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="AttendanceRequirement",
                name="Minimum Attendance 75%",
                summary="75% minimum attendance.",
                key_value="75%",
                evidence_quote="Minimum attendance required is 75%",
            )
        ],
        relations=[],
    )
    ext2 = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Rule",
                name="Medical Condonation",
                summary="65% to 74% condonation exception.",
                key_value="65%-74%",
                evidence_quote="Medical Condonation allows students with 65% to 74% attendance",
            ),
            ExtractedEntityDraft(
                entity_type="Rule",
                name="Hostel Curfew",
                summary="Hostel curfew rule.",
                key_value="",
                evidence_quote="Hostel curfew rule also applies separately",
            ),
        ],
        relations=[
            # Explicit cross-chunk quote mentioning both Medical Condonation and 75% attendance -> extracted
            ExtractedRelationDraft(
                source_name="Medical Condonation",
                relation_type="AFFECTS",
                target_name="Minimum Attendance 75%",
                evidence_quote="Medical Condonation allows students with 65% to 74% attendance to bypass the 75% attendance rule",
            ),
            # Indirect cross-chunk guess where quote does NOT mention target (75% attendance) -> inferred
            ExtractedRelationDraft(
                source_name="Hostel Curfew",
                relation_type="REQUIRES",
                target_name="Minimum Attendance 75%",
                evidence_quote="Hostel curfew rule also applies separately",
            ),
        ],
    )

    payload = validate_and_merge_extractions(
        chunk_extractions=[("c1", 1, c1_text, ext1), ("c2", 2, c2_text, ext2)],
        doc_id="d1",
        version_id="d1:v1",
    )

    rel_by_type = {r.relation_type: r for r in payload.relations}
    assert rel_by_type["AFFECTS"].extraction_type == "extracted"
    assert rel_by_type["AFFECTS"].review_status == "approved"
    assert rel_by_type["REQUIRES"].extraction_type == "inferred"
    assert rel_by_type["REQUIRES"].review_status == "pending_review"


def test_malformed_llm_json_skips_chunk_with_warning_while_503_propagates(tmp_path: Path) -> None:
    """Invalid JSON skips only the failing chunk; Ollama 503 propagates for job resume."""
    settings = _t_settings(tmp_path)

    good_json = ChunkGraphExtraction(
        entities=[
            ExtractedEntityDraft(
                entity_type="Fee",
                name="Late Fee",
                summary="Late fee is 500 INR.",
                key_value="500 INR",
                evidence_quote="Late fee is 500 INR",
            )
        ],
        relations=[],
    ).model_dump_json()

    with patch(
        "app.services.graph_extract.chat_completion",
        new=AsyncMock(side_effect=["{not valid json", good_json]),
    ):
        payload = asyncio.run(
            extract_and_validate_document_graph(
                chunks=[
                    ("c1", 1, "Some valid university policy text long enough for extraction."),
                    ("c2", 2, "Late fee is 500 INR for delayed registration."),
                ],
                doc_id="d1",
                version_id="d1:v1",
                settings=settings,
            )
        )

    assert len(payload.entities) == 1
    assert len(payload.warnings) == 1
    assert "c1" in payload.warnings[0]

    # Checkpoint round-trip
    rehydrated = DocumentGraphPayload.from_dict(payload.to_dict())
    assert len(rehydrated.entities) == 1

    # Service unavailability (503) must propagate to mark job FAILED(GRAPHED).
    with patch(
        "app.services.graph_extract.chat_completion",
        new=AsyncMock(side_effect=AppError(503, "OLLAMA_UNAVAILABLE", "Ollama down")),
    ):
        with pytest.raises(AppError) as exc_info:
            asyncio.run(
                extract_and_validate_document_graph(
                    chunks=[("c1", 1, "Valid university regulation text exceeding 25 characters.")],
                    doc_id="d1",
                    version_id="d1:v1",
                    settings=settings,
                )
            )
    assert exc_info.value.status_code == 503
