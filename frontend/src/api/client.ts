/** Typed HTTP client connecting the React frontend to the local FastAPI backend. */

import type {
  AdminProfile,
  AskRequestPayload,
  AskResponse,
  AuthorityPolicyRecord,
  DeleteJobResponse,
  DeleteVersionResponse,
  DocumentVersionItem,
  HealthReadyResponse,
  IngestionJobRecord,
  PaginatedResponse,
  PendingGraphRelationItem,
  TokenResponse,
  UploadAcceptedResponse,
  VersionGraphResponse,
} from "../types/api";

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/$/, "");
const TOKEN_STORAGE_KEY = "uni_faq_admin_token";

export class ApiClientError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown> | null;

  constructor(
    status: number,
    code: string,
    message: string,
    details: Record<string, unknown> | null = null
  ) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export function getStoredAdminToken(): string | null {
  try {
    return window.sessionStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setStoredAdminToken(token: string | null): void {
  try {
    if (token) {
      window.sessionStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      window.sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // Ignore storage errors in restricted contexts.
  }
}

export function buildActivePdfPageUrl(
  docId: string,
  versionLabel: string,
  pageNumber: number
): string {
  const encodedDoc = encodeURIComponent(docId);
  const encodedVer = encodeURIComponent(versionLabel);
  return `${API_BASE}/api/v1/documents/${encodedDoc}/pdf?version_label=${encodedVer}#page=${pageNumber}`;
}

async function requestJson<T>(
  path: string,
  options: RequestInit = {},
  token?: string | null
): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  if (options.body && !(options.body instanceof FormData) && !(options.body instanceof URLSearchParams)) {
    if (!headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, { ...options, headers });
  } catch {
    throw new ApiClientError(
      503,
      "BACKEND_UNREACHABLE",
      "Backend API is unreachable. Check that FastAPI is running on port 8000."
    );
  }

  if (!response.ok) {
    let code = `HTTP_${response.status}`;
    let message = `Request failed with status ${response.status}.`;
    let details: Record<string, unknown> | null = null;
    try {
      const errData = await response.json();
      if (errData?.error?.code) {
        code = String(errData.error.code);
      }
      if (errData?.error?.message) {
        message = String(errData.error.message);
      } else if (typeof errData?.detail === "string") {
        message = errData.detail;
      }
      if (errData?.error?.details && typeof errData.error.details === "object") {
        details = errData.error.details as Record<string, unknown>;
      }
    } catch {
      // Keep default status error message.
    }
    if (response.status === 401) {
      setStoredAdminToken(null);
    }
    throw new ApiClientError(response.status, code, message, details);
  }

  return (await response.json()) as T;
}

export async function fetchHealthReady(): Promise<HealthReadyResponse> {
  try {
    const res = await fetch(`${API_BASE}/health/ready`);
    const data = (await res.json()) as HealthReadyResponse;
    return data;
  } catch {
    throw new ApiClientError(
      503,
      "BACKEND_UNREACHABLE",
      "Backend API is unreachable. Check that FastAPI is running on port 8000."
    );
  }
}

export async function askStudentQuestion(payload: AskRequestPayload): Promise<AskResponse> {
  return requestJson<AskResponse>("/api/v1/ask", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function loginAdmin(username: string, password: string): Promise<TokenResponse> {
  const form = new URLSearchParams();
  form.set("username", username);
  form.set("password", password);
  const res = await requestJson<TokenResponse>("/api/v1/admin/login", {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: form.toString(),
  });
  setStoredAdminToken(res.access_token);
  return res;
}

export async function fetchAdminProfile(token: string): Promise<AdminProfile> {
  return requestJson<AdminProfile>("/api/v1/admin/me", { method: "GET" }, token);
}

export async function logoutAdmin(token: string): Promise<void> {
  try {
    await requestJson<{ status: string }>("/api/v1/admin/logout", { method: "POST" }, token);
  } finally {
    setStoredAdminToken(null);
  }
}

export interface UploadDocumentParams {
  file: File;
  title?: string;
  version_label: string;
  category: string;
  effective_date?: string;
  academic_year: string;
  applicable_programs: string;
  replaces_version_id?: string;
}

export async function uploadAdminDocument(
  token: string,
  params: UploadDocumentParams
): Promise<UploadAcceptedResponse> {
  const form = new FormData();
  form.append("file", params.file);
  if (params.title && params.title.trim()) {
    form.append("title", params.title.trim());
  }
  form.append("version_label", params.version_label.trim() || "v1");
  form.append("category", params.category.trim() || "general");
  if (params.effective_date && params.effective_date.trim()) {
    form.append("effective_date", params.effective_date.trim());
  }
  form.append("academic_year", params.academic_year.trim() || "ALL");
  form.append("applicable_programs", params.applicable_programs.trim() || "ALL");
  if (params.replaces_version_id && params.replaces_version_id.trim()) {
    form.append("replaces_version_id", params.replaces_version_id.trim());
  }

  return requestJson<UploadAcceptedResponse>(
    "/api/v1/admin/documents/upload",
    { method: "POST", body: form },
    token
  );
}

export async function listIngestionJobs(
  token: string,
  limit = 20,
  offset = 0
): Promise<PaginatedResponse<IngestionJobRecord>> {
  return requestJson<PaginatedResponse<IngestionJobRecord>>(
    `/api/v1/admin/jobs?limit=${limit}&offset=${offset}`,
    { method: "GET" },
    token
  );
}

export async function getIngestionJob(
  token: string,
  jobId: string
): Promise<IngestionJobRecord> {
  return requestJson<IngestionJobRecord>(
    `/api/v1/admin/jobs/${encodeURIComponent(jobId)}`,
    { method: "GET" },
    token
  );
}

export async function resumeIngestionJob(
  token: string,
  jobId: string
): Promise<IngestionJobRecord> {
  return requestJson<IngestionJobRecord>(
    `/api/v1/admin/jobs/${encodeURIComponent(jobId)}/resume`,
    { method: "POST" },
    token
  );
}

export async function stopIngestionJob(
  token: string,
  jobId: string
): Promise<IngestionJobRecord> {
  return requestJson<IngestionJobRecord>(
    `/api/v1/admin/jobs/${encodeURIComponent(jobId)}/stop`,
    { method: "POST" },
    token
  );
}

export async function reprocessDocument(
  token: string,
  docId: string
): Promise<UploadAcceptedResponse> {
  return requestJson<UploadAcceptedResponse>(
    `/api/v1/admin/documents/${encodeURIComponent(docId)}/reprocess`,
    { method: "POST" },
    token
  );
}

export async function listDocumentVersions(
  token: string,
  limit = 50,
  offset = 0
): Promise<PaginatedResponse<DocumentVersionItem>> {
  return requestJson<PaginatedResponse<DocumentVersionItem>>(
    `/api/v1/admin/versions?limit=${limit}&offset=${offset}`,
    { method: "GET" },
    token
  );
}

export async function updateVersionMetadata(
  token: string,
  versionId: string,
  payload: {
    document_name?: string;
    category?: string;
    effective_date?: string;
    academic_year?: string;
    applicable_programs?: string;
  }
): Promise<DocumentVersionItem> {
  return requestJson<DocumentVersionItem>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}/metadata`,
    { method: "PATCH", body: JSON.stringify(payload) },
    token
  );
}

export async function approveVersionGoLive(
  token: string,
  versionId: string,
  payload: {
    supersedes_version_id?: string | null;
    acknowledge_low_confidence: boolean;
  }
): Promise<DocumentVersionItem> {
  return requestJson<DocumentVersionItem>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}/approve`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function retireVersion(
  token: string,
  versionId: string,
  reason: string
): Promise<DocumentVersionItem> {
  return requestJson<DocumentVersionItem>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}/retire`,
    { method: "POST", body: JSON.stringify({ reason }) },
    token
  );
}

export async function reactivateVersion(
  token: string,
  versionId: string,
  payload: { reason: string; acknowledge_low_confidence: boolean }
): Promise<DocumentVersionItem> {
  return requestJson<DocumentVersionItem>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}/reactivate`,
    { method: "POST", body: JSON.stringify(payload) },
    token
  );
}

export async function deleteVersion(
  token: string,
  versionId: string
): Promise<DeleteVersionResponse> {
  return requestJson<DeleteVersionResponse>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}?confirm_delete=true`,
    { method: "DELETE" },
    token
  );
}

export async function deleteIngestionJob(
  token: string,
  jobId: string
): Promise<DeleteJobResponse> {
  return requestJson<DeleteJobResponse>(
    `/api/v1/admin/jobs/${encodeURIComponent(jobId)}?confirm_delete=true`,
    { method: "DELETE" },
    token
  );
}

export async function listAuthorityPolicies(
  token: string
): Promise<{ items: AuthorityPolicyRecord[] }> {
  return requestJson<{ items: AuthorityPolicyRecord[] }>(
    "/api/v1/admin/authority-policies",
    { method: "GET" },
    token
  );
}

export async function upsertAuthorityPolicy(
  token: string,
  category: string,
  rank: number,
  description: string
): Promise<AuthorityPolicyRecord> {
  return requestJson<AuthorityPolicyRecord>(
    `/api/v1/admin/authority-policies/${encodeURIComponent(category)}`,
    { method: "PUT", body: JSON.stringify({ rank, description }) },
    token
  );
}

export async function listPendingGraphRelations(
  token: string,
  limit = 20,
  offset = 0
): Promise<PaginatedResponse<PendingGraphRelationItem>> {
  return requestJson<PaginatedResponse<PendingGraphRelationItem>>(
    `/api/v1/admin/graph/pending?limit=${limit}&offset=${offset}`,
    { method: "GET" },
    token
  );
}

export async function reviewGraphRelation(
  token: string,
  relId: string,
  decision: "approved" | "rejected"
): Promise<PendingGraphRelationItem> {
  return requestJson<PendingGraphRelationItem>(
    `/api/v1/admin/graph/relationships/${encodeURIComponent(relId)}/review`,
    { method: "POST", body: JSON.stringify({ decision }) },
    token
  );
}

export async function fetchVersionGraph(
  token: string,
  versionId: string
): Promise<VersionGraphResponse> {
  return requestJson<VersionGraphResponse>(
    `/api/v1/admin/versions/${encodeURIComponent(versionId)}/graph`,
    { method: "GET" },
    token
  );
}

/** Fetch the exact uploaded PDF bytes for any version using the admin Bearer token. */
export async function fetchAdminVersionPdfBlob(
  token: string,
  versionId: string
): Promise<Blob> {
  const path = `/api/v1/admin/versions/${encodeURIComponent(versionId)}/pdf`;
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: "GET",
      headers: { Authorization: `Bearer ${token}` },
    });
  } catch {
    throw new ApiClientError(
      503,
      "BACKEND_UNREACHABLE",
      "Backend API is unreachable. Check that FastAPI is running on port 8000."
    );
  }

  if (!response.ok) {
    let code = `HTTP_${response.status}`;
    let message = `Request failed with status ${response.status}.`;
    let details: Record<string, unknown> | null = null;
    try {
      const errData = await response.json();
      if (errData?.error?.code) {
        code = String(errData.error.code);
      }
      if (errData?.error?.message) {
        message = String(errData.error.message);
      } else if (typeof errData?.detail === "string") {
        message = errData.detail;
      }
      if (errData?.error?.details && typeof errData.error.details === "object") {
        details = errData.error.details as Record<string, unknown>;
      }
    } catch {
      // Keep default status error message.
    }
    if (response.status === 401) {
      setStoredAdminToken(null);
    }
    throw new ApiClientError(response.status, code, message, details);
  }

  return await response.blob();
}
