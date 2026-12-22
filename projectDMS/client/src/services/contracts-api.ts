import { api } from "./api";
import { joinApiUrl } from "@/config/api";
import { fetchApiFileBlob } from "@/services/http";

export interface ContractUploadSessionResponse {
  upload_id: string;
  organization_id: string;
  project_id?: string | null;
  expires_at: string;
  max_file_size_bytes: number;
  max_chunk_size_bytes: number;
  max_chunks: number;
  allowed_extensions: string[];
  allowed_mime_types: string[];
}

export interface UploadResult {
  upload_id: string;
  document_id: string;
  filename: string;
  status: string;
}

export interface UploadMultipartResponse {
  organization_id: string;
  project_id?: string | null;
  results: UploadResult[];
}

export interface ChunkUploadResponse {
  upload_id: string;
  document_id?: string | null;
  filename: string;
  chunk_index: number;
  total_chunks: number;
  received: boolean;
  merged: boolean;
  scheduled: boolean;
  received_chunks?: number[];
  missing_chunks?: number[];
  upload_complete?: boolean;
}

/**
 * `human_review_required`: extraction left pages unresolved (unreadable text,
 * failed or disabled OCR). Nothing was published and the contract is not
 * evidence until those pages are OCR-retried or reviewed. It is terminal - no
 * further automatic work happens - so polling must stop on it.
 */
export type ContractJobStatus =
  | "queued"
  | "processing"
  | "completed"
  | "failed"
  | "human_review_required"
  | "unknown";

export const isTerminalContractStatus = (status?: string | null): boolean =>
  status === "completed" || status === "failed" || status === "human_review_required";

export interface StatusResponse {
  upload_id: string;
  document_id?: string | null;
  status: ContractJobStatus;
  filename?: string | null;
  categories?: string[] | null;
  error?: string | null;
  organization_id?: string | null;
  project_id?: string | null;
  tags?: string[] | null;
  size?: number | null;
  queue_job_id?: string | null;
  updatedAt?: string | null;
  processing_stage?: string | null;
  stage_label?: string | null;
  progress?: number | null;
  unresolved_pages?: number[] | null;
}

export interface HighlightOffset {
  start: number;
  end: number;
}

export interface ContractSource {
  document_id?: string | null;
  upload_id?: string | null;
  file_name?: string | null;
  clause_number?: string | null;
  clause_title?: string | null;
  section_heading?: string | null;
  clause_tags?: string[] | null;
  page_numbers?: number[] | null;
  page_number?: number | null;
  page?: number | null;
}

export interface SearchChunk {
  upload_id?: string | null;
  document_id?: string | null;
  file_name?: string | null;
  source_filename?: string | null;
  letterNo?: string | null;
  uploadType?: string | null;
  chunk_index: number;
  clause_number?: string | null;
  clause_title?: string | null;
  clause_type?: string | null;
  clause_level?: number | null;
  parent_clause_number?: string | null;
  is_complete_clause?: boolean;
  clause_start_position?: number | null;
  clause_end_position?: number | null;
  text: string;
  score: number;
  page_number?: number | null;
  page?: number | null;
  page_numbers?: number[] | null;
  section?: string | null;
  section_heading?: string | null;
  clause_tags?: string[] | null;
  offsets?: HighlightOffset[] | null;
}

export interface ContractSearchResponse {
  results: SearchChunk[];
  summary?: string | null;
  ai_summary_title?: string | null;
  sources?: ContractSource[];
  total_count?: number;
  has_more?: boolean;
  current_page?: number;
  page_size?: number;
  took_ms?: number;
  ai_summary?: string | null;
  aisummary?: string | null;
}

export async function createContractUploadSession(payload: {
  filename: string;
  organization_id?: string;
  project_id?: string;
}, signal?: AbortSignal): Promise<ContractUploadSessionResponse> {
  const { data } = await api.post("/contracts/upload-session", payload, { signal });
  return data;
}

export async function uploadContractsMultipart(
  files: File[],
  organization_id: string,
  project_id?: string,
  tags?: string[],
  uploadIds?: string[],
  signal?: AbortSignal
): Promise<UploadMultipartResponse> {
  const form = new FormData();
  files.forEach((f) => form.append("files", f, f.name));
  form.append("organization_id", organization_id);
  if (project_id) form.append("project_id", project_id);
  if (uploadIds?.length) {
    uploadIds.forEach((id) => form.append("upload_ids", id));
  }
  if (tags && tags.length) {
    tags.forEach((t) => form.append("tags", t));
  }
  const { data } = await api.post("/contracts/upload-multipart", form, {
    headers: { "Content-Type": "multipart/form-data" },
    signal,
  });
  return data;
}

