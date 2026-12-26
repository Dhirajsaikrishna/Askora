# Known Limitations & Engineering Assumptions

This document states the verified limitations and assumptions of **Askora** (local University Student FAQ System) as of Milestone 8.

1. **CPU Graph Extraction Throughput (`qwen2.5:3b`)**
   - Measured locally on Intel i7-1355U (CPU-only, 15.7 GB RAM): `qwen2.5:3b` structured JSON graph extraction averaged **`47.78 seconds` per extracted chunk** on the 2-page synthetic sample PDF (`79.63 minutes` projected for a 50-page PDF at that skip ratio).
   - Mitigation implemented: deterministic pre-filter skips boilerplate chunks, per-chunk checkpoints let `POST /resume` continue without re-extracting finished chunks, and `GRAPH_EXTRACTION_ENABLED=false` disables `GRAPHED` when ingesting large non-rule handbooks.

2. **Small Local LLM (`qwen2.5:3b`) Reasoning & Extraction Quality**
   - A 3B quantized CPU model can miss subtle multi-sentence nuances, produce malformed JSON, or omit `[SOURCE N]` markers.
   - Mitigation implemented: strict Pydantic schema + quote/number grounding drops ungrounded entities/relations, post-generation numeric verification abstains if the LLM invents numbers, and heuristic fallback citation attribution checks word/number overlap only when grounded.

3. **Real-PDF Evaluation Must Run Locally on Your Laptop**
   - Because real university PDFs contain institutional/sensitive information and cannot be placed in a cloud-connected workspace, all automated workspace runs used synthetic sample PDFs (`data/samples/`) and mocked/synthetic test fixtures.
   - The real-PDF evaluation (`scripts/run_eval.py` -> `manual_grading.csv` -> `scripts/score_eval.py`) is built and documented in [EVALUATION_GUIDE.md](file:///c:/Users/dheer/Documents/csp/docs/EVALUATION_GUIDE.md) for you to execute locally on your 60–100 real-PDF questions.

4. **OCR Quality Limits**
   - Tesseract v5.4.0 handles printed scanned notices reliably at `250 DPI`, but heavily skewed scans, low-DPI photocopies, complex multi-column scans, or handwritten notes can produce low confidence (`< 60.0`), requiring explicit admin review acknowledgment before Go-Live.

5. **Single-Host Local Deployment**
   - Background ingestion uses FastAPI `BackgroundTasks` and local SQLite + Docker Neo4j on one machine. If the FastAPI process stops mid-job, interrupted jobs recover cleanly via `POST /api/v1/admin/jobs/{job_id}/resume` using saved JSON step checkpoints, rather than auto-restarting via a distributed broker.
