# Live Project Demo Script

Estimated duration: **5 to 8 minutes** (Windows PowerShell).

---

## 1. Pre-Demo Startup (1 command)

Open PowerShell in `c:\Users\dheer\Documents\csp` (with Docker Desktop and Ollama running):

```powershell
.\scripts\start.ps1
```

Confirm output prints **`System is READY`** and URLs:
- Web UI: `http://127.0.0.1:5173`
- API OpenAPI Docs: `http://127.0.0.1:8000/docs`

---

## 2. Admin Governance Walkthrough (2–3 minutes)

1. Open `http://127.0.0.1:5173` -> notice the green status indicator on the **`Askora`** Student FAQ header.
2. Click **`Admin Portal`** -> sign in on the centered login card with your local admin username and password (protected by a 5-attempt / 2-minute rate limit with countdown) and notice **`Services: Ready`**.
3. **Upload a PDF**:
   - In the left sidebar, click **Document Ingestion → Upload University PDF**.
   - Select `data\samples\sample_academic_regulations.pdf`, set category `regulations`, effective date `2025-07-01`, academic year `2025-26`, programs `B.Tech`, and click **`Upload and Process PDF`**.
   - Show the live stage progress (`UPLOADED -> VALIDATED -> EXTRACTED -> CHUNKED -> EMBEDDED -> GRAPHED -> PENDING_REVIEW`) and point out that students **cannot** retrieve it yet while in `PENDING_REVIEW`.
4. **Go-Live Approval**:
   - Open **Document Ingestion → Background Ingestion Jobs**.
   - Click **`Approve Go-Live`** -> **`Confirm Go-Live`** -> status changes atomically to **`ACTIVE`**.
5. **Inspect Graph & Metadata Editing**:
   - Open **Policy Governance → Versions and Actions**.
   - Click **`Inspect Graph`** to show extracted Entities and Relationships with page numbers and evidence quotes.
   - Click **`Edit Metadata`** to show administrators can rename **Document title** or adjust category, effective date, academic year, and applicable programs.
6. **Authority & Inferred Graph Review**:
   - Open **Policy Governance → Authority and Graph Review** to show **Pending Inferred Graph Relationships** at the top and the **Authority Rank Policy** table (`regulations` outranks `notice` / `circular`) below.

---

## 3. Student FAQ Walkthrough (2–3 minutes)

1. Switch to **`Student FAQ`** (**`Your University, Your Questions`**).
2. **Single-fact lookup (Graph Skipped)**:
   - Ask: `What is the minimum attendance required for B.Tech?`
   - Show the concise cited answer in the centered **Answers** card and click **`Open PDF page 1`** in the right-hand **Citations** panel to open page 1 of the active PDF.
3. **Multi-rule / Exception Question (Graph Triggered)**:
   - Ask: `Are there any exceptions or medical condonation rules for attendance?`
   - Point out that the **most recent question's answer and citations appear at the top** of both panels, and explain that exception/condonation cues automatically triggered 1–2 hop graph traversal in the backend.
4. **Abstention (No Guessing)**:
   - Ask: `What is the campus shuttle bus schedule to the airport?`
   - Show the **`Abstained (NO_ACTIVE_CHUNKS / LOW_RELEVANCE_EVIDENCE)`** banner proving the system refuses to guess when evidence is missing.
5. **Retire / Reactivate / Delete & Withdraw Test (Optional)**:
   - In **Admin Portal → Policy Governance → Versions and Actions**, click **`Retire`** on the version -> ask the attendance question again in **Student FAQ** -> show it immediately stops retrieving retired rules. You can then click **`Reactivate`** to restore it, or click **`Delete`** (only enabled after retiring) to permanently remove a non-`ACTIVE` version.

---

## 4. Backup & Verification Highlight (1 minute)

Show offline backup/restore capability and automated test suite:

```powershell
.\scripts\backup_neo4j.ps1
.\.venv\Scripts\python.exe -m pytest backend -v
npm.cmd --prefix frontend test
.\scripts\stop.ps1
```
