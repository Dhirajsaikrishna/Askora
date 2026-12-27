"""Unit and API tests for Roman <-> Arabic numeral matching in tables and queries."""

from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.db.neo4j_repo import RetrievedChunk, build_safe_lucene_query
from app.main import create_app
from app.services.numerals import (
    expand_contextual_numeral_equivalents,
    extract_roman_context_integers,
)
from app.services.qa import _extract_ungrounded_numbers


def _chunk(text: str) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id="doc1:v1:p2:c0:tbl",
        doc_id="doc1",
        document_name="Fee and Attendance Table",
        version_id="doc1:v1",
        version_label="v1",
        page_number=2,
        chunk_index=0,
        text=text,
        vector_score=0.72,
        keyword_score=1.4,
        rrf_score=0.03,
    )


def test_expand_contextual_numerals_pairs_arabic_and_roman() -> None:
    """Contextual academic labels expand bidirectionally between Arabic and Roman numerals."""
    assert expand_contextual_numeral_equivalents("What is the fee for Semester 3?") == ["3", "III"]
    assert expand_contextual_numeral_equivalents("Attendance rule for 2nd year") == ["2", "II"]
    assert expand_contextual_numeral_equivalents("Part 1 syllabus") == ["1", "I"]
    assert expand_contextual_numeral_equivalents("Semester X exam form") == ["10", "X"]
    assert expand_contextual_numeral_equivalents("What is Part IV?") == ["4", "IV"]


def test_expand_contextual_numerals_ignores_pronoun_i_and_plain_counts() -> None:
    """English pronoun 'I' and non-label counts like credits or percentages are never expanded."""
    assert expand_contextual_numeral_equivalents("What did I miss yesterday?") == []
    assert expand_contextual_numeral_equivalents("Do I need 3 credits or 75%?") == []


def test_build_safe_lucene_query_expands_roman_equivalents() -> None:
    """Lucene keyword search keeps single-digit semester labels and adds Roman equivalents."""
    q_arabic = build_safe_lucene_query("What is the attendance for semester 3?")
    assert "semester" in q_arabic
    assert "3" in q_arabic.split(" OR ")
    assert "III" in q_arabic.split(" OR ")

    q_roman = build_safe_lucene_query("What is the fee for Part IV?")
    assert "4" in q_roman.split(" OR ")
    assert "IV" in q_roman.split(" OR ")

    q_pronoun = build_safe_lucene_query("What can I submit?")
    assert "1" not in q_pronoun.split(" OR ")


def test_extract_roman_context_integers_handles_markdown_tables_safely() -> None:
    """Markdown table cells match I..XX, while prose pronoun 'I' is ignored."""
    table_text = "| Sem | Min Attendance |\n| --- | --- |\n| I | 75% |\n| III | 80% |\nI must submit."
    assert extract_roman_context_integers(table_text) == {1, 3}

    prose_only = "I must submit the form before Friday."
    assert extract_roman_context_integers(prose_only) == set()


def test_ungrounded_number_verifier_accepts_matching_roman_and_blocks_mismatches() -> None:
    """'Semester 3' is grounded by '| III | 75% |', while wrong semesters or counts stay blocked."""
    table_chunk = _chunk("| Semester | Min Attendance |\n| --- | --- |\n| III | 75% |")

    # Valid Arabic label matching Roman cell in table.
    assert (
        _extract_ungrounded_numbers("For Semester 3, attendance is 75% [SOURCE 1].", [table_chunk])
        == []
    )
    # Wrong semester number must still be rejected.
    assert _extract_ungrounded_numbers(
        "For Semester 4, attendance is 75% [SOURCE 1].", [table_chunk]
    ) == ["4"]
    # Wrong percentage must still be rejected.
    assert _extract_ungrounded_numbers(
        "For Semester 3, attendance is 80% [SOURCE 1].", [table_chunk]
    ) == ["80%"]
    # Non-label count ('3 credits') must NOT be grounded by Roman 'III'.
    assert _extract_ungrounded_numbers(
        "You need 3 credits [SOURCE 1].", [table_chunk]
    ) == ["3"]
    # Percentage matching numeral digit ('3%') must NOT be grounded by Roman 'III'.
    assert _extract_ungrounded_numbers(
        "The penalty is 3% [SOURCE 1].", [table_chunk]
    ) == ["3%"]


def test_ask_endpoint_allows_arabic_answer_from_roman_table_chunk(tmp_path: Path) -> None:
    """End-to-end QA allows 'Semester 3' when cited table evidence contains 'Semester III'."""
    settings = Settings(
        _env_file=None,
        app_env="test",
        sqlite_db_path=str(tmp_path / "app.db"),
        upload_dir=str(tmp_path / "uploads"),
        job_artifacts_dir=str(tmp_path / "jobs"),
        neo4j_password="",
    )
    app = create_app(settings=settings)
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app)

    table_chunk = _chunk("| Semester | Late Fee |\n| --- | --- |\n| III | 500 INR |")

    with (
        patch("app.services.qa.embed_texts", new=AsyncMock(return_value=[[0.01] * 768])),
        patch("app.services.qa.hybrid_search_active_chunks", new=AsyncMock(return_value=[table_chunk])),
        patch(
            "app.services.qa.chat_completion",
            new=AsyncMock(return_value="For Semester 3, the late fee is 500 INR [SOURCE 1]."),
        ),
    ):
        res = client.post("/api/v1/ask", json={"question": "What is the late fee for semester 3?"})

    assert res.status_code == 200
    body = res.json()
    assert body["abstained"] is False
    assert "Semester 3" in body["answer"]
    assert "500 INR" in body["answer"]
    assert body["citations"][0]["page_number"] == 2
