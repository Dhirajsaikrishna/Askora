"""Structured LLM graph extraction, canonical entity resolution, and grounding validation.

Entity Resolution Rule (Adjustment 2):
  Every extracted entity maps to a deterministic `entity_id`:
  - `Program` is normalized across aliases (`btech` -> `b.tech`) and scoped globally
    (`program:<slug>`) so cross-version program links share one node.
  - `Rule`, `AttendanceRequirement`, `Fee`, and `Deadline` are scoped by `version_id`
    and keyed by `(entity_type, canonical_key)` so different document versions never
    collide, while identical rules mentioned across multiple chunks of the same
    version resolve to ONE node with multiple `SUPPORTED_BY` provenance links.

Label Consistency Rule:
  Any extracted `Rule` or `AttendanceRequirement` mentioning attendance alongside a
  percentage is deterministically normalized to `AttendanceRequirement` before
  computing `canonical_key` and `entity_id` so inconsistent LLM labels cannot split
  one rule into two nodes.

Cross-Chunk Relationship Rule (Adjustment 3):
  - If a relationship's `evidence_quote` is grounded in `source_chunk_id` AND
    explicitly mentions identifying terms/numbers for BOTH source and target
    entities, it is tagged `extraction_type = "extracted"`, `review_status = "approved"`.
  - If endpoints span chunks and the quote only grounds one endpoint, it is tagged
    `extraction_type = "inferred"`, `review_status = "pending_review"` (excluded
    from student retrieval until admin review).
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import hashlib
import logging
import re
import time
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from app.core.config import Settings
from app.core.errors import AppError
from app.services.ollama_client import chat_completion

logger = logging.getLogger(__name__)

ALLOWED_NODE_LABELS = frozenset(
    {"Rule", "AttendanceRequirement", "Fee", "Deadline", "Program"}
)
ALLOWED_REL_TYPES = frozenset(
    {"APPLIES_TO", "HAS_DEADLINE", "REQUIRES", "AFFECTS"}
)

_NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?%?")
_PERCENT_RE = re.compile(r"(?:\b\d+(?:\.\d+)?\s*%|\bpercent\b|\bpercentage\b)", re.IGNORECASE)
_WORD_RE = re.compile(r"[A-Za-z0-9]{3,}")

# Cheap pre-filter patterns: skip boilerplate/TOC chunks with zero policy signals.
_PREFILTER_SIGNAL_RE = re.compile(
    r"(?:\d|%|\b(?:inr|rs|rupees|usd|jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    r"january|february|march|april|june|july|august|september|october|november|december|"
    r"must|shall|required|require|minimum|maximum|eligible|eligibility|allowed|prohibited|"
    r"condonation|deadline|due|fee|fine|exempt|exemption|unless|penalty|detained|attendance|"
    r"rule|policy|exception|supplementary)\b|[₹$])",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "that",
        "this",
        "with",
        "from",
        "have",
        "has",
        "may",
        "can",
        "must",
        "not",
        "all",
        "per",
        "rule",
        "policy",
        "regulation",
        "requirement",
    }
)


class ExtractedEntityDraft(BaseModel):
    """Schema requested from Ollama for a single domain entity."""

    entity_type: Literal["Rule", "AttendanceRequirement", "Fee", "Deadline", "Program"]
    name: str = Field(min_length=2, max_length=100)
    summary: str = Field(min_length=2, max_length=120)
    key_value: str = Field(default="", max_length=60)
    evidence_quote: str = Field(min_length=4, max_length=160)


class ExtractedRelationDraft(BaseModel):
    """Schema requested from Ollama for a single relationship between entities."""

    source_name: str = Field(min_length=2, max_length=100)
    relation_type: Literal["APPLIES_TO", "HAS_DEADLINE", "REQUIRES", "AFFECTS"]
    target_name: str = Field(min_length=2, max_length=100)
    evidence_quote: str = Field(min_length=4, max_length=160)


class ChunkGraphExtraction(BaseModel):
    """Top-level structured JSON schema passed to Ollama /api/chat `format`."""

    entities: list[ExtractedEntityDraft] = Field(default_factory=list, max_length=5)
    relations: list[ExtractedRelationDraft] = Field(default_factory=list, max_length=5)


@dataclass(frozen=True)
class ProvenanceRef:
    """Exact source chunk, page number, and quote backing a node or relationship."""

    chunk_id: str
    page_number: int
    evidence_quote: str


@dataclass
class ResolvedEntity:
    """Validated, deduplicated entity node ready for Neo4j MERGE."""

    entity_id: str
    entity_type: str
    canonical_key: str
    name: str
    summary: str
    key_value: str
    doc_id: str
    version_id: str
    extraction_type: str  # "extracted"
    review_status: str  # "approved"
    supported_by: list[ProvenanceRef] = field(default_factory=list)


@dataclass(frozen=True)
class ResolvedRelation:
    """Validated relationship with full provenance and extraction/inference classification."""

    rel_id: str
    source_entity_id: str
    source_label: str
    relation_type: str
    target_entity_id: str
    target_label: str
    doc_id: str
    version_id: str
    source_chunk_id: str
    page_number: int
    evidence_quote: str
    extraction_type: str  # "extracted" | "inferred"
    review_status: str  # "approved" | "pending_review"


@dataclass(frozen=True)
class DocumentGraphPayload:
    """Aggregated validated graph for one DocumentVersion plus extraction metrics."""

    entities: list[ResolvedEntity]
    relations: list[ResolvedRelation]
    warnings: list[str]
    chunks_total: int = 0
    chunks_skipped: int = 0
    chunks_extracted: int = 0
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict:
        """Serialize for JSON checkpointing in data/jobs/<job_id>/graphed.json."""
        return {
            "entities": [
                {
                    **asdict(ent),
                    "supported_by": [asdict(ref) for ref in ent.supported_by],
                }
                for ent in self.entities
            ],
            "relations": [asdict(rel) for rel in self.relations],
            "warnings": list(self.warnings),
            "chunks_total": self.chunks_total,
            "chunks_skipped": self.chunks_skipped,
            "chunks_extracted": self.chunks_extracted,
            "elapsed_seconds": self.elapsed_seconds,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> "DocumentGraphPayload":
        """Rehydrate from checkpoint JSON."""
        entities = [
            ResolvedEntity(
                entity_id=item["entity_id"],
                entity_type=item["entity_type"],
                canonical_key=item["canonical_key"],
                name=item["name"],
                summary=item["summary"],
                key_value=item["key_value"],
                doc_id=item["doc_id"],
                version_id=item["version_id"],
                extraction_type=item["extraction_type"],
                review_status=item["review_status"],
                supported_by=[ProvenanceRef(**ref) for ref in item["supported_by"]],
            )
            for item in payload.get("entities", [])
        ]
        relations = [
            ResolvedRelation(**item) for item in payload.get("relations", [])
        ]
        return cls(
            entities=entities,
            relations=relations,
            warnings=[str(w) for w in payload.get("warnings", [])],
            chunks_total=int(payload.get("chunks_total", 0)),
            chunks_skipped=int(payload.get("chunks_skipped", 0)),
            chunks_extracted=int(payload.get("chunks_extracted", 0)),
            elapsed_seconds=float(payload.get("elapsed_seconds", 0.0)),
        )


# Deliberately avoid concrete example values (such as specific degree lists or rupee amounts)
# because small 3B models can echo prompt examples into JSON output.
_EXTRACTION_SYSTEM_PROMPT = """You extract factual university policy entities and relationships from ONE document chunk.
Allowed entity_type values:
- AttendanceRequirement: a numeric attendance percentage threshold or attendance condonation range stated in the chunk.
- Fee: a monetary fee, fine, or charge explicitly stated in the chunk.
- Deadline: a specific due date, closing date, or submission window explicitly stated in the chunk.
- Program: a specific academic degree or student category explicitly named in the chunk.
- Rule: a general academic, examination, eligibility, or exception rule stated in the chunk.

