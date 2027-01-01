import { api } from "./api";

/**
 * Contractual Parties of one project, and who wrote and received each letter.
 *
 * A party is a record of one project. Its role is the role under that
 * project's Contract, set by a person. It is not an account's role in
 * ContraClaim and it is not the party this organisation represents; the server
 * has no field for either and refuses a request that carries one.
 */

export type ContractualRole =
  | "employer"
  | "engineer"
  | "engineers_representative"
  | "general_consultant"
  | "project_management_consultant"
  | "contractor"
  | "subcontractor"
  | "designer"
  | "authority"
  | "other"
  | "unidentified";

export const CONTRACTUAL_ROLES: { value: ContractualRole; label: string }[] = [
  { value: "employer", label: "Employer" },
  { value: "contractor", label: "Contractor" },
  { value: "engineer", label: "Engineer" },
  { value: "engineers_representative", label: "Engineer's Representative" },
  { value: "general_consultant", label: "General Consultant" },
  { value: "project_management_consultant", label: "Project Management Consultant" },
  { value: "subcontractor", label: "Subcontractor" },
  { value: "designer", label: "Designer / DDC" },
  { value: "authority", label: "Authority" },
  { value: "other", label: "Other contractual participant" },
  { value: "unidentified", label: "Not yet identified" },
];

export const roleLabel = (role?: string | null) =>
  CONTRACTUAL_ROLES.find((item) => item.value === role)?.label ?? "Not yet identified";

export interface PartyAppointment {
  appointment_id?: string;
  role: ContractualRole;
  effective_from?: string | null;
  effective_to?: string | null;
  authority?: string | null;
  document_ids: string[];
  active: boolean;
}

export interface PartyRepresentative {
  representative_id?: string;
  name: string;
  designation?: string | null;
  email?: string | null;
  authority?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  document_ids: string[];
  active: boolean;
}

export interface ContractualPartyInput {
  party_label: string;
  party_role: ContractualRole;
  short_name?: string | null;
  abbreviation?: string | null;
  aliases: string[];
  email_domains: string[];
  /** How this party's own letter numbers begin. */
  letter_number_prefixes: string[];
  appointments: PartyAppointment[];
  representatives: PartyRepresentative[];
  active: boolean;
  reason: string;
}

export interface ContractualParty extends Omit<ContractualPartyInput, "reason"> {
  party_key: string;
  names: string[];
  review_state: string;
  merged_into_party_key?: string | null;
  roles_in_force_today: { role: ContractualRole; authority?: string | null }[];
  history?: { action: string; actor_id?: string; reason?: string; at: string; revision: number }[];
}

export interface PartyCandidate {
  party_key: string;
  party_label: string;
  party_role: ContractualRole;
  score: number;
  method: string;
}

export type IdentificationState = "matched" | "confirmed" | "proposed" | "unresolved";

export interface SpellingGroup {
  side: "sender" | "recipient";
  normalised: string;
  state: IdentificationState;
  party_key: string | null;
  party_label: string | null;
  party_role: ContractualRole;
  method: string | null;
  score: number | null;
  candidates: PartyCandidate[];
  flags: string[];
  as_written: { text: string; letters: number }[];
  letters: number;
  example_document_ids: string[];
  /** Up to 50 of the group's letters, for an answer given for one letter. */
  letters_sample?: { document_id: string; letter_no: string | null; date: string | null }[];
}

export interface ReconciliationPreview {
  registered_parties: number;
  letters: number;
  letters_that_would_change: number;
  sides_by_state: Record<IdentificationState, number>;
  mappings: SpellingGroup[];
  proposed_for_confirmation: SpellingGroup[];
  unresolved: SpellingGroup[];
  fingerprint: string;
  note: string;
}

export interface ProjectRef {
  organization_id: string;
  project_id: string;
}

const one = <T,>(promise: Promise<{ data: unknown }>) => promise.then(({ data }) => data as T);
const base = "/contractual-parties";

export const listContractualParties = (scope: ProjectRef) =>
  one<{ items: ContractualParty[]; total: number; note: string }>(api.get(base, { params: scope }));

export const getContractualParty = (scope: ProjectRef, partyKey: string) =>
  one<ContractualParty>(api.get(`${base}/${encodeURIComponent(partyKey)}`, { params: scope }));

export const registerContractualParty = (scope: ProjectRef, body: ContractualPartyInput) =>
  one<ContractualParty>(api.post(base, body, { params: scope }));

export const changeContractualParty = (scope: ProjectRef, partyKey: string, body: ContractualPartyInput) =>
  one<ContractualParty>(api.put(`${base}/${encodeURIComponent(partyKey)}`, body, { params: scope }));

export const mergeContractualParty = (scope: ProjectRef, partyKey: string, body: { into_party_key: string; reason: string }) =>
  one<ContractualParty>(api.post(`${base}/${encodeURIComponent(partyKey)}/merge`, body, { params: scope }));

export const previewPartyReconciliation = (scope: ProjectRef) =>
  one<ReconciliationPreview>(api.get(`${base}/reconciliation/preview`, { params: scope }));

export const applyPartyReconciliation = (scope: ProjectRef, body: { fingerprint: string; reason: string }) =>
  one<{ letters: number; letters_written: number }>(api.post(`${base}/reconciliation/apply`, body, { params: scope }));

export const confirmDocumentParty = (
  scope: ProjectRef,
  documentId: string,
  body: { side: "sender" | "recipient"; party_key: string | null; save_as_alias: boolean; reason: string;
    capacity?: ContractualRole | null },
) => one<{ alias_saved: boolean; letters_identified_again: number }>(
  api.post(`${base}/documents/${encodeURIComponent(documentId)}/confirm`, body, { params: scope }),
);
