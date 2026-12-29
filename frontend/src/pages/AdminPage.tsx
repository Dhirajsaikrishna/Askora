/** Admin Governance & Ingestion Console wired to FastAPI admin endpoints. */

import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import {
  ApiClientError,
  approveVersionGoLive,
  deleteIngestionJob,
  deleteVersion,
  fetchAdminProfile,
  fetchAdminVersionPdfBlob,
  fetchVersionGraph,
  getIngestionJob,
  getStoredAdminToken,
  listAuthorityPolicies,
  listDocumentVersions,
  listIngestionJobs,
  listPendingGraphRelations,
  loginAdmin,
  logoutAdmin,
  reactivateVersion,
  reprocessDocument,
  resumeIngestionJob,
  retireVersion,
  reviewGraphRelation,
  setStoredAdminToken,
  stopIngestionJob,
  updateVersionMetadata,
  uploadAdminDocument,
  upsertAuthorityPolicy,
} from "../api/client";
import type {
  AdminProfile,
  AuthorityPolicyRecord,
  DocumentVersionItem,
  IngestionJobRecord,
  PendingGraphRelationItem,
  VersionGraphResponse,
} from "../types/api";

const PIPELINE_STAGES = [
  "UPLOADED",
  "VALIDATED",
  "EXTRACTED",
  "CHUNKED",
  "EMBEDDED",
  "GRAPHED",
  "PENDING_REVIEW",
];

const RUNNING_JOB_STATUSES = new Set([
  "UPLOADED",
  "VALIDATED",
  "EXTRACTED",
  "CHUNKED",
  "EMBEDDED",
  "GRAPHED",
]);

const TERMINAL_JOB_STATUSES = new Set([
  "PENDING_REVIEW",
  "ACTIVE",
  "SUPERSEDED",
  "RETIRED",
  "STOPPED",
]);

type AdminTab = "console" | "upload" | "jobs" | "versions" | "governance";

const TAB_META: Record<AdminTab, { group: string; title: string }> = {
  console: { group: "Admin Portal", title: "Service Directory" },
  upload: { group: "Document Ingestion", title: "Upload University PDF" },
  jobs: { group: "Document Ingestion", title: "Background Ingestion Jobs" },
  versions: { group: "Policy Governance", title: "Versions and Actions" },
  governance: { group: "Policy Governance", title: "Authority and Graph Review" },
};

function stageIndex(stepName: string): number {
  const idx = PIPELINE_STAGES.indexOf(stepName);
  return idx >= 0 ? idx : -1;
}

function statusBadgeClass(status: string): string {
  if (status === "ACTIVE") return "badge badge-active";
  if (status.startsWith("FAILED(") || status === "RETIRED") return "badge badge-failed";
  if (status === "PENDING_REVIEW" || status === "SUPERSEDED" || status === "STOPPED") {
    return "badge badge-pending";
  }
  return "badge";
}

function JobProgressCard({
  job,
  onStop,
  onDeleteStopped,
}: {
  job: IngestionJobRecord;
  onStop?: (jobId: string) => void;
  onDeleteStopped?: (job: IngestionJobRecord) => void;
}) {
  const isRunning = RUNNING_JOB_STATUSES.has(job.status);

  return (
    <div className="panel stack-sm" role="status" aria-live="polite">
      <div className="row-wrap" style={{ justifyContent: "space-between", alignItems: "center" }}>
        <h3>
          Job Progress: {job.title} ({job.version_label})
        </h3>
        <div className="row-wrap" style={{ alignItems: "center" }}>
          <span className={statusBadgeClass(job.status)}>{job.status}</span>
          {isRunning && onStop && (
            <button
              type="button"
              className="btn btn-sm btn-danger"
              onClick={() => onStop(job.job_id)}
            >
              Stop
            </button>
          )}
          {job.status === "STOPPED" && onDeleteStopped && (
            <button
              type="button"
              className="btn btn-sm btn-danger"
              onClick={() => onDeleteStopped(job)}
            >
              Delete
            </button>
          )}
        </div>
      </div>

      <div className="stage-strip" aria-label="Ingestion stages">
        {PIPELINE_STAGES.map((stage, idx) => {
          const doneIdx = stageIndex(job.last_completed_step);
          const isDone = doneIdx >= idx || job.status === "ACTIVE";
          const isFailed = job.failed_step === stage;
          return (
            <span
              key={stage}
              className={`stage-step ${
                isFailed ? "stage-step-failed" : isDone ? "stage-step-done" : ""
              }`}
            >
              {stage}
            </span>
          );
        })}
      </div>

      <div className="meta-strip">
        <span>Pages: {job.page_count}</span>
        <span>Chunks: {job.chunk_count}</span>
        <span>
          Graph chunks: {job.graph_chunks_done}/{job.graph_chunks_total} (skipped{" "}
          {job.graph_chunks_skipped})
        </span>
        <span>OCR pages: {job.ocr_pages.length}</span>
        <span>Low-confidence OCR pages: {job.low_confidence_pages.length}</span>
      </div>

      {job.status === "STOPPED" && (
        <div className="banner banner-warn">
          {job.error_message || "Stopped by administrator."}{" "}
          Click Resume in Background Ingestion Jobs to continue from {job.last_completed_step}.
        </div>
      )}

      {job.status !== "STOPPED" && job.error_message && (
        <div className="banner banner-err">
          Failed at {job.failed_step}: {job.error_message}
        </div>
      )}
    </div>
  );
}