Allowed relation_type values:
- APPLIES_TO: connects an entity to a Program explicitly named in the chunk.
- HAS_DEADLINE: connects a Rule or Fee to a Deadline explicitly stated in the chunk.
- REQUIRES: connects a Rule to an AttendanceRequirement, Fee, or prerequisite Rule.
- AFFECTS: connects an exception or modifying Rule to another Rule, AttendanceRequirement, Fee, or Deadline.

Strict rules:
1. Extract ONLY facts explicitly present in the provided chunk text. Never copy instructions or invent values not in the chunk.
2. Every entity and relation MUST include an exact short `evidence_quote` (one clause, under 15 words) copied verbatim from the chunk text.
3. Keep `summary` under 12 words and extract at most 5 key entities and 5 relations per chunk.
4. Every `source_name` and `target_name` in `relations` must match an extracted entity `name` (or an entity already named in the quote).
5. If the chunk contains no policy facts, return empty lists.
"""


def should_extract_chunk(chunk_text: str) -> bool:
    """Cheap deterministic pre-filter to skip non-policy/boilerplate chunks before calling Ollama."""
    stripped = chunk_text.strip()
    if len(stripped) < 25:
        return False
    return _PREFILTER_SIGNAL_RE.search(stripped) is not None


def normalize_entity_label(draft: ExtractedEntityDraft) -> str:
    """Enforce deterministic entity_type assignment for attendance threshold facts."""
    if draft.entity_type in {"Rule", "AttendanceRequirement"}:
        combined = f"{draft.name} {draft.summary} {draft.key_value}".lower()
        if "attendance" in combined and _PERCENT_RE.search(combined):
            return "AttendanceRequirement"
    return draft.entity_type


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.lower().split())


def _content_tokens(text: str) -> set[str]:
    return {
        tok.lower()
        for tok in _WORD_RE.findall(text)
        if tok.lower() not in _STOPWORDS
    }


def _numeric_tokens(text: str) -> set[str]:
    return {tok.rstrip("%") for tok in _NUMBER_RE.findall(text)}


def _normalize_program_name(name: str) -> str:
    compact = re.sub(r"[^a-z0-9]+", "", name.lower())
    aliases = {
        "btech": "b.tech",
        "bacheloroftechnology": "b.tech",
        "mtech": "m.tech",
        "masteroftechnology": "m.tech",
        "ug": "undergraduate",
        "pg": "postgraduate",
        "all": "all",
        "allprograms": "all",
        "allcourses": "all",
    }
    if compact in aliases:
        return aliases[compact]
    return " ".join(re.sub(r"[^a-z0-9.+ ]+", " ", name.lower()).split())


def canonical_entity_key(
    entity_type: str,
    name: str,
    summary: str = "",
    key_value: str = "",
) -> str:
    """Compute a normalized canonical key so equivalent mentions across chunks match."""
    if entity_type == "Program":
        return _normalize_program_name(name)

    if entity_type == "AttendanceRequirement":
        nums = sorted(_numeric_tokens(f"{key_value} {name}"))
        if not nums:
            nums = sorted(_numeric_tokens(summary))
        if nums:
            return f"attendance:{'-'.join(nums)}"

    if entity_type == "Fee":
        clean_name = " ".join(
            sorted(tok for tok in _content_tokens(name) if tok not in {"fee", "inr", "rs", "rupees"})
        )
        nums = sorted(_numeric_tokens(f"{key_value} {name} {summary}"))
        if clean_name or nums:
            return f"fee:{clean_name}:{'-'.join(nums)}"

    if entity_type == "Deadline":
        clean_name = " ".join(sorted(_content_tokens(name)))
        val = _normalize_whitespace(key_value or name)
        return f"deadline:{clean_name}:{val[:40]}"

    tokens = sorted(_content_tokens(name))
    if tokens:
        return f"{entity_type.lower()}:{' '.join(tokens)}"
    return f"{entity_type.lower()}:{_normalize_whitespace(name)}"


def build_deterministic_entity_id(
    *,
    version_id: str,
    entity_type: str,
    canonical_key: str,
) -> str:
    """Create a collision-free deterministic ID scoped globally for Program or by version_id."""
    if entity_type == "Program":
        slug = re.sub(r"[^a-z0-9]+", "-", canonical_key).strip("-") or "unknown"
        return f"program:{slug[:48]}"

    digest = hashlib.sha256(
        f"{version_id}|{entity_type}|{canonical_key}".encode("utf-8")
    ).hexdigest()[:16]
    return f"{version_id}:{entity_type.lower()}:{digest}"


def is_quote_grounded(quote: str, chunk_text: str) -> bool:
    """Verify an LLM-provided evidence_quote genuinely appears in the source chunk."""
    norm_quote = _normalize_whitespace(quote)
    norm_chunk = _normalize_whitespace(chunk_text)
    if not norm_quote or len(norm_quote) < 4:
        return False
    if norm_quote in norm_chunk:
        return True

    q_tokens = _content_tokens(quote)
    c_tokens = _content_tokens(chunk_text)
    if not q_tokens:
        return False
    overlap_ratio = len(q_tokens & c_tokens) / len(q_tokens)
    return overlap_ratio >= 0.65


def has_ungrounded_numbers(entity: ExtractedEntityDraft, chunk_text: str) -> bool:
    """Reject entities containing hallucinated numbers/percentages absent from the chunk."""
    entity_nums = _numeric_tokens(f"{entity.name} {entity.key_value} {entity.summary}")
    if not entity_nums:
        return False
    chunk_nums = _numeric_tokens(chunk_text)
    return not entity_nums.issubset(chunk_nums)


def _quote_mentions_entity(quote: str, entity: ResolvedEntity) -> bool:
    """Check whether a relationship quote explicitly references an entity's key terms/numbers."""
    quote_words = _content_tokens(quote)
    quote_nums = _numeric_tokens(quote)
    ent_words = _content_tokens(f"{entity.name} {entity.key_value}")
    ent_nums = _numeric_tokens(f"{entity.name} {entity.key_value}")

    if ent_nums and (ent_nums & quote_nums):
        return True
    if ent_words and (ent_words & quote_words):
        return True
    norm_name = _normalize_whitespace(entity.name)
    return bool(norm_name and norm_name in _normalize_whitespace(quote))


