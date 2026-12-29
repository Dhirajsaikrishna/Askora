/** Student FAQ workspace: question form, grounded answers, citation panel with PDF page links, and conflict alerts. */

import { FormEvent, useState } from "react";
import { ApiClientError, askStudentQuestion, buildActivePdfPageUrl } from "../api/client";
import type { AskResponse } from "../types/api";

interface QaTurn {
  id: string;
  question: string;
  academicYear: string;
  program: string;
  response: AskResponse;
}

export function StudentPage() {
  const [question, setQuestion] = useState("");
  const [academicYear, setAcademicYear] = useState("");
  const [program, setProgram] = useState("");
  const [useGraph, setUseGraph] = useState(true);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [turns, setTurns] = useState<QaTurn[]>([]);
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);

  const activeTurn =
    turns.find((t) => t.id === selectedTurnId) || (turns.length > 0 ? turns[0] : null);

  async function submitQuestion(textToAsk: string) {
    const trimmed = textToAsk.trim();
    if (trimmed.length < 3) {
      setErrorMsg("Please enter a question with at least 3 characters.");
      return;
    }

    setErrorMsg(null);
    setLoading(true);

    try {
      const trimmedYear = academicYear.trim();
      const trimmedProgram = program.trim();
      const normalizedYear =
        !trimmedYear || trimmedYear.toUpperCase() === "ALL" ? null : trimmedYear;
      const normalizedProgram =
        !trimmedProgram || trimmedProgram.toUpperCase() === "ALL" ? null : trimmedProgram;
      const res = await askStudentQuestion({
        question: trimmed.slice(0, 500),
        academic_year: normalizedYear,
        program: normalizedProgram,
        use_graph: useGraph,
      });
      const turnId = `turn-${Date.now()}-${turns.length + 1}`;
      const newTurn: QaTurn = {
        id: turnId,
        question: trimmed,
        academicYear: academicYear.trim() || "ALL",
        program: program.trim() || "ALL",
        response: res,
      };
      setTurns((prev) => [newTurn, ...prev]);
      setSelectedTurnId(turnId);
      setQuestion("");
    } catch (err) {
      if (err instanceof ApiClientError) {
        setErrorMsg(err.message);
      } else {
        setErrorMsg("Unable to reach the FAQ service. Please try again.");
      }
    } finally {
      setLoading(false);
    }
  }

  function handleMainSubmit(event: FormEvent) {
    event.preventDefault();
    void submitQuestion(question);
  }

  return (
    <div className="student-layout">
      <section
        className={`student-main-stage ${turns.length === 0 ? "student-main-stage-empty" : ""}`}
        aria-label="Ask university policy question"
      >
        <div className="student-hero-head">
          <p className="student-hero-greeting">
            Hey Students! <span aria-hidden="true">👋</span>
          </p>
          <h1>Your University, Your Questions</h1>
          <p className="help-text">
            Answers are grounded strictly in verified university PDFs. Missing or conflicting rules are flagged directly.
          </p>
        </div>

        <form onSubmit={handleMainSubmit} className="student-prompt-box">
          <label htmlFor="student-question" className="sr-only">
            Your question
          </label>
          <div className="student-prompt-input-row">
            <input
              id="student-question"
              type="text"
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="Ask about attendance, exams, fees, deadlines..."
              maxLength={500}
              required
            />
            <button type="submit" className="btn btn-primary" disabled={loading}>
              {loading ? "Searching..." : "Ask Question"}
            </button>
          </div>

          <div className="student-prompt-controls">
            <div className="student-inline-filter">
              <label htmlFor="student-year">Academic year</label>
              <input
                id="student-year"
                type="text"
                value={academicYear}
                onChange={(e) => setAcademicYear(e.target.value)}
                maxLength={16}
              />
            </div>

            <div className="student-inline-filter">
              <label htmlFor="student-program">Program</label>
              <input
                id="student-program"
                type="text"
                value={program}
                onChange={(e) => setProgram(e.target.value)}
                maxLength={32}
              />
            </div>

            <label className="checkbox-row" htmlFor="student-use-graph" style={{ marginLeft: "auto" }}>
              <input
                id="student-use-graph"
                type="checkbox"
                checked={useGraph}
                onChange={(e) => setUseGraph(e.target.checked)}
              />
              Linked rules
            </label>
          </div>
        </form>

        {loading && (
          <div className="banner banner-info" role="status" aria-live="polite">
            Retrieving active regulations and verifying citations against source pages...
          </div>
        )}

        {errorMsg && (
          <div className="banner banner-err" role="alert">
            <strong>Service error:</strong> {errorMsg}
          </div>
        )}

        {turns.length > 0 && (
          <div className="panel stack-md" aria-live="polite">
            <h2>Answers</h2>
            {turns.map((turn) => {
              const isSelected = activeTurn?.id === turn.id;
              const resp = turn.response;
              return (
                <article
                  key={turn.id}
                  tabIndex={0}
                  className={`turn-card stack-sm ${isSelected ? "turn-card-selected" : ""}`}
                  onClick={() => setSelectedTurnId(turn.id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setSelectedTurnId(turn.id);
                    }
                  }}
                  style={{ cursor: "pointer" }}
                >
                  <div className="turn-question">{turn.question}</div>

                  {resp.abstained && (
                    <div className="banner banner-warn" role="status">
                      <strong>Abstained ({resp.abstention_reason || "INSUFFICIENT_EVIDENCE"}):</strong>{" "}
                      {resp.answer}
                    </div>
                  )}

                  {resp.conflict_detected && (
                    <div className="banner banner-warn" role="alert">
                      <strong>Policy Conflict Flagged:</strong> Multiple equal-authority active documents disagree. Review both cited sources in Citations:
                      <ul style={{ margin: "8px 0 0", paddingLeft: "18px" }}>
                        {resp.conflict_details.map((c, idx) => (
                          <li key={`${c.doc_id}-${c.page_number}-${idx}`}>
                            <strong>{c.document_name}</strong> ({c.version_label}, {c.category}, rank{" "}
                            {c.authority_rank}, effective {c.effective_date || "unspecified"}, p.
                            {c.page_number}): "{c.snippet}"
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}

                  {!resp.abstained && <div className="turn-answer">{resp.answer}</div>}
                </article>
              );
            })}
          </div>
        )}
      </section>

      <aside className="panel stack-md student-citations-panel" aria-label="Verified Citations">
        <div>
          <h2>Citations</h2>
          <p className="help-text">
            Every supported answer links to its exact active document, version, and page number.
          </p>
        </div>

        {turns.length === 0 && (
          <p className="help-text">
            Ask a question to inspect cited passages and open matching PDF pages.
          </p>
        )}

        {turns.length > 0 && (
          <div className="stack-md">
            {turns.map((turn) => {
              const isSelected = activeTurn?.id === turn.id;
              return (
                <div
                  key={`cite-group-${turn.id}`}
                  className={`citation-group stack-sm ${isSelected ? "citation-group-selected" : ""}`}
                >
                  <div className="citation-group-question">{turn.question}</div>

                  {turn.response.citations.length === 0 && (
                    <div className="banner banner-warn">
                      No verified citations for this response (
                      {turn.response.abstention_reason || "abstained"}).
                    </div>
                  )}

                  {turn.response.citations.length > 0 && (
                    <div className="stack-sm">
                      {turn.response.citations.map((cite) => (
                        <div
                          key={`${turn.id}-${cite.chunk_id}-${cite.source_number}`}
                          className="citation-card stack-sm"
                        >
                          <div
                            className="row-wrap"
                            style={{ justifyContent: "space-between", alignItems: "center" }}
                          >
                            <span className="badge badge-active">SOURCE {cite.source_number}</span>
                            <span className="mono">
                              {cite.version_label} | Page {cite.page_number}
                            </span>
                          </div>
                          <strong>{cite.document_name}</strong>
                          <div className="meta-strip">
                            <span>Category: {cite.category}</span>
                            <span>Effective: {cite.effective_date || "unspecified"}</span>
                          </div>
                          <p style={{ margin: 0, fontSize: "0.86rem" }}>{cite.snippet}</p>
                          <a
                            className="citation-link"
                            href={buildActivePdfPageUrl(
                              cite.doc_id,
                              cite.version_label,
                              cite.page_number
                            )}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            Open PDF page {cite.page_number}
                          </a>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </aside>
    </div>
  );
}