export async function uploadContractInChunks(
  file: File,
  organization_id: string,
  project_id?: string,
  opts?: {
    chunkSize?: number;
    uploadId: string;
    onProgress?: (p: number) => void;
    tags?: string[];
    signal?: AbortSignal;
  }
): Promise<ChunkUploadResponse> {
  const chunkSize = opts?.chunkSize ?? 5 * 1024 * 1024;
  const uploadId = opts?.uploadId;
  if (!uploadId) {
    throw new Error("uploadId is required for chunked contract uploads");
  }
  const totalChunks = Math.ceil(file.size / chunkSize);

  let lastResp: ChunkUploadResponse = {
    upload_id: uploadId,
    filename: file.name,
    chunk_index: 0,
    total_chunks: totalChunks,
    received: false,
    merged: false,
    scheduled: false,
    received_chunks: [],
    missing_chunks: Array.from({ length: totalChunks }, (_, idx) => idx),
    upload_complete: false,
  };

  const uploaded = new Set<number>();
  for (let i = 0; i < totalChunks; i++) {
    if (opts?.signal?.aborted) {
      throw new Error("Upload canceled");
    }
    const start = i * chunkSize;
    const end = Math.min(file.size, start + chunkSize);
    const blob = file.slice(start, end);

    const form = new FormData();
    form.append("chunk", blob, `${file.name}.part${i}`);
    form.append("upload_id", uploadId);
    form.append("filename", file.name);
    form.append("chunkIndex", String(i));
    form.append("totalChunks", String(totalChunks));
    form.append("organization_id", organization_id);
    if (project_id) form.append("project_id", project_id);
    if (opts?.tags && opts.tags.length) {
      opts.tags.forEach((t) => form.append("tags", t));
    }

    const { data } = await api.post("/contracts/upload-chunk", form, {
      headers: { "Content-Type": "multipart/form-data" },
      signal: opts?.signal,
    });
    lastResp = data;
    (data.received_chunks || []).forEach((idx: number) => uploaded.add(idx));

    if (opts?.onProgress) {
      const progress = Math.round(((uploaded.size || i + 1) / totalChunks) * 100);
      opts.onProgress(progress);
    }
    if (data.upload_complete || data.merged) {
      break;
    }
  }

  return lastResp;
}

export async function getContractStatus(
  upload_id: string
): Promise<StatusResponse> {
  const { data } = await api.get("/contracts/status", {
    params: { upload_id },
  });
  return data;
}

export async function searchContracts(payload: {
  query: string;
  organization_id?: string;
  project_id?: string;
  document_id?: string;
  skip?: number; // pagination offset
  limit?: number;
  top_docs?: number;
  chunks_per_doc?: number;
  summarize?: boolean;
  tags?: string[];
  exact_phrase?: boolean;
  clause_number?: string;
  clause_title?: string;
  section_heading?: string;
  clause_tags?: string[];
  category_terms?: string[];
  page_from?: number;
  page_to?: number;
  signal?: AbortSignal;
}): Promise<ContractSearchResponse> {
  const { signal, ...body } = payload;
  const { data } = await api.post("/contracts/search", body, { signal });
  return data;
}

export async function downloadContractDocument(documentId: string): Promise<Blob> {
  // Not through axios: a stored file answers with a redirect to storage, and the
  // redirected request would carry the navbar selection (see fetchApiFileBlob).
  return fetchApiFileBlob(joinApiUrl(`/contracts/${documentId}/download`));
}

/**
 * Re-run ingestion for an existing contract to rebuild its vector index without
 * re-uploading. Mirrors POST /contracts/{document_id}/reindex.
 */
export async function reindexContract(documentId: string): Promise<StatusResponse> {
  const { data } = await api.post(`/contracts/${documentId}/reindex`, {});
  return data as StatusResponse;
}

// --- Clause Index (clause-wise contract records) --------------------------

export interface ClauseRow {
  clause_uid: string;
  clause_no?: string | null;
  clause_title?: string | null;
  parent_clause_no?: string | null;
  clause_path?: string[] | null;
  level?: number | null;
  document_type?: string | null;
  volume?: string | null;
  page_start?: number | null;
  page_end?: number | null;
  chunk_type?: string | null;
  chunk_part?: number | null;
  chunk_total?: number | null;
  confidence?: string | null;
  quality_status?: string | null;
  is_current?: boolean;
  is_superseded?: boolean;
  superseded_by_clause_id?: string | null;
  is_authorised_for_ai?: boolean;
  embedding_status?: string | null;
  human_review_required?: boolean;
  manually_edited?: boolean;
  verified_by?: string | null;
  linked_clause_no?: string | null;
  table_title?: string | null;
  table_type?: string | null;
  table_rows?: Array<Record<string, unknown>> | null;
  /** Set once a Super Admin has confirmed the document's structure. */
  contract_section?: string | null;
  special_conditions_part?: string | null;
  section_label?: string | null;
  excluded_from_ai?: boolean | null;
  /** Set where the General Conditions were rebuilt from the page layout of the PDF. */
  text_reader?: string | null;
  margin_title?: string | null;
  heading_only?: boolean | null;
  /** The reader could not settle where this clause starts; a person checks and verifies it. */
  start_needs_review?: boolean | null;
  starts_mid_paragraph?: boolean | null;
  lines_taken_from_above?: number | null;
  /** Review screen: one state per record, and the revision a write must name. */
  review_state?: ClauseReviewState;
  record_revision?: number | null;
  content_revision?: number | null;
  correction_pending_review?: boolean | null;
  correction_required?: boolean | null;
  withheld_from_ai?: boolean | null;
  verified_at?: string | null;
  disciplines?: string[] | null;
  origin?: string | null;
  merged_into?: string | null;
  split_from?: string | null;
  search_index_state?: string | null;
  last_corrected_by?: string | null;
  last_corrected_at?: string | null;
}

