r"""Run full Milestone 5 evaluation (Baseline Hybrid RAG vs. Graph-Enhanced RAG) and export grading CSVs.

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\run_eval.py --questions data\eval\sample_questions.json --out-dir data\backups\demo_eval
  .\.venv\Scripts\python.exe scripts\run_eval.py --questions C:\Users\dheer\Documents\university_eval\real_questions.json --out-dir C:\Users\dheer\Documents\university_eval\run1
"""

import argparse
import asyncio
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.core.config import get_settings  # noqa: E402
from app.services.eval_compare import (  # noqa: E402
    GRAPH_EDGE_SAMPLE_HEADERS,
    MANUAL_GRADING_HEADERS,
    export_csv_rows,
    load_comparison_dataset,
    run_full_evaluation,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Stage A (Baseline) vs. Stage B (Graph) evaluation and export grading CSVs."
    )
    parser.add_argument(
        "--questions",
        required=True,
        help="Path to gold-labeled JSON question file.",
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        help="Output folder for raw_results.json, manual_grading.csv, and graph_edge_sample.csv.",
    )
    parser.add_argument(
        "--edge-sample-size",
        type=int,
        default=20,
        help="Number of approved Neo4j relationships to export for accuracy review (default: 20).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Random seed for reproducible edge sampling.",
    )
    parser.add_argument("--academic-year", default=None, help="Optional academic year override.")
    parser.add_argument("--program", default=None, help="Optional program filter override.")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).resolve()
    try:
        dataset = load_comparison_dataset(args.questions)
        if not dataset.demonstration_only and REPO_ROOT in out_dir.parents:
            print(
                "PRIVACY WARNING: --out-dir is inside the Git workspace for a real-PDF evaluation. "
                "Keep real answers and passages outside the repository (e.g. C:\\Users\\dheer\\Documents\\university_eval\\)."
            )

        settings = get_settings()
        result = asyncio.run(
            run_full_evaluation(
                dataset=dataset,
                settings=settings,
                edge_sample_size=args.edge_sample_size,
                seed=args.seed,
                academic_year_override=args.academic_year,
                program_override=args.program,
            )
        )
    except Exception as exc:
        print(f"Evaluation run failed: {type(exc).__name__}: {exc}")
        return 1

    manual_rows = result.pop("manual_grading_rows")
    edge_rows = result.pop("graph_edge_rows")

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_path = out_dir / "raw_results.json"
    grading_path = out_dir / "manual_grading.csv"
    edges_path = out_dir / "graph_edge_sample.csv"

    raw_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    export_csv_rows(grading_path, MANUAL_GRADING_HEADERS, manual_rows)
    export_csv_rows(edges_path, GRAPH_EDGE_SAMPLE_HEADERS, edge_rows)

    print("=" * 72)
    print(f"Dataset: {result['dataset_name']}")
    print(f"Notice:  {result['notice']}")
    for warn in result.get("dataset_warnings", []):
        print(f"WARNING: {warn}")
    print("=" * 72)

    summary = {
        "baseline_overall": result["baseline_summary"]["overall"],
        "graph_overall": result["graph_summary"]["overall"],
        "ingestion_health": result["ingestion_health"],
        "neo4j_graph_status": result["neo4j_graph_status"],
        "memory_mb": result["memory_mb"],
        "exported_files": {
            "raw_results": str(raw_path),
            "manual_grading_csv": str(grading_path),
            "graph_edge_sample_csv": str(edges_path),
        },
    }
    print(json.dumps(summary, indent=2))
    print("\nNext step: Fill yes/no columns in manual_grading.csv and graph_edge_sample.csv, then run:")
    print(
        f"  .\\.venv\\Scripts\\python.exe scripts\\score_eval.py --raw \"{raw_path}\" "
        f"--grading \"{grading_path}\" --edges \"{edges_path}\""
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
