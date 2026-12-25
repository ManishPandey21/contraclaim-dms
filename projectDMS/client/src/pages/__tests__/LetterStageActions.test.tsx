import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const workflow = vi.hoisted(() => ({
  letters: [] as Record<string, unknown>[],
  users: [],
  handleLetterUpdate: vi.fn(),
  approveLetter: vi.fn(),
  completeLetter: vi.fn(),
  sendBackLetter: vi.fn(),
  fetchLetters: vi.fn(),
}));
const toast = vi.hoisted(() => vi.fn());

vi.mock("@/hooks/useLetterWorkflow", () => ({ useLetterWorkflow: () => workflow }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast }) }));
vi.mock("@/components/letter-bench/BenchRoutes", () => ({ BenchReviewLink: () => null }));

import LetterApprovalPage from "../LetterApprovalPage";
import LetterReviewPage from "../LetterReviewPage";

const open = (stage: "review" | "approval") => {
  workflow.letters = [
    {
      id: "L1", title: "Reply", recipient: "Contractor", subject: "Notice", content: "The text.",
      status: stage === "review" ? "Review" : "Approval", comments: [],
      created_at: "2026-12-24T10:00:00Z", updated_at: "2026-12-24T10:00:00Z",
    },
  ];
  render(
    <MemoryRouter initialEntries={[`/letters/L1/${stage}`]}>
      <Routes>
        <Route path={`/letters/:id/${stage}`} element={stage === "review" ? <LetterReviewPage /> : <LetterApprovalPage />} />
        <Route path="*" element={<p>moved on</p>} />
      </Routes>
    </MemoryRouter>
  );
};
const press = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
const write = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

beforeEach(() => {
  vi.clearAllMocks();
  for (const fn of [workflow.handleLetterUpdate, workflow.approveLetter, workflow.completeLetter, workflow.sendBackLetter])
    fn.mockResolvedValue(undefined);
});

describe("the reviewer's page", () => {
  it("approves an unchanged letter without saving it", async () => {
    open("review");
    write("Add a Comment to the Letter", "Checked.");
    press("Approve for Final Review");
    await screen.findByText("moved on");
    expect(workflow.approveLetter).toHaveBeenCalledWith("L1", "Checked.");
    expect(workflow.handleLetterUpdate).not.toHaveBeenCalled();
  });

  it("sends the letter back with the comment, without saving it", async () => {
    open("review");
    press("Send Back");
    write("Comments for Drafter", "Cite the clause.");
    press("Send Back to Draft");
    await screen.findByText("moved on");
    expect(workflow.sendBackLetter).toHaveBeenCalledWith("L1", { comment: "Cite the clause." });
    expect(workflow.handleLetterUpdate).not.toHaveBeenCalled();
  });

  it("saves a changed text first, and does not approve when that is refused", async () => {
    workflow.handleLetterUpdate.mockRejectedValue({ response: { data: { detail: "Not authorized for this letter" } } });
    open("review");
    press("Edit");
    fireEvent.change(screen.getByDisplayValue("The text."), { target: { value: "Another text." } });
    press("Save Edits");
    press("Approve for Final Review");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Approval failed", description: "Not authorized for this letter" })
      )
    );
    expect(workflow.handleLetterUpdate).toHaveBeenCalledWith("L1", { content: "Another text." });
    expect(workflow.approveLetter).not.toHaveBeenCalled();
    expect(screen.queryByText("moved on")).toBeNull();
  });

  it("stays on the page and says why when the approval is refused", async () => {
    workflow.approveLetter.mockRejectedValue({ response: { data: { detail: "1 placeholder is unresolved." } } });
    open("review");
    press("Approve for Final Review");
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        expect.objectContaining({ title: "Approval failed", description: "1 placeholder is unresolved." })
      )
    );
    expect(toast).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("moved on")).toBeNull();
  });
});

describe("the final approver's page", () => {
  it.each([
    ["Approve", () => expect(workflow.completeLetter).toHaveBeenCalledWith("L1")],
    ["Reject", () => expect(workflow.sendBackLetter).toHaveBeenCalledWith("L1", { reject: true })],
  ])("%s acts without saving the letter", async (button, check) => {
    open("approval");
    press(button);
    await screen.findByText("moved on");
    check();
    expect(workflow.handleLetterUpdate).not.toHaveBeenCalled();
  });

  it("sends the letter back to the reviewer with the comment", async () => {
    open("approval");
    press("Send Back");
    write("Comments for Further Review", "Check 17.6.");
    press("Send Back for Review");
    await screen.findByText("moved on");
    expect(workflow.sendBackLetter).toHaveBeenCalledWith("L1", { comment: "Check 17.6." });
    expect(workflow.handleLetterUpdate).not.toHaveBeenCalled();
  });
});
