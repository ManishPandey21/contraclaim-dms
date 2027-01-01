import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const partiesApi = vi.hoisted(() => ({
  listContractualParties: vi.fn(),
  registerContractualParty: vi.fn(),
  changeContractualParty: vi.fn(),
  mergeContractualParty: vi.fn(),
  previewPartyReconciliation: vi.fn(),
  applyPartyReconciliation: vi.fn(),
  confirmDocumentParty: vi.fn(),
}));
const toastApi = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));

vi.mock("@/services/contractual-parties-api", async (original) => ({
  ...(await original<typeof import("@/services/contractual-parties-api")>()),
  ...partiesApi,
}));
vi.mock("sonner", () => ({ toast: toastApi }));

import { ContractualPartiesSection } from "../ContractualPartiesSection";

// Every name is invented for the test.
const SCOPE = { organization_id: "org-1", project_id: "proj-1" };
const party = (overrides: Record<string, unknown> = {}) => ({
  party_key: "northbank-jv", party_label: "Northbank-Riverside JV", party_role: "contractor", short_name: "NB-RS JV",
  abbreviation: "NRJV", aliases: ["Northbank-Riverside JV", "Northbank Riverside Joint Venture"], email_domains: [],
  appointments: [], representatives: [{ representative_id: "r1", name: "A. Example", designation: "Project Director",
    document_ids: [], active: true }],
  active: true, names: [], review_state: "reviewed", roles_in_force_today: [], ...overrides,
});
const consultant = party({
  party_key: "alpine-delta", party_label: "Alpine-Delta JV", party_role: "general_consultant", short_name: null,
  abbreviation: null, aliases: ["Alpine-Delta JV"], representatives: [],
  appointments: [{ appointment_id: "a1", role: "engineers_representative", effective_from: "2025-06-01", effective_to: null,
    authority: "Sub-Clause 3.2 delegation", document_ids: [], active: true }],
});
const group = (overrides: Record<string, unknown> = {}) => ({
  side: "sender", normalised: "northbank riverslde jv", state: "proposed", party_key: null, party_label: null,
  party_role: "unidentified", method: "close_spelling", score: 0.96, flags: [],
  candidates: [{ party_key: "northbank-jv", party_label: "Northbank-Riverside JV", party_role: "contractor", score: 0.96, method: "close_spelling" }],
  as_written: [{ text: "Northbank-Riverslde JV", letters: 3 }], letters: 3, example_document_ids: ["doc-9"], ...overrides,
});
const preview = (overrides: Record<string, unknown> = {}) => ({
  registered_parties: 2, letters: 10, letters_that_would_change: 10,
  sides_by_state: { matched: 12, confirmed: 0, proposed: 3, unresolved: 5 },
  mappings: [group({ state: "matched", party_key: "northbank-jv", party_label: "Northbank-Riverside JV", party_role: "contractor",
    candidates: [], as_written: [{ text: "M/s Northbank Riverside JV", letters: 12 }], letters: 12, normalised: "northbank riverside jv" })],
  proposed_for_confirmation: [group()],
  unresolved: [group({ state: "unresolved", candidates: [], normalised: "employer", as_written: [{ text: "The Employer", letters: 5 }], letters: 5 })],
  fingerprint: "f".repeat(64), note: "", ...overrides,
});
const show = (canManage = true) =>
  render(<ContractualPartiesSection organizationId="org-1" projectId="proj-1" canManage={canManage} />);

beforeEach(() => {
  vi.clearAllMocks();
  partiesApi.listContractualParties.mockResolvedValue({ items: [party(), consultant], total: 2, note: "" });
  partiesApi.previewPartyReconciliation.mockResolvedValue(preview());
});

