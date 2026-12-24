"""Evaluation dataset loader, Baseline vs. Graph comparison, CSV export, and scorecard calculation."""

import csv
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.core.config import Settings
from app.db.neo4j_graph import (
    get_global_graph_status_counts,
    sample_approved_graph_relationships,
)
from app.db.sqlite import get_sqlite_connection
from app.services.qa import AskResponse, answer_student_question

# Approved Milestone 5 evaluation targets from docs/PROJECT_PLAN.md.
TARGET_THRESHOLDS: dict[str, dict[str, Any]] = {
    "retrieval_recall_at_5_pct": {"op": ">=", "target": 85.0, "label": "Retrieval Recall @ 5"},
    "manual_answer_correctness_pct": {"op": ">=", "target": 80.0, "label": "Answer Correctness (Manual)"},
    "citation_precision_pct": {"op": ">=", "target": 95.0, "label": "Citation Precision"},
    "unsupported_claim_rate_pct": {"op": "<", "target": 5.0, "label": "Unsupported-Claim Rate"},
    "correct_abstention_pct": {"op": ">=", "target": 90.0, "label": "Correct Abstention Rate"},
    "ingestion_success_pct": {"op": ">=", "target": 95.0, "label": "Valid-PDF Ingestion Success"},
}

QUESTION_TYPES = (
    "single_fact",
    "multi_rule",
    "no_answer",
    "missing_information",
    "contradiction",
    "wrong_academic_year",
    "version_and_date",
)

MANUAL_GRADING_HEADERS = [
    "id",
    "question_type",
    "expected_behavior",
    "question",
    "verified_answer",
    "supporting_passage",
    "expected_doc",
    "expected_pages",
    "expected_version_label",
    "baseline_abstained",
    "baseline_gold_hit",
    "baseline_citations",
    "baseline_answer",
    "baseline_answer_correct",
    "baseline_citation_accurate",
    "baseline_unsupported_claim",
    "graph_traversal_used",
    "graph_abstained",
    "graph_gold_hit",
    "graph_conflict_detected",
    "graph_citations",
    "graph_answer",
    "graph_answer_correct",
    "graph_citation_accurate",
    "graph_unsupported_claim",
    "reviewer_notes",
]

GRAPH_EDGE_SAMPLE_HEADERS = [
    "rel_id",
    "source_name",
    "source_label",
    "relation_type",
    "target_name",
    "target_label",
    "document_name",
    "version_id",
    "page_number",
    "extraction_type",
    "evidence_quote",
    "edge_accurate",
    "reviewer_notes",
]


class ComparisonQuestion(BaseModel):
    """Gold-labeled evaluation question supporting all M4/M5 question categories."""

    id: str = Field(min_length=1, max_length=64)
    question: str = Field(min_length=3, max_length=500)
    question_type: Literal[
        "single_fact",
        "multi_rule",
        "no_answer",
        "missing_information",
        "contradiction",
        "wrong_academic_year",
        "version_and_date",
    ]
    expected_behavior: Literal["answer", "abstain", "conflict"]
    verified_answer: str = ""
    supporting_passage: str = ""
    expected_doc: str | None = None
    expected_pages: list[int] = Field(default_factory=list)
    expected_version_label: str | None = None
    expected_must_mention: list[str] = Field(default_factory=list)
    academic_year: str | None = None
    program: str | None = None
    as_of_date: str | None = None


class ComparisonDataset(BaseModel):
    """Gold-labeled question file loaded for Baseline vs. Graph comparison & M5 evaluation."""

    dataset_name: str = Field(min_length=1, max_length=120)
    demonstration_only: bool = True
    notice: str = (
        "DEMONSTRATION ONLY on synthetic samples — NOT evidence of real-world performance."
    )
    questions: list[ComparisonQuestion] = Field(min_length=1)


