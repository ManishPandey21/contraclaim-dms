import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const registerApi = vi.hoisted(() => ({
  listPotentialClaims: vi.fn(),
  createPotentialClaim: vi.fn(),
  changePotentialClaim: vi.fn(),
  reviewPotentialClaim: vi.fn(),
  withdrawPotentialClaim: vi.fn(),
  linkSubmittedClaim: vi.fn(),
}));
const toastApi = vi.hoisted(() => ({ error: vi.fn(), success: vi.fn() }));

vi.mock("@/services/event-register-api", () => registerApi);
vi.mock("sonner", () => ({ toast: toastApi }));

import PotentialClaimsPage from "../PotentialClaimsPage";

const claim = (overrides: Record<string, unknown> = {}) => ({
  potential_claim_uuid: "p1", title: "Prolongation from late handover", perspective: "contractor_claim",
  event_uuids: ["e1"], potential_time_exposure: [{ value: 45, unit: "days" }], potential_cost_exposure: [],
  supporting_development_ids: ["d1", "d2"], contrary_development_ids: ["d3"], evidence_gaps: ["No site diary for March"],
  recommended_actions: ["Give notice under the Contract"], linked_claim_id: null, review_state: "unreviewed", revision: 1,
  prepared_under_current_record: true,
  what_this_is: "An assessment prepared for the represented party. Not a submitted, determined, settled or adjudicated claim.",
  ...overrides,
});
const list = (items: unknown[], overrides: Record<string, unknown> = {}) => ({
  represented_party_recorded: true, represented_party: "contractor",
  notice: "Assessments prepared for the represented party. Not submitted, determined or adjudicated claims.",
  prepared_under_an_earlier_record: 0, items, total: items.length, ...overrides,
});
const refusal = (status: number, detail: string) => ({ response: { status, data: { detail } } });
const show = () => render(<MemoryRouter><PotentialClaimsPage /></MemoryRouter>);

beforeEach(() => {
  vi.clearAllMocks();
  registerApi.listPotentialClaims.mockResolvedValue(list([claim()]));
});

describe("PotentialClaimsPage", () => {
  it("shows an entry as an assessment for the represented party, with exposure as assessed and no outcome", async () => {
    show();
    const item = await screen.findByTestId("potential-p1");
    expect(within(item).getByText("Contractor's potential claim")).toBeInTheDocument();
    expect(within(item).getByText("Not reviewed")).toBeInTheDocument();
    expect(within(item).getByText(/Not a submitted, determined, settled or adjudicated claim/)).toBeInTheDocument();
    expect(within(item).getByText("45 days")).toBeInTheDocument();
    expect(within(item).getByText("Not assessed")).toBeInTheDocument();
    expect(within(item).getByText("2 supporting, 1 contrary")).toBeInTheDocument();
    expect(screen.getByTestId("register-notice")).toHaveTextContent("Prepared for the contractor.");
    for (const name of [/establish/i, /approve/i, /entitle/i, /determin/i, /admit/i, /award/i]) {
      expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
    }
  });

  it("prepares nothing and reads nothing until the project records the represented party", async () => {
    registerApi.listPotentialClaims.mockResolvedValue({ represented_party_recorded: false, items: [], total: 0 });
    show();
    expect(await screen.findByText(/does not yet record which party this organisation represents/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Prepare a potential claim" })).not.toBeInTheDocument();
  });

  it("sends a new assessment without a perspective, which the server takes from the project's record", async () => {
    registerApi.createPotentialClaim.mockResolvedValue(claim());
    show();
    await screen.findByTestId("potential-p1");
    fireEvent.click(screen.getByRole("button", { name: "Prepare a potential claim" }));
    expect(screen.queryByLabelText(/perspective/i)).not.toBeInTheDocument();
    fireEvent.change(await screen.findByLabelText("Title"), { target: { value: "Disruption at Station 4" } });
    fireEvent.change(screen.getByLabelText("Event IDs it rests on (one per line)"), { target: { value: "EVT-KNP-000001\nEVT-KNP-000002" } });
    fireEvent.change(screen.getByLabelText(/Potential time exposure/), { target: { value: "30 days" } });
    fireEvent.click(screen.getByRole("button", { name: "Save assessment" }));
    await waitFor(() => expect(registerApi.createPotentialClaim).toHaveBeenCalledWith({
      title: "Disruption at Station 4", event_references: ["EVT-KNP-000001", "EVT-KNP-000002"],
      potential_time_exposure: [{ value: 30, unit: "days" }],
    }));
  });

  it("shows the server's refusal when the author tries to review their own assessment", async () => {
    registerApi.reviewPotentialClaim.mockRejectedValue(refusal(409, "A review is by a different person from the author"));
    show();
    const item = await screen.findByTestId("potential-p1");
    fireEvent.click(within(item).getByRole("button", { name: "Review" }));
    fireEvent.click(await screen.findByRole("button", { name: "Record review" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A review is by a different person from the author");
  });

  it("keeps an assessment made for a different represented party read only, and shows it only when asked", async () => {
    registerApi.listPotentialClaims.mockResolvedValue(list([claim()], { prepared_under_an_earlier_record: 1 }));
    show();
    await screen.findByTestId("potential-p1");
    registerApi.listPotentialClaims.mockResolvedValue(list([claim(), claim({ potential_claim_uuid: "p0", title: "Earlier",
      prepared_under_current_record: false })], { prepared_under_an_earlier_record: 1 }));
    fireEvent.click(screen.getByRole("checkbox"));
    const earlier = await screen.findByTestId("potential-p0");
    expect(registerApi.listPotentialClaims).toHaveBeenLastCalledWith(true);
    expect(within(earlier).getByText("Prepared for a different represented party")).toBeInTheDocument();
    expect(within(earlier).queryAllByRole("button")).toHaveLength(0);
  });

  it("says so when the register is switched off, and shows a refusal of the claims permission as given", async () => {
    registerApi.listPotentialClaims.mockRejectedValueOnce(refusal(404, "The event register is not switched on for this project"));
    const { unmount } = show();
    expect(await screen.findByText("The event register is not switched on for this project.")).toBeInTheDocument();
    unmount();
    registerApi.listPotentialClaims.mockRejectedValueOnce(refusal(403, "You do not have permission to read potential claims"));
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("You do not have permission to read potential claims");
  });
});
