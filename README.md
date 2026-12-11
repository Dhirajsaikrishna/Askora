# University Student FAQ System (Local Graph RAG)

A local-first Question & Answering system for university regulations, policies, circulars, and handbooks using **FastAPI**, **Neo4j**, **Ollama**, and **React**.

> **Privacy Notice:** Real university PDFs must never be placed inside this workspace or committed to Git. Only small non-sensitive sample PDFs belong in `data/samples/`.

---

## Prerequisites (Windows, PowerShell)

- **Python 3.12** (`python --version`)
- **Docker Desktop** running (`docker --version`)
- **Ollama** installed and running (`ollama --version`)
- **Git** (`git --version`)

---

## Milestone 0: Setup & Verification (PowerShell)

Run all commands from the repository root (`c:\Users\dheer\Documents\csp`).

### 1. Create `.env` from `.env.example`

```powershell
Copy-Item .env.example .env
```

Edit `.env` and replace `NEO4J_PASSWORD=CHANGE_ME_LOCAL_DEV_PASSWORD` with a strong local password of your choice.

### 2. Create and activate the Python 3.12 virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r backend\requirements-dev.txt
```

### 3. Pull the approved local Ollama models

```powershell
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
ollama list
```

### 4. Start Neo4j via Docker Compose

Make sure Docker Desktop is running, then run:

```powershell
docker compose up -d
docker compose ps
```

Wait ~20–30 seconds until `csp-neo4j` shows `(healthy)`. You can also open Neo4j Browser at `http://127.0.0.1:7474`.

### 5. Start the FastAPI backend

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload
```

### 6. Verify `/health/live`, `/health/ready`, and OpenAPI docs

In a second PowerShell window:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health/live
Invoke-RestMethod http://127.0.0.1:8000/health/ready
```

Open interactive API docs in your browser: `http://127.0.0.1:8000/docs`

### 7. Run automated tests and security checks

```powershell
cd backend
..\.venv\Scripts\python.exe -m pytest -v
cd ..
.\.venv\Scripts\python.exe -m pip_audit -r backend\requirements.txt
.\.venv\Scripts\python.exe scripts\secret_scan.py
```

---

## Milestone 1: Minimal End-to-End (Auth, Upload Text PDF, Cited QA)

### 1. Initialize Neo4j constraints, vector index, and full-text index

```powershell
.\.venv\Scripts\python.exe scripts\init_neo4j.py
```

### 2. Create a local admin account (stored as an Argon2 hash in `data/app.db`)

```powershell
.\.venv\Scripts\python.exe scripts\create_admin.py --username admin
```

### 3. Upload a text PDF and ask a question via Swagger `/docs`

1. Start FastAPI: `.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload`
2. Open `http://127.0.0.1:8000/docs`.
3. Click **Authorize**, enter your admin `username` and `password`, and authorize.
4. Expand `POST /api/v1/admin/documents/upload`, choose `data/samples/sample_academic_regulations.pdf` (or your own local real PDF path outside this repo), and click **Execute**.
5. Expand `POST /api/v1/ask`, enter e.g. `{"question": "What is the minimum attendance required?"}`, and click **Execute** to receive a cited answer with document, version, and page number.

### Testing your real university PDFs locally (PowerShell)

Keep real PDFs in a private local folder outside this workspace (for example `C:\Users\dheer\Documents\real_university_pdfs\`).

---

## Milestone 2: Robust Ingestion, Scanned PDF OCR & Resumable Jobs

`POST /api/v1/admin/documents/upload` now runs extraction, OCR fallback, header/footer removal, table chunking, embedding, and Neo4j indexing in a background worker and returns a `job_id` (`202 Accepted`).

### 1. Upload a text or scanned PDF and poll job status

```powershell
$token = (Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/admin/login -Form @{ username = "admin"; password = (Read-Host -AsSecureString | ConvertFrom-SecureString -AsPlainText) }).access_token
$headers = @{ Authorization = "Bearer $token" }

$upload = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/admin/documents/upload -Headers $headers -Form @{ file = Get-Item "data/samples/sample_scanned_notice.pdf"; title = "Scanned Hostel Notice"; category = "notices" }
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/v1/admin/jobs/$($upload.job_id)" -Headers $headers
```

### 2. Resume a failed job or reprocess an existing document

```powershell
# Resume a FAILED(step) job from its last saved checkpoint
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/admin/jobs/$($upload.job_id)/resume" -Headers $headers

# Reprocess an existing document without creating duplicate Neo4j chunks
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/admin/documents/$($upload.doc_id)/reprocess" -Headers $headers
```

### 3. Ask a question across uploaded digital and scanned PDFs

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/ask -ContentType "application/json" -Body '{"question":"What is the ID card replacement fee?"}'
```

---

## Milestone 3: Versioning, Authority Policy & Go-Live Transaction

Uploaded PDFs stop at `PENDING_REVIEW` and remain invisible to students until an admin approves Go-Live.

### 1. List pending versions and approve Go-Live (atomic transaction)

```powershell
# List pending versions
Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:8000/api/v1/admin/versions?status=PENDING_REVIEW" -Headers $headers

# Approve version v2 and atomically mark v1 as SUPERSEDED
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/admin/versions/<NEW_VERSION_ID>/approve" -Headers $headers -ContentType "application/json" -Body '{"supersedes_version_id":"<OLD_VERSION_ID>","acknowledge_low_confidence":false}'
```

### 2. Retire a withdrawn document & configure authority policies

```powershell
# Withdraw/retire an outdated document immediately
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/admin/versions/<VERSION_ID>/retire" -Headers $headers -ContentType "application/json" -Body '{"reason":"Replaced by 2026 Senate circular"}'

# View and update category authority ranks
Invoke-RestMethod -Method Get -Uri http://127.0.0.1:8000/api/v1/admin/authority-policies -Headers $headers
Invoke-RestMethod -Method Put -Uri http://127.0.0.1:8000/api/v1/admin/authority-policies/notice -Headers $headers -ContentType "application/json" -Body '{"rank":55,"description":"Campus notices"}'
```

---

## Common Windows PowerShell Errors & Fixes

- **`Activate.ps1 cannot be loaded because running scripts is disabled`**:
  You do not have to change system policy; just call the venv Python directly: `.\.venv\Scripts\python.exe -m pytest`. (Same for `npm.cmd` instead of `npm`.)
- **`NEO4J_PASSWORD` error on `docker compose up -d`**:
  Ensure `.env` exists in the repo root and `NEO4J_PASSWORD` is set inside it.
- **`/health/ready` returns `503 Service Unavailable`**:
  Check `docker compose ps` (is `csp-neo4j` healthy?), confirm Ollama is running (`ollama list`), and verify both `qwen2.5:3b` and `nomic-embed-text` appear in `ollama list`.