@dataclass(frozen=True)
class QuestionEvalResult:
    """Scored comparison outcome for one question under one retrieval mode."""

    question_id: str
    question_type: str
    expected_behavior: str
    mode: Literal["baseline", "graph"]
    abstained: bool
    abstention_reason: str | None
    graph_traversal_used: bool
    graph_trigger_reason: str | None
    graph_extra_chunks_added: int
    gold_retrieval_hit: bool | None
    correct_abstention: bool | None
    contradiction_detected: bool | None
    citation_present: bool | None
    auto_term_hit: bool | None
    conflict_detected: bool
    latency_ms: float
    answer_text: str = ""
    citations_summary: str = ""


class _ProcessMemoryCounters(ctypes.Structure):
    """Windows PROCESS_MEMORY_COUNTERS struct for reading process RAM without psutil."""

    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def get_process_memory_mb() -> dict[str, float | None]:
    """Measure current and peak process RSS memory in MB using Windows API (stdlib only)."""
    if sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.K32GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            handle = k32.GetCurrentProcess()
            if k32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                mb = 1024.0 * 1024.0
                return {
                    "rss_mb": round(counters.WorkingSetSize / mb, 2),
                    "peak_rss_mb": round(counters.PeakWorkingSetSize / mb, 2),
                }
        except (OSError, AttributeError):
            pass
    return {"rss_mb": None, "peak_rss_mb": None}


def get_ingestion_health_summary(sqlite_db_path: str) -> dict[str, Any]:
    """Compute valid-PDF ingestion success metrics from local SQLite ingestion_jobs."""
    db_file = Path(sqlite_db_path)
    if not db_file.exists():
        return {
            "total_jobs": 0,
            "completed_jobs": 0,
            "failed_jobs": 0,
            "in_progress_jobs": 0,
            "ingestion_success_pct": None,
        }

    with get_sqlite_connection(sqlite_db_path) as conn:
        rows = conn.execute("SELECT status, failed_step FROM ingestion_jobs").fetchall()

    completed = 0
    failed = 0
    in_progress = 0
    completed_states = {"PENDING_REVIEW", "ACTIVE", "SUPERSEDED", "RETIRED"}
    for row in rows:
        status = str(row["status"])
        if status in completed_states:
            completed += 1
        elif status.startswith("FAILED(") or row["failed_step"]:
            failed += 1
        else:
            in_progress += 1

    terminal = completed + failed
    return {
        "total_jobs": len(rows),
        "completed_jobs": completed,
        "failed_jobs": failed,
        "in_progress_jobs": in_progress,
        "ingestion_success_pct": _pct(completed, terminal),
    }


def load_comparison_dataset(path: str | Path) -> ComparisonDataset:
    """Load and validate a gold-labeled JSON question file."""
    file_path = Path(path)
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    return ComparisonDataset.model_validate(raw)


def validate_dataset_coverage(dataset: ComparisonDataset) -> list[str]:
    """Return human-readable warnings if a real evaluation set misses size or category goals."""
    warnings: list[str] = []
    if not dataset.demonstration_only and len(dataset.questions) < 60:
        warnings.append(
            f"Real-PDF dataset has {len(dataset.questions)} questions; PROJECT_PLAN.md recommends 60-100."
        )
    present_types = {q.question_type for q in dataset.questions}
    missing_core = []
    if "missing_information" not in present_types and "no_answer" not in present_types:
        missing_core.append("missing_information")
    for req in ("contradiction", "wrong_academic_year", "version_and_date", "multi_rule"):
        if req not in present_types:
            missing_core.append(req)
    if missing_core and not dataset.demonstration_only:
        warnings.append(
            "Missing recommended evaluation categories: " + ", ".join(missing_core)
        )
    if not dataset.demonstration_only:
        unverified = sum(
            1
            for q in dataset.questions
            if not q.verified_answer.strip() or "[REPLACE" in q.verified_answer
        )
        if unverified:
            warnings.append(
                f"{unverified} question(s) still have blank or placeholder verified_answer."
            )
    return warnings


