"""Local Tesseract OCR wrapper for scanned PDF pages with word confidence scoring."""

from dataclasses import dataclass
from pathlib import Path
import shutil

from PIL import Image
import pytesseract
from pytesseract import Output

from app.core.errors import AppError

_WINDOWS_TESSERACT_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)


@dataclass(frozen=True)
class OcrPageResult:
    """Text and word-level confidence summary produced from one scanned PDF page."""

    text: str
    mean_confidence: float
    word_count: int
    low_confidence: bool


def resolve_tesseract_cmd(configured_cmd: str = "") -> str | None:
    """Locate the Tesseract executable from explicit config, PATH, or standard Windows paths."""
    cleaned = configured_cmd.strip()
    if cleaned:
        if Path(cleaned).is_file():
            return cleaned
        found = shutil.which(cleaned)
        if found:
            return found
        return None

    on_path = shutil.which("tesseract")
    if on_path:
        return on_path

    for candidate in _WINDOWS_TESSERACT_CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    return None


def ocr_pil_image(
    image: Image.Image,
    *,
    tesseract_cmd: str,
    confidence_threshold: float,
) -> OcrPageResult:
    """Run Tesseract OCR on a PIL image and compute line text plus mean word confidence."""
    if not tesseract_cmd or not Path(tesseract_cmd).is_file() and not shutil.which(tesseract_cmd):
        raise AppError(
            status_code=503,
            code="OCR_UNAVAILABLE",
            message="Tesseract OCR binary is missing or misconfigured.",
        )

    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
    data = pytesseract.image_to_data(image, lang="eng", output_type=Output.DICT)

    # Reassemble words into lines using Tesseract's block/paragraph/line hierarchy.
    lines_map: dict[tuple[int, int, int], list[str]] = {}
    confidences: list[float] = []

    n_items = len(data.get("text", []))
    for idx in range(n_items):
        word = str(data["text"][idx]).strip()
        if not word:
            continue

        raw_conf = data["conf"][idx]
        try:
            conf_val = float(raw_conf)
        except (TypeError, ValueError):
            conf_val = -1.0

        if conf_val >= 0:
            confidences.append(conf_val)

        line_key = (
            int(data["block_num"][idx]),
            int(data["par_num"][idx]),
            int(data["line_num"][idx]),
        )
        lines_map.setdefault(line_key, []).append(word)

    reconstructed_lines = [" ".join(words) for words in lines_map.values() if words]
    full_text = "\n".join(reconstructed_lines).strip()

    mean_conf = round(sum(confidences) / len(confidences), 2) if confidences else 0.0
    low_conf = (not full_text) or (mean_conf < confidence_threshold)

    return OcrPageResult(
        text=full_text,
        mean_confidence=mean_conf,
        word_count=len(confidences),
        low_confidence=low_conf,
    )
