"""PDF validation, safe storage, OCR fallback, header/footer cleaning, and table-aware chunking."""

import asyncio
from dataclasses import asdict, dataclass
from datetime import date
import hashlib
import logging
import math
from pathlib import Path
import re
import uuid

from fastapi import UploadFile
from PIL import Image
import pymupdf

from app.core.config import Settings
from app.core.errors import AppError
from app.services.ocr import ocr_pil_image, resolve_tesseract_cmd

logger = logging.getLogger(__name__)

_READ_CHUNK_BYTES = 64 * 1024
_MIN_DIGITAL_PAGE_CHARS = 20
_MAX_OCR_PIXELS = 16_000_000
_VERSION_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_CATEGORY_RE = re.compile(r"^[A-Za-z0-9 _-]{1,48}$")
_ACADEMIC_YEAR_RE = re.compile(r"^(?:ALL|\d{4}(?:-\d{2,4})?)$", re.IGNORECASE)
_PROGRAM_TOKEN_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,32}$")


@dataclass(frozen=True)
class ExtractedPage:
    """Extracted prose and intact tables for a single 1-based PDF page."""

    page_number: int
    prose_text: str
    tables_markdown: list[str]
    used_ocr: bool
    ocr_confidence: float | None
    low_confidence: bool


@dataclass(frozen=True)
class PreparedChunk:
    """Chunk ready for embedding and idempotent Neo4j MERGE storage."""

    chunk_id: str
    page_number: int
    chunk_index: int
    chunk_type: str
    text: str
    text_hash: str


def validate_upload_metadata(
    *,
    original_filename: str | None,
    title: str | None,
    version_label: str,
    category: str,
) -> tuple[str, str, str, str]:
    """Validate and sanitize upload metadata fields."""
    clean_version = version_label.strip() or "v1"
    if not _VERSION_LABEL_RE.match(clean_version):
        raise AppError(
            status_code=422,
            code="INVALID_VERSION_LABEL",
            message="version_label may contain only letters, digits, '.', '_', and '-' (max 32 chars).",
        )

    clean_category = (category.strip().lower().replace(" ", "_") or "general")
    if not _CATEGORY_RE.match(clean_category):
        raise AppError(
            status_code=422,
            code="INVALID_CATEGORY",
            message="category may contain only letters, digits, spaces, '_', and '-' (max 48 chars).",
        )

    safe_original_name = Path(original_filename or "document.pdf").name[:120]
    doc_title = (title.strip() if title else "") or Path(safe_original_name).stem or "Untitled PDF"
    return safe_original_name, doc_title[:160], clean_version, clean_category


def validate_governance_metadata(
    *,
    effective_date: str | None = None,
    academic_year: str = "ALL",
    applicable_programs: str = "ALL",
) -> tuple[str, str, list[str]]:
    """Validate effective date (ISO YYYY-MM-DD), academic year, and program list."""
    if effective_date and effective_date.strip():
        try:
            clean_date = date.fromisoformat(effective_date.strip()).isoformat()
        except ValueError as exc:
            raise AppError(
                status_code=422,
                code="INVALID_EFFECTIVE_DATE",
                message="effective_date must be a valid ISO date (YYYY-MM-DD).",
            ) from exc
    else:
        clean_date = date.today().isoformat()

    clean_year = academic_year.strip() or "ALL"
    if not _ACADEMIC_YEAR_RE.match(clean_year):
        raise AppError(
            status_code=422,
            code="INVALID_ACADEMIC_YEAR",
            message="academic_year must be 'ALL' or a year like '2025-26' or '2026'.",
        )
    if clean_year.upper() == "ALL":
        clean_year = "ALL"

    raw_programs = [p.strip() for p in applicable_programs.split(",") if p.strip()]
    if not raw_programs:
        raw_programs = ["ALL"]
    for prog in raw_programs:
        if not _PROGRAM_TOKEN_RE.match(prog):
            raise AppError(
                status_code=422,
                code="INVALID_PROGRAM",
                message="Each applicable program must be 1-32 alphanumeric characters.",
            )
    normalized_programs = ["ALL"] if any(p.upper() == "ALL" for p in raw_programs) else raw_programs
    return clean_date, clean_year, normalized_programs


