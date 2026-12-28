import { api } from "./api";

/**
 * Decision documents (awards, judgments, orders, binding settlements and
 * Engineer's determinations) and the passages read from them.
 *
 * The server decides everything: who may classify, that the person verifying
 * is not the person who recorded, and what a passage's standing is. Standing
 * and reliance are computed when a record is read; nothing here sets them.
 */

export type DecisionKind =
  | "arbitral_award"
  | "court_judgment"
  | "court_order"
  | "binding_settlement"
  | "engineers_determination";

export type Finality = "interim" | "final" | "not_stated";
export type Binding = "binding" | "non_binding" | "not_stated";

export interface SubsequentEntry {
  by_decision_id: string;
  effect: string;
  note?: string | null;
  recorded_by?: string | null;
  recorded_at?: string | null;
}

export interface DecisionDocument {
  decision_id: string;
  document_id: string;
  kind: DecisionKind;
  kind_label: string;
  status: "classified_unverified" | "source_verified" | "withdrawn";
  issuing_authority: string;
  case_reference: string;
  parties: string[];
  decision_date: string;
  finality: Finality;
  binding: Binding;
  legal_status: string;
  reliance_eligible: boolean;
  classified_by?: string | null;
  classified_at?: string | null;
  reason?: string | null;
  source_verification?: { verified_by?: string | null; verified_at?: string | null; method?: string | null; note?: string | null } | null;
  subsequent?: SubsequentEntry[];
}

export interface DecisionProposal {
  proposal_id: string;
  document_id: string;
  kind: DecisionKind;
  status: string;
  signals?: { rule: string; excerpt?: string | null }[];
  proposed_at?: string | null;
  decision_id?: string | null;
  reason?: string | null;
}

export type PassageKind = "party_submission" | "observation" | "reasoning" | "finding" | "operative_decision";

export interface PassageStanding {
  kind: string;
  label: string;
  is_finding: boolean;
  attributed_to?: string | null;
  decision_kind?: string | null;
  legal_status?: string | null;
  finality?: string | null;
  binding?: string | null;
  source_verified: boolean;
  passage_verified: boolean;
  ai_reliance: boolean;
  cautions: string[];
}

export type LinkTargetType =
  | "contract_clause"
  | "document"
  | "claim"
  | "chronology_event"
  | "project_event"
  | "register_event"
  | "event_development"
  | "letter_statement"
  | "key_reply_point";

export interface PassageLink {
  link_id: string;
  target_type: LinkTargetType;
  target_id: string;
  index?: number | null;
  label?: string | null;
  note?: string | null;
  linked_by?: string | null;
  linked_at?: string | null;
}

export interface DecisionPassage {
  finding_id: string;
  decision_id: string;
  document_id: string;
  passage_kind: PassageKind;
  passage_kind_label: string;
  status: "recorded_unverified" | "verified" | "rejected" | "withdrawn";
  text: string;
  summary?: string | null;
  page_start: number;
  page_end?: number | null;
  paragraph?: string | null;
  outcome?: string | null;
  outcome_detail?: string | null;
  attributed_to?: string | null;
  revision: number;
  origin?: string | null;
  recorded_by?: string | null;
  corrected_by?: string | null;
  links: PassageLink[];
  standing: PassageStanding;
}

export interface ClassifyInput {
  document_id: string;
  kind: DecisionKind;
  issuing_authority: string;
  case_reference: string;
  parties: string[];
  decision_date: string;
  reason: string;
  finality: Finality;
  binding: Binding;
}

export interface PassageInput {
  passage_kind: PassageKind;
  text: string;
  page_start: number;
  page_end?: number | null;
  paragraph?: string | null;
  summary?: string | null;
  outcome?: string;
  outcome_detail?: string | null;
  attributed_to?: string | null;
  /** Set when the passage began as a candidate the system offered. */
  proposal?: { detector: string; rule: string } | null;
}

/** A passage the system noticed. It is not a record and has no standing. */
export interface PassageCandidate {
  passage_kind: PassageKind;
  text: string;
  page_start: number;
  paragraph?: string | null;
  attributed_to?: string | null;
  proposal: { detector: string; rule: string };
}

