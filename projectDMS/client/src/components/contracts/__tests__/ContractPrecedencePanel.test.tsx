import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const api = vi.hoisted(() => ({
  getPrecedenceOverview: vi.fn(),
  listContractUploads: vi.fn(),
  confirmPrecedence: vi.fn(),
  proposePrecedenceChange: vi.fn(),
  decidePrecedenceChange: vi.fn(),
  withdrawPrecedenceChange: vi.fn(),
  linkPrecedenceDocuments: vi.fn(),
  unlinkPrecedenceDocument: vi.fn(),
  updateContractAgreementVerification: vi.fn(),
}));
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), message: vi.fn() }));

vi.mock("@/services/contracts-api", () => api);
vi.mock("sonner", () => ({ toast }));

import ContractPrecedencePanel from "../ContractPrecedencePanel";
import { orderDifference } from "../contract-precedence-format";

const REASON = "Checked against GCC Sub-Clause 1.5 on PDF page 13";
const entries = [
  { label: "(a)", name: "Contract Agreement", document_classes: [] },
  { label: "(k)", name: "Special Conditions of Contract", document_classes: ["special_conditions"] },
  { label: "(l)", name: "General Conditions of Contract", document_classes: ["general_conditions"] },
];
const profile = (over: Record<string, unknown> = {}) => ({
  contract_id: "primary",
  source_reference: "GCC Sub-Clause 1.5, Volume 2, page 13",
  entries,
  discrepancy_rule: "",
  discipline_rules: [],
  confirmed: false,
  revision: 1,
  supporting_documents: [],
  ...over,
});
const overview = (over: Record<string, unknown> = {}) => ({
  profile: profile(),
  in_force: false,
  pending_change: null,
  changes: [],
  history: [],
  agreement: { status: "not_uploaded", verified: false },
  can_manage: true,
  can_propose: true,
  can_review: true,
  ...over,
});
const pending = {
  change_id: "chg-1",
  status: "pending_review",
  base_revision: 1,
  proposed: {
    source_reference: "Contract Agreement, Article 3",
    entries: [entries[0], { label: "(c)", name: "Addendum No. 1", document_classes: [] }, entries[1], entries[2]],
    discipline_rules: [],
  },
  contractual_reference: "Contract Agreement, Article 3",
  justification: "The executed agreement places Addendum No. 1 above the Special Conditions.",
  supporting_documents: [{ document_id: "doc-9", name: "Executed agreement.pdf" }],
  proposed_by_name: "S Mandal",
  proposed_at: "2026-12-22T10:00:00",
  proposed_by_role: "project_admin",
  can_decide: true,
  can_withdraw: true,
  approver_hint: "Proposed by a Project Admin. An Organisation Admin of this organisation or the Super Admin approves it.",
};

const show = () =>
  render(
    <MemoryRouter>
      <ContractPrecedencePanel />
    </MemoryRouter>,
  );

