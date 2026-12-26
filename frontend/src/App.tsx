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
                  ? "Askora | Admin Portal"
                  : "Askora"}
              </span>
              <span className="brand-subtitle">
                Local Graph RAG | Grounded in approved university PDFs
              </span>
            </div>
          </div>

          <nav className="nav-controls" aria-label="Primary navigation">
            {view === "admin" ? (
              <span
                className={`health-pill ${servicesHealthy ? "health-ok" : "health-down"}`}
                aria-live="polite"
              >
                {servicesHealthy ? "Services: Ready" : "Services: Check Neo4j / Ollama"}
              </span>
            ) : (
              <span
                className={`health-dot ${servicesHealthy ? "health-dot-ok" : "health-dot-down"}`}
                role="status"
                aria-live="polite"
                aria-label={servicesHealthy ? "Services ready" : "Services unavailable"}
                title={servicesHealthy ? "Services ready" : "Services unavailable: Check Neo4j / Ollama"}
              />
            )}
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
              <svg
                className="admin-avatar-icon"
                width="20"
                height="20"
                viewBox="0 0 24 24"
                aria-hidden="true"
              >
                <defs>
                  <clipPath id="admin-nav-avatar-clip">
                    <circle cx="12" cy="12" r="11" />
                  </clipPath>
                </defs>
                <circle cx="12" cy="12" r="11" fill="#e6e6e6" />
                <g clipPath="url(#admin-nav-avatar-clip)" fill="#b2b7ba">
                  <path d="M10 16.5 C10 15.2 9.4 14.3 8.8 13.2 C8.1 13.0 7.8 12.3 7.8 11.4 C7.8 10.6 8.1 10.1 8.5 9.9 C8.3 8.9 8.2 7.8 8.3 6.8 C8.5 5.6 9.3 5.1 10.5 5.0 C11.8 4.9 12.8 4.6 13.7 3.8 C14.0 4.3 14.2 4.8 14.3 5.2 C15.2 5.6 15.7 6.5 15.7 7.8 C15.7 8.6 15.6 9.3 15.5 9.9 C15.9 10.1 16.2 10.6 16.2 11.4 C16.2 12.3 15.9 13.0 15.2 13.2 C14.6 14.3 14 15.2 14 16.5 C16.6 17.3 19.2 18.7 20.8 20.9 L21.4 23.5 H2.6 L3.2 20.9 C4.8 18.7 7.4 17.3 10 16.5 Z" />
                </g>
              </svg>
              <span>Admin Portal</span>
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
