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

1. Open `http://127.0.0.1:5173` -> notice the green **`Services: Ready`** indicator.
2. Click **`Admin Console`** -> sign in with `admin` and your password.
3. **Upload a PDF**:
   - Select `data\samples\sample_academic_regulations.pdf`, set category `regulations`, effective date `2025-07-01`, academic year `2025-26`, programs `B.Tech`, and click **`Upload and Process PDF`**.
   - Show the live stage progress (`UPLOADED -> VALIDATED -> EXTRACTED -> CHUNKED -> EMBEDDED -> GRAPHED -> PENDING_REVIEW`) and point out that students **cannot** retrieve it yet while in `PENDING_REVIEW`.
4. **Go-Live Approval**:
   - Open **`Versions and Actions`** -> click **`Inspect Graph`** to show extracted entities (`AttendanceRequirement`, `Fee`, `Deadline`, `Program`) and provenance page numbers.
   - Click **`Approve Go-Live`** -> **`Confirm Go-Live`** -> status changes atomically to **`ACTIVE`**.
5. **Authority Policy**:
   - Open **`Authority and Graph Review`** to show category ranks (`regulations` outranks `notice` / `circular`) and the pending inferred-relationship review queue.

---

## 3. Student FAQ Walkthrough (2–3 minutes)

1. Switch to **`Student FAQ`**.
2. **Single-fact lookup (Graph Skipped)**:
   - Ask: `What is the minimum attendance required for B.Tech?`
   - Show the concise cited answer, metadata badge **`Graph traversal skipped (direct lookup)`**, and click **`Open PDF page 1`** in the right-hand Citation Panel to open page 1 of the active PDF.
3. **Multi-rule / Exception Follow-up (Graph Triggered)**:
   - Click the follow-up button **`Are there any exceptions or medical condonation rules for this?`**
   - Point out **`Graph trigger: exception_or_condonation`** and verified graph links.
4. **Abstention (No Guessing)**:
   - Ask: `What is the campus shuttle bus schedule to the airport?`
   - Show the **`Abstained (NO_ACTIVE_CHUNKS / LOW_RELEVANCE_EVIDENCE)`** banner proving the system refuses to guess when evidence is missing.
5. **Retire / Withdraw Test (Optional)**:
   - In Admin Console -> **`Retire`** the version -> ask the attendance question again in Student FAQ -> show it immediately stops retrieving retired rules.

---

## 4. Backup & Verification Highlight (1 minute)

Show offline backup/restore capability and automated test suite:

```powershell
.\scripts\backup_neo4j.ps1
.\.venv\Scripts\python.exe -m pytest backend -v
npm.cmd --prefix frontend test
.\scripts\stop.ps1
```