export function AdminPage() {
  const [token, setToken] = useState<string | null>(() => getStoredAdminToken());
  const [profile, setProfile] = useState<AdminProfile | null>(null);
  const [authChecking, setAuthChecking] = useState<boolean>(Boolean(getStoredAdminToken()));

  const RETRY_UNTIL_KEY = "uni_faq_admin_retry_until";

  function readStoredRetryUntil(): number | null {
    try {
      const raw = window.sessionStorage.getItem(RETRY_UNTIL_KEY);
      const parsed = raw ? Number(raw) : 0;
      if (Number.isFinite(parsed) && parsed > Date.now()) {
        return parsed;
      }
      window.sessionStorage.removeItem(RETRY_UNTIL_KEY);
    } catch {
      // Ignore storage errors in restricted contexts.
    }
    return null;
  }

  // Login form state
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [loginBusy, setLoginBusy] = useState(false);
  const [retryUntilMs, setRetryUntilMs] = useState<number | null>(() => readStoredRetryUntil());
  const [retrySeconds, setRetrySeconds] = useState<number>(() => {
    const stored = readStoredRetryUntil();
    return stored ? Math.max(1, Math.ceil((stored - Date.now()) / 1000)) : 0;
  });

  // Admin sub-navigation and feedback
  const [activeTab, setActiveTab] = useState<AdminTab>("console");
  const [notice, setNotice] = useState<{ kind: "ok" | "err" | "warn"; text: string } | null>(null);
  const workspaceRef = useRef<HTMLDivElement | null>(null);

  function selectTab(nextTab: AdminTab) {
    setActiveTab(nextTab);
    setNotice(null);
    if (workspaceRef.current) {
      workspaceRef.current.scrollTop = 0;
    }
  }

  // Data tables
  const [jobs, setJobs] = useState<IngestionJobRecord[]>([]);
  const [versions, setVersions] = useState<DocumentVersionItem[]>([]);
  const [policies, setPolicies] = useState<AuthorityPolicyRecord[]>([]);
  const [pendingEdges, setPendingEdges] = useState<PendingGraphRelationItem[]>([]);
  const [loadingData, setLoadingData] = useState(false);

  // Upload form state
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [docTitle, setDocTitle] = useState("");
  const [versionLabel, setVersionLabel] = useState("v1");
  const [category, setCategory] = useState("regulations");
  const [effectiveDate, setEffectiveDate] = useState("");
  const [academicYear, setAcademicYear] = useState("2025-26");
  const [programs, setPrograms] = useState("ALL");
  const [replacesVersionId, setReplacesVersionId] = useState("");
  const [uploading, setUploading] = useState(false);
  const [trackedJob, setTrackedJob] = useState<IngestionJobRecord | null>(null);

  // Version governance drawers
  const [approveTarget, setApproveTarget] = useState<{
    version_id: string;
    document_name: string;
    version_label: string;
    needs_review: boolean;
  } | null>(null);
  const [supersedesId, setSupersedesId] = useState("");
  const [ackLowConfidence, setAckLowConfidence] = useState(false);

  const [editTarget, setEditTarget] = useState<DocumentVersionItem | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editCategory, setEditCategory] = useState("");
  const [editEffDate, setEditEffDate] = useState("");
  const [editYear, setEditYear] = useState("");
  const [editPrograms, setEditPrograms] = useState("");

  const [retireTarget, setRetireTarget] = useState<DocumentVersionItem | null>(null);
  const [retireReason, setRetireReason] = useState("Superseded or withdrawn by administration");

  const [reactivateTarget, setReactivateTarget] = useState<DocumentVersionItem | null>(null);
  const [reactivateReason, setReactivateReason] = useState("Restored by administrator");
  const [reactivateAckLowConf, setReactivateAckLowConf] = useState(false);

  const [deleteTarget, setDeleteTarget] = useState<DocumentVersionItem | null>(null);

  const [reprocessTarget, setReprocessTarget] = useState<{
    doc_id: string;
    title: string;
    version_label: string;
  } | null>(null);

  const [deleteStoppedJobTarget, setDeleteStoppedJobTarget] =
    useState<IngestionJobRecord | null>(null);

  const [inspectedGraph, setInspectedGraph] = useState<VersionGraphResponse | null>(null);
  const [openingPdfVersionId, setOpeningPdfVersionId] = useState<string | null>(null);

  // Authority policy form state
  const [policyCat, setPolicyCat] = useState("regulations");
  const [policyRank, setPolicyRank] = useState(100);
  const [policyDesc, setPolicyDesc] = useState("");

  const handleApiError = useCallback((err: unknown, fallback: string) => {
    if (err instanceof ApiClientError) {
      if (err.status === 401) {
        setToken(null);
        setProfile(null);
      }
      setNotice({ kind: "err", text: `${err.code}: ${err.message}` });
      return;
    }
    setNotice({ kind: "err", text: fallback });
  }, []);

  const refreshAdminData = useCallback(
    async (activeToken: string) => {
      setLoadingData(true);
      try {
        const [jobsRes, versionsRes, policiesRes, edgesRes] = await Promise.allSettled([
          listIngestionJobs(activeToken, 30, 0),
          listDocumentVersions(activeToken, 50, 0),
          listAuthorityPolicies(activeToken),
          listPendingGraphRelations(activeToken, 30, 0),
        ]);
        if (jobsRes.status === "fulfilled") setJobs(jobsRes.value.items);
        if (versionsRes.status === "fulfilled") setVersions(versionsRes.value.items);
        if (policiesRes.status === "fulfilled") setPolicies(policiesRes.value.items);
        if (edgesRes.status === "fulfilled") setPendingEdges(edgesRes.value.items);

        const firstFailure = [jobsRes, versionsRes, policiesRes, edgesRes].find(
          (r): r is PromiseRejectedResult => r.status === "rejected"
        );
        if (firstFailure) {
          handleApiError(firstFailure.reason, "Failed to load some admin records.");
        }
      } finally {
        setLoadingData(false);
      }
    },
    [handleApiError]
  );

  // Validate stored token on mount
  useEffect(() => {
    if (!token) {
      setAuthChecking(false);
      return;
    }
    let cancelled = false;
    async function verifySession() {
      try {
        const me = await fetchAdminProfile(token!);
        if (!cancelled) {
          setProfile(me);
          await refreshAdminData(token!);
        }
      } catch {
        if (!cancelled) {
          setStoredAdminToken(null);
          setToken(null);
          setProfile(null);
        }
      } finally {
        if (!cancelled) {
          setAuthChecking(false);
        }
      }
    }
    void verifySession();
    return () => {
      cancelled = true;
    };
  }, [token, refreshAdminData]);

  // Countdown timer when login rate-limit is active (survives page refresh via sessionStorage)
  useEffect(() => {
    if (!retryUntilMs) return;
    const tick = () => {
      const remaining = Math.ceil((retryUntilMs - Date.now()) / 1000);
      if (remaining <= 0) {
        setRetrySeconds(0);
        setRetryUntilMs(null);
        setNotice(null);
        try {
          window.sessionStorage.removeItem(RETRY_UNTIL_KEY);
        } catch {
          // Ignore storage errors.
        }
      } else {
        setRetrySeconds(remaining);
      }
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    return () => window.clearInterval(timer);
  }, [retryUntilMs]);

  // Deterministic stage polling while trackedJob is running
  useEffect(() => {
    if (!token || !trackedJob) return;
    const isTerminal =
      TERMINAL_JOB_STATUSES.has(trackedJob.status) || trackedJob.status.startsWith("FAILED(");
    if (isTerminal) return;

    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const updated = await getIngestionJob(token, trackedJob.job_id);
          setTrackedJob(updated);
          if (
            TERMINAL_JOB_STATUSES.has(updated.status) ||
            updated.status.startsWith("FAILED(")
          ) {
            await refreshAdminData(token);
          }
        } catch {
          // Stop noisy transient errors during background polling.
        }
      })();
    }, 2500);

    return () => window.clearInterval(timer);
  }, [token, trackedJob, refreshAdminData]);

  async function handleLoginSubmit(event: FormEvent) {
    event.preventDefault();
    setNotice(null);
    setLoginBusy(true);
    try {
      const tok = await loginAdmin(username.trim(), password);
      setPassword("");
      setRetrySeconds(0);
      setRetryUntilMs(null);
      try {
        window.sessionStorage.removeItem(RETRY_UNTIL_KEY);
      } catch {
        // Ignore storage errors.
      }
      setToken(tok.access_token);
    } catch (err) {
      if (err instanceof ApiClientError) {
        if (err.status === 401) {
          setNotice({ kind: "err", text: "Check your username and password." });
        } else if (err.status === 429) {
          const wait = Number(err.details?.retry_after_seconds);
          const effectiveWait = Number.isFinite(wait) && wait > 0 ? Math.ceil(wait) : 120;
          const until = Date.now() + effectiveWait * 1000;
          setRetryUntilMs(until);
          setRetrySeconds(effectiveWait);
          try {
            window.sessionStorage.setItem(RETRY_UNTIL_KEY, String(until));
          } catch {
            // Ignore storage errors.
          }
          setNotice({ kind: "err", text: err.message });
        } else {
          setNotice({ kind: "err", text: err.message });
        }
      } else {
        setNotice({ kind: "err", text: "Login failed. Check your connection." });
      }
    } finally {
      setLoginBusy(false);
    }
  }

  async function handleLogout() {
    if (!token) return;
    await logoutAdmin(token);
    setToken(null);
    setProfile(null);
    setTrackedJob(null);
    setNotice({ kind: "ok", text: "Signed out and revoked server session." });
  }

  async function handleUploadSubmit(event: FormEvent) {
    event.preventDefault();
    if (!token) return;
    if (!selectedFile) {
      setNotice({ kind: "err", text: "Select a PDF file before uploading." });
      return;
    }
    setNotice(null);
    setUploading(true);
    try {
      const accepted = await uploadAdminDocument(token, {
        file: selectedFile,
        title: docTitle,
        version_label: versionLabel,
        category,
        effective_date: effectiveDate,
        academic_year: academicYear,
        applicable_programs: programs,
        replaces_version_id: replacesVersionId,
      });
      setNotice({
        kind: accepted.duplicate ? "warn" : "ok",
        text: `${accepted.message} (Version ID: ${accepted.version_id})`,
      });
      const jobDetail = await getIngestionJob(token, accepted.job_id);
      setTrackedJob(jobDetail);
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "PDF upload failed.");
    } finally {
      setUploading(false);
    }
  }

  async function handleResume(jobId: string) {
    if (!token) return;
    setNotice(null);
    try {
      const job = await resumeIngestionJob(token, jobId);
      setTrackedJob(job);
      setNotice({ kind: "ok", text: `Resumed job ${jobId} from ${job.last_completed_step}.` });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Could not resume ingestion job.");
    }
  }

  async function handleStopJob(jobId: string) {
    if (!token) return;
    setNotice(null);
    try {
      const stopped = await stopIngestionJob(token, jobId);
      if (trackedJob?.job_id === jobId) {
        setTrackedJob(stopped);
      }
      setNotice({
        kind: "ok",
        text: `Stopped job ${stopped.title} (${stopped.version_label}) at ${stopped.last_completed_step}. Click Resume anytime to continue.`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Could not stop ingestion job.");
    }
  }

  async function handleConfirmDeleteStoppedJob() {
    if (!token || !deleteStoppedJobTarget) return;
    setNotice(null);
    const jobId = deleteStoppedJobTarget.job_id;
    const label = `${deleteStoppedJobTarget.title} (${deleteStoppedJobTarget.version_label})`;
    try {
      const summary = await deleteIngestionJob(token, jobId);
      setDeleteStoppedJobTarget(null);
      if (trackedJob?.job_id === jobId) {
        setTrackedJob(null);
      }
      setNotice({
        kind: "ok",
        text: `Deleted stopped job ${label} (${summary.deleted_pdfs} PDF removed).`,
      });
      await refreshAdminData(token);
    } catch (err) {
      setDeleteStoppedJobTarget(null);
      handleApiError(err, "Could not delete stopped job.");
    }
  }

  async function handleConfirmReprocess() {
    if (!token || !reprocessTarget) return;
    setNotice(null);
    const targetDocId = reprocessTarget.doc_id;
    try {
      const res = await reprocessDocument(token, targetDocId);
      const job = await getIngestionJob(token, res.job_id);
      setTrackedJob(job);
      setReprocessTarget(null);
      setNotice({ kind: "ok", text: `Queued reprocessing job ${res.job_id}.` });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Could not reprocess document.");
    }
  }

  async function handleConfirmApprove(event: FormEvent) {
    event.preventDefault();
    if (!token || !approveTarget) return;
    setNotice(null);
    try {
      const updated = await approveVersionGoLive(token, approveTarget.version_id, {
        supersedes_version_id: supersedesId.trim() || null,
        acknowledge_low_confidence: ackLowConfidence,
      });
      setApproveTarget(null);
      setNotice({
        kind: "ok",
        text: `${updated.document_name} (${updated.version_label}) is now ACTIVE.`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Approval failed.");
    }
  }

  async function handleConfirmEditMetadata(event: FormEvent) {
    event.preventDefault();
    if (!token || !editTarget) return;
    setNotice(null);
    try {
      const updated = await updateVersionMetadata(token, editTarget.version_id, {
        document_name: editTitle.trim(),
        category: editCategory,
        effective_date: editEffDate,
        academic_year: editYear,
        applicable_programs: editPrograms,
      });
      setEditTarget(null);
      setNotice({
        kind: "ok",
        text: `Updated metadata for ${updated.document_name} (${updated.version_label}).`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Metadata update failed.");
    }
  }

  async function handleConfirmRetire(event: FormEvent) {
    event.preventDefault();
    if (!token || !retireTarget) return;
    setNotice(null);
    try {
      const retired = await retireVersion(token, retireTarget.version_id, retireReason.trim());
      setRetireTarget(null);
      setNotice({
        kind: "ok",
        text: `Retired ${retired.document_name} (${retired.version_label}). Students can no longer retrieve it.`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Retirement failed.");
    }
  }

  async function handleConfirmReactivate(event: FormEvent) {
    event.preventDefault();
    if (!token || !reactivateTarget) return;
    setNotice(null);
    try {
      const restored = await reactivateVersion(token, reactivateTarget.version_id, {
        reason: reactivateReason.trim(),
        acknowledge_low_confidence: reactivateAckLowConf,
      });
      setReactivateTarget(null);
      setReactivateAckLowConf(false);
      setNotice({
        kind: "ok",
        text: `Reactivated ${restored.document_name} (${restored.version_label}) back to ACTIVE.`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Reactivation failed.");
    }
  }

  async function handleConfirmDelete() {
    if (!token || !deleteTarget) return;
    setNotice(null);
    const deletedId = deleteTarget.version_id;
    const deletedName = `${deleteTarget.document_name} (${deleteTarget.version_label})`;
    try {
      const summary = await deleteVersion(token, deletedId);
      setDeleteTarget(null);
      if (inspectedGraph?.version_id === deletedId) {
        setInspectedGraph(null);
      }
      setNotice({
        kind: "ok",
        text: `Deleted ${deletedName} (${summary.deleted_chunks} chunks, ${summary.deleted_jobs} jobs, ${summary.deleted_pdfs} PDF removed).`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Deletion failed.");
    }
  }

  async function handleInspectGraph(versionId: string) {
    if (!token) return;
    setNotice(null);
    try {
      const graph = await fetchVersionGraph(token, versionId);
      setInspectedGraph(graph);
    } catch (err) {
      handleApiError(err, "Failed to load version knowledge graph.");
    }
  }

  async function handleViewPdf(version: DocumentVersionItem) {
    if (!token) return;
    setNotice(null);
    setOpeningPdfVersionId(version.version_id);

    // Open a blank tab synchronously inside the click handler to satisfy popup blockers.
    // Never pass the Bearer token in a URL; clear opener so the new tab stays isolated.
    const previewTab = window.open("", "_blank");
    if (previewTab) {
      previewTab.opener = null;
    }

    try {
      const blob = await fetchAdminVersionPdfBlob(token, version.version_id);
      const pdfBlob =
        blob.type === "application/pdf"
          ? blob
          : new Blob([blob], { type: "application/pdf" });
      const blobUrl = URL.createObjectURL(pdfBlob);

      if (previewTab && !previewTab.closed) {
        previewTab.location.href = blobUrl;
      } else {
        window.open(blobUrl, "_blank", "noopener,noreferrer");
      }
      // Keep the temporary in-memory link alive long enough for the browser PDF viewer to load it.
      window.setTimeout(() => URL.revokeObjectURL(blobUrl), 60_000);
    } catch (err) {
      if (previewTab && !previewTab.closed) {
        previewTab.close();
      }
      handleApiError(err, "Failed to open the uploaded PDF.");
    } finally {
      setOpeningPdfVersionId((current) =>
        current === version.version_id ? null : current
      );
    }
  }

  async function handleSavePolicy(event: FormEvent) {
    event.preventDefault();
    if (!token) return;
    setNotice(null);
    try {
      const saved = await upsertAuthorityPolicy(token, policyCat.trim(), policyRank, policyDesc);
      setNotice({
        kind: "ok",
        text: `Saved authority policy: ${saved.category} = rank ${saved.rank}.`,
      });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Failed to save authority policy.");
    }
  }

  async function handleReviewEdge(relId: string, decision: "approved" | "rejected") {
    if (!token) return;
    setNotice(null);
    try {
      await reviewGraphRelation(token, relId, decision);
      setNotice({ kind: "ok", text: `Relationship marked ${decision}.` });
      await refreshAdminData(token);
    } catch (err) {
      handleApiError(err, "Failed to review relationship.");
    }
  }

  if (authChecking) {
    return (
      <div className="admin-login-screen">
        <div className="admin-login-card" role="status">
          Verifying admin session...
        </div>
      </div>
    );
  }

  if (!token || !profile) {
    const mins = Math.floor(retrySeconds / 60);
    const secs = retrySeconds % 60;
    const waitLabel = mins > 0 ? `${mins}m ${secs}s` : `${secs}s`;
    const reloginClockLabel =
      retryUntilMs && retrySeconds > 0
        ? new Date(retryUntilMs).toLocaleTimeString([], {
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
          })
        : null;
    const loginErrText =
      retrySeconds > 0
        ? `Too many failed login attempts. Try again in ${waitLabel}${
            reloginClockLabel ? ` (re-login at ${reloginClockLabel})` : ""
          }.`
        : notice?.kind === "err"
        ? notice.text
        : null;

    return (
      <div className="admin-login-screen">
        <section className="admin-login-card stack-md">
          <div>
            <h1 className="admin-login-title">Admin Sign In</h1>
            <p className="help-text">
              Sign in with a local administrator account to upload PDFs, approve versions, and manage authority rules.
            </p>
          </div>

          <form onSubmit={handleLoginSubmit} className="stack-sm">
            <div className="field-group">
              <label htmlFor="admin-username">Username</label>
              <input
                id="admin-username"
                type="text"
                value={username}
                onChange={(e) => {
                  setUsername(e.target.value);
                  if (notice && retrySeconds <= 0) setNotice(null);
                }}
                placeholder="Admin username"
                autoComplete="username"
                required
              />
            </div>
            <div className="field-group">
              <label htmlFor="admin-password">Password</label>
              <input
                id="admin-password"
                type="password"
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  if (notice && retrySeconds <= 0) setNotice(null);
                }}
                placeholder="Password"
                autoComplete="current-password"
                required
              />
            </div>
            {loginErrText && (
              <p className="admin-login-error" role="alert">
                {loginErrText}
              </p>
            )}
            <button
              type="submit"
              className="btn btn-primary admin-login-submit"
              disabled={loginBusy || retrySeconds > 0}
            >
              {loginBusy
                ? "Signing in..."
                : retrySeconds > 0
                ? `Re-login in ${waitLabel}`
                : "Sign In"}
            </button>
          </form>

          {notice && notice.kind !== "err" && (
            <p className="admin-login-status" role="status">
              {notice.text}
            </p>
          )}

          <p className="help-text">
            Manage or reset local admin passwords via <span className="mono">scripts/create_admin.py</span>.
          </p>
        </section>
      </div>
    );
  }

  const activeCount = versions.filter((v) => v.status === "ACTIVE").length;
  const pendingReviewCount = versions.filter((v) => v.status === "PENDING_REVIEW").length;
  const failedJobsCount = jobs.filter((j) => j.status.startsWith("FAILED(")).length;

  return (
    <div className="admin-portal-frame">
      <div className="admin-portal-topbar">
        <div className="admin-portal-brand">
          <div>
            <h1 className="admin-portal-title">Admin Governance Console</h1>
            <p className="help-text">
              Versions stay invisible to students until validated and approved to ACTIVE.
            </p>
          </div>
        </div>

        <div className="row-wrap" style={{ alignItems: "center" }}>
          <span className="admin-user-chip" aria-label="Signed in administrator">
            <svg
              className="admin-avatar-icon"
              width="22"
              height="22"
              viewBox="0 0 24 24"
              aria-hidden="true"
            >
              <defs>
                <clipPath id="admin-chip-avatar-clip">
                  <circle cx="12" cy="12" r="11" />
                </clipPath>
              </defs>
              <circle cx="12" cy="12" r="11" fill="#e6e6e6" />
              <g clipPath="url(#admin-chip-avatar-clip)" fill="#b2b7ba">
                <path d="M10 16.5 C10 15.2 9.4 14.3 8.8 13.2 C8.1 13.0 7.8 12.3 7.8 11.4 C7.8 10.6 8.1 10.1 8.5 9.9 C8.3 8.9 8.2 7.8 8.3 6.8 C8.5 5.6 9.3 5.1 10.5 5.0 C11.8 4.9 12.8 4.6 13.7 3.8 C14.0 4.3 14.2 4.8 14.3 5.2 C15.2 5.6 15.7 6.5 15.7 7.8 C15.7 8.6 15.6 9.3 15.5 9.9 C15.9 10.1 16.2 10.6 16.2 11.4 C16.2 12.3 15.9 13.0 15.2 13.2 C14.6 14.3 14 15.2 14 16.5 C16.6 17.3 19.2 18.7 20.8 20.9 L21.4 23.5 H2.6 L3.2 20.9 C4.8 18.7 7.4 17.3 10 16.5 Z" />
              </g>
            </svg>
            <span className="mono">{profile.username}</span>
          </span>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void refreshAdminData(token)}
            disabled={loadingData}
          >
            {loadingData ? "Refreshing..." : "Refresh"}
          </button>
          <button type="button" className="btn btn-sm" onClick={() => void handleLogout()}>
            Sign Out
          </button>
        </div>
      </div>

      <div className="admin-portal-body">
          <aside className="admin-sidebar" aria-label="Admin services navigation">
            <button
              type="button"
              className="admin-sidebar-item"
              aria-current={activeTab === "console" ? "page" : undefined}
              onClick={() => selectTab("console")}
            >
              <span className="admin-sidebar-item-left">
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <rect x="2" y="2" width="5" height="5" stroke="currentColor" strokeWidth="1.4" />
                  <rect x="9" y="2" width="5" height="5" stroke="currentColor" strokeWidth="1.4" />
                  <rect x="2" y="9" width="5" height="5" stroke="currentColor" strokeWidth="1.4" />
                  <rect x="9" y="9" width="5" height="5" stroke="currentColor" strokeWidth="1.4" />
                </svg>
                <span>Admin Governance Console</span>
              </span>
            </button>

            <div className="admin-sidebar-sublist">
              <button
                type="button"
                className="admin-sidebar-subitem"
                aria-current={activeTab === "upload" ? "page" : undefined}
                onClick={() => selectTab("upload")}
              >
                <span>&gt; Upload University PDF</span>
              </button>
              <button
                type="button"
                className="admin-sidebar-subitem"
                aria-current={activeTab === "jobs" ? "page" : undefined}
                onClick={() => selectTab("jobs")}
              >
                <span>&gt; Background Ingestion Jobs</span>
                <span className="admin-sidebar-count">{jobs.length}</span>
              </button>
              <button
                type="button"
                className="admin-sidebar-subitem"
                aria-current={activeTab === "versions" ? "page" : undefined}
                onClick={() => selectTab("versions")}
              >
                <span>&gt; Versions and Actions</span>
                <span className="admin-sidebar-count">{versions.length}</span>
              </button>
              <button
                type="button"
                className="admin-sidebar-subitem"
                aria-current={activeTab === "governance" ? "page" : undefined}
                onClick={() => selectTab("governance")}
              >
                <span>&gt; Authority and Graph Review</span>
                <span className="admin-sidebar-count">{pendingEdges.length}</span>
              </button>
            </div>
          </aside>

        <div ref={workspaceRef} className="admin-workspace stack-md">
          <div className="admin-service-heading-wrap">
            <div className="admin-breadcrumb">
              {TAB_META[activeTab].group} /{" "}
              <span className="admin-breadcrumb-active">{TAB_META[activeTab].title}</span>
            </div>
            <h2 className="admin-service-heading">{TAB_META[activeTab].title}</h2>
            <div className="admin-service-underline" />
          </div>

          {notice && (
            <div
              className={`banner ${
                notice.kind === "err"
                  ? "banner-err"
                  : notice.kind === "warn"
                  ? "banner-warn"
                  : "banner-ok"
              }`}
              role="status"
              aria-live="polite"
              style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px" }}
            >
              <span>{notice.text}</span>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setNotice(null)}
              >
                Dismiss
              </button>
            </div>
          )}

          {activeTab === "console" && (
            <section className="stack-md" aria-label="Admin Governance Overview">
              <div className="section-heading-row">
                <h3 style={{ margin: 0 }}>Document Ingestion Services</h3>
                <div className="section-heading-rule" />
                <span className="badge">2</span>
              </div>

              <div className="hub-grid">
                <button
                  type="button"
                  className="hub-card"
                  onClick={() => selectTab("upload")}
                >
                  <span className="hub-card-icon" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                      <path
                        d="M8 10V3m0 0L5.5 5.5M8 3l2.5 2.5M3 11.5v1.5h10v-1.5"
                        stroke="currentColor"
                        strokeWidth="1.5"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                    </svg>
                  </span>
                  <div className="hub-card-title">Upload University PDF</div>
                  <div className="hub-card-meta">
                    Upload text or scanned university regulations, assign category, effective date, and scope.
                  </div>
                  <div className="hub-card-action">Open</div>
                </button>

                <button
                  type="button"
                  className="hub-card"
                  onClick={() => selectTab("jobs")}
                >
                  <span className="hub-card-icon" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                      <path
                        d="M3 4.5h10M3 8h10M3 11.5h6"
                        stroke="currentColor"
                        strokeWidth="1.5"
                        strokeLinecap="round"
                      />
                    </svg>
                  </span>
                  <div className="hub-card-title">Background Ingestion Jobs</div>
                  <div className="hub-card-meta">
                    {jobs.length} total jobs ({failedJobsCount} failed). Track OCR, embeddings, and graph stages.
                  </div>
                  <div className="hub-card-action">Open</div>
                </button>
              </div>

              <div className="section-heading-row">
                <h3 style={{ margin: 0 }}>Policy Governance</h3>
                <div className="section-heading-rule" />
                <span className="badge">2</span>
              </div>

              <div className="hub-grid">
                <button
                  type="button"
                  className="hub-card"
                  onClick={() => selectTab("versions")}
                >
                  <span className="hub-card-icon" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                      <path
                        d="M4 2.5h5.5L12.5 5.5v8H4v-11z"
                        stroke="currentColor"
                        strokeWidth="1.5"
                        strokeLinejoin="round"
                      />
                    </svg>
                  </span>
                  <div className="hub-card-title">Versions and Actions</div>
                  <div className="hub-card-meta">
                    {activeCount} ACTIVE, {pendingReviewCount} pending Go-Live approval. Retire or supersede old policies.
                  </div>
                  <div className="hub-card-action">Open</div>
                </button>

                <button
                  type="button"
                  className="hub-card"
                  onClick={() => selectTab("governance")}
                >
                  <span className="hub-card-icon" aria-hidden="true">
                    <svg width="16" height="16" viewBox="0 0 16 16" fill="none">
                      <circle cx="4" cy="8" r="1.8" stroke="currentColor" strokeWidth="1.5" />
                      <circle cx="12" cy="4" r="1.8" stroke="currentColor" strokeWidth="1.5" />
                      <circle cx="12" cy="12" r="1.8" stroke="currentColor" strokeWidth="1.5" />
                      <path d="M5.6 7.2l4.8-2.4M5.6 8.8l4.8 2.4" stroke="currentColor" strokeWidth="1.4" />
                    </svg>
                  </span>
                  <div className="hub-card-title">Authority and Graph Review</div>
                  <div className="hub-card-meta">
                    {policies.length} authority rules configured, {pendingEdges.length} inferred edges awaiting review.
                  </div>
                  <div className="hub-card-action">Open</div>
                </button>
              </div>
            </section>
          )}

          {activeTab === "upload" && (
            <section className="stack-md">
              <div className="panel stack-md">
                <h3>Document Details and Scope</h3>
            <form onSubmit={handleUploadSubmit} className="stack-sm">
              <div className="row-wrap">
                <div className="field-group">
                  <label htmlFor="upload-file">PDF file (text or scanned)</label>
                  <input
                    id="upload-file"
                    type="file"
                    accept=".pdf,application/pdf"
                    onChange={(e) => setSelectedFile(e.target.files?.[0] || null)}
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="upload-title">Document title (optional)</label>
                  <input
                    id="upload-title"
                    type="text"
                    value={docTitle}
                    onChange={(e) => setDocTitle(e.target.value)}
                    placeholder="Academic Regulations 2025-26"
                  />
                </div>
              </div>

              <div className="row-wrap">
                <div className="field-group">
                  <label htmlFor="upload-version">Version label</label>
                  <input
                    id="upload-version"
                    type="text"
                    value={versionLabel}
                    onChange={(e) => setVersionLabel(e.target.value)}
                    required
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="upload-category">Category</label>
                  <select
                    id="upload-category"
                    value={category}
                    onChange={(e) => setCategory(e.target.value)}
                  >
                    <option value="regulations">regulations</option>
                    <option value="exam_guidelines">exam_guidelines</option>
                    <option value="fee_notice">fee_notice</option>
                    <option value="circular">circular</option>
                    <option value="handbook">handbook</option>
                    <option value="general">general</option>
                  </select>
                </div>
                <div className="field-group">
                  <label htmlFor="upload-effective-date">Effective date</label>
                  <input
                    id="upload-effective-date"
                    type="date"
                    value={effectiveDate}
                    onChange={(e) => setEffectiveDate(e.target.value)}
                  />
                </div>
              </div>

              <div className="row-wrap">
                <div className="field-group">
                  <label htmlFor="upload-year">Academic year</label>
                  <input
                    id="upload-year"
                    type="text"
                    value={academicYear}
                    onChange={(e) => setAcademicYear(e.target.value)}
                    placeholder="2025-26 or ALL"
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="upload-programs">Applicable programs</label>
                  <input
                    id="upload-programs"
                    type="text"
                    value={programs}
                    onChange={(e) => setPrograms(e.target.value)}
                    placeholder="B.Tech, M.Tech or ALL"
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="upload-replaces">Replaces version (optional)</label>
                  <select
                    id="upload-replaces"
                    value={replacesVersionId}
                    onChange={(e) => setReplacesVersionId(e.target.value)}
                  >
                    <option value="">None (new document)</option>
                    {versions
                      .filter((v) => v.status === "ACTIVE")
                      .map((v) => (
                        <option key={v.version_id} value={v.version_id}>
                          {v.document_name} ({v.version_label})
                        </option>
                      ))}
                  </select>
                </div>
              </div>

              <div>
                <button type="submit" className="btn btn-primary" disabled={uploading}>
                  {uploading ? "Validating and queuing..." : "Upload and Process PDF"}
                </button>
              </div>
            </form>
          </div>

          {reprocessTarget && (
            <div className="panel stack-sm" role="dialog" aria-label="Confirm reprocess">
              <h3>
                Confirm Reprocess: {reprocessTarget.title} ({reprocessTarget.version_label})
              </h3>
              <p className="help-text">
                Confirm: do you want to reprocess this document? This queues a new background ingestion job to re-run extraction, embeddings, and graph indexing.
              </p>
              <div className="row-wrap">
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => void handleConfirmReprocess()}
                >
                  Confirm Reprocess
                </button>
                <button type="button" className="btn" onClick={() => setReprocessTarget(null)}>
                  Cancel
                </button>
              </div>
            </div>
          )}

          {deleteStoppedJobTarget && (
            <div className="panel stack-sm" role="dialog" aria-label="Confirm delete stopped job">
              <h3>
                Confirm Delete Stopped Job: {deleteStoppedJobTarget.title} (
                {deleteStoppedJobTarget.version_label})
              </h3>
              <p className="help-text">
                This permanently removes this stopped job record, its saved checkpoints, and its uploaded PDF (if not used by another job).
              </p>
              <div className="row-wrap">
                <button
                  type="button"
                  className="btn btn-danger"
                  onClick={() => void handleConfirmDeleteStoppedJob()}
                >
                  Confirm Delete
                </button>
                <button
                  type="button"
                  className="btn"
                  onClick={() => setDeleteStoppedJobTarget(null)}
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {trackedJob && (
            <JobProgressCard
              job={trackedJob}
              onStop={(id) => void handleStopJob(id)}
              onDeleteStopped={(job) => setDeleteStoppedJobTarget(job)}
            />
          )}
            </section>
          )}

      {activeTab === "jobs" && (
        <section className="stack-md">
          {approveTarget && (
            <form onSubmit={handleConfirmApprove} className="panel stack-sm">
              <h3>
                Approve Go-Live: {approveTarget.document_name} ({approveTarget.version_label})
              </h3>
              <div className="row-wrap">
                <div className="field-group">
                  <label htmlFor="approve-supersedes">Supersede older version (optional)</label>
                  <select
                    id="approve-supersedes"
                    value={supersedesId}
                    onChange={(e) => setSupersedesId(e.target.value)}
                  >
                    <option value="">Do not supersede any version</option>
                    {versions
                      .filter(
                        (v) => v.status === "ACTIVE" && v.version_id !== approveTarget.version_id
                      )
                      .map((v) => (
                        <option key={v.version_id} value={v.version_id}>
                          {v.document_name} ({v.version_label})
                        </option>
                      ))}
                  </select>
                </div>
              </div>
              {approveTarget.needs_review && (
                <label className="checkbox-row" htmlFor="ack-low-conf">
                  <input
                    id="ack-low-conf"
                    type="checkbox"
                    checked={ackLowConfidence}
                    onChange={(e) => setAckLowConfidence(e.target.checked)}
                    required
                  />
                  Acknowledge low-confidence OCR pages were reviewed before publishing
                </label>
              )}
              <div className="row-wrap">
                <button type="submit" className="btn btn-primary">
                  Confirm Go-Live
                </button>
                <button type="button" className="btn" onClick={() => setApproveTarget(null)}>
                  Cancel
                </button>
              </div>
            </form>
          )}

          {reprocessTarget && (
            <div className="panel stack-sm" role="dialog" aria-label="Confirm reprocess">
              <h3>
                Confirm Reprocess: {reprocessTarget.title} ({reprocessTarget.version_label})
              </h3>
              <p className="help-text">
                Confirm: do you want to reprocess this document? This queues a new background ingestion job to re-run extraction, embeddings, and graph indexing.
              </p>
              <div className="row-wrap">
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={() => void handleConfirmReprocess()}
                >
                  Confirm Reprocess
                </button>
                <button type="button" className="btn" onClick={() => setReprocessTarget(null)}>
                  Cancel
                </button>
              </div>
            </div>
          )}

          {deleteStoppedJobTarget && (
            <div className="panel stack-sm" role="dialog" aria-label="Confirm delete stopped job">
              <h3>
                Confirm Delete Stopped Job: {deleteStoppedJobTarget.title} (
                {deleteStoppedJobTarget.version_label})
              </h3>
              <p className="help-text">
                This permanently removes this stopped job record, its saved checkpoints, and its uploaded PDF (if not used by another job).
              </p>
              <div className="row-wrap">
                <button
                  type="button"
                  className="btn btn-danger"
                  onClick={() => void handleConfirmDeleteStoppedJob()}
                >
                  Confirm Delete
                </button>
                <button
                  type="button"
                  className="btn"
                  onClick={() => setDeleteStoppedJobTarget(null)}
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {trackedJob && (
            <JobProgressCard
              job={trackedJob}
              onStop={(id) => void handleStopJob(id)}
              onDeleteStopped={(job) => setDeleteStoppedJobTarget(job)}
            />
          )}

          <div className="panel stack-sm">
            <h3>Ingestion Job Queue</h3>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Document</th>
                    <th>Status</th>
                    <th>Last Step</th>
                    <th>Pages / Chunks</th>
                    <th>Graph Progress</th>
                    <th>Errors</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {jobs.length === 0 && (
                    <tr>
                      <td colSpan={7}>No ingestion jobs recorded yet.</td>
                    </tr>
                  )}
                  {jobs.map((job) => (
                    <tr key={job.job_id}>
                      <td>
                        <strong>{job.title}</strong>
                        <div className="mono help-text">{job.version_label}</div>
                      </td>
                      <td>
                        <span className={statusBadgeClass(job.status)}>{job.status}</span>
                      </td>
                      <td className="mono">{job.last_completed_step}</td>
                      <td>
                        {job.page_count}p / {job.chunk_count}c
                        {job.needs_review && <div className="badge badge-pending">OCR review</div>}
                      </td>
                      <td>
                        {job.graph_chunks_done}/{job.graph_chunks_total} (E:{job.graph_entities_count} R:
                        {job.graph_relations_count})
                      </td>
                      <td style={{ maxWidth: "240px" }}>
                        {job.error_message ? (
                          <span style={{ color: "var(--status-err-text)" }}>{job.error_message}</span>
                        ) : (
                          "None"
                        )}
                      </td>
                      <td>
                        <div className="row-wrap">
                          {job.status === "PENDING_REVIEW" && (
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              onClick={() => {
                                setApproveTarget({
                                  version_id: job.version_id,
                                  document_name: job.title,
                                  version_label: job.version_label,
                                  needs_review: job.needs_review,
                                });
                                setSupersedesId("");
                                setAckLowConfidence(false);
                              }}
                            >
                              Approve Go-Live
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => setTrackedJob(job)}
                          >
                            Track
                          </button>
                          {RUNNING_JOB_STATUSES.has(job.status) && (
                            <button
                              type="button"
                              className="btn btn-sm btn-danger"
                              onClick={() => void handleStopJob(job.job_id)}
                            >
                              Stop
                            </button>
                          )}
                          {(job.status.startsWith("FAILED(") || job.status === "STOPPED") && (
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              onClick={() => void handleResume(job.job_id)}
                            >
                              Resume
                            </button>
                          )}
                          {job.status === "STOPPED" && (
                            <button
                              type="button"
                              className="btn btn-sm btn-danger"
                              onClick={() => setDeleteStoppedJobTarget(job)}
                            >
                              Delete
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() =>
                              setReprocessTarget({
                                doc_id: job.doc_id,
                                title: job.title,
                                version_label: job.version_label,
                              })
                            }
                          >
                            Reprocess
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </section>
      )}

      {activeTab === "versions" && (
        <section className="stack-md">
          {editTarget && (
            <form onSubmit={handleConfirmEditMetadata} className="panel stack-sm">
              <h3>
                Edit Governance Settings: {editTarget.document_name} ({editTarget.version_label})
              </h3>
              <div className="row-wrap">
                <div className="field-group">
                  <label htmlFor="edit-title">Document title</label>
                  <input
                    id="edit-title"
                    type="text"
                    value={editTitle}
                    onChange={(e) => setEditTitle(e.target.value)}
                    minLength={1}
                    maxLength={160}
                    required
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="edit-cat">Category</label>
                  <input
                    id="edit-cat"
                    type="text"
                    value={editCategory}
                    onChange={(e) => setEditCategory(e.target.value)}
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="edit-eff-date">Effective date</label>
                  <input
                    id="edit-eff-date"
                    type="date"
                    value={editEffDate}
                    onChange={(e) => setEditEffDate(e.target.value)}
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="edit-year">Academic year</label>
                  <input
                    id="edit-year"
                    type="text"
                    value={editYear}
                    onChange={(e) => setEditYear(e.target.value)}
                  />
                </div>
                <div className="field-group">
                  <label htmlFor="edit-programs">Applicable programs</label>
                  <input
                    id="edit-programs"
                    type="text"
                    value={editPrograms}
                    onChange={(e) => setEditPrograms(e.target.value)}
                  />
                </div>
              </div>
              <div className="row-wrap">
                <button type="submit" className="btn btn-primary">
                  Save Settings
                </button>
                <button type="button" className="btn" onClick={() => setEditTarget(null)}>
                  Cancel
                </button>
              </div>
            </form>
          )}

          {retireTarget && (
            <form onSubmit={handleConfirmRetire} className="panel stack-sm">
              <h3>
                Retire Version: {retireTarget.document_name} ({retireTarget.version_label})
              </h3>
              <div className="field-group">
                <label htmlFor="retire-reason">Retirement reason</label>
                <input
                  id="retire-reason"
                  type="text"
                  value={retireReason}
                  onChange={(e) => setRetireReason(e.target.value)}
                  minLength={3}
                  maxLength={240}
                  required
                />
              </div>
              <div className="row-wrap">
                <button type="submit" className="btn btn-danger">
                  Confirm Retire
                </button>
                <button type="button" className="btn" onClick={() => setRetireTarget(null)}>
                  Cancel
                </button>
              </div>
            </form>
          )}

          {reactivateTarget && (
            <form onSubmit={handleConfirmReactivate} className="panel stack-sm">
              <h3>
                Reactivate Version: {reactivateTarget.document_name} ({reactivateTarget.version_label})
              </h3>
              <p className="help-text">
                Restores this retired version back to ACTIVE so students can retrieve it again. Prior retirement audit details are preserved.
              </p>
              <div className="field-group">
                <label htmlFor="reactivate-reason">Reactivation reason</label>
                <input
                  id="reactivate-reason"
                  type="text"
                  value={reactivateReason}
                  onChange={(e) => setReactivateReason(e.target.value)}
                  minLength={3}
                  maxLength={240}
                  required
                />
              </div>
              {reactivateTarget.needs_review && (
                <label className="checkbox-row" htmlFor="reactivate-ack-low-conf">
                  <input
                    id="reactivate-ack-low-conf"
                    type="checkbox"
                    checked={reactivateAckLowConf}
                    onChange={(e) => setReactivateAckLowConf(e.target.checked)}
                    required
                  />
                  Acknowledge low-confidence OCR pages were reviewed before reactivating
                </label>
              )}
              <div className="row-wrap">
                <button type="submit" className="btn btn-primary">
                  Confirm Reactivate
                </button>
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    setReactivateTarget(null);
                    setReactivateAckLowConf(false);
                  }}
                >
                  Cancel
                </button>
              </div>
            </form>
          )}

          {deleteTarget && (
            <div className="panel stack-sm" role="dialog" aria-label="Confirm permanent deletion">
              <h3>
                Delete Version: {deleteTarget.document_name} ({deleteTarget.version_label})
              </h3>
              <p className="help-text">
                This permanently removes the version, its indexed chunks, version-scoped graph data, job history, and stored PDF file (if unused by other versions). This cannot be undone.
              </p>
              <div className="row-wrap">
                <button
                  type="button"
                  className="btn btn-danger"
                  onClick={() => void handleConfirmDelete()}
                >
                  Confirm Delete
                </button>
                <button type="button" className="btn" onClick={() => setDeleteTarget(null)}>
                  Cancel
                </button>
              </div>
            </div>
          )}

          <div className="panel stack-sm">
            <h2>Document Versions</h2>
            <p className="help-text">
              To permanently delete an ACTIVE version, click Retire first, then click Delete.
            </p>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Document and Version</th>
                    <th>Category</th>
                    <th>Effective Date / Scope</th>
                    <th>Status</th>
                    <th>Graph Stats</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {versions.length === 0 && (
                    <tr>
                      <td colSpan={6}>No document versions stored in Neo4j yet.</td>
                    </tr>
                  )}
                  {versions.map((v) => (
                    <tr key={v.version_id}>
                      <td>
                        <strong>{v.document_name}</strong>
                        <div className="mono help-text">
                          {v.version_label} ({v.page_count}p, {v.chunk_count}c)
                        </div>
                      </td>
                      <td className="mono">{v.category}</td>
                      <td>
                        <div>Eff: {v.effective_date || "unspecified"}</div>
                        <div className="help-text">
                          Year: {v.academic_year} | Programs: {v.applicable_programs.join(", ")}
                        </div>
                      </td>
                      <td>
                        <span className={statusBadgeClass(v.status)}>{v.status}</span>
                        {v.needs_review && (
                          <div className="badge badge-pending" style={{ marginTop: "4px" }}>
                            Low OCR conf
                          </div>
                        )}
                      </td>
                      <td>
                        <div>
                          E:{v.graph_entities_count} R:{v.graph_relations_count}
                        </div>
                        <div className="help-text">Warnings: {v.graph_warnings}</div>
                      </td>
                      <td>
                        <div className="row-wrap">
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => {
                              setEditTarget(v);
                              setEditTitle(v.document_name);
                              setEditCategory(v.category);
                              setEditEffDate(v.effective_date);
                              setEditYear(v.academic_year);
                              setEditPrograms(v.applicable_programs.join(", "));
                            }}
                          >
                            Edit Metadata
                          </button>
                          {(v.status === "ACTIVE" || v.status === "PENDING_REVIEW") && (
                            <button
                              type="button"
                              className="btn btn-sm btn-danger"
                              onClick={() => setRetireTarget(v)}
                            >
                              Retire
                            </button>
                          )}
                          {v.status === "RETIRED" && (
                            <button
                              type="button"
                              className="btn btn-sm btn-primary"
                              onClick={() => {
                                setReactivateTarget(v);
                                setReactivateReason("Restored by administrator");
                                setReactivateAckLowConf(false);
                              }}
                            >
                              Reactivate
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn-sm btn-danger"
                            disabled={v.status === "ACTIVE"}
                            title={
                              v.status === "ACTIVE"
                                ? "Retire this version first before deleting"
                                : "Permanently delete this version"
                            }
                            onClick={() => setDeleteTarget(v)}
                          >
                            Delete
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => void handleInspectGraph(v.version_id)}
                          >
                            Inspect Graph
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm"
                            disabled={openingPdfVersionId === v.version_id}
                            aria-label={`View PDF for ${v.document_name} (${v.version_label})`}
                            onClick={() => void handleViewPdf(v)}
                          >
                            {openingPdfVersionId === v.version_id ? "Opening..." : "View PDF"}
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          {inspectedGraph && (
            <div className="panel stack-md">
              <div className="row-wrap" style={{ justifyContent: "space-between" }}>
                <h3>Knowledge Graph Details ({inspectedGraph.version_id})</h3>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setInspectedGraph(null)}
                >
                  Close
                </button>
              </div>
              <p className="help-text">
                Entities: {inspectedGraph.entities.length} | Relations:{" "}
                {inspectedGraph.relations.length}
              </p>

              <div className="stack-sm">
                <h4>Entities ({inspectedGraph.entities.length})</h4>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Type</th>
                        <th>Name</th>
                        <th>Key Value</th>
                        <th>Pages</th>
                        <th>Summary</th>
                      </tr>
                    </thead>
                    <tbody>
                      {inspectedGraph.entities.length === 0 && (
                        <tr>
                          <td colSpan={5}>No entities extracted for this version.</td>
                        </tr>
                      )}
                      {inspectedGraph.entities.map((ent) => (
                        <tr key={ent.entity_id}>
                          <td className="mono">{ent.entity_type}</td>
                          <td>{ent.name}</td>
                          <td className="mono">{ent.key_value || "-"}</td>
                          <td className="mono">{ent.page_numbers.join(", ")}</td>
                          <td>{ent.summary}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>

              <div className="stack-sm">
                <h4>Relationships ({inspectedGraph.relations.length})</h4>
                <div className="table-wrap">
                  <table>
                    <thead>
                      <tr>
                        <th>Relationship</th>
                        <th>Status</th>
                        <th>Page</th>
                        <th>Evidence Quote</th>
                      </tr>
                    </thead>
                    <tbody>
                      {inspectedGraph.relations.length === 0 && (
                        <tr>
                          <td colSpan={4}>No relationships stored for this version.</td>
                        </tr>
                      )}
                      {inspectedGraph.relations.map((rel) => (
                        <tr key={rel.rel_id}>
                          <td>
                            <strong>{rel.source_name}</strong>{" "}
                            <span className="help-text">({rel.source_label})</span>{" "}
                            <span className="mono">-[{rel.relation_type}]-&gt;</span>{" "}
                            <strong>{rel.target_name}</strong>{" "}
                            <span className="help-text">({rel.target_label})</span>
                          </td>
                          <td>
                            <span
                              className={
                                rel.review_status === "approved"
                                  ? "badge badge-active"
                                  : rel.review_status === "pending_review"
                                  ? "badge badge-pending"
                                  : "badge"
                              }
                            >
                              {rel.extraction_type} | {rel.review_status}
                            </span>
                          </td>
                          <td className="mono">p.{rel.page_number}</td>
                          <td>"{rel.evidence_quote}"</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          )}
        </section>
      )}

      {activeTab === "governance" && (
        <section className="stack-md">
          <div className="panel stack-sm">
            <div>
              <h2>Pending Inferred Graph Relationships</h2>
              <p className="help-text">
                Inferred relationships are excluded from student answers until an administrator verifies the quote and approves them.
              </p>
            </div>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Relationship</th>
                    <th>Source Document and Page</th>
                    <th>Evidence Quote</th>
                    <th>Decision</th>
                  </tr>
                </thead>
                <tbody>
                  {pendingEdges.length === 0 && (
                    <tr>
                      <td colSpan={4}>No inferred relationships pending review.</td>
                    </tr>
                  )}
                  {pendingEdges.map((edge) => (
                    <tr key={edge.rel_id}>
                      <td>
                        <strong>{edge.source_name}</strong>{" "}
                        <span className="mono">-[{edge.relation_type}]-&gt;</span>{" "}
                        <strong>{edge.target_name}</strong>
                      </td>
                      <td>
                        {edge.document_name || edge.version_id} (p.{edge.page_number})
                      </td>
                      <td>"{edge.evidence_quote}"</td>
                      <td>
                        <div className="row-wrap">
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            onClick={() => void handleReviewEdge(edge.rel_id, "approved")}
                          >
                            Approve
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-danger"
                            onClick={() => void handleReviewEdge(edge.rel_id, "rejected")}
                          >
                            Reject
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="panel stack-md">
            <div>
              <h2>Authority Rank Policy</h2>
              <p className="help-text">
                Higher rank takes precedence when two active documents disagree. Equal ranks flag a conflict for students.
              </p>
            </div>

            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Category</th>
                    <th>Rank</th>
                    <th>Description</th>
                    <th>Updated By</th>
                  </tr>
                </thead>
                <tbody>
                  {policies.map((p) => (
                    <tr key={p.category}>
                      <td className="mono">{p.category}</td>
                      <td>
                        <strong>{p.rank}</strong>
                      </td>
                      <td>{p.description}</td>
                      <td className="mono">{p.updated_by}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <form onSubmit={handleSavePolicy} className="row-wrap">
              <div className="field-group">
                <label htmlFor="policy-category">Category name</label>
                <input
                  id="policy-category"
                  type="text"
                  value={policyCat}
                  onChange={(e) => setPolicyCat(e.target.value)}
                  required
                />
              </div>
              <div className="field-group">
                <label htmlFor="policy-rank">Rank (1 to 1000)</label>
                <input
                  id="policy-rank"
                  type="number"
                  min={1}
                  max={1000}
                  value={policyRank}
                  onChange={(e) => setPolicyRank(Number(e.target.value))}
                  required
                />
              </div>
              <div className="field-group">
                <label htmlFor="policy-desc">Description</label>
                <input
                  id="policy-desc"
                  type="text"
                  value={policyDesc}
                  onChange={(e) => setPolicyDesc(e.target.value)}
                  placeholder="Rule precedence rationale"
                />
              </div>
              <button type="submit" className="btn btn-primary">
                Save Authority Rank
              </button>
            </form>
          </div>
        </section>
      )}
        </div>
      </div>

      <footer className="admin-portal-footer">
        <span>
          Active Versions: {activeCount} | Pending Review: {pendingReviewCount} | Jobs: {jobs.length}
        </span>
        <span>Askora</span>
      </footer>
    </div>
  );
}
