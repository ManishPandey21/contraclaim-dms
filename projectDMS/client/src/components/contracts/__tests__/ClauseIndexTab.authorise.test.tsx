import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";

const api = vi.hoisted(() => ({
  listDocumentClauses: vi.fn(),
  authoriseDocumentClauses: vi.fn(),
}));

vi.mock("@/services/contracts-api", () => ({
  listDocumentClauses: api.listDocumentClauses,
  authoriseDocumentClauses: api.authoriseDocumentClauses,
  updateClause: vi.fn(),
  regenerateClauseEmbedding: vi.fn(),
  splitClause: vi.fn(),
  mergeClauses: vi.fn(),
  addMissingClause: vi.fn(),
  runClauseIndexing: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import ClauseIndexTab from "../ClauseIndexTab";

const clause = (no: string, authorised: boolean) => ({
  clause_uid: `uid-${no}`,
  clause_no: no,
  clause_title: `Clause ${no}`,
  is_authorised_for_ai: authorised,
  is_current: true,
});

describe("ClauseIndexTab: authorise a document for AI", () => {
  beforeEach(() => {
    api.listDocumentClauses.mockReset();
    api.authoriseDocumentClauses.mockReset();
    api.listDocumentClauses.mockResolvedValue({
      document_id: "doc-1",
      count: 2,
      clauses: [clause("8.1", false), clause("8.2", true)],
    });
    api.authoriseDocumentClauses.mockResolvedValue({
      document_id: "doc-1",
      clauses_total: 2,
      clauses_authorised_now: 1,
      clauses_authorised: 2,
      clauses_not_current: 0,
    });
  });

  it("shows how many clauses are authorised", async () => {
    render(<ClauseIndexTab documentId="doc-1" />);
    expect(await screen.findByText(/2 clause records, 1 authorised/)).toBeTruthy();
  });

  it("marks a clause whose start a person must check", async () => {
    api.listDocumentClauses.mockResolvedValue({
      document_id: "doc-1",
      count: 2,
      clauses: [clause("8.1", false), { ...clause("11.3", false), start_needs_review: true, starts_mid_paragraph: true }],
    });
    render(<ClauseIndexTab documentId="doc-1" />);
    const marks = await screen.findAllByText("Check where it starts");
    expect(marks).toHaveLength(1);
    expect(marks[0].getAttribute("title")).toMatch(/inside a running paragraph/);
  });

  it("sends nothing until a reason of ten characters is given", async () => {
    render(<ClauseIndexTab documentId="doc-1" />);
    fireEvent.click(await screen.findByRole("button", { name: /Authorise document for AI/ }));
    const confirm = screen.getByRole("button", { name: /^Authorise$/ }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Reason for authorising this document"), {
      target: { value: "too short" },
    });
    expect(confirm.disabled).toBe(true);
    fireEvent.click(confirm);
    expect(api.authoriseDocumentClauses).not.toHaveBeenCalled();
  });

  it("authorises the document with the reason and reloads the clauses", async () => {
    render(<ClauseIndexTab documentId="doc-1" />);
    fireEvent.click(await screen.findByRole("button", { name: /Authorise document for AI/ }));
    fireEvent.change(screen.getByLabelText("Reason for authorising this document"), {
      target: { value: "  Checked against the signed contract  " },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Authorise$/ }));
    await waitFor(() =>
      expect(api.authoriseDocumentClauses).toHaveBeenCalledWith(
        "doc-1",
        "Checked against the signed contract",
      ),
    );
    await waitFor(() => expect(api.listDocumentClauses).toHaveBeenCalledTimes(2));
  });
});
