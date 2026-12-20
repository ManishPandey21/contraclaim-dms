import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";

const api = vi.hoisted(() => ({
  getClauseReview: vi.fn(),
  correctClause: vi.fn(),
  reviewClause: vi.fn(),
  splitClause: vi.fn(),
  mergeClauses: vi.fn(),
  moveClauseBoundary: vi.fn(),
  classifySpecialConditionItem: vi.fn(),
  correctSpecialConditionItem: vi.fn(),
  splitSpecialConditionItem: vi.fn(),
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), message: vi.fn() }));

vi.mock("@/services/contracts-api", () => api);
vi.mock("sonner", () => ({ toast }));

import ClauseReviewPanel from "../ClauseReviewPanel";
import { parseList, workflowStage } from "../clause-review-format";

const REASON = "Compared with the printed page";
const WORDING = "The documents forming the Contract are to be taken as mutually explanatory of one another.";

const item = (part: string, over: Record<string, unknown> = {}) => ({
  modification_id: `doc:scc:${part}:2`,
  special_conditions_part: part,
  item_no: "2",
  base_clause_no: "1.5",
  title: "Priority of Documents",
  effect: "substitutes",
  effect_phrase: "GCC clause is replaced with",
  proposed_classification: "full_substitution",
  amendment_classification: null,
  text: `GCC clause is replaced with the Part ${part} order.`,
  page_start: 100,
  verified: false,
  record_revision: 0,
  ...over,
});

const view = (over: Record<string, unknown> = {}, clause: Record<string, unknown> = {}) => ({
  clause: {
    clause_uid: "uid-1.5",
    clause_no: "1.5",
    clause_title: "Priority of Documents",
    contract_section: "general_conditions",
    special_conditions_part: null,
    document_type: "GCC",
    page_start: 13,
    page_end: 13,
    confidence: "high",
    text: WORDING,
    cleaned_text: WORDING,
    record_revision: 3,
    is_current: true,
    disciplines: [],
    related_clause_nos: [],
    ...clause,
  },
  review_state: "extracted_unverified",
  original_extraction: null,
  document: { document_id: "doc", title: "KNPCC-05 Volume 2", page_count: 208 },
  source_pages: [{ page_number: 13, text: "Priority of 1.5 The documents forming the Contract ..." }],
  previous_clause: { clause_uid: "uid-1.4", clause_no: "1.4", record_revision: 0, text: "Earlier." },
  next_clause: { clause_uid: "uid-1.6", clause_no: "1.6", record_revision: 2, text: "Later." },
  amendments: [],
  effective_by_part: [],
  precedence: {
    profile: { contract_id: "primary", source_reference: "GCC Sub-Clause 1.5", entries: [1, 2, 3], confirmed: true },
    problem: null,
    this_clause_stands_at: { rank: 3, label: "(l)", name: "General Conditions of Contract" },
  },
  discipline_rules: [],
  history: [],
  permissions: { can_correct: true, can_review: true },
  ...over,
});

