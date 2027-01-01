import { api } from "./api";
import type { PartyRef, ReviewState, Stance } from "./letter-statements-api";

/**
 * The Master Contractual Event Register: events, their developments, the
 * thirteen views, the review steps and the links to claims and variations
 * (Phases 4 to 7).
 *
 * An event groups what several letters say about one matter. A development is
 * one statement placed on an event, and stays the statement of the party that
 * made it. A review or a verification says only that the entry matches its
 * source. The server computes the standing of each entry when it is read and
 * has no field in which a person could set one.
 */

export type Reading = "live_working" | "reviewed" | "evidence_grade";

export interface Citation {
  document_id?: string | null;
  page_number?: number | null;
  canonical_revision?: number | null;
}

/** How an entry stands on the day it is read. Computed by the server, never stored. */
export interface StandingLabel {
  standing: string;
  label: string;
  unreviewed: boolean;
  second_person_verified: boolean;
  page_cited: boolean;
  source_current: boolean;
  open_flags: string[];
  statement_of?: PartyRef | null;
  is_party_position: boolean;
}

export interface Development {
  development_id: string;
  event_uuid: string;
  kind: string;
  summary: string;
  stance?: Stance | null;
  development_date?: string | null;
  date_type?: string | null;
  asserted_by?: PartyRef | null;
  citation?: Citation | null;
  origin: "rule" | "ai_model" | "person";
  review_state: ReviewState;
  review_flags: string[];
  state: string;
  label?: StandingLabel | null;
  decision_reliable?: boolean;
}

export interface RecordLink {
  link_id: string;
  event_uuid: string;
  target_type: "claim" | "variation";
  target_id: string;
  relation: string;
  review_state: ReviewState;
  proposed_by?: string | null;
  note?: string | null;
  what_this_is?: string;
}

export interface ObligationOccurrence {
  provision?: { clause_no?: string | null; required_action?: string | null } | null;
  computed?: { state?: string | null; due_date?: string | null } | null;
}

/** One value the letters of an event were read as carrying. A suggestion, not a finding. */
export interface ClassifiedField {
  value: string;
  letters_agreeing: number;
  letters_with_a_value: number;
  basis: "extracted_from_letter" | "corrected_by_person_on_letter";
  other_values: string[];
}

export interface ClassifiedLetter {
  document_id: string;
  letter_no?: string | null;
  document_date?: string | null;
  sender_as_recorded?: string | null;
  responsibility_as_read_from_letter?: { value: string; basis: string } | null;
  event_suggested_by_letter?: string | null;
}

export interface EventClassification {
  letters: ClassifiedLetter[];
  fields: Partial<Record<"asset_type" | "location" | "work_type" | "issue_nature" | "claim_category" | "reference_chain", ClassifiedField>>;
  applied: string[];
  possibly_same_event: { event_uuid: string; event_code?: string | null; title?: string | null; as_read_from_letter?: string | null }[];
}

export interface RegisterEvent {
  event_uuid: string;
  event_code: string;
  title: string;
  description?: string | null;
  category?: string | null;
  location?: string | null;
  asset_type?: string | null;
  work_type?: string | null;
  issue_nature?: string | null;
  classification?: EventClassification | null;
  review_flags?: string[];
  review_state: ReviewState;
  revision: number;
  developments: Development[];
  unreviewed_developments?: number;
  record_links?: RecordLink[];
  obligations?: ObligationOccurrence[];
  reached_through_merge?: boolean;
}

export interface PendingItem {
  kind: "open_request" | "open_instruction" | "deadline";
  event_code: string;
  event_uuid: string;
  date?: string | null;
  due_date?: string | null;
  summary?: string | null;
  stated_by?: PartyRef | null;
  provision?: { clause_no?: string | null } | null;
  computed?: { state?: string | null } | null;
  citation?: Citation | null;
}

export interface ViewGroup {
  key: string;
  label: string;
  total: number;
  events?: RegisterEvent[];
  items?: PendingItem[];
}

export interface ViewResult {
  view: string;
  reading: Reading;
  as_of_date: string | null;
  groups: ViewGroup[];
  total: number;
  subsequently_discovered?: Development[];
  note?: string;
}

export interface ViewEntry {
  key: string;
  title: string;
  reads: string;
  parameter: string | null;
}

export type EventCorrection = {
  reason: string;
  expected_revision?: number;
} & Partial<Record<"title" | "description" | "category" | "asset_type" | "location" | "work_type" | "issue_nature", string>>;

const one = <T,>(promise: Promise<{ data: unknown }>) => promise.then(({ data }) => data as T);
const base = "/event-register";
const event = (reference: string) => `${base}/events/${encodeURIComponent(reference)}`;
const development = (id: string) => `${base}/developments/${encodeURIComponent(id)}`;
const link = (id: string) => `${base}/record-links/${encodeURIComponent(id)}`;

export const listRegisterViews = () => one<{ items: ViewEntry[]; readings: Reading[] }>(api.get(`${base}/views`));

export const readRegisterView = (
  viewKey: string,
  params: { reading: Reading; as_of_date?: string; reference?: string; group?: "location" | "asset" },
) => one<ViewResult>(api.get(`${base}/views/${encodeURIComponent(viewKey)}`, { params }));

