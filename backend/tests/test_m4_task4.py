"""Tests for Milestone 4 Task 4: selective graph triggers, active traversal, and baseline-vs-graph comparison."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.neo4j_graph import (
    _GRAPH_EXPAND_CYPHER,
    GraphExpansionChunk,
    GraphExpansionResult,
    expand_active_graph_context,
)
from app.db.neo4j_repo import RetrievedChunk
from app.main import create_app
from app.services.eval_compare import (
    load_comparison_dataset,
    run_baseline_vs_graph_comparison,
)
from app.services.qa import should_use_graph_traversal


def _t4_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "m4_t4.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="test-only-local-password",
        ollama_embed_dimensions=768,
        graph_extraction_enabled=True,
    )


def test_plain_single_fact_questions_skip_graph_traversal(tmp_path: Path) -> None:
    """Single-fact questions (even containing 'if', 'and also', or 'late') must skip graph traversal."""
    single_fact_queries = [
        "What is the minimum attendance required for B.Tech?",
        "What is the late exam registration fee?",
        "If I pay now, what is the tuition fee and also the due date?",
    ]
    for query in single_fact_queries:
        used, reason = should_use_graph_traversal(query)
        assert used is False, f"Unexpected graph trigger {reason} for query: {query}"
        assert reason is None

    settings = _t4_settings(tmp_path)
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    seed_chunk = RetrievedChunk(
        chunk_id="c1",
        doc_id="d1",
        document_name="Sample Academic Regulations",
        version_id="d1:v1",
        version_label="v1",
        page_number=1,
        chunk_index=0,
        text="Minimum attendance is 75% in each course.",
        vector_score=0.91,
        keyword_score=1.4,
        rrf_score=0.03,
        category="regulations",
        effective_date="2025-07-01",
    )

    expand_mock = AsyncMock()
    with (
        TestClient(app) as client,
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.1] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=AsyncMock(return_value=[seed_chunk])),
        patch("app.services.qa.expand_active_graph_context", new=expand_mock),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(return_value="Minimum attendance is 75% [SOURCE 1]."),
        ),
    ):
        res = client.post("/api/v1/ask", json={"question": "What is the minimum attendance?"})

    assert res.status_code == 200
    body = res.json()
    assert body["abstained"] is False
    assert body["graph_traversal_used"] is False
    assert body["graph_trigger_reason"] is None
    assert body["graph_extra_chunks_added"] == 0
    assert expand_mock.await_count == 0


def test_multi_rule_and_exception_questions_fire_and_log_trigger(capsys, tmp_path: Path) -> None:
    """Specific exception/condonation/eligibility/penalty/supplementary cues trigger and log reason."""
    cases = [
        ("Is there any exception to the attendance percentage?", "exception_or_condonation"),
        ("How can I apply for attendance condonation?", "exception_or_condonation"),
        ("Who is eligible for semester examinations?", "eligibility_or_detention"),
        ("What happens if a student is detained?", "eligibility_or_detention"),
        ("When can I register for supplementary exams?", "supplementary_or_reexam"),
        ("Do medical grounds reduce attendance requirements?", "medical_grounds"),
        ("What penalty applies if paid after deadline?", "penalty_or_after_deadline"),
    ]
    for query, expected_trigger in cases:
        used, reason = should_use_graph_traversal(query)
        assert used is True
        assert reason == expected_trigger

    settings = _t4_settings(tmp_path)
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    seed = RetrievedChunk(
        chunk_id="c1",
        doc_id="d1",
        document_name="Sample Academic Regulations",
        version_id="d1:v1",
        version_label="v1",
        page_number=1,
        chunk_index=0,
        text="Students must maintain 75% attendance.",
        vector_score=0.88,
        keyword_score=1.2,
        rrf_score=0.03,
        category="regulations",
        effective_date="2025-07-01",
    )

    with (
        TestClient(app) as client,
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.1] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=AsyncMock(return_value=[seed])),
        patch(
            "app.services.qa.expand_active_graph_context",
            new=AsyncMock(return_value=GraphExpansionResult(extra_chunks=[], graph_facts=[])),
        ),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(return_value="Minimum attendance is 75% [SOURCE 1]."),
        ),
    ):
        res = client.post(
            "/api/v1/ask",
            json={"question": "Are students with medical grounds eligible for condonation?"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["graph_traversal_used"] is True
    assert body["graph_trigger_reason"] == "exception_or_condonation"
    captured = capsys.readouterr().out
    assert '"message": "Graph traversal decision"' in captured
    assert '"trigger_reason": "exception_or_condonation"' in captured


def test_graph_expansion_adds_active_linked_chunk_and_flags_equal_rank_conflict(
    tmp_path: Path,
) -> None:
    """Graph-expanded active chunks participate in conflict detection and return citations."""
    settings = _t4_settings(tmp_path)
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    seed = RetrievedChunk(
        chunk_id="c_seed",
        doc_id="d1",
        document_name="Fee Circular A",
        version_id="d1:v1",
        version_label="v1",
        page_number=1,
        chunk_index=0,
        text="Condonation medical exemption fee for attendance is 500 INR before deadline.",
        vector_score=0.90,
        keyword_score=1.5,
        rrf_score=0.03,
        category="circular",
        effective_date="2025-07-01",
    )
    extra = GraphExpansionChunk(
        chunk_id="c_graph",
        doc_id="d2",
        document_name="Fee Circular B",
        version_id="d2:v1",
        version_label="v1",
        page_number=2,
        chunk_index=1,
        text="Condonation medical exemption fee for attendance is 750 INR before deadline.",
        category="circular",
        effective_date="2025-08-01",
        hops=1,
    )

    with (
        TestClient(app) as client,
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.1] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=AsyncMock(return_value=[seed])),
        patch(
            "app.services.qa.expand_active_graph_context",
            new=AsyncMock(
                return_value=GraphExpansionResult(
                    extra_chunks=[extra],
                    graph_facts=["Medical Condonation --[REQUIRES]--> Condonation Fee (v1, p.2)"],
                )
            ),
        ),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(
                return_value=(
                    "Circular A states 500 INR [SOURCE 1], while Circular B states 750 INR [SOURCE 2]."
                )
            ),
        ),
    ):
        res = client.post(
            "/api/v1/ask",
            json={"question": "What is the medical condonation fee?"},
        )

    assert res.status_code == 200
    body = res.json()
    assert body["abstained"] is False
    assert body["graph_traversal_used"] is True
    assert body["graph_extra_chunks_added"] == 1
    assert body["graph_facts_used"] == [
        "Medical Condonation --[REQUIRES]--> Condonation Fee (v1, p.2)"
    ]
    assert body["conflict_detected"] is True
    assert len(body["conflict_details"]) == 2
    assert len(body["citations"]) == 2


def test_graph_expansion_cypher_templates_and_503_on_missing_neo4j(tmp_path: Path) -> None:
    """Graph Cypher queries enforce approved edges + ACTIVE governance filters; 503 if unconfigured."""
    for hop in (1, 2):
        cypher = _GRAPH_EXPAND_CYPHER[hop]
        assert "review_status = 'approved'" in cypher
        assert "v.status = 'ACTIVE'" in cypher
        assert "v.effective_date <= $as_of_date" in cypher
        assert "v.academic_year = $academic_year" in cypher
        assert "toLower($program)" in cypher
        assert "NOT extra.chunk_id IN $seed_chunk_ids" in cypher
    assert "NOT nodes(path)[1]:Program" in _GRAPH_EXPAND_CYPHER[2]

    settings_no_pw = Settings(
        _env_file=None,
        sqlite_db_path=str(tmp_path / "npw.db"),
        neo4j_password="",
    )
    try:
        asyncio.run(
            expand_active_graph_context(
                settings=settings_no_pw,
                seed_chunk_ids=["c1"],
            )
        )
        raise AssertionError("Expected AppError 503 when Neo4j is not configured")
    except AppError as exc:
        assert exc.status_code == 503
        assert exc.code == "NEO4J_UNAVAILABLE"


def test_eval_comparison_dataset_gold_recall_and_per_type_breakdown(tmp_path: Path) -> None:
    """Comparison helper reports per-type metrics against gold labels without fabricating results."""
    sample_path = Path(__file__).resolve().parents[2] / "data" / "eval" / "sample_questions.json"
    dataset = load_comparison_dataset(sample_path)
    assert dataset.demonstration_only is True
    assert {q.question_type for q in dataset.questions} == {
        "single_fact",
        "multi_rule",
        "no_answer",
    }

    settings = _t4_settings(tmp_path)

    async def _fake_hybrid(*, question: str, **_kwargs) -> list[RetrievedChunk]:
        q_lower = question.lower()
        if "shuttle" in q_lower or "scholarship" in q_lower:
            return []
        if "supplementary" in q_lower:
            # Hybrid returns page 1 only; graph expansion is needed to fetch supplementary page 2.
            return [
                RetrievedChunk(
                    chunk_id="p1_chunk",
                    doc_id="doc1",
                    document_name="Sample Academic Regulations",
                    version_id="doc1:v1",
                    version_label="v1",
                    page_number=1,
                    chunk_index=0,
                    text="Students must maintain 75% attendance in each course.",
                    vector_score=0.82,
                    keyword_score=0.5,
                    rrf_score=0.02,
                )
            ]
        return [
            RetrievedChunk(
                chunk_id="p1_main",
                doc_id="doc1",
                document_name="Sample Academic Regulations",
                version_id="doc1:v1",
                version_label="v1",
                page_number=1,
                chunk_index=0,
                text=(
                    "B.Tech minimum attendance is 75%. Medical condonation 65% to 74% fee is Rs. 500. "
                    "Tuition fee Rs. 45,000 due 10 August 2025; after deadline penalty Rs. 1,000."
                ),
                vector_score=0.90,
                keyword_score=1.2,
                rrf_score=0.03,
            )
        ]

    async def _fake_expand(*, seed_chunk_ids: list[str], **_kwargs) -> GraphExpansionResult:
        if seed_chunk_ids == ["p1_chunk"]:
            return GraphExpansionResult(
                extra_chunks=[
                    GraphExpansionChunk(
                        chunk_id="p2_supp",
                        doc_id="doc1",
                        document_name="Sample Academic Regulations",
                        version_id="doc1:v1",
                        version_label="v1",
                        page_number=2,
                        chunk_index=0,
                        text="Students failing up to 2 courses are eligible for supplementary exams; fee Rs. 750 deadline 20 December 2025.",
                    )
                ],
                graph_facts=["Attendance Rule --[REQUIRES]--> Supplementary Exam (v1, p.2)"],
            )
        return GraphExpansionResult(extra_chunks=[], graph_facts=[])

    async def _fake_chat(messages: list[dict[str, str]], _settings: Settings) -> str:
        user_msg = messages[-1]["content"]
        if "p2_supp" in user_msg or "supplementary" in user_msg.lower() and "20 December 2025" in user_msg:
            return (
                "Students failing at most 2 courses are eligible; fee is Rs. 750 and deadline is 20 December 2025 [SOURCE 2]."
            )
        if "supplementary" in user_msg.lower():
            return "INSUFFICIENT_EVIDENCE"
        return (
            "Minimum attendance is 75% [SOURCE 1]. Condonation 65% to 74% fee Rs. 500 [SOURCE 1]. "
            "Tuition Rs. 45,000 by 10 August 2025 with penalty Rs. 1,000 [SOURCE 1]."
        )

    fake_counts = {
        "entities_total": 8,
        "relations_extracted_approved": 2,
        "relations_inferred_approved": 0,
        "relations_approved_total": 2,
        "relations_pending_review": 0,
        "relations_rejected": 0,
    }

    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.1] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=_fake_hybrid),
        patch("app.services.qa.expand_active_graph_context", new=_fake_expand),
        patch("app.services.qa.chat_completion", new=_fake_chat),
        patch(
            "app.services.eval_compare.get_global_graph_status_counts",
            new=AsyncMock(return_value=fake_counts),
        ),
    ):
        report = asyncio.run(run_baseline_vs_graph_comparison(dataset=dataset, settings=settings))

    assert report["demonstration_only"] is True
    assert report["neo4j_graph_status"]["relations_extracted_approved"] == 2
    assert report["neo4j_graph_status"]["relations_pending_review"] == 0

    base = report["baseline_summary"]
    graph = report["graph_summary"]

    # Plain single_fact questions skip traversal (0%), multi_rule trigger traversal (100%).
    assert base["overall"]["graph_traversal_pct"] == 0.0
    assert graph["single_fact"]["graph_traversal_pct"] == 0.0
    assert graph["multi_rule"]["graph_traversal_pct"] == 100.0

    # Gold-label recall improves on multi_rule because graph traversal fetched page 2.
    assert base["multi_rule"]["gold_retrieval_recall_pct"] == 66.67
    assert graph["multi_rule"]["gold_retrieval_recall_pct"] == 100.0

    # Both modes abstain 100% on no_answer questions.
    assert base["no_answer"]["correct_abstention_pct"] == 100.0
    assert graph["no_answer"]["correct_abstention_pct"] == 100.0