def _resolve_endpoint_name(
    raw_name: str,
    chunk_name_map: dict[str, ResolvedEntity],
    doc_name_map: dict[str, ResolvedEntity],
) -> tuple[ResolvedEntity | None, bool]:
    """Match a relationship endpoint name first within the chunk, then across document entities."""
    norm = _normalize_whitespace(raw_name)
    if norm in chunk_name_map:
        return chunk_name_map[norm], True

    raw_tokens = _content_tokens(raw_name)
    if raw_tokens:
        for ent_name_norm, ent in chunk_name_map.items():
            if raw_tokens.issubset(_content_tokens(ent_name_norm)):
                return ent, True

    if norm in doc_name_map:
        return doc_name_map[norm], False

    if raw_tokens:
        for ent_name_norm, ent in doc_name_map.items():
            if raw_tokens.issubset(_content_tokens(ent_name_norm)):
                return ent, False

    return None, False


def validate_and_merge_extractions(
    *,
    chunk_extractions: list[tuple[str, int, str, ChunkGraphExtraction]],
    doc_id: str,
    version_id: str,
    initial_warnings: list[str] | None = None,
    chunks_total: int = 0,
    chunks_skipped: int = 0,
    chunks_extracted: int = 0,
    elapsed_seconds: float = 0.0,
) -> DocumentGraphPayload:
    """Validate extracted facts against chunk text, resolve duplicate entities, and classify relations."""
    warnings: list[str] = list(initial_warnings or [])
    entities_by_id: dict[str, ResolvedEntity] = {}
    doc_name_map: dict[str, ResolvedEntity] = {}
    per_chunk_name_maps: dict[str, dict[str, ResolvedEntity]] = {}

    for chunk_id, page_number, chunk_text, extraction in chunk_extractions:
        chunk_name_map: dict[str, ResolvedEntity] = {}
        per_chunk_name_maps[chunk_id] = chunk_name_map

        for draft in extraction.entities:
            if draft.entity_type not in ALLOWED_NODE_LABELS:
                warnings.append(f"{chunk_id}: skipped unsupported entity_type")
                continue
            if not is_quote_grounded(draft.evidence_quote, chunk_text):
                warnings.append(f"{chunk_id}: dropped ungrounded entity (quote mismatch)")
                continue
            if has_ungrounded_numbers(draft, chunk_text):
                warnings.append(f"{chunk_id}: dropped entity due to ungrounded number")
                continue

            resolved_label = normalize_entity_label(draft)
            c_key = canonical_entity_key(
                resolved_label,
                draft.name,
                summary=draft.summary,
                key_value=draft.key_value,
            )
            entity_id = build_deterministic_entity_id(
                version_id=version_id,
                entity_type=resolved_label,
                canonical_key=c_key,
            )
            prov = ProvenanceRef(
                chunk_id=chunk_id,
                page_number=page_number,
                evidence_quote=draft.evidence_quote.strip(),
            )

            existing = entities_by_id.get(entity_id)
            if existing is None:
                resolved = ResolvedEntity(
                    entity_id=entity_id,
                    entity_type=resolved_label,
                    canonical_key=c_key,
                    name=draft.name.strip(),
                    summary=draft.summary.strip(),
                    key_value=draft.key_value.strip(),
                    doc_id=doc_id,
                    version_id=version_id,
                    extraction_type="extracted",
                    review_status="approved",
                    supported_by=[prov],
                )
                entities_by_id[entity_id] = resolved
            else:
                resolved = existing
                if not any(ref.chunk_id == chunk_id for ref in resolved.supported_by):
                    resolved.supported_by.append(prov)
                if len(draft.summary.strip()) > len(resolved.summary):
                    resolved.summary = draft.summary.strip()
                if draft.key_value.strip() and not resolved.key_value:
                    resolved.key_value = draft.key_value.strip()

            chunk_name_map[_normalize_whitespace(draft.name)] = resolved
            doc_name_map[_normalize_whitespace(draft.name)] = resolved
            doc_name_map[_normalize_whitespace(resolved.name)] = resolved

    relations_by_id: dict[str, ResolvedRelation] = {}
    for chunk_id, page_number, chunk_text, extraction in chunk_extractions:
        chunk_name_map = per_chunk_name_maps.get(chunk_id, {})

        for rel in extraction.relations:
            if rel.relation_type not in ALLOWED_REL_TYPES:
                warnings.append(f"{chunk_id}: skipped unsupported relation")
                continue
            if not is_quote_grounded(rel.evidence_quote, chunk_text):
                warnings.append(f"{chunk_id}: dropped ungrounded relation (quote mismatch)")
                continue

            src_ent, src_in_chunk = _resolve_endpoint_name(
                rel.source_name, chunk_name_map, doc_name_map
            )
            tgt_ent, tgt_in_chunk = _resolve_endpoint_name(
                rel.target_name, chunk_name_map, doc_name_map
            )
            if src_ent is None or tgt_ent is None:
                warnings.append(f"{chunk_id}: skipped dangling relation (ungrounded endpoint)")
                continue
            if src_ent.entity_id == tgt_ent.entity_id:
                continue

            if src_in_chunk and tgt_in_chunk:
                extraction_type = "extracted"
                review_status = "approved"
            elif _quote_mentions_entity(rel.evidence_quote, src_ent) and _quote_mentions_entity(
                rel.evidence_quote, tgt_ent
            ):
                extraction_type = "extracted"
                review_status = "approved"
            else:
                extraction_type = "inferred"
                review_status = "pending_review"

            rel_id = hashlib.sha256(
                f"{version_id}|{rel.relation_type}|{src_ent.entity_id}|{tgt_ent.entity_id}".encode(
                    "utf-8"
                )
            ).hexdigest()[:20]

            if rel_id not in relations_by_id:
                relations_by_id[rel_id] = ResolvedRelation(
                    rel_id=rel_id,
                    source_entity_id=src_ent.entity_id,
                    source_label=src_ent.entity_type,
                    relation_type=rel.relation_type,
                    target_entity_id=tgt_ent.entity_id,
                    target_label=tgt_ent.entity_type,
                    doc_id=doc_id,
                    version_id=version_id,
                    source_chunk_id=chunk_id,
                    page_number=page_number,
                    evidence_quote=rel.evidence_quote.strip(),
                    extraction_type=extraction_type,
                    review_status=review_status,
                )

    return DocumentGraphPayload(
        entities=list(entities_by_id.values()),
        relations=list(relations_by_id.values()),
        warnings=warnings,
        chunks_total=chunks_total or len(chunk_extractions),
        chunks_skipped=chunks_skipped,
        chunks_extracted=chunks_extracted,
        elapsed_seconds=round(elapsed_seconds, 2),
    )