def _matches_gold_source(
    *,
    doc_id: str,
    document_name: str,
    version_label: str,
    page_number: int,
    expected_doc: str | None,
    expected_pages: list[int],
    expected_version_label: str | None,
) -> bool:
    doc_ok = True
    if expected_doc:
        target = expected_doc.strip().lower()
        doc_ok = target == doc_id.lower() or target in document_name.lower()
    page_ok = True
    if expected_pages:
        page_ok = page_number in expected_pages
    ver_ok = True
    if expected_version_label:
        ver_ok = expected_version_label.strip().lower() == version_label.strip().lower()
    return doc_ok and page_ok and ver_ok


def _format_citations(response: AskResponse) -> str:
    return "; ".join(
        f"{c.document_name} ({c.version_label}, p.{c.page_number})"
        for c in response.citations
    )


def score_prediction(
    question: ComparisonQuestion,
    response: AskResponse,
    *,
    mode: Literal["baseline", "graph"],
) -> QuestionEvalResult:
    """Score one QA response strictly against gold document/version/page/behavior labels."""
    citations_str = _format_citations(response)
    if question.expected_behavior == "abstain":
        return QuestionEvalResult(
            question_id=question.id,
            question_type=question.question_type,
            expected_behavior=question.expected_behavior,
            mode=mode,
            abstained=response.abstained,
            abstention_reason=response.abstention_reason,
            graph_traversal_used=response.graph_traversal_used,
            graph_trigger_reason=response.graph_trigger_reason,
            graph_extra_chunks_added=response.graph_extra_chunks_added,
            gold_retrieval_hit=None,
            correct_abstention=bool(response.abstained),
            contradiction_detected=None,
            citation_present=None,
            auto_term_hit=None,
            conflict_detected=response.conflict_detected,
            latency_ms=response.latency_ms,
            answer_text=response.answer,
            citations_summary=citations_str,
        )

    sources = response.retrieved_sources or [
        type(
            "_CiteRef",
            (),
            {
                "doc_id": c.doc_id,
                "document_name": c.document_name,
                "version_label": c.version_label,
                "page_number": c.page_number,
            },
        )()
        for c in response.citations
    ]
    gold_hit = any(
        _matches_gold_source(
            doc_id=s.doc_id,
            document_name=s.document_name,
            version_label=getattr(s, "version_label", ""),
            page_number=s.page_number,
            expected_doc=question.expected_doc,
            expected_pages=question.expected_pages,
            expected_version_label=question.expected_version_label,
        )
        for s in sources
    )
    citation_present = (not response.abstained) and len(response.citations) > 0
    contradiction_hit = (
        bool(response.conflict_detected)
        if question.expected_behavior == "conflict"
        else None
    )

    auto_term_hit: bool | None = None
    if question.expected_must_mention:
        ans_lower = response.answer.lower()
        auto_term_hit = (not response.abstained) and all(
            term.lower() in ans_lower for term in question.expected_must_mention
        )

    return QuestionEvalResult(
        question_id=question.id,
        question_type=question.question_type,
        expected_behavior=question.expected_behavior,
        mode=mode,
        abstained=response.abstained,
        abstention_reason=response.abstention_reason,
        graph_traversal_used=response.graph_traversal_used,
        graph_trigger_reason=response.graph_trigger_reason,
        graph_extra_chunks_added=response.graph_extra_chunks_added,
        gold_retrieval_hit=gold_hit,
        correct_abstention=None,
        contradiction_detected=contradiction_hit,
        citation_present=citation_present,
        auto_term_hit=auto_term_hit,
        conflict_detected=response.conflict_detected,
        latency_ms=response.latency_ms,
        answer_text=response.answer,
        citations_summary=citations_str,
    )


def _pct(numerator: int, denominator: int) -> float | None:
    if denominator == 0:
        return None
    return round((numerator / denominator) * 100.0, 2)


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1))
    return round(ordered[idx], 2)