async def read_upload_with_size_limit(file: UploadFile, max_bytes: int) -> bytes:
    """Read an uploaded file in chunks and abort before exhausting server memory."""
    chunks: list[bytes] = []
    total_size = 0

    while True:
        block = await file.read(_READ_CHUNK_BYTES)
        if not block:
            break
        total_size += len(block)
        if total_size > max_bytes:
            raise AppError(
                status_code=413,
                code="FILE_TOO_LARGE",
                message=f"File exceeds the maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
            )
        chunks.append(block)

    return b"".join(chunks)


def validate_pdf_bytes_and_structure(file_bytes: bytes, *, max_pages: int = 250) -> int:
    """Verify real PDF signature, parseability, non-encryption, page count, and page cap."""
    if len(file_bytes) < 8:
        raise AppError(
            status_code=400,
            code="INVALID_FILE_TYPE",
            message="Uploaded file is empty or too small to be a valid PDF.",
        )
    if b"%PDF-" not in file_bytes[:1024]:
        raise AppError(
            status_code=400,
            code="INVALID_FILE_TYPE",
            message="Uploaded file is not a valid PDF (missing %PDF- header).",
        )

    try:
        doc = pymupdf.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:
        raise AppError(
            status_code=400,
            code="CORRUPTED_PDF",
            message="The uploaded PDF is corrupted or could not be parsed.",
        ) from exc

    try:
        if doc.needs_pass:
            raise AppError(
                status_code=422,
                code="ENCRYPTED_PDF",
                message="Password-protected or encrypted PDFs are not supported. Upload an unencrypted PDF.",
            )
        if doc.page_count == 0:
            raise AppError(
                status_code=422,
                code="EMPTY_PDF",
                message="The uploaded PDF contains zero pages.",
            )
        if doc.page_count > max_pages:
            raise AppError(
                status_code=422,
                code="TOO_MANY_PAGES",
                message=f"PDF has {doc.page_count} pages, exceeding the maximum allowed {max_pages} pages.",
            )
        return int(doc.page_count)
    finally:
        doc.close()


def save_pdf_safely(upload_dir: str, file_bytes: bytes) -> str:
    """Save uploaded PDF outside public folders using a server-generated UUID filename."""
    target_dir = Path(upload_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4()}.pdf"
    target_path = (target_dir / safe_name).resolve()
    if target_path.parent != target_dir.resolve():
        raise AppError(status_code=500, code="STORAGE_ERROR", message="Invalid upload path.")
    target_path.write_bytes(file_bytes)
    return safe_name


def read_stored_pdf_bytes(upload_dir: str, stored_filename: str) -> bytes:
    """Safely load a previously stored PDF from UPLOAD_DIR."""
    base = Path(upload_dir).resolve()
    target = (base / Path(stored_filename).name).resolve()
    if target.parent != base or not target.is_file():
        raise AppError(
            status_code=404,
            code="STORED_FILE_MISSING",
            message="Stored PDF file could not be found on disk.",
        )
    return target.read_bytes()


def _normalize_text_lines(raw_text: str) -> str:
    cleaned = raw_text.replace("\x00", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in cleaned.split("\n")]
    return "\n".join(line for line in lines if line)


