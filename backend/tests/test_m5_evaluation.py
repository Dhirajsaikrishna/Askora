"""Tests for Milestone 5: evaluation dataset schema, full eval runner, memory/ingestion stats, and scorecard."""

import asyncio
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock, patch

from app.core.config import Settings
from app.db.neo4j_graph import (
    GraphExpansionChunk,
    GraphExpansionResult,
    PendingGraphRelationItem,
)
from app.db.neo4j_repo import RetrievedChunk
from app.services.eval_compare import (
    GRAPH_EDGE_SAMPLE_HEADERS,
    MANUAL_GRADING_HEADERS,
    ComparisonDataset,
    ComparisonQuestion,
    compute_final_scorecard,
    export_csv_rows,
    get_ingestion_health_summary,
    get_process_memory_mb,
    load_comparison_dataset,
    load_csv_rows,
    run_full_evaluation,
    validate_dataset_coverage,
)
from app.services.jobs import create_job, mark_job_failed, update_job_stage


def _m5_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m5.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        graph_extraction_enabled=True,
    )


def test_real_dataset_template_validates_all_categories_and_coverage_warnings() -> None:
    """Real-PDF template parses cleanly and coverage check flags small/placeholder real sets."""
    template_path = Path(__file__).resolve().parents[2] / "data" / "eval" / "real_dataset_template.json"
    dataset = load_comparison_dataset(template_path)

    assert dataset.demonstration_only is False
    types = {q.question_type for q in dataset.questions}
    assert types == {
        "single_fact",
        "multi_rule",
        "missing_information",
        "contradiction",
        "wrong_academic_year",
        "version_and_date",
    }

    warnings = validate_dataset_coverage(dataset)
    assert any("60-100" in w for w in warnings)
    assert any("placeholder" in w for w in warnings)