export type ClauseReviewState =
  | "extracted_unverified"
  | "correction_required"
  | "corrected_awaiting_verification"
  | "verified"
  | "approved_for_ai"
  | "withheld_from_ai"
  | "superseded_or_deleted";

export async function listDocumentClauses(
  documentId: string,
): Promise<{ document_id: string; count: number; clauses: ClauseRow[] }> {
  // A large volume lists over a thousand records; on a slow line the default
  // 20-second limit cut the answer off before it arrived.
  const { data } = await api.get(`/contracts/${documentId}/clauses`, { timeout: 60000 });
  return data;
}

/** Kick off clause-wise indexing for a contract document (runs in background). */
export async function runClauseIndexing(
  documentId: string,
): Promise<{ status: string; document_id: string }> {
  const { data } = await api.post(`/contracts/${documentId}/clauses/index`, {});
  return data;
}

export interface ClauseDocumentAuthorisation {
  document_id: string;
  clauses_total: number;
  clauses_authorised_now: number;
  clauses_authorised: number;
  clauses_not_current: number;
  clauses_excluded?: number;
  clauses_awaiting_start_check?: number;
  structure_confirmed?: boolean;
}

// --- Structure of a conditions-of-contract file ---------------------------

export type ContractSectionKind =
  | "cover"
  | "contents"
  | "general_conditions"
  | "special_conditions"
  | "schedule"
  | "unclassified";

export interface ContractSection {
  kind: ContractSectionKind;
  page_start: number;
  page_end: number;
  heading?: string | null;
  part?: string | null;
  part_scope?: string | null;
  parent_kind?: string | null;
  parent_part?: string | null;
  label?: string | null;
}

export type AmendmentClassification =
  | "supplement"
  | "partial_modification"
  | "full_substitution"
  | "deletion"
  | "new_independent_provision"
  | "clarification"
  | "applicability_requires_review";

export interface AmendmentTarget {
  base_clause_no: string;
  scope: "clause" | "sub_clause" | "paragraph" | "sentence" | "sub_item" | "table" | "other";
  locator?: string;
  affected_text?: string;
}

export interface SpecialConditionItem {
  /** What a reviewer said this provision does; null until someone has. */
  amendment_classification?: AmendmentClassification | null;
  /** What the reader's own reading suggests, for a person to confirm or change. */
  proposed_classification?: AmendmentClassification | null;
  targets?: AmendmentTarget[] | null;
  express_basis?: string | null;
  disciplines?: string[] | null;
  effective_text?: string | null;
  source_note?: string | null;
  split_from?: string | null;
  requires_contractual_review?: boolean | null;
  record_revision?: number | null;
  verified_label?: string | null;
  verified_at?: string | null;
  corrected_by_person?: boolean | null;
  origin?: string | null;
  original_extraction?: Record<string, unknown> | null;
  modification_id: string;
  special_conditions_part?: string | null;
  part_scope?: string | null;
  item_no: string;
  base_clause_no?: string | null;
  title?: string | null;
  effect: string;
  effect_phrase?: string | null;
  text?: string | null;
  page_start?: number | null;
  page_end?: number | null;
  verified?: boolean;
}

export interface ContractStructure {
  status: "proposed" | "confirmed";
  page_count: number;
  sections: ContractSection[];
  item_numbers_not_found?: Record<string, number[]>;
  proposed_items?: Array<Omit<SpecialConditionItem, "modification_id">>;
  confirmed_at?: string | null;
  confirmation_reason?: string | null;
  general_conditions_rebuild?: {
    reader: string;
    rebuilt_at?: string | null;
    clauses_read: number;
    clauses_needing_start_review: number;
  } | null;
}

export interface GeneralConditionsRebuildSummary {
  reader: string;
  pages: number[][];
  clauses_read: number;
  records: Record<string, number>;
  earlier_records_retired: number;
  earlier_records_kept_human_reviewed: number;
  clauses_needing_start_review: number;
  clauses_starting_mid_paragraph: string[];
  clauses_with_lines_taken_from_above: string[];
  heading_only_clauses: string[];
  unplaced_words_by_page: Record<string, string[]>;
}

export interface ContractStructureView {
  document_id: string;
  structure: ContractStructure | null;
  special_condition_items: SpecialConditionItem[];
  clause_records_by_section: Record<string, number>;
}

export async function getContractStructure(documentId: string): Promise<ContractStructureView> {
  const { data } = await api.get(`/contracts/${documentId}/structure`);
  return data;
}

/** Read the stored page text and keep a proposal. Changes no clause record. */
export async function proposeContractStructure(documentId: string): Promise<ContractStructure> {
  const { data } = await api.post(`/contracts/${documentId}/structure/propose`);
  return data;
}

/** Super Admin: confirm the section map, as proposed or as corrected here. */
export async function confirmContractStructure(
  documentId: string,
  reason: string,
  sections?: ContractSection[],
): Promise<Record<string, unknown>> {
  const { data } = await api.post(`/contracts/${documentId}/structure/confirm`, { reason, sections });
  return data;
}

