# Evaluation Guide (Milestone 5)

This guide explains how to evaluate **Stage A (Baseline Hybrid RAG)** versus **Stage B (Graph-Enhanced RAG)** locally on your laptop using your own private university PDFs without ever placing real PDFs or ground-truth passages inside this Git workspace.

---

## Approved Target Thresholds

| Metric | Target |
| --- | --- |
| Retrieval Recall @ 5 | `>= 85%` |
| Answer Correctness (manual grade) | `>= 80%` |
| Citation Precision (manual grade) | `>= 95%` |
| Unsupported-Claim Rate (manual grade) | `< 5%` |
| Correct Abstention Rate | `>= 90%` |
| Valid-PDF Ingestion Success | `>= 95%` |

---

## Step 1: Create Your Private Ground-Truth Dataset Outside the Workspace

1. Create a folder **outside** `c:\Users\dheer\Documents\csp`, for example:
   ```powershell
   New-Item -ItemType Directory -Force C:\Users\dheer\Documents\university_eval
   Copy-Item data\eval\real_dataset_template.json C:\Users\dheer\Documents\university_eval\real_questions.json
   ```
2. Open `C:\Users\dheer\Documents\university_eval\real_questions.json` and add **60 to 100 questions** verified directly from your uploaded real PDFs across all categories:
   - `single_fact` (`expected_behavior: "answer"`)
   - `multi_rule` (`expected_behavior: "answer"`)
   - `missing_information` (`expected_behavior: "abstain"`)
   - `contradiction` (`expected_behavior: "conflict"`)
   - `wrong_academic_year` (`expected_behavior: "abstain"`)
   - `version_and_date` (`expected_behavior: "answer"`, with `as_of_date` and `expected_version_label`)

---

## Step 2: Run the Automated Evaluation + Export Grading Sheets

Ensure Docker Desktop (`csp-neo4j`) and Ollama (`qwen2.5:3b`, `nomic-embed-text`) are running, and that your real PDFs have been approved to **`ACTIVE`** in the Admin API (`/docs`). Then run:

```powershell
.\.venv\Scripts\python.exe scripts\run_eval.py `
  --questions C:\Users\dheer\Documents\university_eval\real_questions.json `
  --out-dir C:\Users\dheer\Documents\university_eval\run1
```

This writes three files inside `C:\Users\dheer\Documents\university_eval\run1`:
- `raw_results.json`: retrieval recall, abstention, contradiction detection, latency (avg & p95 ms), laptop RSS memory (MB), ingestion job stats, and Neo4j graph counts.
- `manual_grading.csv`: side-by-side Baseline vs. Graph answers and citations next to your `verified_answer` and `supporting_passage`.
- `graph_edge_sample.csv`: random sample of up to 20 `approved` Neo4j relationships for accuracy review.

---

## Step 3: Grade Answers & Graph Edges Manually

1. Open `manual_grading.csv` in Excel or VS Code and fill `yes` or `no` for:
   - `baseline_answer_correct`, `baseline_citation_accurate`, `baseline_unsupported_claim`
   - `graph_answer_correct`, `graph_citation_accurate`, `graph_unsupported_claim`
2. Open `graph_edge_sample.csv` and fill `yes` or `no` in `edge_accurate` by comparing each edge against its `evidence_quote`.

---

## Step 4: Generate the Final Baseline vs. Graph Scorecard

```powershell
.\.venv\Scripts\python.exe scripts\score_eval.py `
  --raw C:\Users\dheer\Documents\university_eval\run1\raw_results.json `
  --grading C:\Users\dheer\Documents\university_eval\run1\manual_grading.csv `
  --edges C:\Users\dheer\Documents\university_eval\run1\graph_edge_sample.csv `
  --output C:\Users\dheer\Documents\university_eval\run1\final_scorecard.json
```

Look closely at `graph_vs_baseline_diff` in the printed JSON:
- `graph_helped_ids`: questions where Graph RAG succeeded and Baseline missed.
- `graph_did_not_help_or_hurt_ids`: questions where Baseline succeeded or Graph added no benefit (or regressed).

Use real measured numbers from `final_scorecard.json` to decide whether Stage B (Graph-Enhanced Retrieval) earns its keep over Stage A!