def _format_table_as_markdown(rows: list[list[str | None]]) -> str:
    """Convert extracted PyMuPDF table cells into a clean Markdown pipe table.

    Forward-fills vertically merged continuation cells (`None`) in body rows so
    multi-row spans (Floor, Room Type, Date, Time) remain attached to every row.
    """
    if not rows:
        return ""

    max_cols = max((len(r) for r in rows), default=0)
    if max_cols == 0:
        return ""

    # Preserve None vs "" so only merged continuation cells (None) are forward-filled.
    padded_raw: list[list[str | None]] = [
        list(r) + [None] * (max_cols - len(r)) for r in rows
    ]
    cleaned_rows: list[list[str]] = []
    last_body_value: list[str] = [""] * max_cols

    for row_idx, raw_row in enumerate(padded_raw):
        row_has_own_text = any(
            cell is not None and " ".join(str(cell).split()) != "" for cell in raw_row
        )
        if not row_has_own_text:
            continue

        cleaned_row: list[str] = []
        for col_idx, cell in enumerate(raw_row):
            if cell is None:
                # Only fill merged continuation cells in body rows (never headers).
                value = last_body_value[col_idx] if row_idx > 0 else ""
            else:
                value = " ".join(str(cell).split()).replace("|", "/")
                if row_idx > 0 and value:
                    last_body_value[col_idx] = value
            cleaned_row.append(value)
        cleaned_rows.append(cleaned_row)

    if not cleaned_rows:
        return ""

    non_empty_col_indices = [
        col_idx
        for col_idx in range(max_cols)
        if any(row[col_idx] for row in cleaned_rows)
    ]
    if not non_empty_col_indices:
        return ""

    compact_rows = [
        [row[col_idx] for col_idx in non_empty_col_indices]
        for row in cleaned_rows
        if any(row[col_idx] for col_idx in non_empty_col_indices)
    ]
    if not compact_rows:
        return ""

    header = compact_rows[0]
    separator = ["---"] * len(header)
    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(separator) + " |",
    ]
    for data_row in compact_rows[1:]:
        md_lines.append("| " + " | ".join(data_row) + " |")
    return "\n".join(md_lines)


def _extract_digital_prose_and_tables(page: pymupdf.Page) -> tuple[str, list[str]]:
    """Extract digital text while keeping detected tables separate as Markdown blocks."""
    tables_markdown: list[str] = []
    table_rects: list[pymupdf.Rect] = []

    try:
        found_tables = page.find_tables()
        for tab in getattr(found_tables, "tables", []):
            md = _format_table_as_markdown(tab.extract())
            if md:
                tables_markdown.append(md)
                table_rects.append(pymupdf.Rect(tab.bbox))
    except Exception as exc:
        logger.debug("Table detection skipped on page: %s", type(exc).__name__)

    if not table_rects:
        return _normalize_text_lines(page.get_text("text")), []

    blocks = page.get_text("blocks")
    prose_parts: list[str] = []
    for block in blocks:
        x0, y0, x1, y1, block_text, _block_no, block_type = block
        if block_type != 0:
            continue
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        inside_table = any(
            rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1
            for rect in table_rects
        )
        if not inside_table:
            normalized = _normalize_text_lines(str(block_text))
            if normalized:
                prose_parts.append(normalized)

    return "\n".join(prose_parts), tables_markdown


async def extract_document_pages(
    file_bytes: bytes, settings: Settings
) -> tuple[int, list[ExtractedPage]]:
    """Extract text & tables per page, running Tesseract OCR on pages without selectable text."""
    page_count = validate_pdf_bytes_and_structure(file_bytes, max_pages=settings.max_pdf_pages)
    doc = pymupdf.open(stream=file_bytes, filetype="pdf")
    tesseract_cmd: str | None = None
    extracted: list[ExtractedPage] = []
    total_chars = 0

    try:
        for idx in range(page_count):
            page = doc[idx]
            page_number = idx + 1
            prose_text, tables_md = _extract_digital_prose_and_tables(page)
            digital_len = len("".join(prose_text.split())) + sum(
                len("".join(t.split())) for t in tables_md
            )

            if digital_len >= _MIN_DIGITAL_PAGE_CHARS:
                total_chars += digital_len
                extracted.append(
                    ExtractedPage(
                        page_number=page_number,
                        prose_text=prose_text,
                        tables_markdown=tables_md,
                        used_ocr=False,
                        ocr_confidence=None,
                        low_confidence=False,
                    )
                )
                continue

            if tesseract_cmd is None:
                tesseract_cmd = resolve_tesseract_cmd(settings.tesseract_cmd)
                if tesseract_cmd is None:
                    raise AppError(
                        status_code=503,
                        code="OCR_UNAVAILABLE",
                        message=(
                            "Scanned PDF page detected, but Tesseract OCR is not installed "
                            "or TESSERACT_CMD is invalid."
                        ),
                    )

            # Guard against huge MediaBox decompression bombs by capping total rendered OCR pixels.
            zoom = float(settings.ocr_dpi) / 72.0
            est_width = max(page.rect.width, 1.0) * zoom
            est_height = max(page.rect.height, 1.0) * zoom
            est_pixels = est_width * est_height
            if est_pixels > _MAX_OCR_PIXELS:
                zoom *= math.sqrt(_MAX_OCR_PIXELS / est_pixels)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            pil_image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            ocr_result = await asyncio.to_thread(
                ocr_pil_image,
                pil_image,
                tesseract_cmd=tesseract_cmd,
                confidence_threshold=settings.ocr_confidence_threshold,
            )

            normalized_ocr = _normalize_text_lines(ocr_result.text)
            if normalized_ocr:
                total_chars += len(normalized_ocr)
                extracted.append(
                    ExtractedPage(
                        page_number=page_number,
                        prose_text=normalized_ocr,
                        tables_markdown=[],
                        used_ocr=True,
                        ocr_confidence=ocr_result.mean_confidence,
                        low_confidence=ocr_result.low_confidence,
                    )
                )
    finally:
        doc.close()

    if total_chars == 0:
        raise AppError(
            status_code=422,
            code="EMPTY_PDF",
            message="No selectable or OCR-readable text was found in this PDF.",
        )

    return page_count, extracted


