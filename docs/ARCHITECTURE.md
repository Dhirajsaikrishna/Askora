# System Architecture

This document describes the architecture, data flows, Neo4j schema, and security controls of **Askora (Local Graph RAG University Policy Assistant)**.

---

## 1. High-Level Local Architecture

Everything runs locally on a single machine (no cloud LLMs, no external APIs, no message brokers):

```mermaid
flowchart LR
    U[Student or Admin Browser<br/>http://127.0.0.1:5173] -->|Vite proxy /api & /health| API[FastAPI Backend<br/>http://127.0.0.1:8000]
    API -->|Auth, Jobs, Authority Policy| SQL[(SQLite<br/>data/app.db)]
    API -->|PDF Uploads & Checkpoints| FS[(Local Disk<br/>data/uploads & data/jobs)]
    API -->|Chunks, Vectors, Graph, Cypher| NEO[(Neo4j 5.26 Community<br/>bolt://127.0.0.1:7687)]
    API -->|OCR on scanned pages| OCR[Tesseract OCR]
    API -->|Embeddings & Chat JSON| OLL[Ollama Local Server<br/>qwen2.5:3b + nomic-embed-text]
```

---

## 2. Core Components

| Component | Module / Location | Responsibility |
| --- | --- | --- |
| **React Frontend** | `frontend/src/` | Student FAQ interface (`Askora`, `Your University, Your Questions` centered search, newest-first answers, right-side verified citations with PDF page links, abstentions, conflicts) and Admin Portal (`Askora \| Admin Portal`, centered rate-limited login, fixed sidebar navigation, upload, stage tracking, Go-Live & job cleanup in Background Ingestion Jobs, document title/metadata editing, retire/reactivate/permanent delete, graph inspection, authority ranks, pending graph review). |
| **FastAPI API** | `backend/app/api/` | Versioned JSON REST endpoints (`/api/v1/...`), `/health/live`, `/health/ready`, structured JSON logging with `X-Request-ID`, consistent `ErrorResponse` envelopes, and security headers. |
| **Ingestion Worker** | `backend/app/services/ingestion_worker.py` | Background task running resumable stages (`VALIDATED -> EXTRACTED -> CHUNKED -> EMBEDDED -> GRAPHED -> PENDING_REVIEW`) with per-step checkpoints. |
| **PDF & OCR Pipeline** | `backend/app/services/pdf_ingest.py`, `ocr.py` | Signature/structure validation, SHA-256 hashing, page limit (`MAX_PDF_PAGES`), pixel-capped OCR fallback via Tesseract, header/footer removal, table preservation, and overlapping chunking. |
| **Graph Extraction** | `backend/app/services/graph_extract.py` | Pre-filters non-policy chunks, extracts structured JSON via Ollama (`qwen2.5:3b`), validates every quote & number against source chunk text, normalizes entity IDs, and tags edges `extracted` vs. `inferred`. |
| **Neo4j Repository** | `backend/app/db/neo4j_repo.py`, `neo4j_graph.py`, `neo4j_schema.py` | Parameterized Cypher only, unique constraints, vector index (`768` dims, cosine), full-text index, atomic Go-Live transaction, and 1–2 hop graph traversal. |
| **QA & Verification** | `backend/app/services/qa.py`, `authority.py` | Selective graph trigger, active/effective/year/program filtering, authority-rank precedence, equal-rank conflict detection, post-generation numeric grounding verification, and abstention. |
| **Evaluation Suite** | `backend/app/services/eval_compare.py`, `scripts/run_eval.py`, `scripts/score_eval.py` | Gold-labeled Baseline vs. Graph comparison, Windows process RSS memory, latency (`avg` & `p95`), CSV manual grading workflow, and threshold scorecard. |

---

## 3. Neo4j Schema & Provenance Model

- **Document Hierarchy Nodes**:
  - `SourceDocument` (`doc_id` unique = file SHA-256, `title`, `category`)
  - `DocumentVersion` (`version_id` unique = `<doc_id>:<version_label>`, `status`, `effective_date`, `academic_year`, `applicable_programs`, `needs_review`, graph summary counts)
  - `TextChunk` (`chunk_id` unique derived from version, page, position, and text hash; `text`, `embedding`, `page_number`)
- **Domain Graph Nodes** (created only when grounded in text):
  - `Rule`, `AttendanceRequirement`, `Fee`, `Deadline`, `Program`
- **Relationships**:
  - `HAS_VERSION`, `CONTAINS`, `SUPERSEDES` (document governance)
  - `SUPPORTED_BY` (entity -> `TextChunk` with `chunk_id`, `page_number`, `evidence_quote`)
  - `APPLIES_TO`, `HAS_DEADLINE`, `REQUIRES`, `AFFECTS` (each storing `rel_id`, `version_id`, `source_chunk_id`, `page_number`, `evidence_quote`, `extraction_type` in `{"extracted", "inferred"}`, `review_status` in `{"approved", "pending_review", "rejected"}`)

---

## 4. Retrieval Flow: Stage A (Baseline) vs. Stage B (Graph-Enhanced)

1. **Query analysis**: extracts explicit/inferred academic year and evaluates `should_use_graph_traversal(question)`. Plain single-fact questions skip graph traversal (`0%`). Specific cues (`exception`, `condonation`, `eligible`, `detained`, `supplementary`, `medical`, `penalty`, `after deadline`, etc.) enable graph traversal.
2. **Stage A (Baseline)**: embeds the question (`nomic-embed-text`), runs Neo4j vector + full-text queries filtered strictly to `v.status = 'ACTIVE'`, `effective_date <= as_of_date`, `academic_year`, and case-insensitive `applicable_programs`, and merges via Reciprocal Rank Fusion (`k = 60`).
3. **Stage B (Graph Traversal, only when triggered)**: expands 1–2 hops from seed chunk entities across `review_status = 'approved'` edges (blocking 2-hop expansion through `Program` hub nodes) to fetch additional `ACTIVE` chunks.
4. **Authority & Conflict Check**: sorts by category authority rank; higher rank resolves conflicts, while equal ranks surface **both** conflicting sources to the student (`conflict_detected: true`).
5. **Post-Generation Grounding Verification**: wraps `<evidence>` blocks as untrusted data, rejects answers with unverified citations or ungrounded numbers/dates, and abstains cleanly when evidence is insufficient.

---

## 5. Security & Reliability Controls

- **Admin auth**: Argon2id password hashes (`pwdlib`), random revocable Bearer tokens with TTL in SQLite, `Cache-Control: no-store` on `/api/v1/admin/*`, and per-IP login rate limiting.
- **Upload defense**: max upload bytes (`MAX_UPLOAD_MB`), real `%PDF-` header check, PyMuPDF structure/encryption check, page cap (`MAX_PDF_PAGES`), OCR pixel cap (`16M` pixels), UUID filenames stored outside public static directories, and `ACTIVE`-only PDF streaming on `/api/v1/documents/{doc_id}/pdf`.
- **Database & LLM safety**: parameterized Cypher only (`$param`), bounded retries with exponential backoff, explicit `503` service unavailable responses when Neo4j or Ollama is down, and sanitized error JSON with no stack traces.
