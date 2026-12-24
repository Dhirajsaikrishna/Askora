/** Root application shell switching between Student FAQ and Admin Governance views. */

import { useEffect, useState } from "react";
import { fetchHealthReady } from "./api/client";
import { AdminPage } from "./pages/AdminPage";
import { StudentPage } from "./pages/StudentPage";
import type { HealthReadyResponse } from "./types/api";

type ActiveView = "student" | "admin";

export function App() {
  const [view, setView] = useState<ActiveView>("student");
  const [health, setHealth] = useState<HealthReadyResponse | null>(null);
  const [healthError, setHealthError] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function checkReady() {
      try {
        const status = await fetchHealthReady();
        if (!cancelled) {
          setHealth(status);
          setHealthError(status.status !== "ready" && status.status !== "ok");
        }
      } catch {
        if (!cancelled) {
          setHealth(null);
          setHealthError(true);
        }
      }
    }
    void checkReady();
    return () => {
      cancelled = true;
    };
  }, []);

  const neo4jOk = health?.services?.neo4j?.status === "ok";
  const ollamaOk = health?.services?.ollama?.status === "ok";
  const servicesHealthy = Boolean(health && neo4jOk && ollamaOk && !healthError);

  return (
    <div className={`app-shell ${view === "admin" ? "app-shell-admin" : ""}`}>
      <a className="skip-link" href="#main-content">
        Skip to main content
      </a>

      <header className="topbar">
        <div className={`topbar-inner ${view === "admin" ? "topbar-inner-wide" : ""}`}>
          <div className="brand-row">
            <span className="brand-mark" aria-hidden="true">
              <svg width="24" height="24" viewBox="0 0 24 24" fill="none">
                <rect x="3" y="4" width="18" height="16" rx="2" stroke="currentColor" strokeWidth="1.75" />
                <path d="M7 9h10M7 13h7M7 17h5" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" />
              </svg>
            </span>
            <div className="brand-block">
              <span className="brand-title">
                {view === "admin"
                  ? "University Academic Policy Assistant | Admin Portal"
                  : "University Academic Policy Assistant"}
              </span>
              <span className="brand-subtitle">
                Local Graph RAG | Grounded in approved university PDFs
              </span>
            </div>
          </div>

          <nav className="nav-controls" aria-label="Primary navigation">
            <span
              className={`health-pill ${servicesHealthy ? "health-ok" : "health-down"}`}
              aria-live="polite"
            >
              {servicesHealthy ? "Services: Ready" : "Services: Check Neo4j / Ollama"}
            </span>
            <button
              type="button"
              className="nav-tab"
              aria-current={view === "student" ? "page" : undefined}
              onClick={() => setView("student")}
            >
              Student FAQ
            </button>
            <button
              type="button"
              className="nav-tab"
              aria-current={view === "admin" ? "page" : undefined}
              onClick={() => setView("admin")}
            >
              Admin Console
            </button>
          </nav>
        </div>
      </header>

      <main
        id="main-content"
        className={`main-container ${view === "admin" ? "main-container-wide" : ""}`}
      >
        {!servicesHealthy && health && (
          <div className="banner banner-err" role="alert" style={{ marginBottom: "18px" }}>
            <strong>Service unavailable:</strong> Neo4j ({health.services.neo4j.status}) or Ollama (
            {health.services.ollama.status}) is offline. Answers and ingestion cannot run until both services are up.
          </div>
        )}
        {!health && healthError && (
          <div className="banner banner-err" role="alert" style={{ marginBottom: "18px" }}>
            <strong>Service unavailable:</strong> Cannot reach the local FastAPI backend on port 8000.
          </div>
        )}

        {view === "student" ? <StudentPage /> : <AdminPage />}
      </main>
    </div>
  );
}

export default App;
