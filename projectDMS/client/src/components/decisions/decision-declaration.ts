/** The particulars declared at upload for a decision document, and what is still missing from them. */

export interface DecisionDeclaration {
  kind: string;
  authority: string;
  reference: string;
  parties: string;
  date: string;
  reason: string;
  finality: string;
  binding: string;
}

export const NO_DECLARATION: DecisionDeclaration = {
  kind: "", authority: "", reference: "", parties: "", date: "", reason: "", finality: "not_stated", binding: "not_stated",
};

export const declarationParties = (value: DecisionDeclaration) =>
  value.parties.split("\n").map((item) => item.trim()).filter(Boolean);

/** What is still missing from a declaration, in words for the person; null when nothing is declared or it is complete. */
export function declarationProblem(value: DecisionDeclaration): string | null {
  if (!value.kind) return null;
  if (value.authority.trim().length < 2) return "Name the issuing tribunal, court or authority.";
  if (value.reference.trim().length < 2) return "Give the case or determination reference.";
  if (declarationParties(value).length < 2) return "Name the parties to the decision, one per line (at least two).";
  if (!value.date) return "Give the date of the decision.";
  if (value.reason.trim().length < 10) return "Say why this document is being declared (at least 10 characters).";
  return null;
}
