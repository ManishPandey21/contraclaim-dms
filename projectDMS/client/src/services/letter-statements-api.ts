import { api } from "./api";

/**
 * Statements read from the project's letters, and the project's party roles
 * (Master Contractual Event Register, Phase 2).
 *
 * A statement is what one letter says at one place, recorded as the statement
 * of the party that wrote it. A review or a verification says only that the
 * record matches the page. Nothing here can say that a statement is true, and
 * the server has no field for it.
 */

export type ReviewState = "unreviewed" | "reviewed" | "verified" | "rejected";
export type RecordState = "active" | "stale" | "superseded" | "withdrawn" | "merged";
export type PartyRole =
  | "employer"
  | "engineer"
  | "engineers_representative"
  | "general_consultant"
  | "project_management_consultant"
  | "designer"
  | "contractor"
  | "subcontractor"
  | "authority"
  | "other"
  | "unidentified";
export type Stance =
  | "alleges"
  | "admits"
  | "denies"
  | "disputes"
  | "reserves"
  | "requests"
  | "instructs"
  | "undertakes"
  | "notifies";

export interface PartyRef {
  party_role: PartyRole;
  party_label?: string | null;
  party_key?: string | null;
}

export interface DateMention {
  date_type: string;
  value?: string | null;
  text_as_written?: string | null;
  precision?: string;
}

export interface LetterStatement {
  assertion_id: string;
  kind: "record" | "position" | "joint_record";
  event_type?: string | null;
  stance?: Stance | null;
  proposition: string;
  asserted_by: PartyRef;
  dates: DateMention[];
  clause_mentions?: { text_as_written?: string; clause_no?: string | null }[];
  references?: { letter_no_raw?: string; document_id?: string | null }[];
  amounts?: { text_as_written?: string }[];
  origin: "rule" | "ai_model" | "person";
  review_state: ReviewState;
  reviewed_by?: string | null;
  verified_by?: string | null;
  review_flags: string[];
  state: RecordState;
  citation: { document_id: string; canonical_revision: number; page_number: number };
  reading: { statement_of: PartyRef; is_party_position: boolean; checked_against_page: boolean; note: string };
  /** Only on one statement read by itself: the cited words, read from the page. */
  source?: { quote: string | null; current: boolean; reason: string | null };
}

export interface StatementList {
  items: LetterStatement[];
  total: number;
}

export interface TakeResult {
  document_id: string;
  canonical_revision: number;
  recorded: number;
  already_recorded: number;
  carried_forward: number;
  made_stale: number;
  unavailable: string | null;
  model_proposals: { kept: number; dropped: Record<string, number>; failed: string | null } | null;
}

export interface PartyRoleEntry {
  party_key: string;
  party_label: string;
  party_role: PartyRole;
  aliases: string[];
  origin: string;
  review_state: ReviewState;
  reviewed_by?: string | null;
}

export interface PartyRoleList {
  items: PartyRoleEntry[];
  total: number;
  note: string;
}

export interface Correction {
  reason: string;
  stance?: Stance;
  proposition?: string;
  party_key?: string;
  kind?: "position";
}

const one = <T,>(promise: Promise<{ data: unknown }>) => promise.then(({ data }) => data as T);
const base = "/event-register";

export const listLetterStatements = (params: {
  document_id?: string;
  review_state?: ReviewState;
  include_replaced?: boolean;
  limit?: number;
  skip?: number;
}) => one<StatementList>(api.get(`${base}/statements`, { params }));

export const getLetterStatement = (assertionId: string) =>
  one<LetterStatement>(api.get(`${base}/statements/${assertionId}`));

export const takeLetterStatements = (documentId: string) =>
  one<TakeResult>(api.post(`${base}/documents/${documentId}/statements`));

export const reviewLetterStatement = (assertionId: string, note: string | null) =>
  one<LetterStatement>(api.post(`${base}/statements/${assertionId}/review`, { note }));

export const verifyLetterStatement = (assertionId: string, note: string | null) =>
  one<LetterStatement>(api.post(`${base}/statements/${assertionId}/verify`, { note }));

export const rejectLetterStatement = (assertionId: string, reason: string) =>
  one<LetterStatement>(api.post(`${base}/statements/${assertionId}/reject`, { reason }));

export const correctLetterStatement = (assertionId: string, correction: Correction) =>
  one<LetterStatement>(api.post(`${base}/statements/${assertionId}/correct`, correction));

export const listPartyRoles = () => one<PartyRoleList>(api.get(`${base}/party-roles`));

export const proposePartyRoles = () =>
  one<{ proposed: number; total: number }>(api.post(`${base}/party-roles/propose`));

export const setPartyRole = (
  partyKey: string,
  input: { party_label: string; party_role: PartyRole; aliases: string[]; reason: string },
) =>
  one<PartyRoleEntry & { unreviewed_statements_updated: number; checked_statements_flagged: number }>(
    api.put(`${base}/party-roles/${encodeURIComponent(partyKey)}`, input),
  );
