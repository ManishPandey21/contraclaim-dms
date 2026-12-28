import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const statementsApi = vi.hoisted(() => ({
  listLetterStatements: vi.fn(),
  getLetterStatement: vi.fn(),
  takeLetterStatements: vi.fn(),
  reviewLetterStatement: vi.fn(),
  verifyLetterStatement: vi.fn(),
  rejectLetterStatement: vi.fn(),
  correctLetterStatement: vi.fn(),
  listPartyRoles: vi.fn(),
  proposePartyRoles: vi.fn(),
  setPartyRole: vi.fn(),
}));
const documentsApi = vi.hoisted(() => ({ listDocuments: vi.fn() }));
const toastApi = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));

vi.mock("@/services/letter-statements-api", () => statementsApi);
vi.mock("@/services/documents-api", () => documentsApi);
vi.mock("sonner", () => ({ toast: toastApi }));

import LetterStatementsPage from "../LetterStatementsPage";

const contractor = { party_role: "contractor", party_label: "Sample Builders Ltd", party_key: "sample-builders-ltd" };
const statement = (overrides: Record<string, unknown> = {}) => ({
  assertion_id: "a1", kind: "position", stance: "alleges", proposition: "Access to the Site was given late.",
  asserted_by: contractor, dates: [], origin: "rule", review_state: "unreviewed", review_flags: [], state: "active",
  citation: { document_id: "doc-1", canonical_revision: 3, page_number: 2 },
  reading: { statement_of: contractor, is_party_position: true, checked_against_page: false, note: "" },
  ...overrides,
});
const role = (overrides: Record<string, unknown> = {}) => ({
  party_key: "sample-builders-ltd", party_label: "Sample Builders Ltd", party_role: "unidentified",
  aliases: ["Sample Builders Ltd"], origin: "rule", review_state: "unreviewed", ...overrides,
});
const refusal = (status: number, detail: string) => ({ response: { status, data: { detail } } });
const show = () => render(<MemoryRouter><LetterStatementsPage /></MemoryRouter>);

beforeEach(() => {
  vi.clearAllMocks();
  statementsApi.listPartyRoles.mockResolvedValue({ items: [role()], total: 1, note: "" });
  statementsApi.listLetterStatements.mockResolvedValue({ items: [statement()], total: 1 });
});

describe("LetterStatementsPage", () => {
  it("shows a statement as the party's own, with no control that marks it true or established", async () => {
    show();
    const item = await screen.findByTestId("statement-a1");
    expect(within(item).getByText("Statement of Sample Builders Ltd (Contractor)")).toBeInTheDocument();
    expect(within(item).getByText("Read by rules")).toBeInTheDocument();
    expect(within(item).getByText("Not checked")).toBeInTheDocument();
    expect(within(item).getByText("Page 2")).toBeInTheDocument();
    for (const name of [/establish/i, /confirm as fact/i, /mark as true/i, /admitted/i]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("offers the first check only for an unchecked statement and the second check only after the first", async () => {
    statementsApi.listLetterStatements.mockResolvedValue({
      items: [statement(), statement({ assertion_id: "a2", review_state: "reviewed" }),
        statement({ assertion_id: "a3", state: "stale" })],
      total: 3,
    });
    show();
    const first = await screen.findByTestId("statement-a1");
    expect(within(first).getByRole("button", { name: "Matches the page" })).toBeInTheDocument();
    expect(within(first).queryByRole("button", { name: "Second check" })).not.toBeInTheDocument();
    const second = screen.getByTestId("statement-a2");
    expect(within(second).getByRole("button", { name: "Second check" })).toBeInTheDocument();
    expect(within(second).queryByRole("button", { name: "Matches the page" })).not.toBeInTheDocument();
    // A statement whose words left the letter is shown, with no step offered on it.
    const stale = screen.getByTestId("statement-a3");
    expect(within(stale).getByText("No longer in the current text of the letter")).toBeInTheDocument();
    expect(within(stale).queryByRole("button", { name: "Correct" })).not.toBeInTheDocument();
  });

  it("shows the server's refusal of a second check in the dialog", async () => {
    statementsApi.listLetterStatements.mockResolvedValue({ items: [statement({ review_state: "reviewed" })], total: 1 });
    statementsApi.verifyLetterStatement.mockRejectedValue(refusal(409, "The second check must be made by a different person"));
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Second check" }));
    fireEvent.click(await screen.findByRole("button", { name: "Record second check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The second check must be made by a different person");
    expect(statementsApi.verifyLetterStatement).toHaveBeenCalledWith("a1", null);
  });

  it("sends a correction with only what changed and the reason", async () => {
    statementsApi.correctLetterStatement.mockResolvedValue(statement());
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Correct" }));
    fireEvent.change(await screen.findByLabelText("What the letter says, in short"), { target: { value: "Access was given on 3 March." } });
    fireEvent.change(screen.getByLabelText("Reason (at least 10 characters)"), { target: { value: "The date was read wrongly." } });
    fireEvent.click(screen.getByRole("button", { name: "Save correction" }));
    await waitFor(() => expect(statementsApi.correctLetterStatement).toHaveBeenCalledWith("a1", {
      reason: "The date was read wrongly.", proposition: "Access was given on 3 March.",
    }));
  });

  it("sets a party's role with a reason", async () => {
    statementsApi.setPartyRole.mockResolvedValue(role({ party_role: "contractor" }));
    show();
    const row = await screen.findByTestId("party-sample-builders-ltd");
    expect(within(row).getByText("Role not set by a person")).toBeInTheDocument();
    fireEvent.click(within(row).getByRole("button", { name: "Set role" }));
    fireEvent.change(await screen.findByLabelText("Role under the Contract"), { target: { value: "contractor" } });
    fireEvent.change(screen.getByLabelText("Reason (at least 10 characters)"), { target: { value: "Named as Contractor in the Agreement." } });
    fireEvent.click(screen.getByRole("button", { name: "Save role" }));
    await waitFor(() => expect(statementsApi.setPartyRole).toHaveBeenCalledWith("sample-builders-ltd", {
      party_label: "Sample Builders Ltd", party_role: "contractor", aliases: ["Sample Builders Ltd"],
      reason: "Named as Contractor in the Agreement.",
    }));
  });

  it("reads the cited words from the server and says why when they cannot be shown", async () => {
    statementsApi.getLetterStatement.mockResolvedValue(
      statement({ source: { quote: null, current: false, reason: "The words at the cited place have changed" } }),
    );
    show();
    fireEvent.click(await screen.findByRole("button", { name: "Show the words on the page" }));
    expect(await screen.findByText("The words at the cited place have changed")).toBeInTheDocument();
  });

  it("says the register is switched off instead of showing an error", async () => {
    statementsApi.listPartyRoles.mockRejectedValue(refusal(404, "The event register is not switched on"));
    show();
    expect(await screen.findByRole("status")).toHaveTextContent("The event register is not switched on for this project");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("shows the server's message when the statements cannot be loaded", async () => {
    statementsApi.listLetterStatements.mockRejectedValue(refusal(403, "You do not have access to this project's chronology"));
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("You do not have access to this project's chronology");
  });

  it("shows empty states for a project with no parties and no statements", async () => {
    statementsApi.listPartyRoles.mockResolvedValue({ items: [], total: 0, note: "" });
    statementsApi.listLetterStatements.mockResolvedValue({ items: [], total: 0 });
    show();
    expect(await screen.findByText(/No party is listed yet/)).toBeInTheDocument();
    expect(screen.getByText(/No statement has been read from this project's letters yet/)).toBeInTheDocument();
  });
});
