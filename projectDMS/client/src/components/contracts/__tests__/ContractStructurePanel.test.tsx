import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

const api = vi.hoisted(() => ({
  getContractStructure: vi.fn(),
  getPrecedenceProfile: vi.fn(),
  proposeContractStructure: vi.fn(),
  confirmContractStructure: vi.fn(),
  verifySpecialConditionItem: vi.fn(),
  savePrecedenceProfile: vi.fn(),
  rebuildGeneralConditions: vi.fn(),
}));

vi.mock("@/services/contracts-api", () => api);
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import ContractStructurePanel from "../ContractStructurePanel";
import { sectionLabel, textToEntries } from "../contract-structure-format";

const REASON = "Checked against the printed volume";
const sections = [
  { kind: "general_conditions", page_start: 7, page_end: 95, heading: "GENERAL CONDITIONS OF CONTRACT" },
  { kind: "special_conditions", part: "1", page_start: 99, page_end: 122, heading: "Special Conditions" },
];
const item = (verified: boolean) => ({
  modification_id: "doc:scc:1:21",
  special_conditions_part: "1",
  item_no: "21",
  base_clause_no: "8.5",
  title: "Liquidated Damages for Delay",
  effect: "partially_modifies",
  page_start: 112,
  verified,
});

const view = (status: "proposed" | "confirmed" | null, items: unknown[] = []) => ({
  document_id: "doc",
  structure:
    status === null ? null : { status, page_count: 208, sections, item_numbers_not_found: { "1": [26, 27] } },
  special_condition_items: items,
  clause_records_by_section: {},
});

