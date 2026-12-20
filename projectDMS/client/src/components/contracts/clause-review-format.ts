import type {
  AmendmentClassification,
  ClauseReviewState,
  ClauseRevisionEntry,
  SpecialConditionItem,
} from "@/services/contracts-api";

export const MIN_REASON = 10;

export const REVIEW_STATE_LABEL: Record<ClauseReviewState, string> = {
  extracted_unverified: "Extracted, not verified",
  correction_required: "Correction required",
  corrected_awaiting_verification: "Corrected, awaiting verification",
  verified: "Verified",
  approved_for_ai: "Approved for AI use",
  withheld_from_ai: "Withheld from AI use",
  superseded_or_deleted: "Superseded or deleted",
};

export const REVIEW_STATE_VARIANT: Record<ClauseReviewState, "success" | "warning" | "danger" | "neutral"> = {
  extracted_unverified: "neutral",
  correction_required: "danger",
  corrected_awaiting_verification: "warning",
  verified: "success",
  approved_for_ai: "success",
  withheld_from_ai: "warning",
  superseded_or_deleted: "neutral",
};

/** The four stages of the workflow strip, and which one a state stands at. */
export const WORKFLOW_STAGES = ["Extracted", "Corrected", "Verified", "AI authorised"] as const;

export const workflowStage = (state: ClauseReviewState, corrected: boolean): number => {
  if (state === "approved_for_ai") return 3;
  if (state === "verified") return 2;
  if (state === "corrected_awaiting_verification") return 1;
  // Withheld, flagged or never reviewed: back at the stage its wording has reached.
  return corrected && state !== "correction_required" ? 1 : 0;
};

export const CLASSIFICATIONS: Array<{ value: AmendmentClassification; label: string; hint: string }> = [
  { value: "supplement", label: "Supplement or addition", hint: "Adds to the clause; the clause still applies." },
  {
    value: "partial_modification",
    label: "Partial modification",
    hint: "Changes a paragraph, sentence or item; the rest of the clause still applies.",
  },
  {
    value: "full_substitution",
    label: "Full substitution",
    hint: "Replaces the whole clause. Only where the Special Conditions say so in words you can quote.",
  },
  { value: "deletion", label: "Deletion", hint: "Deletes the whole clause, in words you can quote." },
  {
    value: "new_independent_provision",
    label: "New independent provision",
    hint: "Stands by itself and amends no General Conditions clause.",
  },
  { value: "clarification", label: "Clarification", hint: "Explains how the clause is to be read." },
  {
    value: "applicability_requires_review",
    label: "Applicability requires contractual review",
    hint: "Not decided here. Stays unverified and is flagged wherever the clause is used.",
  },
];

export const classificationLabel = (value?: string | null): string =>
  CLASSIFICATIONS.find((entry) => entry.value === value)?.label ?? "Not classified";

export const needsExpressWords = (value?: string | null): boolean =>
  value === "full_substitution" || value === "deletion";

export const TARGET_SCOPES: Array<{ value: string; label: string }> = [
  { value: "clause", label: "Whole clause" },
  { value: "sub_clause", label: "Sub-clause" },
  { value: "paragraph", label: "Paragraph" },
  { value: "sentence", label: "Sentence" },
  { value: "sub_item", label: "Item of a list" },
  { value: "table", label: "Table" },
  { value: "other", label: "Other" },
];

export const SECTION_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "general_conditions", label: "General Conditions (GCC)" },
  { value: "special_conditions", label: "Special Conditions (SCC)" },
  { value: "schedule", label: "Schedule, annexure or form" },
  { value: "contents", label: "Contents (not a provision)" },
  { value: "cover", label: "Cover or divider (not a provision)" },
  { value: "unclassified", label: "Not classified" },
];

/** "civil, E&M" -> ["civil", "e&m"]; order kept, repeats dropped. */
export const parseList = (text: string, lower = false): string[] => {
  const seen: string[] = [];
  for (const raw of text.split(/[,;\n]/)) {
    const value = lower ? raw.trim().toLowerCase() : raw.trim();
    if (value && !seen.includes(value)) seen.push(value);
  }
  return seen;
};

export const sameList = (a: string[] | null | undefined, b: string[]): boolean =>
  JSON.stringify(a ?? []) === JSON.stringify(b);

const ACTION_LABEL: Record<string, string> = {
  corrected: "Corrected",
  split: "Split",
  created_by_split: "Created by a split",
  merged: "Merged with other records",
  merged_into_another: "Merged into another record",
  boundary_adjusted: "Boundary adjusted",
  added: "Added by a person",
  classified: "Classified",
  verified: "Verified",
  verification_withdrawn: "Verification withdrawn",
  "review:verify": "Verified",
  "review:authorise": "Authorised for AI use",
  "review:verify_and_authorise": "Verified and authorised for AI use",
  "review:require_correction": "Marked as needing correction",
  "review:withhold": "Withheld from AI use",
  "review:release": "Released from withholding",
  "review:supersede": "Marked superseded",
  "review:restore": "Restored as current",
};

export const actionLabel = (entry: ClauseRevisionEntry): string => ACTION_LABEL[entry.action] ?? entry.action;

const HIDDEN_HISTORY_FIELDS = new Set([
  "record_revision",
  "content_revision",
  "checksum",
  "cleaned_text",
  "manually_edited",
  "correction_locked",
  "last_corrected_by",
  "last_corrected_at",
  "review_invalidated_at",
  "qdrant_point_id",
  "embedding_status",
  "chunk_type",
  "chunk_part",
  "chunk_total",
  "heading_only",
  "duplicate_group_key",
  "clause_path",
  "level",
  "parent_clause_no",
]);

/** The fields of a history entry worth showing a reviewer, in a stable order. */
export const changedFields = (entry: ClauseRevisionEntry): string[] =>
  Object.keys(entry.after ?? {})
    .filter((key) => !HIDDEN_HISTORY_FIELDS.has(key))
    .sort();

export const showValue = (value: unknown): string => {
  if (value === null || value === undefined || value === "") return "\u2014";
  if (typeof value === "boolean") return value ? "yes" : "no";
  if (Array.isArray(value)) return value.length ? value.map((v) => (typeof v === "object" ? JSON.stringify(v) : String(v))).join(", ") : "\u2014";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
};

export const formatWhen = (iso?: string | null): string => {
  if (!iso) return "";
  // Stored in UTC without a zone suffix.
  const date = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`);
  return Number.isNaN(date.getTime()) ? iso : date.toLocaleString();
};

export const partLabel = (part?: string | null): string => (part ? `SCC Part ${part}` : "SCC");

/** What the screen pre-selects for an item nobody has classified yet. */
export const startingClassification = (item: SpecialConditionItem): string =>
  item.amendment_classification ?? item.proposed_classification ?? "";
