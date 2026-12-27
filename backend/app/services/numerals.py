"""Context-aware Roman <-> Arabic numeral helpers for university policy tables and queries."""

import re

# Canonical Roman numeral mapping covering semesters, years, parts, units, and clauses (1..20).
INT_TO_ROMAN: dict[int, str] = {
    1: "I",
    2: "II",
    3: "III",
    4: "IV",
    5: "V",
    6: "VI",
    7: "VII",
    8: "VIII",
    9: "IX",
    10: "X",
    11: "XI",
    12: "XII",
    13: "XIII",
    14: "XIV",
    15: "XV",
    16: "XVI",
    17: "XVII",
    18: "XVIII",
    19: "XIX",
    20: "XX",
}

ROMAN_TO_INT: dict[str, int] = {roman: num for num, roman in INT_TO_ROMAN.items()}

# Academic/policy label nouns that pair with ordinal Roman or Arabic numerals.
# Deliberately excludes quantity nouns like "credits", "days", "marks", or "hours".
_CUE_WORDS = (
    r"(?:semesters?|sems?|trimesters?|quarters?|years?|yrs?|parts?|units?|modules?|"
    r"terms?|papers?|sections?|secs?|clauses?|chapters?|phases?|stages?|tiers?|"
    r"levels?|grades?|classes?|groups?|regulations?|regs?|schedules?|annexures?|"
    r"appendi(?:x|ces)|volumes?|vols?|sets?|series|tables?|batch(?:es)?|options?|"
    r"categor(?:y|ies)|types?)"
)

_ROMAN_TOKEN = r"(?:XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|X|IX|VIII|VII|VI|V|IV|III|II|I)"
_ROMAN_MULTI_TOKEN = r"(?:XX|XIX|XVIII|XVII|XVI|XV|XIV|XIII|XII|XI|IX|VIII|VII|VI|IV|III|II)"
_ARABIC_TOKEN = r"(?:20|1[0-9]|[1-9])"

# Query & evidence patterns: "<cue> 3", "<cue> III", "<cue> No. 3", "3rd <cue>", "III <cue>".
_CUE_BEFORE_RE = re.compile(
    rf"\b{_CUE_WORDS}(?:\s+(?:no\.?|number|#))?[-_.\s]+"
    rf"(?P<val>{_ARABIC_TOKEN}|{_ROMAN_TOKEN})\b",
    re.IGNORECASE,
)
_VALUE_BEFORE_CUE_RE = re.compile(
    rf"\b(?P<val>{_ARABIC_TOKEN}(?:st|nd|rd|th)?|{_ROMAN_TOKEN})[-_.\s]+{_CUE_WORDS}\b",
    re.IGNORECASE,
)

# Evidence-only patterns: standalone Markdown table cell "| III |" / "| I |" and
# unambiguous multi-letter uppercase Roman numerals like "II", "III", "IV", "VI".."XX".
_TABLE_CELL_ROMAN_RE = re.compile(rf"(?:\||^)[ \t]*(?P<roman>{_ROMAN_TOKEN})[ \t]*(?=\|)", re.MULTILINE)
_STANDALONE_UPPER_ROMAN_RE = re.compile(rf"\b(?P<roman>{_ROMAN_MULTI_TOKEN})\b")

# Answer-span cue patterns used to verify bare Arabic integers grounded by Roman numerals.
_ANSWER_PRECEDED_BY_CUE_RE = re.compile(
    rf"\b{_CUE_WORDS}(?:\s+(?:no\.?|number|#))?[-_.\s]+"
    rf"(?:{_ARABIC_TOKEN}\s*(?:,|and|&|to|-)\s*)*$",
    re.IGNORECASE,
)
_ANSWER_FOLLOWED_BY_CUE_RE = re.compile(
    rf"^(?:st|nd|rd|th)?[-_.\s]+{_CUE_WORDS}\b",
    re.IGNORECASE,
)


def _pair_from_token(raw_val: str) -> tuple[str, str] | None:
    """Convert a matched Arabic or Roman token (1..20) into `(arabic_str, roman_str)`."""
    cleaned = raw_val.strip()
    lower = cleaned.lower()
    for suffix in ("st", "nd", "rd", "th"):
        if lower.endswith(suffix) and lower[: -len(suffix)].isdigit():
            cleaned = lower[: -len(suffix)]
            break

    if cleaned.isdigit():
        num = int(cleaned)
        roman = INT_TO_ROMAN.get(num)
        return (str(num), roman) if roman else None

    roman_upper = cleaned.upper()
    num = ROMAN_TO_INT.get(roman_upper)
    return (str(num), roman_upper) if num is not None else None


def expand_contextual_numeral_equivalents(text: str) -> list[str]:
    """Return Arabic and Roman equivalents for contextual numerals in a student question.

    Examples:
      - "What is the attendance for Semester 3?" -> ["3", "III"]
      - "Fee for 2nd year students" -> ["2", "II"]
      - "Part IV exam rules" -> ["4", "IV"]
      - "What did I miss?" -> [] (pronoun "I" is never treated as 1)
    """
    result: list[str] = []
    seen: set[str] = set()

    matches = sorted(
        [*_CUE_BEFORE_RE.finditer(text), *_VALUE_BEFORE_CUE_RE.finditer(text)],
        key=lambda m: m.start("val"),
    )
    for match in matches:
        pair = _pair_from_token(match.group("val"))
        if not pair:
            continue
        for token in pair:
            key = token.lower()
            if key not in seen:
                seen.add(key)
                result.append(token)
    return result


def extract_roman_context_integers(evidence_text: str) -> set[int]:
    """Extract integer equivalents (1..20) for Roman numerals present in cited evidence.

    Accepts:
      - Cue-paired Roman numerals (e.g., "Semester III", "Part I", "III Semester")
      - Uppercase Roman numerals in Markdown table cells (e.g., "| I |", "| III |")
      - Standalone multi-letter uppercase Roman numerals (II..XX)
    Never treats the standalone English pronoun "I" in prose as integer 1.
    """
    found: set[int] = set()

    for match in (*_CUE_BEFORE_RE.finditer(evidence_text), *_VALUE_BEFORE_CUE_RE.finditer(evidence_text)):
        raw_val = match.group("val")
        if raw_val.isdigit():
            continue
        num = ROMAN_TO_INT.get(raw_val.upper())
        if num is not None:
            found.add(num)

    for match in _TABLE_CELL_ROMAN_RE.finditer(evidence_text):
        num = ROMAN_TO_INT.get(match.group("roman"))
        if num is not None:
            found.add(num)

    for match in _STANDALONE_UPPER_ROMAN_RE.finditer(evidence_text):
        num = ROMAN_TO_INT.get(match.group("roman"))
        if num is not None:
            found.add(num)

    return found


def has_numeral_cue_around_span(text: str, start: int, end: int) -> bool:
    """Return True if the integer at `text[start:end]` is labelled by an academic/policy cue."""
    before = text[max(0, start - 48) : start]
    after = text[end : min(len(text), end + 32)]
    return bool(
        _ANSWER_PRECEDED_BY_CUE_RE.search(before)
        or _ANSWER_FOLLOWED_BY_CUE_RE.search(after)
    )