def _normalize_header_footer_key(line: str) -> str:
    """Normalize variable digits (like page numbers) when detecting repeated headers/footers."""
    return re.sub(r"\d+", "#", " ".join(line.lower().split()))


def strip_repeated_headers_and_footers(pages: list[ExtractedPage]) -> list[ExtractedPage]:
    """Remove boilerplate lines repeated at top/bottom across 3+ pages before chunking."""
    if len(pages) < 3:
        return pages

    threshold = max(3, int(len(pages) * 0.5))
    header_counts: dict[str, int] = {}
    footer_counts: dict[str, int] = {}

    split_lines_per_page: list[list[str]] = []
    for p in pages:
        lines = [line for line in p.prose_text.split("\n") if line.strip()]
        split_lines_per_page.append(lines)
        for top_line in lines[:2]:
            key = _normalize_header_footer_key(top_line)
            if len(key) >= 4:
                header_counts[key] = header_counts.get(key, 0) + 1
        for bottom_line in lines[-2:]:
            key = _normalize_header_footer_key(bottom_line)
            if len(key) >= 4:
                footer_counts[key] = footer_counts.get(key, 0) + 1

    repeated_headers = {k for k, cnt in header_counts.items() if cnt >= threshold}
    repeated_footers = {k for k, cnt in footer_counts.items() if cnt >= threshold}

    if not repeated_headers and not repeated_footers:
        return pages

    cleaned_pages: list[ExtractedPage] = []
    for page, lines in zip(pages, split_lines_per_page, strict=True):
        start_idx = 0
        end_idx = len(lines)
        while start_idx < min(2, end_idx):
            if _normalize_header_footer_key(lines[start_idx]) in repeated_headers:
                start_idx += 1
            else:
                break
        while end_idx > start_idx and (len(lines) - end_idx) < 2:
            if _normalize_header_footer_key(lines[end_idx - 1]) in repeated_footers:
                end_idx -= 1
            else:
                break

        cleaned_prose = "\n".join(lines[start_idx:end_idx]).strip()
        cleaned_pages.append(
            ExtractedPage(
                page_number=page.page_number,
                prose_text=cleaned_prose,
                tables_markdown=page.tables_markdown,
                used_ocr=page.used_ocr,
                ocr_confidence=page.ocr_confidence,
                low_confidence=page.low_confidence,
            )
        )
    return cleaned_pages