async def extract_chunk_graph_with_ollama(
    *,
    chunk_id: str,
    chunk_text: str,
    settings: Settings,
) -> tuple[ChunkGraphExtraction | None, str | None]:
    """Call Ollama structured outputs for one chunk; return (extraction, warning_if_failed)."""
    if not should_extract_chunk(chunk_text):
        return ChunkGraphExtraction(), None

    messages = [
        {"role": "system", "content": _EXTRACTION_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Extract facts from this university document chunk:\n\n{chunk_text}",
        },
    ]
    schema = ChunkGraphExtraction.model_json_schema()

    try:
        raw_json = await chat_completion(
            messages,
            settings,
            response_format=schema,
            timeout_seconds=settings.ollama_graph_timeout_seconds,
            num_ctx=2048,
            num_predict=700,
        )
    except AppError:
        raise

    try:
        parsed = ChunkGraphExtraction.model_validate_json(raw_json)
        return parsed, None
    except (ValidationError, ValueError) as exc:
        logger.warning(
            "Invalid structured graph JSON from Ollama for chunk %s: %s",
            chunk_id,
            type(exc).__name__,
        )
        return None, f"{chunk_id}: LLM returned invalid JSON for graph extraction (skipped)."


async def extract_and_validate_document_graph(
    *,
    chunks: list[tuple[str, int, str]],
    doc_id: str,
    version_id: str,
    settings: Settings,
    existing_chunk_results: dict[str, dict] | None = None,
    on_chunk_done: Callable[[str, dict | None, int, int, int], None] | None = None,
) -> DocumentGraphPayload:
    """Extract, validate, and deduplicate graph facts with per-chunk checkpointing and pre-filter."""
    if not settings.graph_extraction_enabled:
        return DocumentGraphPayload(
            entities=[],
            relations=[],
            warnings=[],
            chunks_total=len(chunks),
            chunks_skipped=len(chunks),
            chunks_extracted=0,
        )

    started = time.perf_counter()
    cached = dict(existing_chunk_results or {})
    parsed_chunks: list[tuple[str, int, str, ChunkGraphExtraction]] = []
    warnings: list[str] = []
    chunks_total = len(chunks)
    chunks_skipped = 0
    chunks_extracted = 0

    for idx, (chunk_id, page_number, chunk_text) in enumerate(chunks, start=1):
        if chunk_id in cached:
            entry = cached[chunk_id]
            if entry.get("skipped"):
                chunks_skipped += 1
            elif entry.get("warning"):
                warnings.append(str(entry["warning"]))
            elif entry.get("extraction") is not None:
                parsed_chunks.append(
                    (
                        chunk_id,
                        page_number,
                        chunk_text,
                        ChunkGraphExtraction.model_validate(entry["extraction"]),
                    )
                )
                chunks_extracted += 1
            if on_chunk_done:
                on_chunk_done(chunk_id, None, idx, chunks_total, chunks_skipped)
            continue

        if not should_extract_chunk(chunk_text):
            chunks_skipped += 1
            checkpoint_entry = {"skipped": True, "extraction": None, "warning": None}
            if on_chunk_done:
                on_chunk_done(chunk_id, checkpoint_entry, idx, chunks_total, chunks_skipped)
            continue

        extraction, warning = await extract_chunk_graph_with_ollama(
            chunk_id=chunk_id,
            chunk_text=chunk_text,
            settings=settings,
        )
        chunks_extracted += 1
        if warning:
            warnings.append(warning)
        if extraction is not None:
            parsed_chunks.append((chunk_id, page_number, chunk_text, extraction))

        checkpoint_entry = {
            "skipped": False,
            "extraction": extraction.model_dump() if extraction is not None else None,
            "warning": warning,
        }
        if on_chunk_done:
            on_chunk_done(chunk_id, checkpoint_entry, idx, chunks_total, chunks_skipped)

    elapsed = time.perf_counter() - started
    payload = validate_and_merge_extractions(
        chunk_extractions=parsed_chunks,
        doc_id=doc_id,
        version_id=version_id,
        initial_warnings=warnings,
        chunks_total=chunks_total,
        chunks_skipped=chunks_skipped,
        chunks_extracted=chunks_extracted,
        elapsed_seconds=elapsed,
    )
    logger.info(
        "Validated document graph",
        extra={
            "context": {
                "version_id": version_id[:20],
                "chunks_total": chunks_total,
                "chunks_skipped": chunks_skipped,
                "chunks_extracted": chunks_extracted,
                "entities": len(payload.entities),
                "relations": len(payload.relations),
                "warnings": len(payload.warnings),
                "elapsed_seconds": payload.elapsed_seconds,
            }
        },
    )
    return payload