/**
 * Super Admin: rebuild the General Conditions clause records from the page
 * layout of the stored PDF. Earlier records are retired, not deleted, and
 * nothing is authorised for AI.
 */
export async function rebuildGeneralConditions(
  documentId: string,
  reason: string,
): Promise<GeneralConditionsRebuildSummary> {
  const { data } = await api.post(`/contracts/${documentId}/structure/rebuild-general-conditions`, { reason });
  return data;
}

/** Super Admin: confirm or correct what one Special Conditions item does. */
export async function verifySpecialConditionItem(payload: {
  modification_id: string;
  reason: string;
  effect?: string;
  base_clause_no?: string;
  verified?: boolean;
}): Promise<SpecialConditionItem> {
  const { data } = await api.post(`/contract-structure/items/verify`, payload);
  return data;
}

export interface PrecedenceProfile {
  contract_id: string;
  source_reference: string;
  entries: Array<{ label: string; name: string; document_classes: string[] }>;
  discrepancy_rule?: string;
  discipline_rules: Array<{ discipline: string; special_conditions_part: string; description?: string }>;
  confirmed: boolean;
  revision?: number;
}

export async function getPrecedenceProfile(contractId = "primary"): Promise<PrecedenceProfile | null> {
  const { data } = await api.get(`/contract-structure/precedence-profile`, {
    params: { contract_id: contractId },
  });
  return data.profile ?? null;
}

/** Super Admin: record the selected project's order of priority as its contract states it. */
export async function savePrecedenceProfile(
  profile: PrecedenceProfile & { reason: string },
): Promise<PrecedenceProfile> {
  const { data } = await api.put(`/contract-structure/precedence-profile`, profile);
  return data;
}

// --- Order of priority: confirm, change under review, documents, history ---

export interface PrecedenceSupportingDocument {
  document_id: string;
  name: string;
  upload_type?: string;
  linked_by_name?: string | null;
  linked_at?: string | null;
  note?: string | null;
}

export interface PrecedenceOrder {
  source_reference: string;
  entries: PrecedenceProfile["entries"];
  discrepancy_rule?: string;
  discipline_rules: PrecedenceProfile["discipline_rules"];
  confirmed?: boolean;
  revision?: number;
}

export interface PrecedenceRecord extends PrecedenceProfile {
  confirmed_by_name?: string | null;
  confirmed_at?: string | null;
  confirmation_reason?: string | null;
  contractual_reference?: string | null;
  supporting_documents?: PrecedenceSupportingDocument[];
}

export interface PrecedenceChange {
  change_id: string;
  status: "pending_review" | "approved" | "rejected" | "withdrawn";
  base_revision: number;
  proposed: PrecedenceOrder;
  contractual_reference: string;
  justification: string;
  supporting_documents: PrecedenceSupportingDocument[];
  proposed_by_name?: string | null;
  proposed_at?: string | null;
  decided_by_name?: string | null;
  decided_at?: string | null;
  decision_reason?: string | null;
  proposed_by_role?: string | null;
  decided_by_role?: string | null;
  /** Set on the change awaiting review: what this account may do with it. */
  can_decide?: boolean;
  can_withdraw?: boolean;
  /** Who may approve it, in words, following the role of the person who proposed it. */
  approver_hint?: string;
}

export interface PrecedenceHistoryEntry {
  history_id: string;
  sequence: number;
  event: string;
  at: string;
  actor_name?: string | null;
  reason?: string | null;
  change_id?: string | null;
  order?: PrecedenceOrder | null;
  details?: Record<string, unknown>;
}

export interface ContractAgreementVerification {
  status: "not_uploaded" | "uploaded_not_reviewed" | "verified";
  verified: boolean;
  basis?: "document_review" | "express_confirmation" | null;
  document?: PrecedenceSupportingDocument | null;
  statement?: string | null;
  effect_on_order?: "none" | "changes_order" | "not_assessed";
  verified_by_name?: string | null;
  verified_at?: string | null;
  next_step?: string;
}

export interface PrecedenceOverview {
  profile: PrecedenceRecord | null;
  in_force: boolean;
  pending_change: PrecedenceChange | null;
  changes: PrecedenceChange[];
  history: PrecedenceHistoryEntry[];
  agreement: ContractAgreementVerification;
  /** The role this account acts in for this project, in words. */
  your_role?: string | null;
  /** May link documents and the uploaded Contract Agreement. */
  can_manage: boolean;
  /** May propose a change: the permission and one of the four roles. */
  can_propose: boolean;
  /** Super Admin, or an Organisation Admin of the organisation: confirm the order, verify the Contract Agreement, remove a link. */
  can_review: boolean;
}

/** The selected project's order of priority with its review state, documents and history. */
export async function getPrecedenceOverview(contractId = "primary"): Promise<PrecedenceOverview> {
  const { data } = await api.get(`/contract-structure/precedence`, { params: { contract_id: contractId } });
  return data;
}

/** A reviewer (see `can_review`): confirm the recorded order as the one in force. */
export async function confirmPrecedence(payload: {
  contract_id?: string;
  expected_revision: number;
  reason: string;
}): Promise<PrecedenceRecord> {
  const { data } = await api.post(`/contract-structure/precedence/confirm`, payload);
  return data;
}