export const reviewEvent = (reference: string, note: string | null) =>
  one<RegisterEvent>(api.post(`${event(reference)}/review`, { note }));
export const verifyEvent = (reference: string, note: string | null) =>
  one<RegisterEvent>(api.post(`${event(reference)}/verify`, { note }));
export const correctEvent = (reference: string, correction: EventCorrection) =>
  one<RegisterEvent>(api.post(`${event(reference)}/correct`, correction));
export const mergeEvent = (reference: string, into: string, reason: string) =>
  one<RegisterEvent>(api.post(`${event(reference)}/merge`, { into, reason }));
export const unmergeEvent = (reference: string, reason: string) =>
  one<RegisterEvent>(api.post(`${event(reference)}/unmerge`, { reason }));
export const splitEvent = (reference: string, input: { development_ids: string[]; title: string; reason: string }) =>
  one<RegisterEvent>(api.post(`${event(reference)}/split`, input));
export const moveDevelopments = (reference: string, input: { into: string; development_ids: string[]; reason: string }) =>
  one<RegisterEvent>(api.post(`${event(reference)}/move-developments`, input));

export const reviewDevelopment = (id: string, note: string | null) =>
  one<Development>(api.post(`${development(id)}/review`, { note }));
export const verifyDevelopment = (id: string, note: string | null) =>
  one<Development>(api.post(`${development(id)}/verify`, { note }));
export const rejectDevelopment = (id: string, reason: string) =>
  one<Development>(api.post(`${development(id)}/reject`, { reason }));

export const linkEventToRecord = (
  reference: string,
  input: { target_type: "claim" | "variation"; target_id: string; relation: string; note?: string | null },
) => one<RecordLink>(api.post(`${event(reference)}/record-links`, input));
export const reviewRecordLink = (id: string, note: string | null) =>
  one<RecordLink>(api.post(`${link(id)}/review`, { note }));
export const verifyRecordLink = (id: string, note: string | null) =>
  one<RecordLink>(api.post(`${link(id)}/verify`, { note }));
export const withdrawRecordLink = (id: string, reason: string) =>
  one<RecordLink>(api.post(`${link(id)}/withdraw`, { reason }));

/** The register as a file, from one reading. The server names the file and records the export. */
export const exportRegister = async (params: { format: "xlsx" | "docx" | "pdf"; reading: Reading; as_of_date?: string }) => {
  const response = await api.get(`${base}/export`, { params, responseType: "blob" });
  const disposition = String(response.headers?.["content-disposition"] ?? "");
  const filename = /filename="([^"]+)"/.exec(disposition)?.[1] ?? `event-register.${params.format}`;
  return { blob: response.data as Blob, filename };
};

// --------------------------------------------------------------------------- //
// Potential Claims Register: the represented party's own assessments.
// --------------------------------------------------------------------------- //

export interface Exposure {
  value: number;
  unit: string;
  note?: string | null;
  stated_by?: PartyRef | null;
  entered_by?: string | null;
}

export interface PotentialClaim {
  potential_claim_uuid: string;
  title: string;
  perspective: "contractor_claim" | "employer_counterclaim";
  event_uuids: string[];
  potential_time_exposure: Exposure[];
  potential_cost_exposure: Exposure[];
  supporting_development_ids: string[];
  contrary_development_ids: string[];
  evidence_gaps: string[];
  recommended_actions: string[];
  linked_claim_id?: string | null;
  assessed_by?: string | null;
  review_state: ReviewState;
  reviewed_by?: string | null;
  revision: number;
  prepared_under_current_record: boolean;
  what_this_is: string;
}

export interface PotentialClaimList {
  represented_party_recorded: boolean;
  represented_party?: string;
  notice?: string;
  prepared_under_an_earlier_record?: number;
  items: PotentialClaim[];
  total: number;
}

export interface PotentialClaimInput {
  title?: string;
  event_references?: string[];
  potential_time_exposure?: { value: number; unit: string; note?: string | null }[];
  potential_cost_exposure?: { value: number; unit: string; note?: string | null }[];
  evidence_gaps?: string[];
  recommended_actions?: string[];
}

const potential = (id: string) => `${base}/potential-claims/${encodeURIComponent(id)}`;

export const listPotentialClaims = (includeEarlier = false) =>
  one<PotentialClaimList>(api.get(`${base}/potential-claims`, { params: { include_earlier: includeEarlier } }));
export const createPotentialClaim = (input: PotentialClaimInput & { title: string }) =>
  one<PotentialClaim>(api.post(`${base}/potential-claims`, input));
export const changePotentialClaim = (id: string, input: PotentialClaimInput & { reason: string }) =>
  one<PotentialClaim>(api.post(`${potential(id)}/change`, input));
export const reviewPotentialClaim = (id: string, note: string | null) =>
  one<PotentialClaim>(api.post(`${potential(id)}/review`, { note }));
export const withdrawPotentialClaim = (id: string, reason: string) =>
  one<PotentialClaim>(api.post(`${potential(id)}/withdraw`, { reason }));
export const linkSubmittedClaim = (id: string, claimId: string, reason: string) =>
  one<PotentialClaim>(api.post(`${potential(id)}/link-claim`, { claim_id: claimId, reason }));
