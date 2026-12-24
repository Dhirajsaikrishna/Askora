r"""Score Milestone 5 evaluation results using raw_results.json + human-graded CSVs.

Usage (PowerShell):
  .\.venv\Scripts\python.exe scripts\score_eval.py --raw C:\path\raw_results.json --grading C:\path\manual_grading.csv --edges C:\path\graph_edge_sample.csv --output C:\path\final_scorecard.json
"""

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.services.eval_compare import (  # noqa: E402
    compute_final_scorecard,
    load_csv_rows,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compute final Milestone 5 Baseline vs. Graph scorecard against approved targets."
    )
    parser.add_argument("--raw", required=True, help="Path to raw_results.json from run_eval.py.")
    parser.add_argument(
        "--grading",
        required=True,
        help="Path to manual_grading.csv (with yes/no human grades filled in).",
    )
    parser.add_argument(
        "--edges",
        default=None,
        help="Optional path to graded graph_edge_sample.csv.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional path to write final_scorecard.json.",
    )
    args = parser.parse_args()

    try:
        raw_results = json.loads(Path(args.raw).read_text(encoding="utf-8"))
        manual_rows = load_csv_rows(args.grading)
        edge_rows = load_csv_rows(args.edges) if args.edges else None
        scorecard = compute_final_scorecard(
            raw_results=raw_results,
            manual_rows=manual_rows,
            edge_rows=edge_rows,
        )
    except Exception as exc:
        print(f"Scoring failed: {type(exc).__name__}: {exc}")
        return 1

    print("=" * 72)
    print(f"Scorecard: {scorecard['dataset_name']}")
    print(f"Notice:    {scorecard['notice']}")
    print("=" * 72)
    print(json.dumps(scorecard, indent=2))

    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(scorecard, indent=2), encoding="utf-8")
        print(f"\nSaved scorecard to {out}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
