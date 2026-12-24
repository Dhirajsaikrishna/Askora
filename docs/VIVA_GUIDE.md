# B.Tech Project Viva / Reviewer Question & Answer Guide

---

## 1. Architecture & RAG Fundamentals

**Q1: What is RAG, and why didn't you just fine-tune an LLM on university PDFs?**
- **Answer**: RAG (Retrieval-Augmented Generation) keeps university PDFs in a searchable database (Neo4j), retrieves only relevant passages at question time, and tells the local LLM (`qwen2.5:3b`) to answer strictly from those passages with citations. Fine-tuning bakes outdated rules into model weights, cannot provide page-level citations, and cannot instantly withdraw a superseded circular.

**Q2: Why use hybrid search (vector + full-text) instead of vector search alone?**
- **Answer**: Vector search (`nomic-embed-text`) understands synonyms and phrasing (like "attendance shortage" vs. "minimum attendance"), while full-text keyword search catches exact course codes, percentages (`75%`), rupee amounts (`Rs. 500`), and dates (`15 November 2025`). Combining both using Reciprocal Rank Fusion (`RRF`) outperforms either alone.

**Q3: Why does everything run locally instead of using an OpenAI/Gemini API?**
- **Answer**: Institutional privacy and cost. Internal university circulars and regulations should not leave campus hardware, and running `qwen2.5:3b` + `nomic-embed-text` via Ollama alongside Neo4j 5.26 Community Edition in Docker costs zero API fees.

---

## 2. Knowledge Graph & Neo4j Design

**Q4: Why add a Neo4j Knowledge Graph if hybrid search already finds chunks?**
- **Answer**: Multi-rule policy questions often span separate sections or pages (for example, an attendance threshold on page 1, a medical condonation exception, and a supplementary fee on page 2). Graph relationships (`AFFECTS`, `REQUIRES`, `HAS_DEADLINE`, `APPLIES_TO`) connect those rules explicitly. For simple single-fact questions, we skip traversal completely to save latency and avoid noise.

**Q5: How do you prevent LLM extraction hallucinations in the knowledge graph?**
- **Answer**: Every extracted node and relationship must carry an exact verbatim `evidence_quote` from its source chunk, and our validator checks that the quote and every numeric value actually exist in the chunk text. Cross-chunk guesses without quotes grounding both endpoints are tagged `inferred` (`pending_review`) and excluded from student answers until an admin approves them.

**Q6: How do you prevent `Program` nodes (like `B.Tech`) from pulling unrelated rules during traversal?**
- **Answer**: In our 2-hop Cypher query, we explicitly forbid intermediate hops through `Program` nodes (`NOT nodes(path)[1]:Program`), preventing hub explosion across unrelated sections.

---

## 3. Ingestion, OCR, Versioning & Governance

**Q7: How do you handle scanned (image-only) PDFs and bad OCR?**
- **Answer**: Each page is first checked for selectable digital text using PyMuPDF. Only pages below a text threshold are rendered to images (with a `16M` pixel memory guard) and sent to Tesseract OCR. If mean OCR confidence falls below `60%`, the version is flagged `needs_review = true`, and Go-Live approval blocks until an admin explicitly acknowledges reviewing it.

**Q8: How do you handle duplicate uploads, retries, and updated policies?**
- **Answer**: `doc_id` is the file's SHA-256 hash, so duplicate uploads are detected immediately. Every chunk gets a deterministic `chunk_id`, and Neo4j writes use `MERGE` (idempotency), so resuming or reprocessing never duplicates nodes. Publishing a new version runs in one Neo4j transaction that activates the new version and marks the old one `SUPERSEDED`, while search filters strictly on `v.status = 'ACTIVE'`.

**Q9: What happens if two active documents disagree?**
- **Answer**: We never silently pick the newest PDF. Our SQLite `authority_policies` table gives each category a rank (e.g., `regulations` outranks `notice`). If ranks differ, the higher-authority source takes precedence; if equal-rank active sources disagree on numbers/dates for the same topic, the system flags `conflict_detected = true` and displays both sources with citations.

---

## 4. Security, Reliability & Evaluation

**Q10: How do you protect against malicious PDFs, prompt injection inside PDFs, and unauthorized access?**
- **Answer**: Admin endpoints require Argon2id-authenticated Bearer sessions (`sessionStorage`, rate-limited login, server-side revocation, `Cache-Control: no-store`). Uploads validate real `%PDF-` bytes, file size, encryption, page limits (`MAX_PDF_PAGES`), and OCR bitmap size, storing files under server-generated UUIDs outside public folders. Retrieved PDF text is placed inside `<evidence>` tags marked untrusted, and post-generation checks verify every citation and number/date before showing an answer.

**Q11: How do you prove empirically whether Graph RAG helps over Baseline RAG?**
- **Answer**: In Milestone 5 (`scripts/run_eval.py` and `scripts/score_eval.py`), we run Baseline (`use_graph=False`) and Graph (`use_graph=True`) on the exact same gold-labeled question set covering single-fact, multi-rule, missing-info, contradiction, wrong-academic-year, and version/date cases, and report both improvements and regressions (`graph_helped_ids` vs. `graph_did_not_help_or_hurt_ids`).
