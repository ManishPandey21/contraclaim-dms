import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const decisionsApi = vi.hoisted(() => ({
  listDecisionDocuments: vi.fn(),
  listDecisionProposals: vi.fn(),
  listDecisionPassages: vi.fn(),
  listPassageCandidates: vi.fn(),
  listLinkTargets: vi.fn(),
  classifyDecisionDocument: vi.fn(),
  confirmDecisionProposal: vi.fn(),
  dismissDecisionProposal: vi.fn(),
  verifyDecisionSource: vi.fn(),
  withdrawDecisionDocument: vi.fn(),
  recordDecisionCharacter: vi.fn(),
  recordSubsequentDecision: vi.fn(),
  recordDecisionPassage: vi.fn(),
  verifyDecisionPassage: vi.fn(),
  rejectDecisionPassage: vi.fn(),
  withdrawDecisionPassage: vi.fn(),
  correctDecisionPassage: vi.fn(),
  linkDecisionPassage: vi.fn(),
  unlinkDecisionPassage: vi.fn(),
}));
const documentsApi = vi.hoisted(() => ({ listDocuments: vi.fn() }));
const toastApi = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));

vi.mock("@/services/decision-documents-api", () => decisionsApi);
vi.mock("@/services/documents-api", () => documentsApi);
vi.mock("sonner", () => ({ toast: toastApi }));

import DecisionDocumentsPage from "../DecisionDocumentsPage";

const decision = (overrides: Record<string, unknown> = {}) => ({
  decision_id: "d1", document_id: "doc-award", kind: "arbitral_award", kind_label: "Arbitral award",
  status: "source_verified", issuing_authority: "Arbitral Tribunal", case_reference: "ARB/12/2025",
  parties: ["Contractor", "Employer"], decision_date: "2026-11-20", finality: "final", binding: "binding",
  legal_status: "in_force", reliance_eligible: true, subsequent: [], ...overrides,
});
const standing = (overrides: Record<string, unknown> = {}) => ({
  kind: "tribunal_or_court_finding", label: "Tribunal or court finding", is_finding: true,
  attributed_to: "Arbitral Tribunal", source_verified: true, passage_verified: true, ai_reliance: true, cautions: [],
  ...overrides,
});
const passage = (overrides: Record<string, unknown> = {}) => ({
  finding_id: "f1", decision_id: "d1", document_id: "doc-award", passage_kind: "finding", passage_kind_label: "Finding",
  status: "verified", text: "The Employer gave access to the Site 140 days late.", page_start: 41, page_end: 41,
  paragraph: "212", revision: 1, links: [], standing: standing(), ...overrides,
});

const show = () => render(<MemoryRouter><DecisionDocumentsPage /></MemoryRouter>);
const open = async () => {
  show();
  fireEvent.click(await screen.findByRole("button", { name: "Open" }));
  return screen.findByRole("region", { name: "Selected decision" });
};

beforeEach(() => {
  vi.clearAllMocks();
  decisionsApi.listDecisionDocuments.mockResolvedValue([decision()]);
  decisionsApi.listDecisionProposals.mockResolvedValue([]);
  decisionsApi.listDecisionPassages.mockResolvedValue([passage()]);
});