def summarize_mode_results(results: list[QuestionEvalResult]) -> dict[str, dict[str, object]]:
    """Aggregate metrics overall and broken down by every present question_type."""
    buckets: dict[str, list[QuestionEvalResult]] = {
        "single_fact": [],
        "multi_rule": [],
        "no_answer": [],
        "overall": list(results),
    }
    for item in results:
        if item.question_type not in buckets:
            buckets[item.question_type] = []
        buckets[item.question_type].append(item)

    summary: dict[str, dict[str, object]] = {}
    for bucket_name, items in buckets.items():
        n = len(items)
        answer_items = [x for x in items if x.expected_behavior in {"answer", "conflict"}]
        abstain_items = [x for x in items if x.expected_behavior == "abstain"]
        conflict_items = [x for x in items if x.expected_behavior == "conflict"]
        term_items = [x for x in answer_items if x.auto_term_hit is not None]
        trav_used = sum(1 for x in items if x.graph_traversal_used)
        latencies = [x.latency_ms for x in items]

        summary[bucket_name] = {
            "count": n,
            "graph_traversal_used_count": trav_used,
            "graph_traversal_pct": _pct(trav_used, n),
            "gold_retrieval_recall_pct": _pct(
                sum(1 for x in answer_items if x.gold_retrieval_hit), len(answer_items)
            ),
            "correct_abstention_pct": _pct(
                sum(1 for x in abstain_items if x.correct_abstention), len(abstain_items)
            ),
            "contradiction_detection_pct": _pct(
                sum(1 for x in conflict_items if x.contradiction_detected),
                len(conflict_items),
            ),
            "citation_present_pct": _pct(
                sum(1 for x in answer_items if x.citation_present), len(answer_items)
            ),
            "auto_term_hit_pct": _pct(
                sum(1 for x in term_items if x.auto_term_hit), len(term_items)
            ),
            "avg_latency_ms": round(sum(latencies) / n, 2) if n else 0.0,
            "p95_latency_ms": _p95(latencies),
        }
    return summary


async def run_baseline_vs_graph_comparison(
    *,
    dataset: ComparisonDataset,
    settings: Settings,
    academic_year_override: str | None = None,
    program_override: str | None = None,
) -> dict[str, object]:
    """Run Baseline Hybrid RAG and Graph-Enhanced RAG over the same question set."""
    graph_counts = await get_global_graph_status_counts(settings)
    baseline_results: list[QuestionEvalResult] = []
    graph_results: list[QuestionEvalResult] = []

    for q in dataset.questions:
        year = academic_year_override or q.academic_year
        prog = program_override or q.program

        base_resp = await answer_student_question(
            question=q.question,
            settings=settings,
            academic_year=year,
            program=prog,
            as_of_date=q.as_of_date,
            use_graph=False,
        )
        baseline_results.append(score_prediction(q, base_resp, mode="baseline"))

        graph_resp = await answer_student_question(
            question=q.question,
            settings=settings,
            academic_year=year,
            program=prog,
            as_of_date=q.as_of_date,
            use_graph=True,
        )
        graph_results.append(score_prediction(q, graph_resp, mode="graph"))

    return {
        "dataset_name": dataset.dataset_name,
        "demonstration_only": dataset.demonstration_only,
        "notice": (
            dataset.notice
            if dataset.demonstration_only
            else "Real-PDF evaluation run (manual answer review still required)."
        ),
        "neo4j_graph_status": graph_counts,
        "baseline_summary": summarize_mode_results(baseline_results),
        "graph_summary": summarize_mode_results(graph_results),
        "per_question": [
            {
                "id": b.question_id,
                "question_type": b.question_type,
                "expected_behavior": b.expected_behavior,
                "baseline_gold_hit": b.gold_retrieval_hit,
                "baseline_abstained": b.abstained,
                "baseline_conflict_detected": b.conflict_detected,
                "baseline_latency_ms": b.latency_ms,
                "graph_traversal_used": g.graph_traversal_used,
                "graph_trigger_reason": g.graph_trigger_reason,
                "graph_extra_chunks_added": g.graph_extra_chunks_added,
                "graph_gold_hit": g.gold_retrieval_hit,
                "graph_abstained": g.abstained,
                "graph_conflict_detected": g.conflict_detected,
                "graph_latency_ms": g.latency_ms,
            }
            for b, g in zip(baseline_results, graph_results, strict=True)
        ],
    }


