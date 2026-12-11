---
trigger: always_on
---

# Project Rules

Read `docs/PROJECT_PLAN.md` before every task.

## FIXED DECISIONS (do not change without asking the user)

- Everything runs locally. No hosted LLM, no paid API, no cloud services for the application.
- LLM: Ollama, running locally. Embeddings: a local model served through Ollama or a local Python library.
- Stack: Python 3.12, FastAPI, Neo4j, React, pytest.
- Machine: Windows, PowerShell only, 15.7 GB RAM, Intel i7-1355U, integrated graphics only (no NVIDIA GPU), about 305 GB free disk. Git 2.53+ and Python 3.12.10 are installed. Use Docker Desktop for Neo4j if available, or fall back to native Neo4j if Docker is not feasible.
- Choose models that run acceptably on CPU with this RAM. Check current Ollama model availability and sizes before choosing. Do not guess model names or sizes. Propose candidates with RAM estimates and let the user approve.
- Build and test locally first. Cloud deployment only if the university approves later. Do not build cloud deployment now, but keep the project portable (configuration through environment variables, containerized services).
- Privacy: real university PDFs must NEVER be committed to Git or placed in this workspace, because this agent's models run in the cloud. Use small non-sensitive sample PDFs in `data/samples/` only. The user will run real-PDF ingestion and evaluation locally and must be given exact commands for that.

## HOW TO WORK (mandatory)

1. One milestone at a time, only the one named by the user. Do not start later milestones.
2. For EVERY milestone: first give an implementation plan and task list and STOP for user approval. After approval, build it. Then run the tests, show real command output, give a milestone report, and STOP for user "continue".
3. Never invent library names, APIs, versions, configuration options, Cypher syntax, Ollama behavior, or test results. Check current official documentation before using version-sensitive features, and state what was checked. Pin dependency versions in requirements files.
4. Never claim something works until you ran it and saw it work. Report the exact command and its real output. If something fails, show the error, explain it, and fix it. Never fabricate benchmark numbers or accuracy figures.
5. If a tool is missing (Docker, Tesseract, Ollama, Node.js), tell the user and guide them. Do not silently install or work around it.
6. Do not silently delete or rewrite working files. Explain every change and its impact.
7. Keep file names, imports, API contracts, database schema, environment variables, and dependencies consistent across milestones.
8. Keep modules small and clearly separated. Use type hints, validation, error handling, and logging. No placeholder or TODO code for security features. No unnecessary abstractions.
9. Do not add features the user did not ask for. If something is worth adding, propose it and wait.
10. Each milestone report states: what was built, tests run with real output, acceptance criteria met or not, what is NOT verified, known risks. Use the labels "implemented", "tested", "deployed", and "independently verified" correctly, since they mean different things.
11. Clearly separate confirmed facts, assumptions, proposals, implemented functionality, and measured results.
12. If essential information is missing, ask ONE focused question. Otherwise state the assumption and continue.

## EXPLAIN LIKE I AM A BEGINNER

The user is a third-year B.Tech student who knows Java, Python, basic DBMS, and Git, and does not know RAG, Neo4j, or FastAPI well. For every milestone and every important file:
- Explain what it is, why we need it, and how it works in plain language, step by step, BEFORE showing code.
- Define each new term the first time it appears (embedding, chunk, vector index, node, relationship, Cypher, idempotency, OCR, etc.) with a simple analogy.
- Comment the code so the user can explain it in a project review.
- Give exact PowerShell commands, the expected output, and common errors with fixes.
- End each milestone with "How to explain this in my viva": 3 to 5 likely reviewer questions with answers.

## SECURITY AND RELIABILITY (required from the first endpoint)

- Admin authentication before any upload endpoint exists: hashed passwords with a modern algorithm, session expiry and revocation, server-side permission checks on every admin endpoint, login rate limiting, CSRF protection if cookies are used, restrictive CORS, security headers.
- Upload checks on real file type (not just extension) and size, safe server-generated filenames, files stored outside public folders.
- Credentials only in environment variables. Provide `.env.example` with placeholders. `.env` in `.gitignore`. Never commit secrets.
- Parameterized Cypher only. Never build queries from user text.
- Timeout and bounded retries with backoff on every Ollama and database call.
- `/health/live` and `/health/ready` endpoints, structured logs with request IDs, no student personal data or secrets in logs.
- Consistent API error format, pagination, automatic OpenAPI docs, no stack traces in responses.
- Repeatable Neo4j setup script. A Neo4j offline backup and a restore that is actually tested.
- Before accepting each milestone, run `pip-audit`, `npm audit` (once the frontend exists), and a secret scan, and report the real output.
- If Neo4j or Ollama is down, show a clear "service unavailable" message. Never guess an answer.
- Address malicious PDFs, resource exhaustion from large uploads, and prompt injection inside documents, each with a test.

## FRONTEND AND UI RULES

Build two working interfaces wired to the real API:
- Student: question box, answer, citation panel showing document, version, and page (linking to the PDF page where practical), abstention and conflict messages, follow-up questions.
- Admin: login, upload, processing status per stage, document table with version, category, status, and errors, replace and retire actions, authority and effective-date settings.
- Every visible feature must be implemented, or clearly labelled "prototype".
- Design like a real, custom, credible university technology product: strong information hierarchy, restrained neutral palette (not pure white) with one muted accent, a distinctive but suitable font pairing (state choices), modestly rounded corners, clear processing states.
- Accessibility: keyboard navigation, visible focus, good contrast, labelled forms, reduced-motion support, phone layout.
- Do NOT use: gradients, glass effects, radial orbs, dot grids, drop shadows, big rounded corners, hover animations, animated arrows, skeleton loaders, emoji, sparkle icons, purple-and-black palettes, neon or rainbow colors, pure white backgrounds, generic pastel styling, generic three-feature-card layouts, bento grids, fake testimonials, pricing tiers, terminal-window mockups, template Terms of Service or Privacy Policy filler, the fonts Inter, Geist, and Space Grotesk, a UI made entirely of Lucide icons, checkmark bullet lists, em dashes in UI text, and the phrasing "It's not X, it's Y".