/** Propose a changed order. It takes effect only when a reviewer approves it. */
export async function proposePrecedenceChange(payload: {
  contract_id?: string;
  source_reference: string;
  entries: PrecedenceProfile["entries"];
  discrepancy_rule?: string;
  discipline_rules: PrecedenceProfile["discipline_rules"];
  contractual_reference: string;
  justification: string;
  supporting_document_ids: string[];
}): Promise<PrecedenceChange> {
  const { data } = await api.post(`/contract-structure/precedence/changes`, payload);
  return data;
}

/** Whoever may decide it (`pending_change.can_decide`): approve (the change takes effect) or reject. */
export async function decidePrecedenceChange(
  changeId: string,
  payload: { approve: boolean; reason: string },
): Promise<{ change: PrecedenceChange; profile: PrecedenceRecord | null }> {
  const { data } = await api.post(`/contract-structure/precedence/changes/${changeId}/decision`, payload);
  return data;
}

export async function withdrawPrecedenceChange(changeId: string, reason: string): Promise<PrecedenceChange> {
  const { data } = await api.post(`/contract-structure/precedence/changes/${changeId}/withdraw`, { reason });
  return data;
}

export async function linkPrecedenceDocuments(payload: {
  contract_id?: string;
  document_ids: string[];
  note: string;
}): Promise<PrecedenceRecord> {
  const { data } = await api.post(`/contract-structure/precedence/documents`, payload);
  return data;
}

export async function unlinkPrecedenceDocument(payload: {
  contract_id?: string;
  document_id: string;
  reason: string;
}): Promise<PrecedenceRecord> {
  const { data } = await api.post(`/contract-structure/precedence/documents/unlink`, payload);
  return data;
}

/** The executed Contract Agreement's own verification record; separate from the order. */
export async function updateContractAgreementVerification(payload: {
  contract_id?: string;
  action: "link_document" | "verify_reviewed" | "confirm_provisions" | "withdraw";
  document_id?: string;
  statement?: string;
  effect_on_order?: "none" | "changes_order" | "not_assessed";
  reason: string;
}): Promise<ContractAgreementVerification> {
  const { data } = await api.post(`/contract-structure/precedence/agreement`, payload);
  return data;
}

/** Authorise every current clause of one contract document for AI use (Super Admin). */
export async function authoriseDocumentClauses(
  documentId: string,
  reason: string,
): Promise<ClauseDocumentAuthorisation> {
  const { data } = await api.post(`/contracts/${documentId}/clauses/authorise`, { reason });
  return data;
}

export async function updateClause(
  clauseUid: string,
  patch: {
    clause_title?: string;
    mark_verified?: boolean;
    is_superseded?: boolean;
    superseded_by_clause_id?: string;
    reason?: string;
    expected_revision?: number;
  },
): Promise<ClauseRow> {
  const { data } = await api.patch(`/contracts/clauses/${clauseUid}`, patch);
  return data as ClauseRow;
}

export async function regenerateClauseEmbedding(clauseUid: string): Promise<ClauseRow> {
  const { data } = await api.post(`/contracts/clauses/${clauseUid}/regenerate-embedding`, {});
  return data as ClauseRow;
}

// --- Clause correction and review -----------------------------------------
// The stored PDF is never changed. Every write names the revision of the
// record it was made against (409 when someone else changed it meanwhile).

export interface ClauseRecord extends ClauseRow {
  text?: string | null;
  cleaned_text?: string | null;
  related_clause_nos?: string[] | null;
  /** A misprint in the contract itself: kept as printed, noted here. */
  source_note?: string | null;
  document_id?: string;
}

export interface ClauseRevisionEntry {
  revision: number;
  action: string;
  material: boolean;
  reason: string;
  actor_id?: string | null;
  actor_label?: string | null;
  at: string;
  before: Record<string, unknown>;
  after: Record<string, unknown>;
  review_state_after?: ClauseReviewState;
}

export interface ClauseNeighbour {
  clause_uid: string;
  clause_no?: string | null;
  clause_title?: string | null;
  page_start?: number | null;
  page_end?: number | null;
  record_revision: number;
  text: string;
}

export interface EffectiveByPart {
  special_conditions_part: string | null;
  disciplines?: string[];
  status: string;
  general_conditions_wording_applies?: boolean;
  review_reasons: string[];
  items: string[];
  effective_wording?: string | null;
}

export interface ClauseReviewView {
  clause: ClauseRecord;
  review_state: ClauseReviewState;
  original_extraction: (Record<string, unknown> & { text?: string | null }) | null;
  document: { document_id: string; title?: string | null; filename?: string | null; page_count: number };
  source_pages: Array<{ page_number: number; text: string }>;
  previous_clause: ClauseNeighbour | null;
  next_clause: ClauseNeighbour | null;
  amendments: SpecialConditionItem[];
  effective_by_part: EffectiveByPart[];
  precedence: {
    profile: PrecedenceProfile | null;
    problem: string | null;
    this_clause_stands_at: { rank: number; label: string; name: string } | null;
  };
  discipline_rules: Array<{ discipline: string; special_conditions_part: string; description?: string }>;
  history: ClauseRevisionEntry[];
  permissions: { can_correct: boolean; can_review: boolean };
}