const type = (label: string | RegExp, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("ClauseReviewPanel", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    Object.values(toast).forEach((mock) => mock.mockReset());
    api.getClauseReview.mockResolvedValue(view());
    api.correctClause.mockResolvedValue({});
    api.reviewClause.mockResolvedValue({});
    api.classifySpecialConditionItem.mockResolvedValue({});
  });

  it("sets the immutable source beside the editable record", async () => {
    render(<ClauseReviewPanel clauseUid="uid-1.5" pdfUrl="blob:pdf" onClose={() => {}} />);
    expect(await screen.findByText("Contract Clause Review")).toBeInTheDocument();
    const source = screen.getByRole("region", { name: "Original PDF" });
    expect(within(source).getByText(/Immutable contractual source/)).toBeInTheDocument();
    expect(within(source).getByTitle("Source page of the contract PDF")).toHaveAttribute(
      "src",
      expect.stringContaining("blob:pdf#page=13"),
    );
    expect(within(source).getByText(/Priority of 1.5 The documents forming/)).toBeInTheDocument();
    expect(within(source).getByText(/Source: General Conditions \(GCC\), page 13/)).toBeInTheDocument();
    expect(screen.getByLabelText("Clause number")).toHaveValue("1.5");
    expect(screen.getByLabelText("Classification")).toHaveValue("general_conditions");
    expect(screen.getByLabelText("Corrected text")).toHaveValue(WORDING);
    expect(screen.getByText("Extracted, not verified")).toBeInTheDocument();
    expect(screen.getByText(/stands at \(l\) General Conditions of Contract, position 3 of 3/)).toBeInTheDocument();
    expect(screen.getByText("Every material correction returns the clause to the verification stage.")).toBeInTheDocument();
    expect(screen.getByText("Extracted")).toHaveAttribute("aria-current", "step");
  });

  it("sends only what was changed, with the reason and the revision it was made on", async () => {
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const save = await screen.findByRole("button", { name: "Save correction" });
    expect(save).toBeDisabled();
    type("Corrected text", `${WORDING} Corrected.`);
    type("Clause title", "Priority of Documents (corrected)");
    expect(save).toBeDisabled(); // no reason yet
    type("Reason", REASON);
    fireEvent.click(save);
    await waitFor(() =>
      expect(api.correctClause).toHaveBeenCalledWith("uid-1.5", {
        text: `${WORDING} Corrected.`,
        clause_title: "Priority of Documents (corrected)",
        reason: REASON,
        expected_revision: 3,
      }),
    );
    expect(toast.success).toHaveBeenCalledWith("Correction saved. The clause is back at the verification stage.");
  });

  it("shows a refusal, such as a record changed by someone else, and keeps the typed text", async () => {
    api.correctClause.mockRejectedValue(new Error("This record was changed by someone else after you opened it."));
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    await screen.findByText("Contract Clause Review");
    type("Corrected text", "Mine.");
    type("Reason", REASON);
    fireEvent.click(screen.getByRole("button", { name: "Save correction" }));
    await waitFor(() => expect(toast.error).toHaveBeenCalled());
    expect(screen.getByLabelText("Corrected text")).toHaveValue("Mine.");
  });

  it("keeps the first extraction on view once a clause has been corrected", async () => {
    api.getClauseReview.mockResolvedValue(
      view({
        review_state: "corrected_awaiting_verification",
        original_extraction: { text: "Priority of The documents forming Documents" },
        history: [
          {
            revision: 1,
            action: "corrected",
            material: true,
            reason: REASON,
            actor_label: "S Mandal",
            at: "2026-12-19T08:00:00",
            before: { text: "Priority of The documents forming Documents", verified_by: "user-1" },
            after: { text: WORDING, verified_by: null },
          },
        ],
      }),
    );
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    fireEvent.click(await screen.findByRole("button", { name: /Show the text as first extracted/ }));
    expect(screen.getByTestId("original-extraction")).toHaveTextContent("Priority of The documents forming Documents");
    expect(screen.getByText("Corrected")).toHaveAttribute("aria-current", "step");
    const history = screen.getByRole("region", { name: "Revision history" });
    expect(within(history).getByText(/1\. Corrected/)).toBeInTheDocument();
    expect(within(history).getByText(/by S Mandal on/)).toBeInTheDocument();
    expect(within(history).getByText(`Reason: ${REASON}`)).toBeInTheDocument();
  });

  it("lets a Super Admin verify first and authorise only a verified clause", async () => {
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const authorise = await screen.findByRole("button", { name: "Authorise for AI use" });
    type("Reason", REASON);
    expect(authorise).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Verify" }));
    await waitFor(() =>
      expect(api.reviewClause).toHaveBeenCalledWith("uid-1.5", {
        decision: "verify",
        reason: REASON,
        expected_revision: 3,
      }),
    );
  });

  it("does not offer to verify text that has been typed but not saved", async () => {
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    await screen.findByText("Contract Clause Review");
    type("Reason", REASON);
    type("Corrected text", "Unsaved.");
    expect(screen.getByRole("button", { name: "Verify" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Split at the cursor" })).toBeDisabled();
  });

  it("is read-only for someone who may neither correct nor review", async () => {
    api.getClauseReview.mockResolvedValue(view({ permissions: { can_correct: false, can_review: false } }));
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    expect(await screen.findByLabelText("Corrected text")).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Save correction" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Verify" })).not.toBeInTheDocument();
    expect(screen.getByText(/are a Super Admin's decisions/)).toBeInTheDocument();
  });

  it("moves wording to the next clause from the cursor, naming both revisions", async () => {
    api.moveClauseBoundary.mockResolvedValue({ clauses: [] });
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const text = (await screen.findByLabelText("Corrected text")) as HTMLTextAreaElement;
    type("Reason", REASON);
    text.setSelectionRange(14, 14);
    fireEvent.click(screen.getByRole("button", { name: /Text after the cursor belongs to 1.6/ }));
    await waitFor(() =>
      expect(api.moveClauseBoundary).toHaveBeenCalledWith({
        source_uid: "uid-1.5",
        target_uid: "uid-1.6",
        take: "end",
        split_at: 14,
        reason: REASON,
        expected_revisions: { "uid-1.5": 3, "uid-1.6": 2 },
      }),
    );
  });

  it("keeps each part's provision apart and asks for the express words before a full substitution", async () => {
    api.getClauseReview.mockResolvedValue(
      view({
        amendments: [item("1", { effect: "partially_modifies", proposed_classification: "partial_modification" }), item("2")],
        effective_by_part: [
          { special_conditions_part: "1", disciplines: ["civil"], status: "partially_modified", general_conditions_wording_applies: true, review_reasons: ["item 2 has not been verified"], items: ["2"] },
          { special_conditions_part: "2", disciplines: ["e&m"], status: "substituted", general_conditions_wording_applies: false, review_reasons: [], items: ["2"], effective_wording: "The Part 2 order." },
        ],
      }),
    );
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const one = await screen.findByTestId("effective-part-1");
    const two = screen.getByTestId("effective-part-2");
    expect(one).toHaveTextContent("SCC Part 1 (civil): partially modified");
    expect(one).toHaveTextContent("Needs review: item 2 has not been verified.");
    expect(two).toHaveTextContent("The General Conditions wording does not apply under this part.");
    expect(two).toHaveTextContent("The Part 2 order.");

    const partTwo = screen.getByTestId("amendment-doc:scc:2:2");
    expect(within(partTwo).getByText(/Proposed from the wording: Full substitution/)).toBeInTheDocument();
    expect(within(partTwo).getByLabelText("Express words of item 2")).toHaveValue("GCC clause is replaced with");
    const partOne = screen.getByTestId("amendment-doc:scc:1:2");
    expect(within(partOne).queryByLabelText("Express words of item 2")).not.toBeInTheDocument();

    fireEvent.change(within(partOne).getByLabelText("Extent affected by item 2"), { target: { value: "paragraph" } });
    fireEvent.change(within(partOne).getByLabelText("Place affected by item 2"), { target: { value: "first paragraph" } });
    fireEvent.change(within(partOne).getByLabelText("Disciplines of item 2"), { target: { value: "Civil" } });
    fireEvent.change(within(partOne).getByLabelText("Reason for item 2"), { target: { value: REASON } });
    fireEvent.click(within(partOne).getByRole("button", { name: "Save and verify classification" }));
    await waitFor(() =>
      expect(api.classifySpecialConditionItem).toHaveBeenCalledWith(
        expect.objectContaining({
          modification_id: "doc:scc:1:2",
          classification: "partial_modification",
          targets: [{ base_clause_no: "1.5", scope: "paragraph", locator: "first paragraph", affected_text: "" }],
          disciplines: ["civil"],
          verified: true,
          expected_revision: 0,
        }),
      ),
    );
  });

  it("records an undecided provision as needing contractual review, never as verified", async () => {
    api.getClauseReview.mockResolvedValue(view({ amendments: [item("1")] }));
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const editor = await screen.findByTestId("amendment-doc:scc:1:2");
    fireEvent.change(within(editor).getByLabelText("Classification of item 2"), {
      target: { value: "applicability_requires_review" },
    });
    fireEvent.change(within(editor).getByLabelText("Reason for item 2"), { target: { value: REASON } });
    fireEvent.click(within(editor).getByRole("button", { name: "Record as needing review" }));
    await waitFor(() =>
      expect(api.classifySpecialConditionItem).toHaveBeenCalledWith(
        expect.objectContaining({ classification: "applicability_requires_review", verified: false }),
      ),
    );
  });

  it("divides an item holding two provisions at the cursor and notes a misprint without changing wording", async () => {
    api.getClauseReview.mockResolvedValue(view({ amendments: [item("1")] }));
    api.splitSpecialConditionItem.mockResolvedValue({});
    api.correctSpecialConditionItem.mockResolvedValue({});
    render(<ClauseReviewPanel clauseUid="uid-1.5" onClose={() => {}} />);
    const editor = await screen.findByTestId("amendment-doc:scc:1:2");
    fireEvent.change(within(editor).getByLabelText("Reason for item 2"), { target: { value: REASON } });
    fireEvent.change(within(editor).getByLabelText("Note on the printed source of item 2"), {
      target: { value: "Printed 'Cement' for 'Steel'" },
    });
    fireEvent.click(within(editor).getByRole("button", { name: "Save note" }));
    await waitFor(() =>
      expect(api.correctSpecialConditionItem).toHaveBeenCalledWith({
        modification_id: "doc:scc:1:2",
        reason: REASON,
        expected_revision: 0,
        source_note: "Printed 'Cement' for 'Steel'",
      }),
    );

    fireEvent.click(within(editor).getByRole("button", { name: "Correct this wording" }));
    const wording = within(editor).getByLabelText("Wording of item 2") as HTMLTextAreaElement;
    wording.setSelectionRange(11, 11);
    fireEvent.change(within(editor).getByLabelText("Reason for item 2"), { target: { value: REASON } });
    fireEvent.change(within(editor).getByLabelText("Number of the second provision of item 2"), {
      target: { value: "2(b)" },
    });
    fireEvent.click(within(editor).getByRole("button", { name: "Split at the cursor" }));
    await waitFor(() =>
      expect(api.splitSpecialConditionItem).toHaveBeenCalledWith({
        modification_id: "doc:scc:1:2",
        split_at: 11,
        new_item_no: "2(b)",
        reason: REASON,
        expected_revision: 0,
      }),
    );
  });
});

describe("clause review formatting", () => {
  it("reads lists and places a state on the workflow strip", () => {
    expect(parseList("Civil, e&m; civil\n TVS", true)).toEqual(["civil", "e&m", "tvs"]);
    expect(workflowStage("extracted_unverified", false)).toBe(0);
    expect(workflowStage("corrected_awaiting_verification", true)).toBe(1);
    expect(workflowStage("verified", true)).toBe(2);
    expect(workflowStage("approved_for_ai", false)).toBe(3);
    expect(workflowStage("correction_required", true)).toBe(0);
  });
});