describe("DecisionDocumentsPage", () => {
  it("shows a verified finding as the authority's, with the standing the server computed", async () => {
    const region = await open();
    const item = await within(region).findByTestId("passage-f1");
    expect(within(item).getByText("Tribunal or court finding")).toBeInTheDocument();
    expect(within(item).getByText(/Attributed to Arbitral Tribunal\./)).toBeInTheDocument();
    expect(within(item).getByText(/May be relied on by the AI\./)).toBeInTheDocument();
    // A verified passage is not offered for verification again.
    expect(within(item).queryByRole("button", { name: "Verify" })).not.toBeInTheDocument();
  });

  it("shows a recited submission as the party's position and never as a finding", async () => {
    decisionsApi.listDecisionPassages.mockResolvedValue([
      passage({
        passage_kind: "party_submission", passage_kind_label: "Party submission",
        standing: standing({ kind: "party_position", label: "Party's position (recited)", is_finding: false,
          attributed_to: "Contractor", ai_reliance: false, cautions: ["under_challenge"] }),
      }),
    ]);
    const region = await open();
    const item = await within(region).findByTestId("passage-f1");
    expect(within(item).getByText("Party's position (recited)")).toBeInTheDocument();
    expect(within(item).getByText(/Attributed to Contractor\./)).toBeInTheDocument();
    expect(within(item).getByText(/Not relied on by the AI\./)).toBeInTheDocument();
    expect(within(item).getByText("The decision is under challenge.")).toBeInTheDocument();
  });

  it("offers no control that sets a standing or marks anything established", async () => {
    const region = await open();
    await within(region).findByTestId("passage-f1");
    for (const name of [/establish/i, /mark as finding/i, /set standing/i, /rely/i]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("does not offer recording a passage until the source is verified", async () => {
    decisionsApi.listDecisionDocuments.mockResolvedValue([decision({ status: "classified_unverified", reliance_eligible: false })]);
    decisionsApi.listDecisionPassages.mockResolvedValue([]);
    const region = await open();
    expect(within(region).queryByRole("button", { name: "Record a passage" })).not.toBeInTheDocument();
    expect(within(region).getByText(/once the source is verified/)).toBeInTheDocument();
    expect(within(region).getByRole("button", { name: "Verify the source" })).toBeInTheDocument();
  });

  it("sends a verification with its note and reloads", async () => {
    decisionsApi.listDecisionPassages.mockResolvedValue([
      passage({ status: "recorded_unverified", standing: standing({ kind: "unverified_reading", label: "Unverified reading", is_finding: false, passage_verified: false, ai_reliance: false }) }),
    ]);
    decisionsApi.verifyDecisionPassage.mockResolvedValue(passage());
    const region = await open();
    fireEvent.click(await within(region).findByRole("button", { name: "Verify" }));
    const dialog = await screen.findByRole("dialog");
    const confirm = within(dialog).getByRole("button", { name: "Verify passage" });
    expect(confirm).toBeDisabled(); // a note is required
    fireEvent.change(within(dialog).getByLabelText(/Note/), { target: { value: "Compared with page 41 of the award" } });
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(decisionsApi.verifyDecisionPassage).toHaveBeenCalledWith("f1", "Compared with page 41 of the award"));
    await waitFor(() => expect(decisionsApi.listDecisionPassages).toHaveBeenCalledTimes(2));
    expect(toastApi.success).toHaveBeenCalledWith("Passage verified.");
  });

  it("shows the server's refusal in the dialog as it was given", async () => {
    decisionsApi.listDecisionPassages.mockResolvedValue([passage({ status: "recorded_unverified" })]);
    decisionsApi.verifyDecisionPassage.mockRejectedValue({
      response: { status: 409, data: { detail: "The person who recorded a passage cannot verify it" } },
    });
    const region = await open();
    fireEvent.click(await within(region).findByRole("button", { name: "Verify" }));
    const dialog = await screen.findByRole("dialog");
    fireEvent.change(within(dialog).getByLabelText(/Note/), { target: { value: "Compared with page 41 of the award" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Verify passage" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("The person who recorded a passage cannot verify it");
    expect(toastApi.success).not.toHaveBeenCalled();
  });

  it("lists a system proposal as having no standing and confirms it only with the decision's particulars", async () => {
    decisionsApi.listDecisionDocuments.mockResolvedValue([]);
    decisionsApi.listDecisionProposals.mockResolvedValue([
      { proposal_id: "p1", document_id: "doc-letter", kind: "engineers_determination", status: "proposed",
        signals: [{ rule: "issues_determination", excerpt: "the Engineer hereby determines" }] },
    ]);
    decisionsApi.confirmDecisionProposal.mockResolvedValue(decision({ kind: "engineers_determination" }));
    show();
    const region = await screen.findByRole("region", { name: "Proposed by the system" });
    expect(within(region).getByText(/has no standing until an authorised administrator confirms it/)).toBeInTheDocument();
    fireEvent.click(within(region).getByRole("button", { name: "Confirm" }));
    const dialog = await screen.findByRole("dialog");
    const confirm = within(dialog).getByRole("button", { name: "Confirm" });
    expect(confirm).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText(/Issuing tribunal/), { target: { value: "The Engineer" } });
    fireEvent.change(within(dialog).getByLabelText(/reference/), { target: { value: "ENG/DET/14" } });
    fireEvent.change(within(dialog).getByLabelText(/Parties/), { target: { value: "Contractor\nEmployer" } });
    fireEvent.change(within(dialog).getByLabelText(/Date of the decision/), { target: { value: "2026-10-02" } });
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: "Determination under Sub-Clause 3.5" } });
    fireEvent.click(confirm);
    await waitFor(() => expect(decisionsApi.confirmDecisionProposal).toHaveBeenCalledWith("p1", {
      issuing_authority: "The Engineer", case_reference: "ENG/DET/14", parties: ["Contractor", "Employer"],
      decision_date: "2026-10-02", finality: "not_stated", binding: "not_stated",
      reason: "Determination under Sub-Clause 3.5",
    }));
  });

  it("offers system proposals as unrecorded suggestions and records one only after a person reviews it", async () => {
    decisionsApi.listDecisionPassages.mockResolvedValue([]);
    decisionsApi.listPassageCandidates.mockResolvedValue({
      decision_id: "d1", detector: "decision_passages.v1", unavailable: null,
      candidates: [{ passage_kind: "party_submission", text: "The Claimant submits that access was given 140 days late.",
        page_start: 40, paragraph: "210", attributed_to: "Claimant",
        proposal: { detector: "decision_passages.v1", rule: "recites_a_party" } }],
    });
    decisionsApi.recordDecisionPassage.mockResolvedValue(passage({ status: "recorded_unverified" }));
    const region = await open();
    fireEvent.click(within(region).getByRole("button", { name: /Propose passages from the document/ }));
    const group = await within(region).findByRole("group", { name: "Proposed passages" });
    expect(within(group).getByText(/A proposal is not a record and has no standing/)).toBeInTheDocument();
    expect(decisionsApi.recordDecisionPassage).not.toHaveBeenCalled();
    fireEvent.click(within(group).getByRole("button", { name: "Review and record" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText("Kind of passage")).toHaveValue("party_submission");
    fireEvent.click(within(dialog).getByRole("button", { name: "Record passage" }));
    await waitFor(() => expect(decisionsApi.recordDecisionPassage).toHaveBeenCalledWith("d1", expect.objectContaining({
      passage_kind: "party_submission", page_start: 40, paragraph: "210", attributed_to: "Claimant",
      proposal: { detector: "decision_passages.v1", rule: "recites_a_party" },
    })));
    await waitFor(() => expect(within(group).queryByRole("button", { name: "Review and record" })).not.toBeInTheDocument());
  });

  it("shows a failed load as an error and never as an empty list", async () => {
    decisionsApi.listDecisionDocuments.mockRejectedValue({
      response: { status: 400, data: { detail: { code: "selection_required", message: "Select a project" } } },
    });
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("Select a project in the navbar");
    expect(screen.queryByText(/No decision document has been classified/)).not.toBeInTheDocument();
  });

  it("says so when nothing has been classified", async () => {
    decisionsApi.listDecisionDocuments.mockResolvedValue([]);
    show();
    expect(await screen.findByText("No decision document has been classified for this project.")).toBeInTheDocument();
  });

  it("links a passage to a record chosen from the project's own records, not a typed identifier", async () => {
    decisionsApi.listLinkTargets.mockResolvedValue([
      { target_id: "doc-7", index: 1, label: "Reserve cost", detail: "Key Reply Point 2 of KNP/ENG/114" },
    ]);
    decisionsApi.linkDecisionPassage.mockResolvedValue(passage());
    const region = await open();
    fireEvent.click(await within(region).findByRole("button", { name: "Link" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).queryByLabelText(/Identifier/)).not.toBeInTheDocument();
    expect(within(dialog).getByText("Choose what it is linked to first.")).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Linked to"), { target: { value: "key_reply_point" } });
    fireEvent.change(within(dialog).getByLabelText("The record"), { target: { value: "reserve" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Find" }));
    await waitFor(() => expect(decisionsApi.listLinkTargets).toHaveBeenCalledWith("f1", "key_reply_point", "reserve"));
    const add = within(dialog).getByRole("button", { name: "Add link" });
    fireEvent.change(within(dialog).getByLabelText(/Where the decision refers to it/), { target: { value: "Paragraph 212 refers to it" } });
    expect(add).toBeDisabled(); // nothing chosen yet
    fireEvent.click(await within(dialog).findByRole("button", { name: /Reserve cost/ }));
    expect(within(dialog).getByText("Reserve cost · Key Reply Point 2 of KNP/ENG/114")).toBeInTheDocument();
    fireEvent.click(add);
    await waitFor(() => expect(decisionsApi.linkDecisionPassage).toHaveBeenCalledWith("f1", {
      target_type: "key_reply_point", target_id: "doc-7", index: 1, note: "Paragraph 212 refers to it",
    }));
  });

  it("shows a stayed decision as kept but not relied on", async () => {
    decisionsApi.listDecisionDocuments.mockResolvedValue([
      decision({ legal_status: "stayed", reliance_eligible: false,
        subsequent: [{ by_decision_id: "d2", effect: "stayed", note: "paragraph 12" }] }),
      decision({ decision_id: "d2", kind: "court_order", kind_label: "Court order", case_reference: "OMP/77" }),
    ]);
    decisionsApi.listDecisionPassages.mockResolvedValue([]);
    show();
    const rows = await screen.findAllByRole("row");
    const stayed = rows.find((row) => within(row).queryByText("ARB/12/2025"))!;
    expect(within(stayed).getByText("Stayed")).toBeInTheDocument();
    expect(within(stayed).getByText("Not relied on")).toBeInTheDocument();
    fireEvent.click(within(stayed).getByRole("button", { name: "Open" }));
    const region = await screen.findByRole("region", { name: "Selected decision" });
    expect(within(region).getByText(/Stayed by Court order, OMP\/77: paragraph 12/)).toBeInTheDocument();
  });

  it("classifies a document found by search", async () => {
    decisionsApi.listDecisionDocuments.mockResolvedValue([]);
    documentsApi.listDocuments.mockResolvedValue({ documents: [{ _id: "doc-9", letterNo: "AWARD-1", subject: "Final Award" }] });
    decisionsApi.classifyDecisionDocument.mockResolvedValue(decision());
    show();
    fireEvent.change(await screen.findByLabelText("Search documents"), { target: { value: "award" } });
    fireEvent.click(screen.getByRole("button", { name: "Search" }));
    fireEvent.click(await screen.findByRole("button", { name: "Classify" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText(/it does not say it is authentic/)).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("Kind of decision"), { target: { value: "arbitral_award" } });
    fireEvent.change(within(dialog).getByLabelText(/Issuing tribunal/), { target: { value: "Arbitral Tribunal" } });
    fireEvent.change(within(dialog).getByLabelText(/reference/), { target: { value: "ARB/12/2025" } });
    fireEvent.change(within(dialog).getByLabelText(/Parties/), { target: { value: "Contractor\nEmployer" } });
    fireEvent.change(within(dialog).getByLabelText(/Date of the decision/), { target: { value: "2026-11-20" } });
    fireEvent.change(within(dialog).getByLabelText(/Reason/), { target: { value: "Final award received from the tribunal" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Classify" }));
    await waitFor(() => expect(decisionsApi.classifyDecisionDocument).toHaveBeenCalledWith(
      expect.objectContaining({ document_id: "doc-9", kind: "arbitral_award", parties: ["Contractor", "Employer"] })));
  });
});