def chunk_page_text(
    text: str,
    *,
    chunk_size: int,
    overlap: int,
) -> list[str]:
    """Split a page's prose into overlapping character chunks at clean boundaries."""
    if not text:
        return []
    if len(text) <= chunk_size:
        return [text]

    step_floor = max(chunk_size // 3, 100)
    chunks: list[str] = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = min(start + chunk_size, text_len)
        if end < text_len:
            newline_pos = text.rfind("\n", start + step_floor, end)
            space_pos = text.rfind(" ", start + step_floor, end)
            split_pos = max(newline_pos, space_pos)
            if split_pos > start:
                end = split_pos

        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= text_len:
            break
        start = max(end - overlap, start + 1)

    return chunks


def _chunk_table_markdown(table_md: str, max_table_chars: int) -> list[str]:
    """Keep a table as one intact chunk whenever possible; split by rows preserving header if huge."""
    if len(table_md) <= max_table_chars:
        return [table_md]

    lines = table_md.split("\n")
    if len(lines) <= 3:
        return [table_md]

    header_block = "\n".join(lines[:2])
    body_rows = lines[2:]
    pieces: list[str] = []
    current_lines = [header_block]

    for row in body_rows:
        candidate = "\n".join([*current_lines, row])
        if len(candidate) > max_table_chars and len(current_lines) > 1:
            pieces.append("\n".join(current_lines))
            current_lines = [header_block, row]
        else:
            current_lines.append(row)

    if len(current_lines) > 1:
        pieces.append("\n".join(current_lines))
    return pieces


_NOTE_START_RE = re.compile(r"^(?:notes?\b[:\s-]?|\d+[.)]\s+)", re.IGNORECASE)


def _extract_page_heading_prefix(
    prose_text: str, *, max_lines: int = 5, max_chars: int = 320
) -> str:
    """Extract short page heading lines (before NOTE/footnote blocks) to label table chunks."""
    heading_lines: list[str] = []
    total_chars = 0
    for raw_line in prose_text.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _NOTE_START_RE.match(line):
            break
        if len(line) > 100:
            break
        next_len = total_chars + len(line) + (1 if heading_lines else 0)
        if len(heading_lines) >= max_lines or next_len > max_chars:
            break
        heading_lines.append(line)
        total_chars = next_len
    return "\n".join(heading_lines)


def build_document_chunks(
    pages: list[ExtractedPage],
    *,
    version_id: str,
    settings: Settings,
) -> list[PreparedChunk]:
    """Build deterministic prose and intact-table chunks preserving 1-based page numbers."""
    prepared: list[PreparedChunk] = []

    for page in pages:
        chunk_idx = 0
        heading_prefix = (
            _extract_page_heading_prefix(page.prose_text) if page.tables_markdown else ""
        )
        prefix_block = f"{heading_prefix}\n\n" if heading_prefix else ""
        table_budget = max(settings.max_table_chunk_chars - len(prefix_block), 400)

        for table_md in page.tables_markdown:
            for piece in _chunk_table_markdown(table_md, table_budget):
                full_piece = f"{prefix_block}{piece}"
                text_hash = hashlib.sha256(full_piece.encode("utf-8")).hexdigest()[:16]
                chunk_id = f"{version_id}:p{page.page_number}:c{chunk_idx}:{text_hash}"
                prepared.append(
                    PreparedChunk(
                        chunk_id=chunk_id,
                        page_number=page.page_number,
                        chunk_index=chunk_idx,
                        chunk_type="table",
                        text=full_piece,
                        text_hash=text_hash,
                    )
                )
                chunk_idx += 1

        for piece in chunk_page_text(
            page.prose_text,
            chunk_size=settings.chunk_size_chars,
            overlap=settings.chunk_overlap_chars,
        ):
            text_hash = hashlib.sha256(piece.encode("utf-8")).hexdigest()[:16]
            chunk_id = f"{version_id}:p{page.page_number}:c{chunk_idx}:{text_hash}"
            prepared.append(
                PreparedChunk(
                    chunk_id=chunk_id,
                    page_number=page.page_number,
                    chunk_index=chunk_idx,
                    chunk_type="prose",
                    text=piece,
                    text_hash=text_hash,
                )
            )
            chunk_idx += 1

    return prepared


def serialize_extracted_pages(pages: list[ExtractedPage]) -> list[dict]:
    """Serialize ExtractedPage dataclasses for SQLite/JSON checkpoints."""
    return [asdict(page) for page in pages]


def deserialize_extracted_pages(items: list[dict]) -> list[ExtractedPage]:
    """Rehydrate ExtractedPage dataclasses from a checkpoint JSON list."""
    return [ExtractedPage(**item) for item in items]