describe("ContractStructurePanel", () => {
  beforeEach(() => {
    Object.values(api).forEach((mock) => mock.mockReset());
    api.getPrecedenceProfile.mockResolvedValue(null);
    api.confirmContractStructure.mockResolvedValue({});
    api.verifySpecialConditionItem.mockResolvedValue({});
    api.savePrecedenceProfile.mockResolvedValue({});
  });

  it("offers to read the structure and says a proposal changes nothing", async () => {
    api.getContractStructure.mockResolvedValue(view(null));
    api.proposeContractStructure.mockResolvedValue({});
    render(<ContractStructurePanel documentId="doc" />);
    fireEvent.click(await screen.findByRole("button", { name: /Read the document's structure/ }));
    await waitFor(() => expect(api.proposeContractStructure).toHaveBeenCalledWith("doc"));
    expect(api.confirmContractStructure).not.toHaveBeenCalled();
  });

  it("confirms the corrected page ranges only with a reason, and reports item numbers not found", async () => {
    api.getContractStructure.mockResolvedValue(view("proposed"));
    render(<ContractStructurePanel documentId="doc" />);
    const confirm = (await screen.findByRole("button", { name: "Confirm structure" })) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    expect(screen.getByText(/no heading was found for item 26, 27/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Last page of section 1"), { target: { value: "96" } });
    fireEvent.change(screen.getByLabelText("Reason for this decision"), { target: { value: REASON } });
    fireEvent.click(confirm);
    await waitFor(() => expect(api.confirmContractStructure).toHaveBeenCalledTimes(1));
    const [documentId, reason, sent] = api.confirmContractStructure.mock.calls[0];
    expect(documentId).toBe("doc");
    expect(reason).toBe(REASON);
    expect(sent[0].page_end).toBe(96);
    expect(sent[1].part).toBe("1");
  });

  it("verifies an item with the effect the person chose", async () => {
    api.getContractStructure.mockResolvedValue(view("confirmed", [item(false)]));
    render(<ContractStructurePanel documentId="doc" />);
    const verify = (await screen.findByRole("button", { name: "Verify" })) as HTMLButtonElement;
    expect(verify.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason for this decision"), { target: { value: REASON } });
    fireEvent.change(screen.getByLabelText("Effect of Part 1 item 21"), { target: { value: "substitutes" } });
    fireEvent.click(verify);
    await waitFor(() =>
      expect(api.verifySpecialConditionItem).toHaveBeenCalledWith({
        modification_id: "doc:scc:1:21",
        reason: REASON,
        effect: "substitutes",
      }),
    );
  });

  it("shows a verified item as verified, with no verify action", async () => {
    api.getContractStructure.mockResolvedValue(view("confirmed", [item(true)]));
    render(<ContractStructurePanel documentId="doc" />);
    expect(await screen.findByText("Verified")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Verify" })).toBeNull();
  });

  it("rebuilds the General Conditions only with a reason and lists the clauses to check", async () => {
    api.getContractStructure.mockResolvedValue(view("confirmed"));
    api.rebuildGeneralConditions.mockResolvedValue({
      clauses_read: 348,
      records: 348,
      pages: [[7, 95]],
      earlier_records_retired: 207,
      earlier_records_kept_human_reviewed: 0,
      clauses_needing_start_review: 3,
      clauses_starting_mid_paragraph: ["11.3.1", "13.2.6"],
      clauses_with_lines_taken_from_above: ["11.3"],
      heading_only_clauses: 17,
      unplaced_words_by_page: {},
    });
    render(<ContractStructurePanel documentId="doc" />);
    const rebuild = (await screen.findByRole("button", {
      name: "Rebuild General Conditions from the PDF",
    })) as HTMLButtonElement;
    expect(rebuild.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason for this decision"), { target: { value: REASON } });
    fireEvent.click(rebuild);
    await waitFor(() => expect(api.rebuildGeneralConditions).toHaveBeenCalledWith("doc", REASON));
    const result = await screen.findByTestId("gcc-rebuild-result");
    expect(result.textContent).toContain("348 clauses read on pages 7 to 95");
    expect(result.textContent).toContain("11.3.1, 13.2.6");
    expect(result.textContent).toContain("11.3.");
  });

  it("does not offer the rebuild before the structure is confirmed", async () => {
    api.getContractStructure.mockResolvedValue(view("proposed"));
    render(<ContractStructurePanel documentId="doc" />);
    await screen.findByRole("button", { name: "Confirm structure" });
    expect(screen.queryByTestId("gcc-rebuild")).toBeNull();
  });

  it("saves the order of priority with the contract's own markers, gaps kept", async () => {
    api.getContractStructure.mockResolvedValue(view(null));
    render(<ContractStructurePanel documentId="doc" />);
    await screen.findByText(/Order of priority for this project/);
    fireEvent.change(screen.getByLabelText("Where the contract states its order of priority"), {
      target: { value: "GCC Sub-Clause 1.5" },
    });
    fireEvent.change(screen.getByLabelText("Order of priority, one document per line"), {
      target: {
        value:
          "(a) | Contract Agreement |\n(b) | Letter of Acceptance\n(g) | ITT |\n(k) | Special Conditions of Contract | special_conditions\n(l) | General Conditions of Contract | general_conditions",
      },
    });
    fireEvent.change(screen.getByLabelText("Reason for this decision"), { target: { value: REASON } });
    fireEvent.click(screen.getByRole("button", { name: "Save order of priority" }));
    await waitFor(() => expect(api.savePrecedenceProfile).toHaveBeenCalledTimes(1));
    const sent = api.savePrecedenceProfile.mock.calls[0][0];
    expect(sent.entries.map((entry: { label: string }) => entry.label)).toEqual(["(a)", "(b)", "(g)", "(k)", "(l)"]);
    expect(sent.entries[3].document_classes).toEqual(["special_conditions"]);
    expect(sent.confirmed).toBe(false);
    expect(sent.contract_id).toBe("primary");
  });

  it("reads one entry per line and ignores blank ones", () => {
    expect(textToEntries("(a) | Contract Agreement |\n\n | nameless | x")).toEqual([
      { label: "(a)", name: "Contract Agreement", document_classes: [] },
    ]);
  });

  it("names a clause row by the part of the file it stands in", () => {
    const row = (extra: object) => ({ clause_uid: "u", document_type: "general", ...extra });
    expect(sectionLabel(row({}))).toBe("general");
    expect(sectionLabel(row({ contract_section: "general_conditions" }))).toBe("GCC");
    expect(sectionLabel(row({ contract_section: "special_conditions", special_conditions_part: "2" }))).toBe(
      "SCC Part 2",
    );
    expect(
      sectionLabel(row({ contract_section: "schedule", special_conditions_part: "1", section_label: "Schedule 1 A" })),
    ).toBe("Schedule 1 A (SCC Part 1)");
  });
});
