"""Synthetic unit tests for merged-cell table filling, heading attachment, and synonym expansion."""

from app.core.config import Settings
from app.db.neo4j_repo import build_safe_lucene_query
from app.services.pdf_ingest import (
    ExtractedPage,
    _extract_page_heading_prefix,
    _format_table_as_markdown,
    build_document_chunks,
)


def test_format_table_forward_fills_merged_none_cells_only() -> None:
    """Vertically merged continuation cells (None) inherit prior values; unmerged '' stays blank."""
    rows = [
        ["Sl.No", "Floor", "Room Type", "Room Nos.", "Beds", "Year", "Date"],
        ["1", "Ground", "Attached", "101 - 105", "3", "IV", "10.05.2026"],
        [None, None, "Non-Attached", "106 - 110", "4", "IV", None],
        [None, None, None, "111 - 115", "", "IV", None],
        ["2", "1st", "Attached", "201 - 205", "3", "III", "11.05.2026"],
    ]

    md = _format_table_as_markdown(rows)
    lines = md.split("\n")

    assert lines[0] == "| Sl.No | Floor | Room Type | Room Nos. | Beds | Year | Date |"
    # Row 2 inherits Sl.No, Floor, Date from row 1.
    assert lines[3] == "| 1 | Ground | Non-Attached | 106 - 110 | 4 | IV | 10.05.2026 |"
    # Row 3 inherits merged None cells, while unmerged "" Beds cell stays blank.
    assert lines[4] == "| 1 | Ground | Non-Attached | 111 - 115 |  | IV | 10.05.2026 |"
    # Row 4 resets cleanly with new Sl.No, Floor, Room Type, Date.
    assert lines[5] == "| 2 | 1st | Attached | 201 - 205 | 3 | III | 11.05.2026 |"


def test_format_table_skips_blank_rows_and_preserves_header_none() -> None:
    """Empty separator rows are skipped and None in the header row is never forward-filled."""
    rows = [
        ["Category", None, "Amount"],
        [None, None, None],
        ["Hostel A", "Attached", "500 INR"],
        [None, "Non-Attached", "300 INR"],
    ]
    md = _format_table_as_markdown(rows)
    lines = md.split("\n")
    assert lines[0] == "| Category |  | Amount |"
    assert lines[2] == "| Hostel A | Attached | 500 INR |"
    assert lines[3] == "| Hostel A | Non-Attached | 300 INR |"


def test_extract_page_heading_prefix_stops_before_notes() -> None:
    """Heading extractor captures short title lines and stops at NOTE/footnote blocks."""
    prose = (
        "OFFICE OF RESIDENCE\n"
        "SYNTHETIC ROOM BOOKING 2026\n"
        "SAMPLE LADIES BLOCK A\n"
        "NOTE:\n"
        "1. First year students only on floor 2."
    )
    prefix = _extract_page_heading_prefix(prose)
    assert prefix == (
        "OFFICE OF RESIDENCE\n"
        "SYNTHETIC ROOM BOOKING 2026\n"
        "SAMPLE LADIES BLOCK A"
    )
    assert "NOTE:" not in prefix
    assert "First year" not in prefix


def test_build_document_chunks_attaches_heading_to_table_chunks() -> None:
    """Every table chunk receives its page heading so retrieval knows which block/hostel it is."""
    settings = Settings(_env_file=None, neo4j_password="")
    page = ExtractedPage(
        page_number=1,
        prose_text=(
            "OFFICE OF RESIDENCE\n"
            "SAMPLE LADIES BLOCK A\n"
            "NOTE:\n"
            "1. Bring ID card."
        ),
        tables_markdown=["| Floor | Year |\n| --- | --- |\n| 1st | III |"],
        used_ocr=False,
        ocr_confidence=None,
        low_confidence=False,
    )

    chunks = build_document_chunks([page], version_id="doc:v1", settings=settings)
    table_chunks = [c for c in chunks if c.chunk_type == "table"]
    prose_chunks = [c for c in chunks if c.chunk_type == "prose"]

    assert len(table_chunks) == 1
    assert "SAMPLE LADIES BLOCK A" in table_chunks[0].text
    assert "| 1st | III |" in table_chunks[0].text
    assert "NOTE:" not in table_chunks[0].text
    assert len(prose_chunks) == 1
    assert "Bring ID card." in prose_chunks[0].text


def test_build_safe_lucene_query_expands_hostel_synonyms_and_numerals() -> None:
    """Common wording differences ('girls'/'ladies', 'vacant'/'pending') combine with numerals."""
    q_girls = build_safe_lucene_query("hostel for 3rd year girls")
    terms_girls = q_girls.split(" OR ")
    assert "3" in terms_girls
    assert "III" in terms_girls
    assert "ladies" in terms_girls
    assert "residence" in terms_girls

    q_vacant = build_safe_lucene_query("vacant rooms for 3 year students")
    terms_vacant = q_vacant.split(" OR ")
    assert "3" in terms_vacant
    assert "III" in terms_vacant
    assert "pending" in terms_vacant
    assert "booking" in terms_vacant