describe("ContractPrecedencePanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.getPrecedenceOverview.mockResolvedValue(overview());
    api.listContractUploads.mockResolvedValue([{ document_id: "doc-9", filename: "Executed agreement.pdf", status: "done" }]);
    Object.values(api).forEach((fn) => {
      if (!fn.getMockImplementation()) fn.mockResolvedValue({});
    });
  });

  it("confirms the recorded order with a reason and the revision that was shown", async () => {
    show();
    expect(await screen.findByText("Recorded, not confirmed")).toBeTruthy();
    const order = screen.getByLabelText("Order of priority in force");
    expect(within(order).getAllByRole("listitem").map((li) => li.textContent)).toEqual([
      "1.(a)Contract Agreement",
      "2.(k)Special Conditions of Contract",
      "3.(l)General Conditions of Contract",
    ]);
    const button = screen.getByRole("button", { name: "Confirm this order" }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason for confirming the order"), { target: { value: REASON } });
    fireEvent.click(button);
    await waitFor(() => expect(api.confirmPrecedence).toHaveBeenCalledTimes(1));
    expect(api.confirmPrecedence.mock.calls[0][0]).toEqual({
      contract_id: "primary",
      expected_revision: 1,
      reason: REASON,
    });
    // The agreement is its own record and stays unverified.
    expect(screen.getByText("Not uploaded, not verified")).toBeTruthy();
    expect(api.updateContractAgreementVerification).not.toHaveBeenCalled();
  });

  it("sends a proposed change only with its contractual reference and justification", async () => {
    api.getPrecedenceOverview.mockResolvedValue(overview({ profile: profile({ confirmed: true }), in_force: true }));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Propose a change" }));
    const submit = screen.getByRole("button", { name: "Submit for review" }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Proposed order, one document per line"), {
      target: { value: "(a) | Contract Agreement |\n(c) | Addendum No. 1 |\n(k) | Special Conditions of Contract | special_conditions" },
    });
    fireEvent.change(screen.getByLabelText("Contractual reference for the change"), {
      target: { value: "Contract Agreement, Article 3" },
    });
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Justification for the change"), {
      target: { value: pending.justification },
    });
    fireEvent.click(screen.getByLabelText("Executed agreement.pdf"));
    expect(submit.disabled).toBe(false);
    fireEvent.click(submit);
    await waitFor(() => expect(api.proposePrecedenceChange).toHaveBeenCalledTimes(1));
    const sent = api.proposePrecedenceChange.mock.calls[0][0];
    expect(sent.entries.map((entry: { label: string }) => entry.label)).toEqual(["(a)", "(c)", "(k)"]);
    expect(sent.contractual_reference).toBe("Contract Agreement, Article 3");
    expect(sent.supporting_document_ids).toEqual(["doc-9"]);
    expect(api.confirmPrecedence).not.toHaveBeenCalled();
  });

  it("shows a change awaiting review beside the order in force, and only an account allowed to decide can approve it", async () => {
    api.getPrecedenceOverview.mockResolvedValue(
      overview({ profile: profile({ confirmed: true }), in_force: true, pending_change: { ...pending, can_decide: false, can_withdraw: false }, can_review: false }),
    );
    const { unmount } = show();
    expect(await screen.findByText("Awaiting review")).toBeTruthy();
    expect(screen.getByText(/stays in force until this is approved/)).toBeTruthy();
    expect(within(screen.getByLabelText("What changes")).getByText("(c) Addendum No. 1 is added at position 2.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve and put in force" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Withdraw" })).toBeNull();
    expect(screen.queryByLabelText("Reason for the decision")).toBeNull();
    expect(screen.getByText(/An Organisation Admin of this organisation or the Super Admin approves it/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Propose a change" })).toBeNull();
    unmount();

    api.getPrecedenceOverview.mockResolvedValue(
      overview({ profile: profile({ confirmed: true }), in_force: true, pending_change: pending, can_review: false }),
    );
    show();
    const approve = (await screen.findByRole("button", { name: "Approve and put in force" })) as HTMLButtonElement;
    expect(approve.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason for the decision"), { target: { value: REASON } });
    fireEvent.click(approve);
    await waitFor(() => expect(api.decidePrecedenceChange).toHaveBeenCalledWith("chg-1", { approve: true, reason: REASON }));
  });

  it("does not offer to mark the agreement verified without a document or a stated finding", async () => {
    show();
    const verify = (await screen.findByRole("button", { name: "Mark verified after review" })) as HTMLButtonElement;
    const confirmOnly = screen.getByRole("button", { name: "Confirm provisions without the document" }) as HTMLButtonElement;
    expect(verify.disabled).toBe(true);
    expect(confirmOnly.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("What was reviewed or confirmed"), {
      target: { value: "Article 3 adopts GCC Sub-Clause 1.5 unchanged." },
    });
    fireEvent.change(screen.getByLabelText("Effect of the agreement on the order of priority"), {
      target: { value: "none" },
    });
    fireEvent.change(screen.getByLabelText("Reason for this step"), { target: { value: REASON } });
    expect(verify.disabled).toBe(true); // still no uploaded document
    expect(confirmOnly.disabled).toBe(false);
    fireEvent.change(screen.getByLabelText("Uploaded Contract Agreement"), { target: { value: "doc-9" } });
    expect(verify.disabled).toBe(false);
    fireEvent.click(verify);
    await waitFor(() => expect(api.updateContractAgreementVerification).toHaveBeenCalledTimes(1));
    expect(api.updateContractAgreementVerification.mock.calls[0][0]).toMatchObject({
      action: "verify_reviewed",
      document_id: "doc-9",
      effect_on_order: "none",
    });
    expect(api.confirmPrecedence).not.toHaveBeenCalled();
  });

  it("lists the history newest first and opens the order as it stood", async () => {
    api.getPrecedenceOverview.mockResolvedValue(
      overview({
        history: [
          { history_id: "h2", sequence: 2, event: "order_confirmed", at: "2026-12-22T10:00:00", actor_name: "Manish",
            reason: REASON, order: { ...profile({ confirmed: true }) } },
          { history_id: "h1", sequence: 1, event: "order_recorded", at: "2026-12-20T14:48:00", actor_name: "Manish",
            reason: "Recorded provisionally", order: { ...profile() } },
        ],
      }),
    );
    show();
    const first = await screen.findByRole("button", { name: "Order confirmed and put in force" });
    expect(screen.getByRole("button", { name: "Order recorded (not confirmed)" })).toBeTruthy();
    fireEvent.click(first);
    expect(within(screen.getByLabelText("Order at this step")).getAllByRole("listitem")).toHaveLength(3);
  });
});

describe("orderDifference", () => {
  it("names what is added, moved and removed", () => {
    const current = { source_reference: "GCC 1.5", entries, discipline_rules: [] };
    const proposed = { source_reference: "GCC 1.5", entries: [entries[1], entries[0]], discipline_rules: [] };
    expect(orderDifference(current, proposed)).toEqual([
      "(k) Special Conditions of Contract moves from position 2 to 1.",
      "(a) Contract Agreement moves from position 1 to 2.",
      "(l) General Conditions of Contract (position 3) is removed.",
    ]);
  });
});
