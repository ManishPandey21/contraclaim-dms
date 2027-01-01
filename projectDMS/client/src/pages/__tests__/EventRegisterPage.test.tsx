import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const registerApi = vi.hoisted(() => ({
  listRegisterViews: vi.fn(),
  readRegisterView: vi.fn(),
  reviewEvent: vi.fn(),
  verifyEvent: vi.fn(),
  correctEvent: vi.fn(),
  mergeEvent: vi.fn(),
  splitEvent: vi.fn(),
  moveDevelopments: vi.fn(),
  reviewDevelopment: vi.fn(),
  verifyDevelopment: vi.fn(),
  rejectDevelopment: vi.fn(),
  linkEventToRecord: vi.fn(),
  reviewRecordLink: vi.fn(),
  verifyRecordLink: vi.fn(),
  withdrawRecordLink: vi.fn(),
  exportRegister: vi.fn(),
}));
const toastApi = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));

vi.mock("@/services/event-register-api", () => registerApi);
vi.mock("sonner", () => ({ toast: toastApi }));

import EventRegisterPage from "../EventRegisterPage";

const contractor = { party_role: "contractor", party_label: "Sample Builders Ltd" };
const engineer = { party_role: "engineer", party_label: "Sample Consultants" };
const development = (overrides: Record<string, unknown> = {}) => ({
  development_id: "d1", event_uuid: "e1", kind: "notice", summary: "Access to the Site was given late.", stance: "alleges",
  development_date: "2026-03-01", asserted_by: contractor, citation: { document_id: "doc-1", page_number: 2 },
  origin: "rule", review_state: "unreviewed", review_flags: [], state: "active",
  label: { standing: "ai_generated_assessment", label: "Unreviewed suggestion (rule)", unreviewed: true,
    second_person_verified: false, page_cited: true, source_current: true, open_flags: [], is_party_position: true },
  ...overrides,
});
const event = (overrides: Record<string, unknown> = {}) => ({
  event_uuid: "e1", event_code: "EVT-KNP-000001", title: "Late access to the Site", review_state: "unreviewed", revision: 1,
  developments: [development(), development({ development_id: "d2", summary: "The Engineer denies that access was late.",
    stance: "denies", asserted_by: engineer, development_date: "2026-03-10", review_state: "reviewed" })],
  unreviewed_developments: 1, record_links: [], obligations: [], ...overrides,
});
const view = (events: unknown[], overrides: Record<string, unknown> = {}) => ({
  view: "master", reading: "live_working", as_of_date: null,
  groups: [{ key: "all", label: "All", events, total: events.length }], total: events.length, ...overrides,
});
const refusal = (status: number, detail: string) => ({ response: { status, data: { detail } } });
const show = () => render(<MemoryRouter><EventRegisterPage /></MemoryRouter>);
const openEvent = async () => {
  const card = await screen.findByTestId("event-EVT-KNP-000001");
  fireEvent.click(within(card).getByRole("button", { expanded: false }));
  return card;
};

beforeEach(() => {
  vi.clearAllMocks();
  registerApi.listRegisterViews.mockResolvedValue({
    items: [
      { key: "master", title: "Master project chronology", reads: "", parameter: null },
      { key: "event", title: "Event-wise", reads: "", parameter: "reference" },
      { key: "pending", title: "Pending action and deadline register", reads: "", parameter: null },
    ],
    readings: ["evidence_grade", "live_working", "reviewed"],
  });
  registerApi.readRegisterView.mockResolvedValue(view([event()]));
});

