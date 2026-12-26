# Askora — University Policy Assistant (Local Graph RAG)

A local-first Question & Answering web application for university academic regulations, circulars, fee notices, exam guidelines, and handbooks using **FastAPI**, **Neo4j 5.26**, **Ollama**, **Tesseract OCR**, and **React**.

> **Privacy Notice:** Real university PDFs and real ground-truth files must never be placed inside this workspace or committed to Git. Only small non-sensitive sample PDFs belong in `data/samples/`.

---

## Prerequisites (Windows, PowerShell)

- **Python 3.12** (`python --version`)
- **Docker Desktop** running (`docker --version`)
- **Ollama** installed and running (`ollama --version`)
- **Node.js & npm** (`node --version`, `npm.cmd --version`)
- **Tesseract OCR** (`tesseract --version` or installed at `C:\Program Files\Tesseract-OCR\tesseract.exe`)
- **Git** (`git --version`)

---

## Fresh-Clone Setup (PowerShell)

Run all commands from the repository root (`c:\Users\dheer\Documents\csp`).

### 1. Create `.env` from `.env.example`

```powershell
Copy-Item .env.example .env
```

Edit `.env` and replace `NEO4J_PASSWORD=CHANGE_ME_LOCAL_DEV_PASSWORD` with a strong local password of your choice.

### 2. Install Python and Frontend Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements-dev.txt
npm.cmd --prefix frontend install --save-exact
```

### 3. Pull Local Ollama Models

```powershell
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
ollama list
```

### 4. Create Your Local Admin User

```powershell
$sec = Read-Host "Enter admin password (min 10 chars)" -AsSecureString
$env:ADMIN_PW = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
.\.venv\Scripts\python.exe scripts\create_admin.py --username admin --password-env ADMIN_PW
Remove-Item Env:ADMIN_PW
```

---

## One-Command Startup & Shutdown

Make sure **Docker Desktop** and **Ollama** are running, then launch Neo4j, schema init, FastAPI (`127.0.0.1:8000`), and React (`127.0.0.1:5173`) in one command:

```powershell
.\scripts\start.ps1
```

Open **`http://127.0.0.1:5173`** in your browser (or `http://127.0.0.1:8000/docs` for Swagger OpenAPI).

To run only the pre-flight service checks without launching background servers:

```powershell
.\scripts\start.ps1 -CheckOnly
```

To stop background servers cleanly later:

```powershell
.\scripts\stop.ps1
# Or also stop the Neo4j container:
.\scripts\stop.ps1 -StopNeo4j
```

*(Manual two-terminal startup is also supported: Terminal 1 runs `.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload`, Terminal 2 runs `npm.cmd --prefix frontend run dev`.)*

---

## Testing, Audits & Security Scans

```powershell
# Backend tests (Milestones 0 through 7)
.\.venv\Scripts\python.exe -m pytest backend -v

# Frontend tests and production build
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build

# Dependency & secret/privacy audits
.\.venv\Scripts\python.exe -m pip_audit -r backend\requirements.txt
npm.cmd --prefix frontend audit
.\.venv\Scripts\python.exe scripts\secret_scan.py
```

---

## Real-PDF Evaluation (Baseline RAG vs. Graph-Enhanced RAG)

Keep your real university PDFs and evaluation JSON **outside** this repository (for example `C:\Users\dheer\Documents\university_eval\`). Full walkthrough: [docs/EVALUATION_GUIDE.md](docs/EVALUATION_GUIDE.md).

```powershell
# Quick synthetic sample comparison (demonstration only)
.\.venv\Scripts\python.exe scripts\compare_rag_vs_graph.py --questions data\eval\sample_questions.json

# Full evaluation run exporting manual_grading.csv + graph_edge_sample.csv
.\.venv\Scripts\python.exe scripts\run_eval.py `
  --questions C:\Users\dheer\Documents\university_eval\real_questions.json `
  --out-dir C:\Users\dheer\Documents\university_eval\run1

# Compute final scorecard after filling yes/no grades
.\.venv\Scripts\python.exe scripts\score_eval.py `
  --raw C:\Users\dheer\Documents\university_eval\run1\raw_results.json `
  --grading C:\Users\dheer\Documents\university_eval\run1\manual_grading.csv `
  --edges C:\Users\dheer\Documents\university_eval\run1\graph_edge_sample.csv `
  --output C:\Users\dheer\Documents\university_eval\run1\final_scorecard.json
```

---

## Neo4j + SQLite Offline Backup & Restore

```powershell
# Create an offline dump (data\backups\backup_<timestamp>\neo4j.dump + app.db)
.\scripts\backup_neo4j.ps1

# Restore from a backup folder and verify all Neo4j indexes
.\scripts\restore_neo4j.ps1 -BackupDir data\backups\backup_<timestamp>
```

---

## Project Documentation

- [Project Plan & Requirements](docs/PROJECT_PLAN.md)
- [System Architecture & Neo4j Schema](docs/ARCHITECTURE.md)
- [Evaluation Guide (Baseline vs. Graph)](docs/EVALUATION_GUIDE.md)
- [Known Limitations](docs/KNOWN_LIMITATIONS.md)
- [Live Demo Script](docs/DEMO_SCRIPT.md)
- [Viva Question & Answer Guide](docs/VIVA_GUIDE.md)

---

## Common Windows PowerShell Errors & Fixes

- **`Activate.ps1 cannot be loaded because running scripts is disabled`**:
  Call the venv Python directly (`.\.venv\Scripts\python.exe ...`) and `npm.cmd` instead of `npm`.
- **`Neo4j authentication failed (Unauthorized)` after changing `.env`**:
  Neo4j stores its initial password in the `csp_neo4j_data` volume. If `.env` changed after first creation and you have no important Neo4j data, run `docker compose down -v; docker compose up -d --wait; .\.venv\Scripts\python.exe scripts\init_neo4j.py`.
- **`/health/ready` returns `503 Service Unavailable`**:
  Ensure Docker Desktop is open (`docker compose ps` shows `csp-neo4j` healthy), Ollama is running (`ollama list`), and both `qwen2.5:3b` and `nomic-embed-text` are pulled.
- **Large PDF graph extraction takes a long time on CPU**:
  `qwen2.5:3b` runs on CPU (`~48 s/chunk` measured on `i7-1355U`). Per-chunk checkpoints let you `POST /api/v1/admin/jobs/{job_id}/resume` without losing work, or set `GRAPH_EXTRACTION_ENABLED=false` in `.env` for non-rule handbooks.