export async function getClauseReview(clauseUid: string): Promise<ClauseReviewView> {
  const { data } = await api.get(`/contracts/clauses/${clauseUid}/review`);
  return data;
}

export interface ClauseCorrection {
  reason: string;
  expected_revision: number;
  text?: string;
  clause_no?: string;
  clause_title?: string;
  page_start?: number;
  page_end?: number;
  document_type?: string;
  contract_section?: string;
  special_conditions_part?: string;
  disciplines?: string[];
  related_clause_nos?: string[];
  source_note?: string;
}

/** Correct one clause. A material correction returns it to verification. */
export async function correctClause(clauseUid: string, correction: ClauseCorrection): Promise<ClauseRecord> {
  const { data } = await api.post(`/contracts/clauses/${clauseUid}/corrections`, correction);
  return data;
}

export type ClauseReviewDecision =
  | "verify"
  | "authorise"
  | "verify_and_authorise"
  | "require_correction"
  | "withhold"
  | "release"
  | "supersede"
  | "restore";

/** Super Admin: a recorded decision on one clause. */
export async function reviewClause(
  clauseUid: string,
  payload: { decision: ClauseReviewDecision; reason: string; expected_revision: number },
): Promise<ClauseRecord> {
  const { data } = await api.post(`/contracts/clauses/${clauseUid}/review`, payload);
  return data;
}

export async function splitClause(
  clauseUid: string,
  payload: {
    split_at: number;
    reason: string;
    expected_revision: number;
    second_clause_no?: string;
    second_clause_title?: string;
    second_page_start?: number;
  },
): Promise<{ parts: ClauseRecord[] }> {
  const { data } = await api.post(`/contracts/clauses/${clauseUid}/split`, payload);
  return data;
}

/** The first keeps the merged wording; the others are retired, not deleted. */
export async function mergeClauses(payload: {
  clause_uids: string[];
  reason: string;
  expected_revisions?: Record<string, number>;
  separator?: "paragraph" | "line" | "space";
}): Promise<ClauseRecord> {
  const { data } = await api.post(`/contracts/clauses/merge`, payload);
  return data;
}

/** Move wording across the boundary between two clauses; no word is added or lost. */
export async function moveClauseBoundary(payload: {
  source_uid: string;
  target_uid: string;
  take: "end" | "start";
  split_at: number;
  reason: string;
  expected_revisions: Record<string, number>;
}): Promise<{ clauses: ClauseRecord[] }> {
  const { data } = await api.post(`/contracts/clauses/boundary`, payload);
  return data;
}

/** Record a clause the readers missed, as read on the page. */
export async function addMissingClause(
  documentId: string,
  payload: {
    clause_no?: string;
    clause_title?: string;
    text: string;
    page_start: number;
    page_end?: number;
    contract_section?: string;
    special_conditions_part?: string;
    reason: string;
  },
): Promise<ClauseRecord> {
  const { data } = await api.post(`/contracts/${documentId}/clauses`, payload);
  return data;
}

export interface ClauseReviewSummary {
  document_id: string;
  total: number;
  by_state: Record<ClauseReviewState, number>;
  by_section: Record<string, Record<ClauseReviewState, number>>;
}

export async function getClauseReviewSummary(documentId: string): Promise<ClauseReviewSummary> {
  const { data } = await api.get(`/contracts/${documentId}/clauses/review-summary`);
  return data;
}

export async function getContractPageText(
  documentId: string,
  start: number,
  end?: number,
): Promise<Array<{ page_number: number; text: string }>> {
  const { data } = await api.get(`/contracts/${documentId}/page-text`, { params: { start, end } });
  return data.pages ?? [];
}

/** Super Admin: classify a Special Conditions provision and name what it affects. */
export async function classifySpecialConditionItem(payload: {
  modification_id: string;
  classification: AmendmentClassification;
  targets: AmendmentTarget[];
  express_basis?: string;
  disciplines?: string[];
  effective_text?: string;
  verified?: boolean;
  reason: string;
  expected_revision: number;
}): Promise<SpecialConditionItem> {
  const { data } = await api.post(`/contract-structure/items/classify`, payload);
  return data;
}

/** Correct the stored wording, heading, number or pages of one Special Conditions item. */
export async function correctSpecialConditionItem(payload: {
  modification_id: string;
  reason: string;
  expected_revision: number;
  text?: string;
  title?: string;
  item_no?: string;
  page_start?: number;
  page_end?: number;
  source_note?: string;
}): Promise<SpecialConditionItem> {
  const { data } = await api.post(`/contract-structure/items/correct`, payload);
  return data;
}

/** Divide a stored item that holds more than one provision. No word is added or dropped. */
export async function splitSpecialConditionItem(payload: {
  modification_id: string;
  split_at: number;
  new_item_no: string;
  new_title?: string;
  new_page_start?: number;
  reason: string;
  expected_revision: number;
}): Promise<{ first: SpecialConditionItem; second: SpecialConditionItem }> {
  const { data } = await api.post(`/contract-structure/items/split`, payload);
  return data;
}