describe("EventRegisterPage", () => {
  it("shows each entry as its party's statement with its computed standing, and no control that marks it true", async () => {
    show();
    const card = await openEvent();
    expect(within(card).getByText("2026-03-01 to 2026-03-10")).toBeInTheDocument();
    expect(within(card).getByText("1 not checked")).toBeInTheDocument();
    const first = within(card).getByTestId("development-d1");
    expect(within(first).getByText("Statement of Sample Builders Ltd (contractor)")).toBeInTheDocument();
    expect(within(first).getByText("alleges")).toBeInTheDocument();
    expect(within(first).getByText("Page 2")).toBeInTheDocument();
    expect(within(first).getByText("Standing today: Unreviewed suggestion (rule)")).toBeInTheDocument();
    expect(within(card).getByText("Statement of Sample Consultants (engineer)")).toBeInTheDocument();
    for (const name of [/establish/i, /confirm as fact/i, /mark as true/i, /admit/i, /responsib/i, /entitle/i, /approve/i]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
    expect(screen.getByTestId("reading-note")).toHaveTextContent("Not for reliance");
  });

  it("offers the first check only for an unchecked entry and the second check only after the first", async () => {
    show();
    const card = await openEvent();
    const first = within(card).getByTestId("development-d1");
    const second = within(card).getByTestId("development-d2");
    expect(within(first).getByRole("button", { name: "Matches the source" })).toBeInTheDocument();
    expect(within(first).queryByRole("button", { name: "Second check" })).not.toBeInTheDocument();
    expect(within(second).getByRole("button", { name: "Second check" })).toBeInTheDocument();
    expect(within(second).queryByRole("button", { name: "Matches the source" })).not.toBeInTheDocument();

    registerApi.verifyDevelopment.mockRejectedValue(refusal(409, "The person who reviewed an entry cannot verify it"));
    fireEvent.click(within(second).getByRole("button", { name: "Second check" }));
    fireEvent.click(await screen.findByRole("button", { name: "Record second check" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("The person who reviewed an entry cannot verify it");
    expect(registerApi.verifyDevelopment).toHaveBeenCalledWith("d2", null);
  });

  it("asks the server for the chosen reading and says what that reading is", async () => {
    show();
    await screen.findByTestId("event-EVT-KNP-000001");
    registerApi.readRegisterView.mockResolvedValue(view([], { reading: "evidence_grade" }));
    fireEvent.change(screen.getByLabelText("Reading"), { target: { value: "evidence_grade" } });
    await waitFor(() => expect(registerApi.readRegisterView).toHaveBeenLastCalledWith("master", { reading: "evidence_grade", as_of_date: undefined }));
    expect(await screen.findByText("Nothing in this view has reached the evidence-grade reading yet.")).toBeInTheDocument();
    expect(screen.getByTestId("reading-note")).toHaveTextContent("verified by a second");
    // The event-wise view needs an Event ID and is reached from an event, not from the list of views.
    expect(within(screen.getByLabelText("View")).queryByText("Event-wise")).not.toBeInTheDocument();
  });

  it("offers no step while a past day is shown, and sets later-found entries apart", async () => {
    registerApi.readRegisterView.mockResolvedValue(view([event()], {
      as_of_date: "2026-04-01", subsequently_discovered: [development({ development_id: "d9", summary: "Found later." })] }));
    show();
    await screen.findByTestId("event-EVT-KNP-000001");
    fireEvent.change(screen.getByLabelText("As it stood on (optional)"), { target: { value: "2026-04-01" } });
    await waitFor(() => expect(registerApi.readRegisterView).toHaveBeenLastCalledWith("master", { reading: "live_working", as_of_date: "2026-04-01" }));
    const card = await openEvent();
    await waitFor(() => expect(within(card).queryByRole("button", { name: "Matches the source" })).not.toBeInTheDocument());
    expect(within(card).queryByRole("button", { name: "Merge into another event" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Subsequently discovered" })).toHaveTextContent("Found later.");
    expect(screen.getByTestId("reading-note")).toHaveTextContent("cannot be changed from this view");
  });

  it("proposes a link in neutral words only and says what a link is", async () => {
    registerApi.readRegisterView.mockResolvedValue(view([event({ record_links: [
      { link_id: "l1", event_uuid: "e1", target_type: "claim", target_id: "claim-1", relation: "indicates_potential_cause_of_delay", review_state: "unreviewed" }] })]));
    registerApi.linkEventToRecord.mockResolvedValue({});
    show();
    const card = await openEvent();
    const link = within(card).getByTestId("link-l1");
    expect(link).toHaveTextContent("Indicates potential cause of delay claim claim-1");
    expect(within(card).getByText(/does not establish entitlement, causation or responsibility/)).toBeInTheDocument();

    fireEvent.click(within(card).getByRole("button", { name: "Link to a claim or variation" }));
    const relations = within(await screen.findByLabelText("How the event bears on it")).getAllByRole("option").map((option) => option.textContent);
    expect(relations).toEqual(["Choose", "Relates to", "Supports claim", "Rebuts claim", "Indicates potential cause of delay",
      "Indicates potential cause of variation", "Indicates potential breach", "Indicates potential entitlement"]);
    fireEvent.change(screen.getByLabelText("Kind of record"), { target: { value: "claim" } });
    fireEvent.change(screen.getByLabelText("Identifier of the claim or variation"), { target: { value: "claim-2" } });
    fireEvent.change(screen.getByLabelText("How the event bears on it"), { target: { value: "relates_to" } });
    fireEvent.click(screen.getByRole("button", { name: "Propose link" }));
    await waitFor(() => expect(registerApi.linkEventToRecord).toHaveBeenCalledWith("EVT-KNP-000001",
      { target_type: "claim", target_id: "claim-2", relation: "relates_to", note: null }));
  });

  it("lists open requests and deadlines in the pending view", async () => {
    show();
    await screen.findByTestId("event-EVT-KNP-000001");
    registerApi.readRegisterView.mockResolvedValue({ view: "pending", reading: "live_working", as_of_date: null, total: 1,
      groups: [{ key: "all", label: "All", total: 1, items: [{ kind: "open_request", event_code: "EVT-KNP-000001", event_uuid: "e1",
        date: "2026-03-01", due_date: null, summary: "Requests the Engineer's determination.", stated_by: contractor }] }] });
    fireEvent.change(screen.getByLabelText("View"), { target: { value: "pending" } });
    expect(await screen.findByText("Request without a reply")).toBeInTheDocument();
    expect(screen.getByText("Sample Builders Ltd (contractor)")).toBeInTheDocument();
    expect(screen.getByText("Awaiting a reply")).toBeInTheDocument();
  });

  it("shows what the letters' extracted details suggest as unreviewed suggestions, and responsibility only as alleged", async () => {
    registerApi.readRegisterView.mockResolvedValue(view([event({ asset_type: "Tunnel", classification: {
      letters: [{ document_id: "doc1", letter_no: "C/INV/001", document_date: "2026-03-01", sender_as_recorded: "Sample Builders Ltd",
        responsibility_as_read_from_letter: { value: "Employer", basis: "extracted_from_letter" } }],
      fields: {
        asset_type: { value: "Tunnel", letters_agreeing: 1, letters_with_a_value: 2, basis: "extracted_from_letter", other_values: ["Viaduct"] },
        claim_category: { value: "Not claim related", letters_agreeing: 1, letters_with_a_value: 1, basis: "extracted_from_letter", other_values: [] },
      },
      applied: ["asset_type"],
      possibly_same_event: [{ event_uuid: "e9", event_code: "EVT-KNP-000009", title: "Access to the Site" }],
    } })]));
    show();
    await openEvent();
    const block = await screen.findByTestId("classification-EVT-KNP-000001");
    expect(block).toHaveTextContent("Suggested from the details extracted from 1 letter. Not reviewed.");
    expect(block).toHaveTextContent("Tunnel (1 of 2 letters; other letters read: Viaduct)");
    expect(block).toHaveTextContent("This is what the letter was read as alleging, not a finding.");
    expect(block).toHaveTextContent("C/INV/001, 2026-03-01, from Sample Builders Ltd: Employer");
    expect(block).toHaveTextContent("EVT-KNP-000009 (Access to the Site). Nothing was merged.");
  });

  it("exports the reading on screen and shows a refusal in plain words", async () => {
    registerApi.exportRegister.mockRejectedValueOnce(refusal(403, "x"));
    show();
    await screen.findByTestId("event-EVT-KNP-000001");
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("You do not have permission to export the register.");
    expect(registerApi.exportRegister).toHaveBeenCalledWith({ format: "xlsx", reading: "live_working", as_of_date: undefined });
  });

  it("says so when the register is switched off, and shows another failure as the server gave it", async () => {
    registerApi.readRegisterView.mockRejectedValueOnce(refusal(404, "The event register is not switched on for this project"));
    const { unmount } = show();
    expect(await screen.findByText("The event register is not switched on for this project.")).toBeInTheDocument();
    expect(screen.queryByLabelText("Reading")).not.toBeInTheDocument();
    unmount();
    registerApi.readRegisterView.mockRejectedValueOnce(refusal(403, "You do not have permission to read the chronology"));
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("You do not have permission to read the chronology");
  });
});