def test_full_evaluation_version_date_contradiction_memory_and_ingestion_stats(
    tmp_path: Path,
) -> None:
    """run_full_evaluation records as_of_date, version label, conflict detection, memory, and ingestion stats."""
    settings = _m5_settings(tmp_path)

    # Seed SQLite jobs: 2 completed, 1 failed => 66.67% ingestion success.
    for idx, final_status in enumerate(["ACTIVE", "PENDING_REVIEW", "FAILED(EXTRACTED)"], start=1):
        jid = f"job-m5-test-{idx}"
        create_job(
            settings.sqlite_db_path,
            job_id=jid,
            doc_id=f"doc-{idx}",
            version_id=f"doc-{idx}:v1",
            title=f"Doc {idx}",
            version_label="v1",
            category="regulations",
            original_filename=f"doc{idx}.pdf",
            stored_filename=f"uuid{idx}.pdf",
            uploaded_by="admin",
        )
        if final_status.startswith("FAILED"):
            mark_job_failed(
                settings.sqlite_db_path,
                jid,
                failed_step="EXTRACTED",
                error_message="Simulated OCR failure",
            )
        else:
            update_job_stage(
                settings.sqlite_db_path,
                jid,
                status=final_status,
                last_completed_step=final_status,
            )

    health = get_ingestion_health_summary(settings.sqlite_db_path)
    assert health["total_jobs"] == 3
    assert health["completed_jobs"] == 2
    assert health["failed_jobs"] == 1
    assert health["ingestion_success_pct"] == 66.67

    mem = get_process_memory_mb()
    if sys.platform == "win32":
        assert mem["rss_mb"] is not None and mem["rss_mb"] > 0
        assert mem["peak_rss_mb"] is not None and mem["peak_rss_mb"] >= mem["rss_mb"]

    dataset = ComparisonDataset(
        dataset_name="M5 Integration Synthetic Test",
        demonstration_only=True,
        questions=[
            ComparisonQuestion(
                id="ver_1",
                question="What is the revised exam fee in v2?",
                question_type="version_and_date",
                expected_behavior="answer",
                verified_answer="Revised exam fee is Rs. 900 in v2.",
                supporting_passage="Revised exam fee is Rs. 900.",
                expected_doc="Exam Regulations",
                expected_pages=[1],
                expected_version_label="v2",
                as_of_date="2025-09-01",
            ),
            ComparisonQuestion(
                id="con_1",
                question="What is the medical condonation fee?",
                question_type="contradiction",
                expected_behavior="conflict",
                verified_answer="Circular A says Rs. 500; Circular B says Rs. 750.",
                supporting_passage="500 vs 750",
                expected_doc="Fee Circular",
                expected_pages=[1],
            ),
            ComparisonQuestion(
                id="yr_1",
                question="What was the hostel fee in 2018-19?",
                question_type="wrong_academic_year",
                expected_behavior="abstain",
                academic_year="2018-19",
            ),
        ],
    )

    seen_dates: list[str | None] = []

    async def _fake_hybrid(*, question: str, as_of_date: str | None = None, **_kwargs):
        seen_dates.append(as_of_date)
        ql = question.lower()
        if "2018-19" in ql:
            return []
        if "condonation" in ql:
            return [
                RetrievedChunk(
                    chunk_id="c_circ_a",
                    doc_id="d_ca",
                    document_name="Fee Circular A",
                    version_id="d_ca:v1",
                    version_label="v1",
                    page_number=1,
                    chunk_index=0,
                    text="Medical condonation fee for attendance is 500 INR.",
                    vector_score=0.9,
                    keyword_score=1.1,
                    rrf_score=0.03,
                    category="circular",
                )
            ]
        return [
            RetrievedChunk(
                chunk_id="c_v2",
                doc_id="d_ex",
                document_name="Exam Regulations",
                version_id="d_ex:v2",
                version_label="v2",
                page_number=1,
                chunk_index=0,
                text="Revised exam fee is Rs. 900.",
                vector_score=0.92,
                keyword_score=1.4,
                rrf_score=0.03,
                category="regulations",
            )
        ]

    async def _fake_expand(*, seed_chunk_ids: list[str], **_kwargs) -> GraphExpansionResult:
        if seed_chunk_ids == ["c_circ_a"]:
            return GraphExpansionResult(
                extra_chunks=[
                    GraphExpansionChunk(
                        chunk_id="c_circ_b",
                        doc_id="d_cb",
                        document_name="Fee Circular B",
                        version_id="d_cb:v1",
                        version_label="v1",
                        page_number=2,
                        chunk_index=0,
                        text="Medical condonation fee for attendance is 750 INR.",
                        category="circular",
                    )
                ],
                graph_facts=["Condonation --[REQUIRES]--> Fee 750 (v1, p.2)"],
            )
        return GraphExpansionResult(extra_chunks=[], graph_facts=[])

    async def _fake_chat(messages: list[dict[str, str]], _settings: Settings) -> str:
        prompt = messages[-1]["content"]
        if "750 INR" in prompt:
            return "Circular A says 500 INR [SOURCE 1] and Circular B says 750 INR [SOURCE 2]."
        if "500 INR" in prompt:
            return "Fee is 500 INR [SOURCE 1]."
        return "Revised exam fee is Rs. 900 [SOURCE 1]."

    sample_edge = PendingGraphRelationItem(
        rel_id="rel-1",
        relation_type="REQUIRES",
        source_entity_id="e1",
        source_name="Medical Condonation",
        source_label="Rule",
        target_entity_id="e2",
        target_name="Rs. 500",
        target_label="Fee",
        version_id="d_ca:v1",
        document_name="Fee Circular A",
        source_chunk_id="c_circ_a",
        page_number=1,
        evidence_quote="Medical condonation fee for attendance is 500 INR",
        extraction_type="extracted",
        review_status="approved",
    )

    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.1] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=_fake_hybrid),
        patch("app.services.qa.expand_active_graph_context", new=_fake_expand),
        patch("app.services.qa.chat_completion", new=_fake_chat),
        patch(
            "app.services.eval_compare.get_global_graph_status_counts",
            new=AsyncMock(return_value={"entities_total": 2, "relations_approved_total": 1}),
        ),
        patch(
            "app.services.eval_compare.sample_approved_graph_relationships",
            new=AsyncMock(return_value=[sample_edge]),
        ),
    ):
        result = asyncio.run(run_full_evaluation(dataset=dataset, settings=settings))

    assert "2025-09-01" in seen_dates
    assert result["baseline_summary"]["contradiction"]["contradiction_detection_pct"] == 0.0
    assert result["graph_summary"]["contradiction"]["contradiction_detection_pct"] == 100.0
    assert result["graph_summary"]["wrong_academic_year"]["correct_abstention_pct"] == 100.0
    assert result["graph_summary"]["overall"]["p95_latency_ms"] >= 0.0

    manual_csv = export_csv_rows(
        tmp_path / "manual_grading.csv", MANUAL_GRADING_HEADERS, result["manual_grading_rows"]
    )
    edges_csv = export_csv_rows(
        tmp_path / "graph_edge_sample.csv", GRAPH_EDGE_SAMPLE_HEADERS, result["graph_edge_rows"]
    )
    assert len(load_csv_rows(manual_csv)) == 3
    assert len(load_csv_rows(edges_csv)) == 1