/** Record a Special Conditions item the reader did not find. */
export async function addSpecialConditionItem(
  documentId: string,
  payload: {
    special_conditions_part?: string;
    item_no: string;
    title?: string;
    text: string;
    page_start: number;
    page_end?: number;
    reason: string;
  },
): Promise<SpecialConditionItem> {
  const { data } = await api.post(`/contracts/${documentId}/structure/items`, payload);
  return data;
}

export async function getSpecialConditionItemHistory(modificationId: string): Promise<ClauseRevisionEntry[]> {
  const { data } = await api.get(`/contract-structure/items/history`, {
    params: { modification_id: modificationId },
  });
  return data.history ?? [];
}

export type ContractRagRequest = {
  query: string;
  filters: {
    org_id: string;
    project_id: string;
    document_id?: string | null;
    tags?: string[];
  };
  limit?: number;
  strategy?: "vanilla" | "hyde" | "rag_fusion";
  backend?: "auto" | "qdrant" | "mongo";
  use_enriched_text?: boolean;
  answer_style?: string;
  max_tokens?: number;
};

export type ContractCitation = {
  document_id: string;
  chunk_id: string;
  page?: number | null;
  score?: number | null;
  snippet: string;
  document_title?: string | null;
  letter_no?: string | null;
  file_name?: string | null;
  clause_number?: string | null;
  clause_title?: string | null;
  section_heading?: string | null;
  page_numbers?: number[] | null;
};

export type ContractRagResponse = {
  answer: string;
  citations: ContractCitation[];
  strategy_used: string;
  timings: Record<string, number>;
};

export async function askContractQuestion(payload: ContractRagRequest): Promise<ContractRagResponse> {
  const { data } = await api.post("/v1/retrieval/rag", payload);
  return data;
}

export type IterationTrace = {
  iteration: number;
  queries: string[];
  retrieved_ids: string[];
  critique?: string | null;
  refinements?: string[];
  notes?: string | null;
};

export type ContractIterativeQARequest = ContractRagRequest & {
  require_citations?: boolean;
  max_iterations?: number;
  metadata_filters?: Record<string, any>;
};

export type ContractIterativeQAResponse = {
  answer: string;
  citations: ContractCitation[];
  strategy_used: string;
  timings: Record<string, number>;
  trace?: IterationTrace[];
};

export async function askIterativeContractQuestion(
  payload: ContractIterativeQARequest,
  signal?: AbortSignal
): Promise<ContractIterativeQAResponse> {
  const { data } = await api.post("/v1/retrieval/contract-qa", payload, { signal });
  return data;
}

// ---------------------------------------------------------------------------
// Contract Document Appraisal (Contract Appraisal Report — v2 Phase 1).
// Mirrors backend routers/contract_appraisal.py.
// ---------------------------------------------------------------------------

export type AppraisalJobStatus =
  | "queued"
  | "running"
  | "generating"
  | "completed"
  | "failed"
  | "cancelled";

export type ReportStatus =
  | "draft"
  | "under_review"
  | "approved"
  | "superseded"
  | "rejected";

export interface AppraisalJob {
  _id: string;
  organization_id?: string | null;
  project_id?: string | null;
  document_ids: string[];
  status: AppraisalJobStatus;
  current_step?: string | null;
  progress: number;
  error_message?: string | null;
  report_id?: string | null;
}

export interface AppraisalSection {
  key: string;
  title: string;
  markdown: string;
  citations: ContractCitation[];
  supported: boolean;
  confidence: number;
}

export interface AppraisalReport {
  _id: string;
  organization_id?: string | null;
  project_id?: string | null;
  job_id?: string | null;
  document_ids: string[];
  report_version: number;
  status: ReportStatus;
  document_completeness_status: "complete" | "incomplete" | "requires_review";
  missing_documents: string[];
  executive_summary: string;
  full_report_markdown: string;
  sections: AppraisalSection[];
  citations: ContractCitation[];
  overall_risk_rating?: string | null;
  confidence_score: number;
  review_comments_count: number;
  approved_by?: string | null;
  is_locked: boolean;
  created_at?: string | null;
}

export interface AppraisalReviewComment {
  _id: string;
  report_id: string;
  commented_by?: string | null;
  comment_text: string;
  section_reference?: string | null;
  status: string;
  created_at?: string | null;
}

export async function generateAppraisal(payload: {
  organization_id?: string;
  project_id: string;
  document_ids?: string[];
}): Promise<AppraisalJob> {
  const { data } = await api.post("/contracts/appraisal/generate", payload);
  return data as AppraisalJob;
}

export async function getAppraisalJob(jobId: string): Promise<AppraisalJob> {
  const { data } = await api.get(`/contracts/appraisal/jobs/${jobId}`);
  return data as AppraisalJob;
}

export async function listAppraisals(params?: {
  organization_id?: string;
  project_id?: string;
}): Promise<AppraisalReport[]> {
  const { data } = await api.get("/contracts/appraisal", { params });
  return Array.isArray(data) ? (data as AppraisalReport[]) : [];
}

export async function getAppraisal(reportId: string): Promise<AppraisalReport> {
  const { data } = await api.get(`/contracts/appraisal/${reportId}`);
  return data as AppraisalReport;
}

