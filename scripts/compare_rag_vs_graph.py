r"""Compare Baseline Hybrid RAG vs. Graph-Enhanced RAG on a gold-labeled question file.

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\compare_rag_vs_graph.py --questions data\eval\sample_questions.json
  .\.venv\Scripts\python.exe scripts\compare_rag_vs_graph.py --questions C:\path\to\real_questions.json --output C:\path\to\report.json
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
    load_comparison_dataset,
    run_baseline_vs_graph_comparison,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Baseline Hybrid RAG vs. Graph-Enhanced RAG comparison."
    )
    parser.add_argument(
        "--questions",
        default="data/eval/sample_questions.json",
        help="Path to gold-labeled JSON question file.",
    )
    parser.add_argument(
        "--academic-year",
        default=None,
        help="Optional academic year override for all questions (e.g. 2025-26).",
    )
    parser.add_argument(
        "--program",
        default=None,
        help="Optional program filter override (e.g. B.Tech).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to save JSON comparison report.",
    )
    args = parser.parse_args()

    try:
        dataset = load_comparison_dataset(args.questions)
        settings = get_settings()
        report = asyncio.run(
            run_baseline_vs_graph_comparison(
                dataset=dataset,
                settings=settings,
                academic_year_override=args.academic_year,
                program_override=args.program,
            )
        )
    except Exception as exc:
        print(f"Comparison run failed: {type(exc).__name__}: {exc}")
        return 1

    if report["demonstration_only"]:
        print("=" * 72)
        print(f"WARNING: {report['notice']}")
        print("=" * 72)

    print(json.dumps(report, indent=2))

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"\nSaved comparison report to {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