def test_scorecard_manual_grading_thresholds_and_graph_diff(tmp_path: Path) -> None:
    """compute_final_scorecard calculates manual metrics, threshold checks, and helped/hurt IDs."""
    raw_results = {
        "dataset_name": "Real Eval Run 1",
        "demonstration_only": False,
        "notice": "Real-PDF evaluation run",
        "ingestion_health": {"ingestion_success_pct": 96.0},
        "memory_mb": {"before": {"rss_mb": 120.0}, "after": {"rss_mb": 135.0}},
        "neo4j_graph_status": {"relations_approved_total": 12, "relations_pending_review": 1},
        "baseline_summary": {
            "overall": {
                "gold_retrieval_recall_pct": 70.0,
                "correct_abstention_pct": 92.0,
                "contradiction_detection_pct": 50.0,
                "graph_traversal_pct": 0.0,
                "avg_latency_ms": 420.0,
                "p95_latency_ms": 700.0,
            }
        },
        "graph_summary": {
            "overall": {
                "gold_retrieval_recall_pct": 90.0,
                "correct_abstention_pct": 92.0,
                "contradiction_detection_pct": 100.0,
                "graph_traversal_pct": 40.0,
                "avg_latency_ms": 510.0,
                "p95_latency_ms": 820.0,
            }
        },
        "per_question": [
            {
                "id": "q1_helped",
                "expected_behavior": "answer",
                "baseline_abstained": True,
                "baseline_gold_hit": False,
                "baseline_conflict_detected": False,
                "graph_abstained": False,
                "graph_gold_hit": True,
                "graph_conflict_detected": False,
            },
            {
                "id": "q2_hurt",
                "expected_behavior": "answer",
                "baseline_abstained": False,
                "baseline_gold_hit": True,
                "baseline_conflict_detected": False,
                "graph_abstained": False,
                "graph_gold_hit": True,
                "graph_conflict_detected": False,
            },
            {
                "id": "q3_tied",
                "expected_behavior": "abstain",
                "baseline_abstained": True,
                "baseline_gold_hit": None,
                "baseline_conflict_detected": False,
                "graph_abstained": True,
                "graph_gold_hit": None,
                "graph_conflict_detected": False,
            },
        ],
    }

    manual_rows = [
        {
            "id": "q1_helped",
            "baseline_answer_correct": "no",
            "baseline_citation_accurate": "no",
            "baseline_unsupported_claim": "no",
            "graph_answer_correct": "yes",
            "graph_citation_accurate": "yes",
            "graph_unsupported_claim": "no",
        },
        {
            "id": "q2_hurt",
            "baseline_answer_correct": "yes",
            "baseline_citation_accurate": "yes",
            "baseline_unsupported_claim": "no",
            "graph_answer_correct": "no",
            "graph_citation_accurate": "yes",
            "graph_unsupported_claim": "no",
        },
        {
            "id": "q3_tied",
            "baseline_answer_correct": "",
            "baseline_citation_accurate": "",
            "baseline_unsupported_claim": "",
            "graph_answer_correct": "",
            "graph_citation_accurate": "",
            "graph_unsupported_claim": "",
        },
    ]
    edge_rows = [
        {"rel_id": "r1", "edge_accurate": "yes"},
        {"rel_id": "r2", "edge_accurate": "yes"},
        {"rel_id": "r3", "edge_accurate": "no"},
        {"rel_id": "r4", "edge_accurate": ""},
    ]

    csv_path = export_csv_rows(tmp_path / "graded.csv", MANUAL_GRADING_HEADERS, manual_rows)
    loaded_manual = load_csv_rows(csv_path)

    scorecard = compute_final_scorecard(
        raw_results=raw_results,
        manual_rows=loaded_manual,
        edge_rows=edge_rows,
    )

    assert scorecard["graph"]["thresholds"]["retrieval_recall_at_5_pct"]["passed"] is True
    assert scorecard["baseline"]["thresholds"]["retrieval_recall_at_5_pct"]["passed"] is False
    assert scorecard["graph"]["thresholds"]["unsupported_claim_rate_pct"]["passed"] is True
    assert scorecard["graph"]["thresholds"]["ingestion_success_pct"]["passed"] is True
    assert scorecard["graph"]["metrics"]["citation_precision_pct"] == 100.0
    assert scorecard["graph"]["metrics"]["manual_answer_correctness_pct"] == 50.0
    assert scorecard["graph"]["thresholds"]["manual_answer_correctness_pct"]["passed"] is False

    diff = scorecard["graph_vs_baseline_diff"]
    assert diff["graph_helped_ids"] == ["q1_helped"]
    assert diff["graph_did_not_help_or_hurt_ids"] == ["q2_hurt"]
    assert diff["tied_ids"] == ["q3_tied"]

    assert scorecard["graph_relationship_sample"]["graded_edges"] == 3
    assert scorecard["graph_relationship_sample"]["accurate_edges"] == 2
    assert scorecard["graph_relationship_sample"]["graph_relationship_accuracy_pct"] == 66.67

    out_json = tmp_path / "scorecard.json"
    out_json.write_text(json.dumps(scorecard, indent=2), encoding="utf-8")
    assert json.loads(out_json.read_text(encoding="utf-8"))["dataset_name"] == "Real Eval Run 1"