/** The live report for an (org, project, document) selection, or null. */
export async function getExistingAppraisal(params: {
  organization_id?: string;
  project_id: string;
  document_id?: string;
}): Promise<AppraisalReport | null> {
  const { data } = await api.get("/contracts/appraisal/existing", { params });
  return data ? (data as AppraisalReport) : null;
}

export async function editAppraisal(
  reportId: string,
  fields: {
    full_report_markdown?: string;
    executive_summary?: string;
    overall_risk_rating?: string;
  },
): Promise<AppraisalReport> {
  const { data } = await api.put(`/contracts/appraisal/${reportId}`, fields);
  return data as AppraisalReport;
}

export async function deleteAppraisal(reportId: string): Promise<void> {
  await api.delete(`/contracts/appraisal/${reportId}`);
}

export async function approveAppraisal(reportId: string): Promise<AppraisalReport> {
  const { data } = await api.post(`/contracts/appraisal/${reportId}/approve`, {});
  return data as AppraisalReport;
}

export async function rejectAppraisal(reportId: string): Promise<AppraisalReport> {
  const { data } = await api.post(`/contracts/appraisal/${reportId}/reject`, {});
  return data as AppraisalReport;
}

export async function regenerateAppraisal(reportId: string): Promise<AppraisalJob> {
  const { data } = await api.post(`/contracts/appraisal/${reportId}/regenerate`, {});
  return data as AppraisalJob;
}

export async function addAppraisalComment(
  reportId: string,
  comment_text: string,
  section_reference?: string,
): Promise<AppraisalReviewComment> {
  const { data } = await api.post(`/contracts/appraisal/${reportId}/review-comments`, {
    comment_text,
    section_reference,
  });
  return data as AppraisalReviewComment;
}

export async function listAppraisalComments(reportId: string): Promise<AppraisalReviewComment[]> {
  const { data } = await api.get(`/contracts/appraisal/${reportId}/review-comments`);
  return Array.isArray(data) ? (data as AppraisalReviewComment[]) : [];
}

export async function exportAppraisalDocx(reportId: string): Promise<Blob> {
  const { data } = await api.get(`/contracts/appraisal/${reportId}/export/docx`, {
    responseType: "blob",
  });
  return data instanceof Blob ? data : new Blob([data]);
}

export async function exportAppraisalPdf(reportId: string): Promise<Blob> {
  const { data } = await api.get(`/contracts/appraisal/${reportId}/export/pdf`, {
    responseType: "blob",
  });
  return data instanceof Blob ? data : new Blob([data]);
}

// --- registers + clause library (Phase 2) ---------------------------------

export type RegisterKind = "obligations" | "risks" | "key-dates";

export interface RegisterItem {
  _id: string;
  report_id: string;
  clause_reference?: string | null;
  document_name?: string | null;
  page_number?: number | null;
  source_quote?: string | null;
  confidence_score: number;
  verification_status: string;
  status?: string;
  // obligation
  party?: string;
  obligation_title?: string;
  obligation_description?: string;
  // risk
  risk_title?: string;
  risk_description?: string;
  risk_category?: string;
  severity?: string | null;
  // key date
  date_title?: string;
  date_type?: string;
}

export interface ClauseEntry {
  document_id?: string | null;
  document_name?: string | null;
  clause_number?: string | null;
  clause_title?: string | null;
  page_numbers: number[];
  snippet: string;
}

export async function createAppraisalRegisters(
  reportId: string,
): Promise<{ report_id: string; created: Record<string, number> }> {
  const { data } = await api.post(`/contracts/appraisal/${reportId}/create-registers`, {});
  return data;
}

export async function listRegister(
  kind: RegisterKind,
  params: { organization_id?: string; project_id?: string; report_id?: string },
): Promise<RegisterItem[]> {
  const { data } = await api.get(`/contracts/${kind}`, { params });
  return Array.isArray(data) ? (data as RegisterItem[]) : [];
}

export async function updateRegisterItem(
  kind: RegisterKind,
  itemId: string,
  fields: Partial<Pick<RegisterItem, "verification_status" | "status" | "severity">>,
): Promise<RegisterItem> {
  const { data } = await api.put(`/contracts/${kind}/${itemId}`, fields);
  return data as RegisterItem;
}

export async function listClauses(params: {
  organization_id?: string;
  project_id?: string;
  q?: string;
  limit?: number;
}): Promise<ClauseEntry[]> {
  const { data } = await api.get("/contracts/clauses", { params });
  return Array.isArray(data) ? (data as ClauseEntry[]) : [];
}

// --- uploaded contract documents (for the appraisal source dropdown) ------

export interface ContractUpload {
  document_id: string;
  upload_id?: string | null;
  filename?: string | null;
  status: string;
  createdAt?: string | null;
}

export async function listContractUploads(params?: {
  organization_id?: string;
  project_id?: string;
  limit?: number;
}): Promise<ContractUpload[]> {
  const { data } = await api.get("/contracts/list", { params });
  const uploads = data?.uploads;
  return Array.isArray(uploads) ? (uploads as ContractUpload[]) : [];
}