describe("ContractualPartiesSection", () => {
  it("lists each party of the project with its role, appointments, names and representatives", async () => {
    show();
    const row = await screen.findByTestId("contractual-party-northbank-jv");
    expect(partiesApi.listContractualParties).toHaveBeenCalledWith(SCOPE);
    expect(within(row).getByText("Contractor")).toBeInTheDocument();
    expect(within(row).getByText("Northbank Riverside Joint Venture")).toBeInTheDocument();
    expect(within(row).getByText("A. Example, Project Director")).toBeInTheDocument();
    const gc = screen.getByTestId("contractual-party-alpine-delta");
    expect(within(gc).getByText("General Consultant")).toBeInTheDocument();
    expect(within(gc).getByText("Engineer's Representative, 2025-06-01 to open")).toBeInTheDocument();
  });

  it("registers a party with all the roles on offer and a reason, and has no field for an account or a side", async () => {
    partiesApi.registerContractualParty.mockResolvedValue(party());
    show();
    await screen.findByTestId("contractual-party-northbank-jv");
    fireEvent.click(screen.getByRole("button", { name: /add party/i }));
    const roles = within(screen.getByLabelText("Contractual role")).getAllByRole("option").map((item) => item.textContent);
    expect(roles).toEqual(expect.arrayContaining(["Employer", "Contractor", "Engineer", "Engineer's Representative",
      "General Consultant", "Project Management Consultant", "Subcontractor", "Designer / DDC", "Other contractual participant"]));
    for (const name of [/user account/i, /rbac/i, /represented party/i]) {
      expect(screen.queryByLabelText(name)).not.toBeInTheDocument();
    }
    const save = screen.getByRole("button", { name: "Register party" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Official organisation name"), { target: { value: "State Metro Rail Corporation" } });
    fireEvent.change(screen.getByLabelText("Contractual role"), { target: { value: "employer" } });
    fireEvent.change(screen.getByLabelText(/Alternative names/), { target: { value: "SMRC\n State Metro \n" } });
    fireEvent.change(screen.getByLabelText(/Official email domains/), { target: { value: "smrc.example" } });
    fireEvent.click(screen.getByRole("button", { name: /add appointment/i }));
    fireEvent.change(screen.getByLabelText("Effective from"), { target: { value: "2024-01-01" } });
    expect(save).toBeDisabled();   // no reason yet
    fireEvent.change(screen.getByLabelText(/Reason for this entry/), { target: { value: "As named in the Contract Agreement" } });
    fireEvent.click(save);
    await waitFor(() => expect(partiesApi.registerContractualParty).toHaveBeenCalled());
    const [scope, body] = partiesApi.registerContractualParty.mock.calls[0];
    expect(scope).toEqual(SCOPE);
    expect(body).toMatchObject({
      party_label: "State Metro Rail Corporation", party_role: "employer", aliases: ["SMRC", "State Metro"],
      email_domains: ["smrc.example"], active: true, reason: "As named in the Contract Agreement",
    });
    expect(body.appointments[0]).toMatchObject({ role: "engineers_representative", effective_from: "2024-01-01", effective_to: null });
    expect(Object.keys(body)).not.toEqual(expect.arrayContaining(["user_id", "represented_party"]));
  });

  it("shows the server's refusal when a name already belongs to another party", async () => {
    partiesApi.changeContractualParty.mockRejectedValue({ response: { status: 409, data: { detail: "'Alpine-Delta JV' already answers to 'general consultant'. Merge the two records if they are the same party." } } });
    show();
    const row = await screen.findByTestId("contractual-party-northbank-jv");
    fireEvent.click(within(row).getByRole("button", { name: "Edit" }));
    fireEvent.change(screen.getByLabelText(/Reason for this entry/), { target: { value: "Adding a spelling from the letterhead" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("already answers to");
    expect(partiesApi.changeContractualParty.mock.calls[0][1]).toBe("northbank-jv");
  });

  it("previews without writing, then applies exactly that preview with a reason", async () => {
    partiesApi.applyPartyReconciliation.mockResolvedValue({ letters: 10, letters_written: 10 });
    show();
    await screen.findByTestId("contractual-party-northbank-jv");
    expect(screen.queryByTestId("party-reconciliation-preview")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /preview matching/i }));
    const panel = await screen.findByTestId("party-reconciliation-preview");
    expect(within(panel).getByText(/Needing\s+confirmation: 3/)).toBeInTheDocument();
    expect(within(panel).getByText("Northbank-Riverslde JV (3)")).toBeInTheDocument();
    expect(within(panel).getByText("Northbank-Riverside JV (96%)")).toBeInTheDocument();
    expect(within(panel).getByText("The Employer (5)")).toBeInTheDocument();
    expect(partiesApi.applyPartyReconciliation).not.toHaveBeenCalled();
    fireEvent.click(within(panel).getByRole("button", { name: "Apply to 10 letters" }));
    fireEvent.change(screen.getByLabelText(/Reason \(at least/), { target: { value: "Preview checked by the contracts manager" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(partiesApi.applyPartyReconciliation).toHaveBeenCalledWith(SCOPE, {
      fingerprint: "f".repeat(64), reason: "Preview checked by the contracts manager" }));
  });

  it("lets a person confirm a close spelling and keep it as a name of the party", async () => {
    partiesApi.confirmDocumentParty.mockResolvedValue({ alias_saved: true, letters_identified_again: 2 });
    show();
    await screen.findByTestId("contractual-party-northbank-jv");
    fireEvent.click(screen.getByRole("button", { name: /preview matching/i }));
    const panel = await screen.findByTestId("party-reconciliation-preview");
    fireEvent.click(within(panel).getAllByRole("button", { name: "Confirm party" })[0]);
    expect(screen.getByLabelText("The party")).toHaveValue("northbank-jv");
    // Keeping the spelling is a choice the person makes; it is off until ticked.
    const keep = screen.getByRole("checkbox");
    expect(keep).not.toBeChecked();
    fireEvent.click(keep);
    fireEvent.change(screen.getByLabelText(/Reason \(at least/), { target: { value: "Scan damage, same letterhead" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(partiesApi.confirmDocumentParty).toHaveBeenCalledWith(SCOPE, "doc-9", {
      side: "sender", party_key: "northbank-jv", save_as_alias: true, reason: "Scan damage, same letterhead", capacity: null }));
  });

  it("lets a person choose the letter and the capacity a party with two roles wrote it in", async () => {
    partiesApi.confirmDocumentParty.mockResolvedValue({ alias_saved: false, letters_identified_again: 0 });
    partiesApi.previewPartyReconciliation.mockResolvedValue(preview({
      mappings: [group({ state: "matched", party_key: "alpine-delta", party_label: "Alpine-Delta JV", party_role: "general_consultant",
        candidates: [], flags: ["several_roles_held"], as_written: [{ text: "Alpine-Delta JV", letters: 2 }], letters: 2,
        normalised: "alpine delta jv", example_document_ids: ["doc-1", "doc-2"],
        letters_sample: [{ document_id: "doc-1", letter_no: "AD/61", date: "2026-03-15" },
          { document_id: "doc-2", letter_no: "AD/62", date: "2026-03-18" }] })],
      proposed_for_confirmation: [], unresolved: [],
    }));
    show();
    await screen.findByTestId("contractual-party-northbank-jv");
    fireEvent.click(screen.getByRole("button", { name: /preview matching/i }));
    const panel = await screen.findByTestId("party-reconciliation-preview");
    fireEvent.click(within(panel).getByRole("button", { name: "Set for a letter" }));
    // A name already registered is not offered for saving again.
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    // A party with one role is not asked for a capacity.
    expect(screen.queryByLabelText("Capacity on this letter")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("The party"), { target: { value: "alpine-delta" } });
    fireEvent.change(screen.getByLabelText("Letter"), { target: { value: "doc-2" } });
    expect(within(screen.getByLabelText("Letter")).getByText("AD/62, 2026-03-18")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Capacity on this letter"), { target: { value: "engineers_representative" } });
    fireEvent.change(screen.getByLabelText(/Reason \(at least/), { target: { value: "Signed under the delegation" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    await waitFor(() => expect(partiesApi.confirmDocumentParty).toHaveBeenCalledWith(SCOPE, "doc-2", {
      side: "sender", party_key: "alpine-delta", save_as_alias: false, reason: "Signed under the delegation",
      capacity: "engineers_representative" }));
  });

  it("merges one entry into another and offers no change to an account that may not manage", async () => {
    partiesApi.mergeContractualParty.mockResolvedValue(party());
    const first = show();
    const row = await screen.findByTestId("contractual-party-alpine-delta");
    fireEvent.click(within(row).getByRole("button", { name: /merge into/i }));
    expect(within(screen.getByLabelText("The party it is")).getAllByRole("option")).toHaveLength(1);
    fireEvent.change(screen.getByLabelText(/Reason \(at least/), { target: { value: "Same party under two spellings" } });
    fireEvent.click(screen.getByRole("button", { name: "Merge" }));
    await waitFor(() => expect(partiesApi.mergeContractualParty).toHaveBeenCalledWith(SCOPE, "alpine-delta", {
      into_party_key: "northbank-jv", reason: "Same party under two spellings" }));
    first.unmount();
    show(false);
    await screen.findByTestId("contractual-party-northbank-jv");
    for (const name of [/add party/i, "Edit", /merge into/i]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("says so when the list cannot be read", async () => {
    partiesApi.listContractualParties.mockRejectedValue({ response: { status: 403, data: { detail: "Not authorized: scope_denied" } } });
    show();
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    expect(screen.queryByText(/No contractual party is registered/)).not.toBeInTheDocument();
  });
});
