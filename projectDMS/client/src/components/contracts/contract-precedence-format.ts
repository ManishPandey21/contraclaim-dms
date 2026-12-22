import type { PrecedenceOrder } from "@/services/contracts-api";

export const AGREEMENT_STATUS: Record<string, string> = {
  not_uploaded: "Not uploaded, not verified",
  uploaded_not_reviewed: "Uploaded, not yet reviewed",
  verified: "Verified",
};

export const EFFECT_ON_ORDER: Record<string, string> = {
  none: "leaves the order as it is",
  changes_order: "changes the order",
  not_assessed: "not assessed",
};

const EVENTS: Record<string, string> = {
  order_recorded: "Order recorded (not confirmed)",
  order_confirmed: "Order confirmed and put in force",
  order_reconfirmed: "Order confirmed again",
  change_proposed: "Change proposed",
  change_approved: "Change approved and put in force",
  change_rejected: "Change rejected",
  change_withdrawn: "Proposal withdrawn",
  document_linked: "Supporting document linked",
  document_unlinked: "Supporting document link removed",
  agreement_document_linked: "Contract Agreement uploaded and linked",
  agreement_verified_by_review: "Contract Agreement verified after review",
  agreement_provisions_confirmed: "Contract Agreement provisions expressly confirmed",
  agreement_verification_withdrawn: "Contract Agreement verification withdrawn",
};

export const historyEventLabel = (event: string): string => EVENTS[event] ?? event.replace(/_/g, " ");

export const whenText = (value?: string | null): string => {
  if (!value) return "date not recorded";
  // Stored in UTC without a zone marker.
  const date = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
};

/** What a proposal does to the order in force, in plain sentences. */
export const orderDifference = (
  current: PrecedenceOrder | null | undefined,
  proposed: PrecedenceOrder,
): string[] => {
  const before = current?.entries ?? [];
  const after = proposed.entries;
  if (!before.length) return [];
  const key = (entry: { label: string; name: string }) => `${entry.label} ${entry.name}`;
  const beforeKeys = before.map(key);
  const afterKeys = after.map(key);
  const lines: string[] = [];
  // A document "moves" only when its place among the documents both orders
  // share has changed; an insertion above it does not count as a move.
  const keptBefore = beforeKeys.filter((name) => afterKeys.includes(name));
  const keptAfter = afterKeys.filter((name) => beforeKeys.includes(name));
  afterKeys.forEach((name, index) => {
    const was = beforeKeys.indexOf(name);
    if (was === -1) lines.push(`${name} is added at position ${index + 1}.`);
    else if (keptBefore.indexOf(name) !== keptAfter.indexOf(name)) {
      lines.push(`${name} moves from position ${was + 1} to ${index + 1}.`);
    }
  });
  beforeKeys.forEach((name, index) => {
    if (!afterKeys.includes(name)) lines.push(`${name} (position ${index + 1}) is removed.`);
  });
  if (current && (current.source_reference ?? "") !== proposed.source_reference) {
    lines.push(`The stated source changes to ${proposed.source_reference}.`);
  }
  if (current && (current.discrepancy_rule ?? "") !== (proposed.discrepancy_rule ?? "")) {
    lines.push("The rule for a discrepancy changes.");
  }
  if (current && JSON.stringify(current.discipline_rules ?? []) !== JSON.stringify(proposed.discipline_rules ?? [])) {
    lines.push("The rules for which part of the Special Conditions a kind of work reads change.");
  }
  return lines;
};
