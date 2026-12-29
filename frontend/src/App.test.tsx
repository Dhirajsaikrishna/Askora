import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";

function mockJsonResponse(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function getRequestUrl(input: RequestInfo | URL): string {
  if (typeof input === "string") return input;
  if (input instanceof URL) return input.toString();
  return input.url;
}

describe("University FAQ Frontend (Student & Admin)", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows service unavailable alert when Neo4j or Ollama is down", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          status: "unavailable",
          services: {
            neo4j: { status: "unavailable", latency_ms: null, detail: "Down", models_present: null },
            ollama: { status: "ok", latency_ms: 12.4, detail: "OK", models_present: {} },
          },
        },
        503
      )
    );

    render(<App />);
    expect(await screen.findByText(/Service unavailable:/i)).toBeInTheDocument();
    expect(screen.getByRole("status", { name: /Services unavailable/i })).toBeInTheDocument();
  });

  it("handles student question, citations linking to PDF page, conflicts, and follow-up", async () => {
    const user = userEvent.setup();
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = getRequestUrl(input);
      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 8.1, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 15.2, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/ask")) {
        return mockJsonResponse({
          answer: "Attendance must be 75% [SOURCE 1]. Condonation fee is Rs. 500 or Rs. 750 [SOURCE 2].",
          abstained: false,
          abstention_reason: null,
          conflict_detected: true,
          conflict_details: [
            {
              doc_id: "doc1",
              document_name: "Circular A",
              version_label: "v1",
              category: "circular",
              authority_rank: 70,
              effective_date: "2025-07-01",
              page_number: 1,
              snippet: "Condonation fee is Rs. 500.",
            },
            {
              doc_id: "doc2",
              document_name: "Circular B",
              version_label: "v1",
              category: "circular",
              authority_rank: 70,
              effective_date: "2025-08-01",
              page_number: 2,
              snippet: "Condonation fee is Rs. 750.",
            },
          ],
          citations: [
            {
              source_number: 1,
              doc_id: "doc1",
              document_name: "Academic Regulations",
              version_label: "v1",
              page_number: 2,
              chunk_id: "c1",
              snippet: "Students must maintain 75% attendance.",
              category: "regulations",
              effective_date: "2025-07-01",
            },
          ],
          graph_traversal_used: true,
          graph_trigger_reason: "exception_or_condonation",
          graph_extra_chunks_added: 1,
          graph_facts_used: ["Medical Condonation --[REQUIRES]--> Fee (v1, p.2)"],
          latency_ms: 145.2,
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    render(<App />);
    await screen.findByRole("status", { name: /Services ready/i });

    await user.type(
      screen.getByLabelText(/Your question/i),
      "What is the attendance rule and condonation fee?"
    );
    await user.click(screen.getByRole("button", { name: /Ask Question/i }));

    expect(await screen.findByText(/Policy Conflict Flagged:/i)).toBeInTheDocument();
    expect(screen.getByText(/Academic Regulations/i)).toBeInTheDocument();
    // Verify student view omits developer debug telemetry & clutter
    expect(screen.queryByRole("button", { name: /View citations|Showing citations/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/145\.2 ms/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/Verified graph links used/i)).not.toBeInTheDocument();
    const pdfLink = screen.getByRole("link", { name: /Open PDF page 2/i });
    expect(pdfLink).toHaveAttribute(
      "href",
      "/api/v1/documents/doc1/pdf?version_label=v1#page=2"
    );

    expect(screen.queryByRole("button", { name: /Send Follow-up/i })).not.toBeInTheDocument();

    await user.type(screen.getByLabelText(/Your question/i), "What deadline applies?");
    await user.click(screen.getByRole("button", { name: /Ask Question/i }));

    await waitFor(() => {
      const askCalls = fetchMock.mock.calls.filter(([u]) =>
        getRequestUrl(u).endsWith("/api/v1/ask")
      );
      expect(askCalls).toHaveLength(2);
    });

    // Verify most recent question/answer and its citations both appear at the top
    const answersSection = screen.getByLabelText(/Ask university policy question/i);
    const answerQuestions = await within(answersSection).findAllByText(
      /What is the attendance rule and condonation fee\?|What deadline applies\?/i
    );
    expect(answerQuestions[0]).toHaveTextContent(/What deadline applies\?/i);
    expect(answerQuestions[1]).toHaveTextContent(/What is the attendance rule and condonation fee\?/i);

    const citationsPanel = screen.getByLabelText(/Verified Citations/i);
    const citationQuestions = await within(citationsPanel).findAllByText(
      /What is the attendance rule and condonation fee\?|What deadline applies\?/i
    );
    expect(citationQuestions[0]).toHaveTextContent(/What deadline applies\?/i);
    expect(citationQuestions[1]).toHaveTextContent(/What is the attendance rule and condonation fee\?/i);
  });

  it("authenticates admin, shows upload stage progress, approves go-live, and updates authority policy", async () => {
    const user = userEvent.setup();
    let approved = false;
    let docTitle = "Sample Regs";

    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = getRequestUrl(input);
      const method = init?.method || "GET";

      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 5.0, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 10.0, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/admin/login")) {
        const rawBody = typeof init?.body === "string" ? init.body : "";
        if (rawBody.includes("WrongPassword123")) {
          return mockJsonResponse(
            {
              error: {
                code: "INVALID_CREDENTIALS",
                message: "Invalid username or password.",
                request_id: "req-1",
                details: null,
              },
            },
            401
          );
        }
        return mockJsonResponse({
          access_token: "tok-123",
          token_type: "bearer",
          expires_at: "2026-12-19T00:00:00Z",
        });
      }
      if (url.endsWith("/api/v1/admin/me")) {
        return mockJsonResponse({ id: 1, username: "admin" });
      }
      if (url.includes("/api/v1/admin/jobs?")) {
        return mockJsonResponse({
          total: 1,
          limit: 30,
          offset: 0,
          items: [
            {
              job_id: "job-1",
              doc_id: "d1",
              version_id: "d1:v1",
              title: docTitle,
              version_label: "v1",
              category: "regulations",
              original_filename: "sample.pdf",
              stored_filename: "uuid.pdf",
              uploaded_by: "admin",
              status: approved ? "ACTIVE" : "PENDING_REVIEW",
              last_completed_step: approved ? "ACTIVE" : "PENDING_REVIEW",
              failed_step: null,
              error_message: null,
              page_count: 2,
              ocr_pages: [],
              low_confidence_pages: [],
              needs_review: false,
              chunk_count: 2,
              graph_entities_count: 4,
              graph_relations_count: 2,
              graph_warnings: 1,
              graph_warning_messages: [
                "d1:v1:p1:0: dropped ungrounded entity (quote mismatch)",
              ],
              graph_chunks_done: 2,
              graph_chunks_total: 2,
              graph_chunks_skipped: 0,
              effective_date: "2025-07-01",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              replaces_version_id: null,
              approved_by: approved ? "admin" : null,
              approved_at: approved ? "2026-12-18T00:01:00Z" : null,
              retired_by: null,
              retired_at: null,
              retirement_reason: null,
              created_at: "2026-12-18T00:00:00Z",
              updated_at: "2026-12-18T00:00:05Z",
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/documents/upload")) {
        return mockJsonResponse(
          {
            job_id: "job-1",
            doc_id: "d1",
            version_id: "d1:v1",
            title: "Sample Regs",
            version_label: "v1",
            category: "regulations",
            status: "VALIDATED",
            page_count: 2,
            duplicate: false,
            message: "PDF validated and queued for background ingestion.",
          },
          202
        );
      }
      if (url.endsWith("/api/v1/admin/jobs/job-1")) {
        return mockJsonResponse({
          job_id: "job-1",
          doc_id: "d1",
          version_id: "d1:v1",
          title: "Sample Regs",
          version_label: "v1",
          category: "regulations",
          original_filename: "sample.pdf",
          stored_filename: "uuid.pdf",
          uploaded_by: "admin",
          status: "PENDING_REVIEW",
          last_completed_step: "PENDING_REVIEW",
          failed_step: null,
          error_message: null,
          page_count: 2,
          ocr_pages: [],
          low_confidence_pages: [],
          needs_review: false,
          chunk_count: 2,
          graph_entities_count: 4,
          graph_relations_count: 2,
          graph_warnings: 0,
          graph_warning_messages: [],
          graph_chunks_done: 2,
          graph_chunks_total: 2,
          graph_chunks_skipped: 0,
          effective_date: "2025-07-01",
          academic_year: "2025-26",
          applicable_programs: ["ALL"],
          replaces_version_id: null,
          approved_by: null,
          approved_at: null,
          retired_by: null,
          retired_at: null,
          retirement_reason: null,
          created_at: "2026-12-18T00:00:00Z",
          updated_at: "2026-12-18T00:00:05Z",
        });
      }
      if (url.includes("/api/v1/admin/versions?")) {
        return mockJsonResponse({
          total: 1,
          limit: 50,
          offset: 0,
          items: [
            {
              doc_id: "d1",
              document_name: docTitle,
              version_id: "d1:v1",
              version_label: "v1",
              category: "regulations",
              status: approved ? "ACTIVE" : "PENDING_REVIEW",
              effective_date: "2025-07-01",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              page_count: 2,
              chunk_count: 2,
              needs_review: false,
              uploaded_by: "admin",
              uploaded_at: "2026-12-18T00:00:00Z",
              graph_entities_count: 4,
              graph_relations_count: 2,
              graph_warnings: 1,
              graph_warning_messages: [
                "d1:v1:p1:0: dropped ungrounded entity (quote mismatch)",
              ],
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/versions/d1%3Av1/graph")) {
        return mockJsonResponse({
          version_id: "d1:v1",
          entities: [
            {
              entity_id: "ent-1",
              entity_type: "AttendanceRequirement",
              name: "75% Attendance",
              summary: "Minimum 75% attendance required.",
              key_value: "75%",
              source_chunk_ids: ["c1"],
              page_numbers: [1],
              extraction_type: "extracted",
              review_status: "approved",
            },
          ],
          relations: [
            {
              rel_id: "rel-1",
              relation_type: "APPLIES_TO",
              source_entity_id: "ent-1",
              source_name: "75% Attendance",
              source_label: "AttendanceRequirement",
              target_entity_id: "ent-2",
              target_name: "B.Tech",
              target_label: "Program",
              version_id: "d1:v1",
              document_name: docTitle,
              source_chunk_id: "c1",
              page_number: 1,
              evidence_quote: "B.Tech students must maintain 75% attendance.",
              extraction_type: "extracted",
              review_status: "approved",
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/versions/d1%3Av1/metadata") && method === "PATCH") {
        const body = JSON.parse(String(init?.body || "{}"));
        if (body.document_name) {
          docTitle = body.document_name;
        }
        return mockJsonResponse({
          doc_id: "d1",
          document_name: docTitle,
          version_id: "d1:v1",
          version_label: "v1",
          category: body.category || "regulations",
          status: approved ? "ACTIVE" : "PENDING_REVIEW",
          effective_date: body.effective_date || "2025-07-01",
          academic_year: body.academic_year || "2025-26",
          applicable_programs: ["ALL"],
          page_count: 2,
          chunk_count: 2,
          needs_review: false,
          uploaded_by: "admin",
          uploaded_at: "2026-12-18T00:00:00Z",
          graph_entities_count: 4,
          graph_relations_count: 2,
          graph_warnings: 1,
          graph_warning_messages: [],
        });
      }
      if (url.endsWith("/api/v1/admin/versions/d1%3Av1/approve")) {
        approved = true;
        return mockJsonResponse({
          doc_id: "d1",
          document_name: "Sample Regs",
          version_id: "d1:v1",
          version_label: "v1",
          category: "regulations",
          status: "ACTIVE",
          effective_date: "2025-07-01",
          academic_year: "2025-26",
          applicable_programs: ["ALL"],
          page_count: 2,
          chunk_count: 2,
          needs_review: false,
          uploaded_by: "admin",
          uploaded_at: "2026-12-18T00:00:00Z",
          graph_entities_count: 4,
          graph_relations_count: 2,
          graph_warnings: 0,
          graph_warning_messages: [],
        });
      }
      if (url.endsWith("/api/v1/admin/authority-policies")) {
        return mockJsonResponse({
          items: [
            {
              category: "regulations",
              rank: 100,
              description: "University academic regulations",
              updated_by: "system",
              updated_at: "2026-12-18T00:00:00Z",
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/authority-policies/regulations") && method === "PUT") {
        return mockJsonResponse({
          category: "regulations",
          rank: 120,
          description: "Highest precedence",
          updated_by: "admin",
          updated_at: "2026-12-18T00:00:00Z",
        });
      }
      if (url.includes("/api/v1/admin/graph/pending")) {
        return mockJsonResponse({ total: 0, limit: 30, offset: 0, items: [] });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    render(<App />);
    await user.click(screen.getByRole("button", { name: /Admin Portal/i }));

    await user.type(screen.getByLabelText(/^Username$/i), "admin");
    await user.type(screen.getByLabelText(/^Password$/i), "WrongPassword123");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    const loginErr = await screen.findByText(/Check your username and password\./i);
    expect(loginErr).toBeInTheDocument();
    expect(loginErr.closest("form")).not.toBeNull();

    await user.clear(screen.getByLabelText(/^Password$/i));
    expect(screen.queryByText(/Check your username and password\./i)).not.toBeInTheDocument();
    await user.type(screen.getByLabelText(/^Password$/i), "StrongPassword123");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    expect(
      await screen.findByRole("heading", { name: /Admin Governance Console/i })
    ).toBeInTheDocument();

    // Verify Admin Governance Console overview renders first, and selecting each left-sidebar
    // service isolates only that service view while the sidebar stays permanently fixed.
    expect(screen.queryByLabelText(/PDF file/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Collapse admin sidebar/i })).not.toBeInTheDocument();

    const sidebar = screen.getByLabelText(/Admin services navigation/i);
    expect(sidebar).not.toHaveTextContent(/Document Ingestion/i);
    expect(sidebar).not.toHaveTextContent(/Policy Governance/i);
    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Upload University PDF/i.test(btn.textContent || "")
      )!
    );
    expect(screen.queryByRole("heading", { name: /Background Ingestion Jobs/i })).not.toBeInTheDocument();

    const pdfFile = new File(["%PDF-1.4\n%%EOF"], "sample.pdf", { type: "application/pdf" });
    await user.upload(screen.getByLabelText(/PDF file/i), pdfFile);
    await user.click(screen.getByRole("button", { name: /Upload and Process PDF/i }));

    expect(await screen.findByText(/Job Progress: Sample Regs/i)).toBeInTheDocument();
    expect(screen.getByText(/Graph chunks: 2\/2/i)).toBeInTheDocument();

    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Background Ingestion Jobs/i.test(btn.textContent || "")
      )!
    );
    expect(await screen.findByRole("heading", { name: /Background Ingestion Jobs/i })).toBeInTheDocument();
    expect(screen.queryByLabelText(/PDF file/i)).not.toBeInTheDocument();

    // Approve Go-Live lives in Background Ingestion Jobs
    await user.click(screen.getByRole("button", { name: /Approve Go-Live/i }));
    await user.click(screen.getByRole("button", { name: /Confirm Go-Live/i }));
    expect(await screen.findByText(/Sample Regs \(v1\) is now ACTIVE/i)).toBeInTheDocument();

    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Versions and Actions/i.test(btn.textContent || "")
      )!
    );
    // Versions and Actions no longer renders Approve Go-Live button
    expect(screen.queryByRole("button", { name: /Approve Go-Live/i })).not.toBeInTheDocument();

    // Edit Metadata allows renaming Document title
    await user.click(screen.getByRole("button", { name: /Edit Metadata/i }));
    const editTitleInput = screen.getByLabelText(/Document title/i);
    await user.clear(editTitleInput);
    await user.type(editTitleInput, "Academic Regulations 2025-26");
    await user.click(screen.getByRole("button", { name: /Save Settings/i }));
    expect(await screen.findByText(/Updated metadata for Academic Regulations 2025-26 \(v1\)/i)).toBeInTheDocument();
    expect(screen.getByText("Academic Regulations 2025-26")).toBeInTheDocument();

    // Clicking Inspect Graph displays Entities and Relationships without Validation Warnings list
    await user.click(screen.getByRole("button", { name: /Inspect Graph/i }));
    expect(await screen.findByRole("heading", { name: /Knowledge Graph Details \(d1:v1\)/i })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /Relationships \(1\)/i })).toBeInTheDocument();
    expect(screen.getByText(/B\.Tech students must maintain 75% attendance\./i)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: /Validation Warnings/i })).not.toBeInTheDocument();

    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Authority and Graph Review/i.test(btn.textContent || "")
      )!
    );
    // Verify Pending Inferred Graph Relationships appears before Authority Rank Policy
    const governanceHeadings = screen
      .getAllByRole("heading")
      .map((h) => h.textContent || "");
    const pendingIdx = governanceHeadings.findIndex((t) =>
      /Pending Inferred Graph Relationships/i.test(t)
    );
    const authorityIdx = governanceHeadings.findIndex((t) =>
      /Authority Rank Policy/i.test(t)
    );
    expect(pendingIdx).toBeGreaterThan(-1);
    expect(authorityIdx).toBeGreaterThan(pendingIdx);
    const rankInput = screen.getByLabelText(/Rank \(1 to 1000\)/i);
    await user.clear(rankInput);
    await user.type(rankInput, "120");
    await user.click(screen.getByRole("button", { name: /Save Authority Rank/i }));

    expect(await screen.findByText(/Saved authority policy: regulations = rank 120/i)).toBeInTheDocument();

    // Switching to another service must clear notices from the previous service
    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Upload University PDF/i.test(btn.textContent || "")
      )!
    );
    expect(screen.queryByText(/Saved authority policy: regulations = rank 120/i)).not.toBeInTheDocument();

    expect(fetchMock).toHaveBeenCalled();
  });

  it("displays retry countdown timer when login rate limit is triggered", async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = getRequestUrl(input);
      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 5.0, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 10.0, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/admin/login")) {
        return mockJsonResponse(
          {
            error: {
              code: "RATE_LIMIT_EXCEEDED",
              message: "Too many failed login attempts. Try again in 1m 55s.",
              request_id: "req-429",
              details: { retry_after_seconds: 115 },
            },
          },
          429
        );
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    render(<App />);
    await user.click(screen.getByRole("button", { name: /Admin Portal/i }));
    await user.type(screen.getByLabelText(/^Username$/i), "admin");
    await user.type(screen.getByLabelText(/^Password$/i), "WrongPass123");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    expect(
      await screen.findByText(/Too many failed login attempts\. Try again in 1m 5\ds \(re-login at .+\)\./i)
    ).toBeInTheDocument();
    const retryBtn = screen.getByRole("button", { name: /Re-login in 1m 5\ds/i });
    expect(retryBtn).toBeDisabled();
  });

  it("requires 2-step confirmation for reprocess, reactivate, and delete actions", async () => {
    const user = userEvent.setup();
    let reprocessCalls = 0;
    let reactivateCalls = 0;
    let deleteCalls = 0;
    let versionStatus = "RETIRED";
    let versionExists = true;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = getRequestUrl(input);
      const method = init?.method || "GET";

      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 4.0, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 9.0, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/admin/login")) {
        return mockJsonResponse({
          access_token: "tok-confirm",
          token_type: "bearer",
          expires_at: "2026-12-27T00:00:00Z",
        });
      }
      if (url.endsWith("/api/v1/admin/me")) {
        return mockJsonResponse({ username: "admin", is_active: true });
      }
      if (url.includes("/api/v1/admin/jobs?")) {
        return mockJsonResponse({
          total: 1,
          limit: 30,
          offset: 0,
          items: [
            {
              job_id: "job-r1",
              doc_id: "doc-r1",
              version_id: "doc-r1:v1",
              title: "Hostel Rules",
              version_label: "v1",
              category: "notice",
              original_filename: "hostel.pdf",
              stored_filename: "hostel.pdf",
              uploaded_by: "admin",
              status: versionStatus,
              last_completed_step: "PENDING_REVIEW",
              failed_step: null,
              error_message: null,
              page_count: 1,
              ocr_pages: [],
              low_confidence_pages: [],
              needs_review: false,
              chunk_count: 2,
              graph_entities_count: 0,
              graph_relations_count: 0,
              graph_warnings: 0,
              graph_warning_messages: [],
              effective_date: "2025-07-01",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              replaces_version_id: null,
              approved_by: null,
              approved_at: null,
              retired_by: "admin",
              retired_at: "2026-01-01T00:00:00Z",
              retirement_reason: "Outdated",
              created_at: "2025-07-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/api/v1/admin/versions?")) {
        return mockJsonResponse({
          total: versionExists ? 1 : 0,
          limit: 50,
          offset: 0,
          items: versionExists
            ? [
                {
                  doc_id: "doc-r1",
                  document_name: "Hostel Rules",
                  version_id: "doc-r1:v1",
                  version_label: "v1",
                  category: "notice",
                  status: versionStatus,
                  effective_date: "2025-07-01",
                  academic_year: "2025-26",
                  applicable_programs: ["ALL"],
                  page_count: 1,
                  chunk_count: 2,
                  needs_review: false,
                  uploaded_by: "admin",
                  uploaded_at: "2025-07-01T00:00:00Z",
                  graph_entities_count: 0,
                  graph_relations_count: 0,
                  graph_warnings: 0,
                  graph_warning_messages: [],
                  approved_by: null,
                  approved_at: null,
                  superseded_by: null,
                  retired_by: "admin",
                  retired_at: "2026-01-01T00:00:00Z",
                  retirement_reason: "Outdated",
                },
              ]
            : [],
        });
      }
      if (url.endsWith("/api/v1/admin/authority-policies")) {
        return mockJsonResponse({ items: [] });
      }
      if (url.includes("/api/v1/admin/graph/pending")) {
        return mockJsonResponse({ total: 0, limit: 30, offset: 0, items: [] });
      }
      if (url.endsWith("/api/v1/admin/documents/doc-r1/reprocess") && method === "POST") {
        reprocessCalls += 1;
        return mockJsonResponse({
          job_id: "job-r2",
          doc_id: "doc-r1",
          version_id: "doc-r1:v1",
          title: "Hostel Rules",
          version_label: "v1",
          category: "notice",
          status: "VALIDATED",
          page_count: 1,
          duplicate: false,
          message: "Queued",
        });
      }
      if (url.endsWith("/api/v1/admin/jobs/job-r2")) {
        return mockJsonResponse({
          job_id: "job-r2",
          doc_id: "doc-r1",
          version_id: "doc-r1:v1",
          title: "Hostel Rules",
          version_label: "v1",
          category: "notice",
          original_filename: "hostel.pdf",
          stored_filename: "hostel.pdf",
          uploaded_by: "admin",
          status: "PENDING_REVIEW",
          last_completed_step: "PENDING_REVIEW",
          failed_step: null,
          error_message: null,
          page_count: 1,
          ocr_pages: [],
          low_confidence_pages: [],
          needs_review: false,
          chunk_count: 2,
          graph_entities_count: 0,
          graph_relations_count: 0,
          graph_warnings: 0,
          graph_warning_messages: [],
          effective_date: "2025-07-01",
          academic_year: "2025-26",
          applicable_programs: ["ALL"],
          replaces_version_id: null,
          approved_by: null,
          approved_at: null,
          retired_by: null,
          retired_at: null,
          retirement_reason: null,
          created_at: "2026-01-02T00:00:00Z",
          updated_at: "2026-01-02T00:00:00Z",
        });
      }
      if (url.includes("/reactivate") && method === "POST") {
        reactivateCalls += 1;
        versionStatus = "ACTIVE";
        return mockJsonResponse({
          doc_id: "doc-r1",
          document_name: "Hostel Rules",
          version_id: "doc-r1:v1",
          version_label: "v1",
          category: "notice",
          status: "ACTIVE",
          effective_date: "2025-07-01",
          academic_year: "2025-26",
          applicable_programs: ["ALL"],
          page_count: 1,
          chunk_count: 2,
          needs_review: false,
          uploaded_by: "admin",
          uploaded_at: "2025-07-01T00:00:00Z",
          graph_entities_count: 0,
          graph_relations_count: 0,
          graph_warnings: 0,
          graph_warning_messages: [],
          approved_by: "admin",
          approved_at: "2026-01-02T00:00:00Z",
          superseded_by: null,
          retired_by: "admin",
          retired_at: "2026-01-01T00:00:00Z",
          retirement_reason: "Outdated",
        });
      }
      if (url.includes("confirm_delete=true") && method === "DELETE") {
        deleteCalls += 1;
        versionExists = false;
        return mockJsonResponse({
          deleted_version_id: "doc-r1:v1",
          deleted_chunks: 2,
          deleted_jobs: 1,
          deleted_pdfs: 1,
        });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    render(<App />);
    await user.click(screen.getByRole("button", { name: /Admin Portal/i }));
    await user.type(screen.getByLabelText(/^Username$/i), "admin");
    await user.type(screen.getByLabelText(/^Password$/i), "StrongPass123!");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    const sidebar = await screen.findByLabelText(/Admin services navigation/i);

    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Ingestion Job/i.test(btn.textContent || "")
      )!
    );

    // Background Ingestion Jobs must NOT expose a Delete button
    expect(screen.queryByRole("button", { name: /^Delete$/i })).not.toBeInTheDocument();

    // 1. 2-step confirmation for Reprocess
    await user.click(await screen.findByRole("button", { name: /^Reprocess$/i }));
    expect(reprocessCalls).toBe(0);
    expect(await screen.findByRole("dialog", { name: /Confirm reprocess/i })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Cancel$/i }));
    expect(reprocessCalls).toBe(0);

    await user.click(screen.getByRole("button", { name: /^Reprocess$/i }));
    await user.click(await screen.findByRole("button", { name: /Confirm Reprocess/i }));
    expect(reprocessCalls).toBe(1);
    expect(await screen.findByText(/Queued reprocessing job job-r2/i)).toBeInTheDocument();

    // 2. 2-step confirmation for Delete on a RETIRED version
    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Versions and Actions/i.test(btn.textContent || "")
      )!
    );
    await user.click(await screen.findByRole("button", { name: /^Delete$/i }));
    expect(deleteCalls).toBe(0);
    expect(await screen.findByRole("dialog", { name: /Confirm permanent deletion/i })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^Cancel$/i }));
    expect(deleteCalls).toBe(0);

    // 3. 2-step confirmation for Reactivate on a RETIRED version
    await user.click(screen.getByRole("button", { name: /^Reactivate$/i }));
    expect(reactivateCalls).toBe(0);
    await user.click(await screen.findByRole("button", { name: /Confirm Reactivate/i }));
    expect(reactivateCalls).toBe(1);
    expect(await screen.findByText(/Reactivated Hostel Rules \(v1\) back to ACTIVE/i)).toBeInTheDocument();

    // Verify ACTIVE versions keep Delete disabled (must Retire first)
    expect(screen.getByRole("button", { name: /^Delete$/i })).toBeDisabled();
  });

  it("stops an in-progress VALIDATED job, exposes Resume and Delete, and deletes after confirmation", async () => {
    const user = userEvent.setup();
    let jobStatus = "VALIDATED";
    let jobDeleted = false;
    let deleteJobCalls = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = getRequestUrl(input);
      const method = init?.method || "GET";

      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 4.0, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 9.0, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/admin/login")) {
        return mockJsonResponse({
          access_token: "tok-stop",
          token_type: "bearer",
          expires_at: "2026-12-28T00:00:00Z",
        });
      }
      if (url.endsWith("/api/v1/admin/me")) {
        return mockJsonResponse({ id: 1, username: "admin" });
      }
      if (url.includes("/api/v1/admin/jobs?")) {
        return mockJsonResponse({
          total: jobDeleted ? 0 : 1,
          limit: 30,
          offset: 0,
          items: jobDeleted
            ? []
            : [
            {
              job_id: "job-big",
              doc_id: "doc-big",
              version_id: "doc-big:02",
              title: "regulations",
              version_label: "02",
              category: "regulations",
              original_filename: "regs.pdf",
              stored_filename: "regs.pdf",
              uploaded_by: "admin",
              status: jobStatus,
              last_completed_step: "VALIDATED",
              failed_step: null,
              error_message: jobStatus === "STOPPED" ? "Stopped by administrator at VALIDATED." : null,
              page_count: 125,
              ocr_pages: [],
              low_confidence_pages: [],
              needs_review: false,
              chunk_count: 0,
              graph_entities_count: 0,
              graph_relations_count: 0,
              graph_warnings: 0,
              graph_warning_messages: [],
              graph_chunks_done: 0,
              graph_chunks_total: 0,
              graph_chunks_skipped: 0,
              effective_date: "2026-12-28",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              replaces_version_id: null,
              approved_by: null,
              approved_at: null,
              retired_by: null,
              retired_at: null,
              retirement_reason: null,
              created_at: "2026-12-28T00:00:00Z",
              updated_at: "2026-12-28T00:00:00Z",
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/jobs/job-big/stop") && method === "POST") {
        jobStatus = "STOPPED";
        return mockJsonResponse({
          job_id: "job-big",
          doc_id: "doc-big",
          version_id: "doc-big:02",
          title: "regulations",
          version_label: "02",
          category: "regulations",
          original_filename: "regs.pdf",
          stored_filename: "regs.pdf",
          uploaded_by: "admin",
          status: "STOPPED",
          last_completed_step: "VALIDATED",
          failed_step: null,
          error_message: "Stopped by administrator at VALIDATED.",
          page_count: 125,
          ocr_pages: [],
          low_confidence_pages: [],
          needs_review: false,
          chunk_count: 0,
          graph_entities_count: 0,
          graph_relations_count: 0,
          graph_warnings: 0,
          graph_warning_messages: [],
          graph_chunks_done: 0,
          graph_chunks_total: 0,
          graph_chunks_skipped: 0,
          effective_date: "2026-12-28",
          academic_year: "2025-26",
          applicable_programs: ["ALL"],
          replaces_version_id: null,
          approved_by: null,
          approved_at: null,
          retired_by: null,
          retired_at: null,
          retirement_reason: null,
          created_at: "2026-12-28T00:00:00Z",
          updated_at: "2026-12-28T00:00:05Z",
        });
      }
      if (url.endsWith("/api/v1/admin/jobs/job-big?confirm_delete=true") && method === "DELETE") {
        deleteJobCalls += 1;
        jobDeleted = true;
        return mockJsonResponse({
          deleted_job_id: "job-big",
          deleted_artifacts: true,
          deleted_pdfs: 1,
        });
      }
      if (url.includes("/api/v1/admin/versions?")) {
        return mockJsonResponse({ total: 0, limit: 50, offset: 0, items: [] });
      }
      if (url.endsWith("/api/v1/admin/authority-policies")) {
        return mockJsonResponse({ items: [] });
      }
      if (url.includes("/api/v1/admin/graph/pending")) {
        return mockJsonResponse({ total: 0, limit: 30, offset: 0, items: [] });
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    render(<App />);
    await user.click(screen.getByRole("button", { name: /Admin Portal/i }));
    await user.type(screen.getByLabelText(/^Username$/i), "admin");
    await user.type(screen.getByLabelText(/^Password$/i), "StrongPass123!");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    const sidebar = await screen.findByLabelText(/Admin services navigation/i);
    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Background Ingestion Jobs/i.test(btn.textContent || "")
      )!
    );

    const stopBtn = await screen.findByRole("button", { name: /^Stop$/i });
    await user.click(stopBtn);

    expect(
      await screen.findByText(/Stopped job regulations \(02\) at VALIDATED/i)
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Resume$/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Stop$/i })).not.toBeInTheDocument();

    // Only after stopping, Delete becomes available
    await user.click(screen.getByRole("button", { name: /^Delete$/i }));
    expect(
      await screen.findByRole("dialog", { name: /Confirm delete stopped job/i })
    ).toBeInTheDocument();
    expect(deleteJobCalls).toBe(0);
    await user.click(screen.getByRole("button", { name: /Confirm Delete/i }));
    expect(deleteJobCalls).toBe(1);
    expect(
      await screen.findByText(/Deleted stopped job regulations \(02\) \(1 PDF removed\)\./i)
    ).toBeInTheDocument();
  });

  it("opens the exact uploaded PDF per row from Versions and Actions using auth header", async () => {
    const user = userEvent.setup();
    const fakeTab = { opener: window as unknown, closed: false, location: { href: "" }, close: vi.fn() };
    const openSpy = vi.spyOn(window, "open").mockReturnValue(fakeTab as unknown as Window);
    const createObjectUrlSpy = vi
      .spyOn(URL, "createObjectURL")
      .mockReturnValue("blob:http://localhost/pdf-preview-1");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});

    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = getRequestUrl(input);
      const method = init?.method || "GET";

      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 4.0, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 9.0, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/admin/login")) {
        return mockJsonResponse({
          access_token: "tok-pdf",
          token_type: "bearer",
          expires_at: "2026-12-29T00:00:00Z",
        });
      }
      if (url.endsWith("/api/v1/admin/me")) {
        return mockJsonResponse({ id: 1, username: "admin" });
      }
      if (url.includes("/api/v1/admin/jobs?")) {
        return mockJsonResponse({ total: 0, limit: 30, offset: 0, items: [] });
      }
      if (url.includes("/api/v1/admin/versions?")) {
        return mockJsonResponse({
          total: 2,
          limit: 50,
          offset: 0,
          items: [
            {
              doc_id: "doc-rules",
              document_name: "Rules",
              version_id: "doc-rules:02",
              version_label: "02",
              category: "regulations",
              status: "ACTIVE",
              effective_date: "2026-12-28",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              page_count: 2,
              chunk_count: 5,
              needs_review: false,
              uploaded_by: "admin",
              uploaded_at: "2026-12-28T00:00:00Z",
              graph_entities_count: 9,
              graph_relations_count: 3,
              graph_warnings: 0,
              graph_warning_messages: [],
            },
            {
              doc_id: "doc-hostel",
              document_name: "Hostel booking",
              version_id: "doc-hostel:03",
              version_label: "03",
              category: "circular",
              status: "PENDING_REVIEW",
              effective_date: "2026-12-28",
              academic_year: "2025-26",
              applicable_programs: ["ALL"],
              page_count: 2,
              chunk_count: 7,
              needs_review: false,
              uploaded_by: "admin",
              uploaded_at: "2026-12-28T00:00:00Z",
              graph_entities_count: 14,
              graph_relations_count: 5,
              graph_warnings: 0,
              graph_warning_messages: [],
            },
          ],
        });
      }
      if (url.endsWith("/api/v1/admin/authority-policies")) {
        return mockJsonResponse({ items: [] });
      }
      if (url.includes("/api/v1/admin/graph/pending")) {
        return mockJsonResponse({ total: 0, limit: 30, offset: 0, items: [] });
      }
      if (url.endsWith("/api/v1/admin/versions/doc-hostel%3A03/pdf") && method === "GET") {
        const headers = new Headers(init?.headers || {});
        expect(headers.get("Authorization")).toBe("Bearer tok-pdf");
        return new Response(new Uint8Array([0x25, 0x50, 0x44, 0x46]), {
          status: 200,
          headers: { "Content-Type": "application/pdf" },
        });
      }
      if (url.endsWith("/api/v1/admin/versions/doc-rules%3A02/pdf") && method === "GET") {
        return mockJsonResponse(
          {
            error: {
              code: "STORED_FILE_MISSING",
              message: "Stored PDF file could not be found on disk.",
              request_id: "req-404",
              details: null,
            },
          },
          404
        );
      }
      throw new Error(`Unexpected fetch: ${method} ${url}`);
    });

    render(<App />);
    await user.click(screen.getByRole("button", { name: /Admin Portal/i }));
    await user.type(screen.getByLabelText(/^Username$/i), "admin");
    await user.type(screen.getByLabelText(/^Password$/i), "StrongPass123!");
    await user.click(screen.getByRole("button", { name: /Sign In/i }));

    const sidebar = await screen.findByLabelText(/Admin services navigation/i);
    await user.click(
      Array.from(sidebar.querySelectorAll("button")).find((btn) =>
        /Versions and Actions/i.test(btn.textContent || "")
      )!
    );

    const rulesPdfBtn = await screen.findByRole("button", {
      name: /View PDF for Rules \(02\)/i,
    });
    const hostelPdfBtn = screen.getByRole("button", {
      name: /View PDF for Hostel booking \(03\)/i,
    });
    expect(rulesPdfBtn).toBeInTheDocument();
    expect(hostelPdfBtn).toBeInTheDocument();

    // Success flow: opens exact PDF for PENDING_REVIEW version using Bearer token (never in URL).
    await user.click(hostelPdfBtn);
    await waitFor(() => {
      expect(createObjectUrlSpy).toHaveBeenCalledTimes(1);
    });
    expect(openSpy).toHaveBeenCalledWith("", "_blank");
    expect(fakeTab.opener).toBeNull();
    expect(fakeTab.location.href).toBe("blob:http://localhost/pdf-preview-1");

    // Error flow: missing PDF closes placeholder tab and displays error banner.
    await user.click(rulesPdfBtn);
    expect(
      await screen.findByText(/STORED_FILE_MISSING: Stored PDF file could not be found on disk\./i)
    ).toBeInTheDocument();
    expect(fakeTab.close).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalled();
  });

  it("defaults student Academic year and Program filters to blank and normalizes 'all' to null", async () => {
    const user = userEvent.setup();
    const capturedBodies: Record<string, unknown>[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = getRequestUrl(input);
      if (url.endsWith("/health/ready")) {
        return mockJsonResponse({
          status: "ready",
          services: {
            neo4j: { status: "ok", latency_ms: 8.1, detail: "OK", models_present: null },
            ollama: { status: "ok", latency_ms: 15.2, detail: "OK", models_present: {} },
          },
        });
      }
      if (url.endsWith("/api/v1/ask")) {
        capturedBodies.push(JSON.parse(String(init?.body || "{}")));
        return mockJsonResponse({
          answer: "Minimum attendance is 75% [SOURCE 1].",
          abstained: false,
          abstention_reason: null,
          conflict_detected: false,
          conflict_details: [],
          citations: [],
          graph_traversal_used: false,
          graph_trigger_reason: null,
          graph_extra_chunks_added: 0,
          graph_facts_used: [],
          latency_ms: 120,
        });
      }
      throw new Error(`Unexpected fetch: ${url}`);
    });

    render(<App />);
    await screen.findByRole("status", { name: /Services ready/i });

    const yearInput = screen.getByLabelText(/Academic year/i) as HTMLInputElement;
    const programInput = screen.getByLabelText(/Program/i) as HTMLInputElement;
    expect(yearInput.value).toBe("");
    expect(yearInput.placeholder).toBe("");
    expect(programInput.value).toBe("");
    expect(programInput.placeholder).toBe("");

    await user.type(yearInput, "all");
    await user.type(programInput, "ALL");
    await user.type(screen.getByLabelText(/Your question/i), "minimum attendance for b.tech");
    await user.click(screen.getByRole("button", { name: /Ask Question/i }));

    await waitFor(() => {
      expect(capturedBodies).toHaveLength(1);
    });
    expect(capturedBodies[0].academic_year).toBeNull();
    expect(capturedBodies[0].program).toBeNull();
  });
});