async def run_full_evaluation(
    *,
    dataset: ComparisonDataset,
    settings: Settings,
    edge_sample_size: int = 20,
    seed: int = 42,
    academic_year_override: str | None = None,
    program_override: str | None = None,
) -> dict[str, Any]:
    """Run complete M5 evaluation: Baseline vs. Graph, memory/latency, ingestion health, and CSV exports."""
    mem_before = get_process_memory_mb()
    dataset_warnings = validate_dataset_coverage(dataset)
    graph_counts = await get_global_graph_status_counts(settings)
    sampled_edges = await sample_approved_graph_relationships(
        settings, limit=edge_sample_size, seed=seed
    )
    ingestion_health = get_ingestion_health_summary(settings.sqlite_db_path)

    baseline_results: list[QuestionEvalResult] = []
    graph_results: list[QuestionEvalResult] = []
    manual_rows: list[dict[str, str]] = []

    for q in dataset.questions:
        year = academic_year_override or q.academic_year
        prog = program_override or q.program

        base_resp = await answer_student_question(
            question=q.question,
            settings=settings,
            academic_year=year,
            program=prog,
            as_of_date=q.as_of_date,
            use_graph=False,
        )
        base_eval = score_prediction(q, base_resp, mode="baseline")
        baseline_results.append(base_eval)

        graph_resp = await answer_student_question(
            question=q.question,
            settings=settings,
            academic_year=year,
            program=prog,
            as_of_date=q.as_of_date,
            use_graph=True,
        )
        graph_eval = score_prediction(q, graph_resp, mode="graph")
        graph_results.append(graph_eval)

        manual_rows.append(
            {
                "id": q.id,
                "question_type": q.question_type,
                "expected_behavior": q.expected_behavior,
                "question": q.question,
                "verified_answer": q.verified_answer,
                "supporting_passage": q.supporting_passage,
                "expected_doc": q.expected_doc or "",
                "expected_pages": ",".join(str(p) for p in q.expected_pages),
                "expected_version_label": q.expected_version_label or "",
                "baseline_abstained": str(base_eval.abstained),
                "baseline_gold_hit": str(base_eval.gold_retrieval_hit),
                "baseline_citations": base_eval.citations_summary,
                "baseline_answer": base_eval.answer_text,
                "baseline_answer_correct": "",
                "baseline_citation_accurate": "",
                "baseline_unsupported_claim": "",
                "graph_traversal_used": str(graph_eval.graph_traversal_used),
                "graph_abstained": str(graph_eval.abstained),
                "graph_gold_hit": str(graph_eval.gold_retrieval_hit),
                "graph_conflict_detected": str(graph_eval.conflict_detected),
                "graph_citations": graph_eval.citations_summary,
                "graph_answer": graph_eval.answer_text,
                "graph_answer_correct": "",
                "graph_citation_accurate": "",
                "graph_unsupported_claim": "",
                "reviewer_notes": "",
            }
        )

    mem_after = get_process_memory_mb()
    edge_rows = [
        {
            "rel_id": edge.rel_id,
            "source_name": edge.source_name,
            "source_label": edge.source_label,
            "relation_type": edge.relation_type,
            "target_name": edge.target_name,
            "target_label": edge.target_label,
            "document_name": edge.document_name,
            "version_id": edge.version_id,
            "page_number": str(edge.page_number),
            "extraction_type": edge.extraction_type,
            "evidence_quote": edge.evidence_quote,
            "edge_accurate": "",
            "reviewer_notes": "",
        }
        for edge in sampled_edges
    ]

    return {
        "dataset_name": dataset.dataset_name,
        "demonstration_only": dataset.demonstration_only,
        "notice": (
            dataset.notice
            if dataset.demonstration_only
            else "Real-PDF evaluation run (manual grading required in manual_grading.csv)."
        ),
        "dataset_warnings": dataset_warnings,
        "neo4j_graph_status": graph_counts,
        "ingestion_health": ingestion_health,
        "memory_mb": {
            "before": mem_before,
            "after": mem_after,
        },
        "baseline_summary": summarize_mode_results(baseline_results),
        "graph_summary": summarize_mode_results(graph_results),
        "per_question": [
            {
                "id": b.question_id,
                "question_type": b.question_type,
                "expected_behavior": b.expected_behavior,
                "baseline_gold_hit": b.gold_retrieval_hit,
                "baseline_abstained": b.abstained,
                "baseline_conflict_detected": b.conflict_detected,
                "baseline_latency_ms": b.latency_ms,
                "graph_traversal_used": g.graph_traversal_used,
                "graph_trigger_reason": g.graph_trigger_reason,
                "graph_extra_chunks_added": g.graph_extra_chunks_added,
                "graph_gold_hit": g.gold_retrieval_hit,
                "graph_abstained": g.abstained,
                "graph_conflict_detected": g.conflict_detected,
                "graph_latency_ms": g.latency_ms,
            }
            for b, g in zip(baseline_results, graph_results, strict=True)
        ],
        "manual_grading_rows": manual_rows,
        "graph_edge_rows": edge_rows,
    }


