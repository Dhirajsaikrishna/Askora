/** TypeScript contracts mirroring the FastAPI OpenAPI schemas in backend/app/api/. */

export interface ServiceCheck {
  status: string;
  latency_ms: number | null;
  detail: string;
  models_present: Record<string, boolean> | null;
}

export interface HealthReadyResponse {
  status: string;
  services: {
    neo4j: ServiceCheck;
    ollama: ServiceCheck;
  };
}

export interface Citation {
  source_number: number;
  doc_id: string;
  document_name: string;
  version_label: string;
  page_number: number;
  chunk_id: string;
  snippet: string;
  category: string;
  effective_date: string;
}

export interface ConflictSource {
  doc_id: string;
  document_name: string;
  version_label: string;
  category: string;
  authority_rank: number;
  effective_date: string;
  page_number: number;
  snippet: string;
}

export interface AskResponse {
  answer: string;
  abstained: boolean;
  abstention_reason: string | null;
  conflict_detected: boolean;
  conflict_details: ConflictSource[];
  citations: Citation[];
  graph_traversal_used: boolean;
  graph_trigger_reason: string | null;
  graph_extra_chunks_added: number;
  graph_facts_used: string[];
  latency_ms: number;
}

export interface AskRequestPayload {
  question: string;
  academic_year?: string | null;
  program?: string | null;
  as_of_date?: string | null;
  use_graph?: boolean;
}

export interface TokenResponse {
  access_token: string;
  token_type: "bearer";
  expires_at: string;
}

export interface AdminProfile {
  id: number;
  username: string;
}

export interface IngestionJobRecord {
  job_id: string;
  doc_id: string;
  version_id: string;
  title: string;
  version_label: string;
  category: string;
  original_filename: string;
  stored_filename: string;
  uploaded_by: string;
  status: string;
  last_completed_step: string;
  failed_step: string | null;
  error_message: string | null;
  page_count: number;
  ocr_pages: number[];
  low_confidence_pages: number[];
  needs_review: boolean;
  chunk_count: number;
  graph_entities_count: number;
  graph_relations_count: number;
  graph_warnings: number;
  graph_warning_messages: string[];
  graph_chunks_done: number;
  graph_chunks_total: number;
  graph_chunks_skipped: number;
  effective_date: string | null;
  academic_year: string;
  applicable_programs: string[];
  replaces_version_id: string | null;
  approved_by: string | null;
  approved_at: string | null;
  retired_by: string | null;
  retired_at: string | null;
  retirement_reason: string | null;
  stop_requested?: boolean;
  created_at: string;
  updated_at: string;
}

export interface UploadAcceptedResponse {
  job_id: string;
  doc_id: string;
  version_id: string;
  title: string;
  version_label: string;
  category: string;
  status: string;
  page_count: number;
  duplicate: boolean;
  message: string;
}

export interface DocumentVersionItem {
  doc_id: string;
  document_name: string;
  version_id: string;
  version_label: string;
  category: string;
  status: string;
  effective_date: string;
  academic_year: string;
  applicable_programs: string[];
  page_count: number;
  chunk_count: number;
  needs_review: boolean;
  uploaded_by: string;
  uploaded_at: string;
  graph_entities_count: number;
  graph_relations_count: number;
  graph_warnings: number;
  graph_warning_messages: string[];
  approved_by: string | null;
  approved_at: string | null;
  superseded_by: string | null;
  retired_by: string | null;
  retired_at: string | null;
  retirement_reason: string | null;
  reactivated_by?: string | null;
  reactivated_at?: string | null;
  reactivation_reason?: string | null;
}

export interface DeleteVersionResponse {
  deleted_version_id: string;
  deleted_chunks: number;
  deleted_jobs: number;
  deleted_pdfs: number;
}

export interface DeleteJobResponse {
  deleted_job_id: string;
  deleted_artifacts: boolean;
  deleted_pdfs: number;
}

export interface PaginatedResponse<T> {
  total: number;
  limit: number;
  offset: number;
  items: T[];
}

export interface AuthorityPolicyRecord {
  category: string;
  rank: number;
  description: string;
  updated_by: string;
  updated_at: string;
}

export interface PendingGraphRelationItem {
  rel_id: string;
  relation_type: string;
  source_entity_id: string;
  source_name: string;
  source_label: string;
  target_entity_id: string;
  target_name: string;
  target_label: string;
  version_id: string;
  document_name: string;
  source_chunk_id: string;
  page_number: number;
  evidence_quote: string;
  extraction_type: string;
  review_status: string;
}

export interface GraphEntityView {
  entity_id: string;
  entity_type: string;
  name: string;
  summary: string;
  key_value: string;
  source_chunk_ids: string[];
  page_numbers: number[];
  extraction_type: string;
  review_status: string;
}

export interface VersionGraphResponse {
  version_id: string;
  entities: GraphEntityView[];
  relations: PendingGraphRelationItem[];
}