export interface PassageCandidates {
  decision_id: string;
  detector: string;
  candidates: PassageCandidate[];
  unavailable?: string | null;
}

const one = <T,>(promise: Promise<{ data: unknown }>) => promise.then(({ data }) => data as T);

export const listDecisionDocuments = (includeWithdrawn = false) =>
  one<DecisionDocument[]>(api.get("/decision-documents", { params: { include_withdrawn: includeWithdrawn } }));

export const classifyDecisionDocument = (input: ClassifyInput) =>
  one<DecisionDocument>(api.post("/decision-documents", input));

export const verifyDecisionSource = (decisionId: string, method: string, note: string) =>
  one<DecisionDocument>(api.post(`/decision-documents/${decisionId}/verify-source`, { method, note }));

export const withdrawDecisionDocument = (decisionId: string, reason: string) =>
  one<DecisionDocument>(api.post(`/decision-documents/${decisionId}/withdraw`, { reason }));

export const recordDecisionCharacter = (decisionId: string, finality: Finality, binding: Binding, reason: string) =>
  one<DecisionDocument>(api.post(`/decision-documents/${decisionId}/character`, { finality, binding, reason }));

export const recordSubsequentDecision = (decisionId: string, byDecisionId: string, effect: string, note: string) =>
  one<DecisionDocument>(
    api.post(`/decision-documents/${decisionId}/subsequent`, { by_decision_id: byDecisionId, effect, note }),
  );

export const listDecisionProposals = () => one<DecisionProposal[]>(api.get("/decision-documents/proposals"));

export const confirmDecisionProposal = (proposalId: string, input: Omit<ClassifyInput, "document_id" | "kind">) =>
  one<DecisionDocument>(api.post(`/decision-documents/proposals/${proposalId}/confirm`, input));

export const dismissDecisionProposal = (proposalId: string, reason: string) =>
  one<DecisionProposal>(api.post(`/decision-documents/proposals/${proposalId}/dismiss`, { reason }));

export const listDecisionPassages = (decisionId: string, includeClosed = false) =>
  one<DecisionPassage[]>(
    api.get(`/decision-documents/${decisionId}/findings`, { params: { include_closed: includeClosed } }),
  );

export const listPassageCandidates = (decisionId: string) =>
  one<PassageCandidates>(api.get(`/decision-documents/${decisionId}/finding-candidates`));

export const recordDecisionPassage = (decisionId: string, input: PassageInput) =>
  one<DecisionPassage>(api.post(`/decision-documents/${decisionId}/findings`, input));

export const verifyDecisionPassage = (findingId: string, note: string) =>
  one<DecisionPassage>(api.post(`/decision-findings/${findingId}/verify`, { note }));

export const rejectDecisionPassage = (findingId: string, reason: string) =>
  one<DecisionPassage>(api.post(`/decision-findings/${findingId}/reject`, { reason }));

export const withdrawDecisionPassage = (findingId: string, reason: string) =>
  one<DecisionPassage>(api.post(`/decision-findings/${findingId}/withdraw`, { reason }));

export const correctDecisionPassage = (findingId: string, reason: string, changes: Partial<PassageInput>) =>
  one<DecisionPassage>(api.post(`/decision-findings/${findingId}/correct`, { reason, ...changes }));

export const linkDecisionPassage = (
  findingId: string,
  link: { target_type: LinkTargetType; target_id: string; index?: number | null; note: string },
) => one<DecisionPassage>(api.post(`/decision-findings/${findingId}/links`, link));

export const unlinkDecisionPassage = (findingId: string, linkId: string, reason: string) =>
  one<DecisionPassage>(api.post(`/decision-findings/${findingId}/links/${linkId}/remove`, { reason }));

/** A record of this project that a passage could be linked to. */
export interface LinkTargetOption {
  target_id: string;
  index?: number | null;
  label: string;
  detail?: string | null;
}

export const listLinkTargets = (findingId: string, targetType: LinkTargetType, q: string) =>
  one<LinkTargetOption[]>(
    api.get(`/decision-findings/${findingId}/link-targets`, { params: { target_type: targetType, q } }),
  );