def export_csv_rows(path: str | Path, fieldnames: list[str], rows: list[dict[str, str]]) -> Path:
    """Write evaluation grading rows to UTF-8 CSV cleanly."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
    return out


def load_csv_rows(path: str | Path) -> list[dict[str, str]]:
    """Read UTF-8 CSV grading rows back as normalized string dictionaries."""
    with Path(path).open("r", encoding="utf-8", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _parse_bool_flag(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if not val:
        return None
    if val in {"yes", "y", "true", "1", "pass", "correct"}:
        return True
    if val in {"no", "n", "false", "0", "fail", "incorrect"}:
        return False
    raise ValueError(f"Unrecognized manual grading value: {raw!r}. Use yes/no or blank.")


def _evaluate_threshold(value: float | None, rule: dict[str, Any]) -> bool | None:
    if value is None:
        return None
    if rule["op"] == ">=":
        return value >= float(rule["target"])
    if rule["op"] == "<":
        return value < float(rule["target"])
    return None


def _question_succeeded(
    row: dict[str, Any],
    manual_row: dict[str, str] | None,
    *,
    prefix: Literal["baseline", "graph"],
) -> bool:
    """Determine whether one mode succeeded on a question (manual grade takes precedence if filled)."""
    if manual_row is not None:
        manual_ok = _parse_bool_flag(manual_row.get(f"{prefix}_answer_correct"))
        if manual_ok is not None:
            return manual_ok
    behavior = row["expected_behavior"]
    if behavior == "abstain":
        return bool(row[f"{prefix}_abstained"])
    if behavior == "conflict":
        return bool(row[f"{prefix}_conflict_detected"]) and bool(row[f"{prefix}_gold_hit"])
    return (not bool(row[f"{prefix}_abstained"])) and bool(row[f"{prefix}_gold_hit"])


def compute_final_scorecard(
    *,
    raw_results: dict[str, Any],
    manual_rows: list[dict[str, str]],
    edge_rows: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Combine automated run output with human grading CSVs into an M5 Baseline vs. Graph scorecard."""
    manual_by_id = {str(r.get("id", "")).strip(): r for r in manual_rows if str(r.get("id", "")).strip()}

    def _manual_mode_metrics(prefix: Literal["baseline", "graph"]) -> dict[str, Any]:
        ans_flags: list[bool] = []
        cite_flags: list[bool] = []
        unsup_flags: list[bool] = []
        for q_id, row in manual_by_id.items():
            _ = q_id
            a_val = _parse_bool_flag(row.get(f"{prefix}_answer_correct"))
            if a_val is not None:
                ans_flags.append(a_val)
            c_val = _parse_bool_flag(row.get(f"{prefix}_citation_accurate"))
            if c_val is not None:
                cite_flags.append(c_val)
            u_val = _parse_bool_flag(row.get(f"{prefix}_unsupported_claim"))
            if u_val is not None:
                unsup_flags.append(u_val)

        return {
            "graded_answers": len(ans_flags),
            "manual_answer_correctness_pct": _pct(sum(ans_flags), len(ans_flags)),
            "graded_citations": len(cite_flags),
            "citation_precision_pct": _pct(sum(cite_flags), len(cite_flags)),
            "graded_claims": len(unsup_flags),
            "unsupported_claim_rate_pct": _pct(sum(unsup_flags), len(unsup_flags)),
        }

    base_overall = raw_results["baseline_summary"]["overall"]
    graph_overall = raw_results["graph_summary"]["overall"]
    base_manual = _manual_mode_metrics("baseline")
    graph_manual = _manual_mode_metrics("graph")
    ingestion = raw_results.get("ingestion_health", {})

    def _mode_scorecard(
        auto_overall: dict[str, Any], manual: dict[str, Any]
    ) -> dict[str, Any]:
        metrics = {
            "retrieval_recall_at_5_pct": auto_overall.get("gold_retrieval_recall_pct"),
            "manual_answer_correctness_pct": manual.get("manual_answer_correctness_pct"),
            "citation_precision_pct": manual.get("citation_precision_pct"),
            "unsupported_claim_rate_pct": manual.get("unsupported_claim_rate_pct"),
            "correct_abstention_pct": auto_overall.get("correct_abstention_pct"),
            "contradiction_detection_pct": auto_overall.get("contradiction_detection_pct"),
            "ingestion_success_pct": ingestion.get("ingestion_success_pct"),
            "graph_traversal_pct": auto_overall.get("graph_traversal_pct"),
            "avg_latency_ms": auto_overall.get("avg_latency_ms"),
            "p95_latency_ms": auto_overall.get("p95_latency_ms"),
        }
        threshold_checks = {
            key: {
                "value": metrics.get(key),
                "target": f"{rule['op']} {rule['target']}%",
                "passed": _evaluate_threshold(metrics.get(key), rule),
            }
            for key, rule in TARGET_THRESHOLDS.items()
        }
        return {"metrics": metrics, "manual_counts": manual, "thresholds": threshold_checks}

    helped_ids: list[str] = []
    hurt_ids: list[str] = []
    tied_ids: list[str] = []
    for row in raw_results.get("per_question", []):
        qid = str(row["id"])
        m_row = manual_by_id.get(qid)
        base_ok = _question_succeeded(row, m_row, prefix="baseline")
        graph_ok = _question_succeeded(row, m_row, prefix="graph")
        if graph_ok and not base_ok:
            helped_ids.append(qid)
        elif base_ok and not graph_ok:
            hurt_ids.append(qid)
        else:
            tied_ids.append(qid)

    edge_accuracy = {"graded_edges": 0, "accurate_edges": 0, "graph_relationship_accuracy_pct": None}
    if edge_rows:
        edge_flags = [
            flag
            for r in edge_rows
            if (flag := _parse_bool_flag(r.get("edge_accurate"))) is not None
        ]
        edge_accuracy = {
            "graded_edges": len(edge_flags),
            "accurate_edges": sum(edge_flags),
            "graph_relationship_accuracy_pct": _pct(sum(edge_flags), len(edge_flags)),
        }

    return {
        "dataset_name": raw_results.get("dataset_name"),
        "demonstration_only": raw_results.get("demonstration_only", True),
        "notice": raw_results.get("notice"),
        "baseline": _mode_scorecard(base_overall, base_manual),
        "graph": _mode_scorecard(graph_overall, graph_manual),
        "graph_vs_baseline_diff": {
            "graph_helped_ids": helped_ids,
            "graph_did_not_help_or_hurt_ids": hurt_ids,
            "tied_ids": tied_ids,
        },
        "graph_relationship_sample": edge_accuracy,
        "ingestion_health": ingestion,
        "memory_mb": raw_results.get("memory_mb"),
        "neo4j_graph_status": raw_results.get("neo4j_graph_status"),
    }
