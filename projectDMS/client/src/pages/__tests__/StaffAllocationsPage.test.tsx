import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.hoisted(() => ({
  listStaffAllocations: vi.fn(),
  getAllocationOptions: vi.fn(),
  getAllocationHistory: vi.fn(),
  createStaffAllocation: vi.fn(),
  updateStaffAllocation: vi.fn(),
}));
const stepUp = vi.hoisted(() => ({ requestToken: vi.fn() }));

vi.mock("@/services/staff-allocations-api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/staff-allocations-api")>()),
  ...api,
}));
vi.mock("@/hooks/useStepUp", () => ({
  useStepUp: () => ({ requestToken: stepUp.requestToken, StepUpDialog: null }),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import StaffAllocationsPage from "../StaffAllocationsPage";

const DRAFTER = ["dms.document.view", "drafting.request.view", "drafting.draft.edit", "drafting.draft.submit_for_review"];

const options = {
  staff: [
    { id: "s-1", name: "Asha Rao", email: "asha@example.com", disabled: false, role_permissions: DRAFTER },
    { id: "s-2", name: "Vikram Shah", email: "vikram@example.com", disabled: false, role_permissions: ["drafting.request.view"] },
    { id: "s-3", name: "Nobody Yet", email: "nobody@example.com", disabled: false, role_permissions: [] },
  ],
  organizations: [
    { id: "org-A", name: "Metro JV", projects: [{ id: "p-1", name: "Package 05" }, { id: "p-2", name: "Package 06" }] },
    { id: "org-B", name: "Highway Co", projects: [{ id: "p-9", name: "NH Stretch" }] },
  ],
  roles: [
    { value: "drafter", label: "Drafter", description: "Prepares drafts.", default_permissions: DRAFTER },
    { value: "approver", label: "Approver", description: "Final approval.", default_permissions: ["drafting.request.view", "drafting.final.approve"] },
  ],
  permissions: [
    { name: "dms.document.view", label: "View Documents", group: "Documents" },
    { name: "drafting.request.view", label: "View Drafting Requests", group: "Drafting requests" },
    { name: "drafting.draft.edit", label: "Edit Expert Drafts", group: "Drafting" },
    { name: "drafting.draft.submit_for_review", label: "Submit Drafts for Review", group: "Drafting" },
    { name: "drafting.review.approve", label: "Approve Reviews", group: "Review" },
    { name: "drafting.final.approve", label: "Approve Final Letters", group: "Final approval" },
  ],
  states: ["active", "scheduled", "suspended", "expired", "revoked", "unreadable_dates"],
};

const allocation = (overrides: Record<string, unknown> = {}) => ({
  id: "a-1",
  expert_user_id: "s-1",
  expert_name: "Asha Rao",
  expert_email: "asha@example.com",
  organization_id: "org-A",
  organization_name: "Metro JV",
  project_id: "p-1",
  project_name: "Package 05",
  covers: "project",
  assignment_role: "drafter",
  permissions_granted: DRAFTER,
  status: "active",
  state: "active",
  start_date: null,
  end_date: null,
  allocation_reason: null,
  work_order_reference: null,
  stage_signing_conflict: [],
  ...overrides,
});

const rows = [
  allocation(),
  allocation({ id: "a-2", organization_id: "org-B", organization_name: "Highway Co", project_id: "p-9", project_name: "NH Stretch", assignment_role: "approver" }),
  allocation({ id: "a-3", expert_user_id: "s-2", expert_name: "Vikram Shah", expert_email: "vikram@example.com", project_id: null, project_name: null, covers: "organization" }),
  allocation({ id: "a-4", expert_user_id: "s-2", expert_name: "Vikram Shah", expert_email: "vikram@example.com", organization_id: "org-B", organization_name: "Highway Co", project_id: "p-9", project_name: "NH Stretch", status: "revoked", state: "revoked" }),
];

async function renderPage() {
  render(<StaffAllocationsPage />);
  await screen.findByRole("heading", { name: /Staff & Expert Allocations/ });
}

beforeEach(() => {
  vi.clearAllMocks();
  api.listStaffAllocations.mockResolvedValue(rows);
  api.getAllocationOptions.mockResolvedValue(options);
  api.createStaffAllocation.mockResolvedValue(allocation());
  api.updateStaffAllocation.mockResolvedValue(allocation());
  stepUp.requestToken.mockResolvedValue("step-up-token");
});

describe("StaffAllocationsPage", () => {
  it("shows each staff member with every organisation and project they are allocated to", async () => {
    await renderPage();
    const asha = within(screen.getByTestId("staff-group-s-1"));
    expect(asha.getByText("Metro JV")).toBeInTheDocument();
    expect(asha.getByText("Package 05")).toBeInTheDocument();
    expect(asha.getByText("Highway Co")).toBeInTheDocument();
    expect(asha.getByText("NH Stretch")).toBeInTheDocument();
    const vikram = within(screen.getByTestId("staff-group-s-2"));
    expect(vikram.getByText("Whole organisation")).toBeInTheDocument();
    expect(vikram.getByText("Revoked")).toBeInTheDocument();
    // A staff account with nothing yet is offered for allocation, not hidden.
    expect(screen.getByRole("button", { name: /Nobody Yet/ })).toBeInTheDocument();
  });

  it("shows each project with its staff, including those allocated to the whole organisation", async () => {
    await renderPage();
    fireEvent.mouseDown(screen.getByRole("tab", { name: /By project/ }));
    fireEvent.click(screen.getByRole("tab", { name: /By project/ }));
    const package05 = within(await screen.findByTestId("project-group-org-A::p-1"));
    expect(package05.getByText("Asha Rao")).toBeInTheDocument();
    expect(package05.getByText("Vikram Shah")).toBeInTheDocument();
    expect(package05.getByText(/through the whole organisation/)).toBeInTheDocument();
    // The whole-organisation allocation reaches Package 06 too, and no other organisation.
    expect(within(screen.getByTestId("project-group-org-A::p-2")).getByText("Vikram Shah")).toBeInTheDocument();
    const highway = within(screen.getByTestId("project-group-org-B::p-9"));
    expect(highway.queryByText(/through the whole organisation/)).not.toBeInTheDocument();
  });

  it("filters by staff, organisation, role and status", async () => {
    await renderPage();
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "revoked" } });
    expect(screen.queryByTestId("staff-group-s-1")).not.toBeInTheDocument();
    expect(screen.getByTestId("staff-group-s-2")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Status"), { target: { value: "" } });

    fireEvent.change(screen.getByLabelText("Role"), { target: { value: "approver" } });
    expect(within(screen.getByTestId("staff-group-s-1")).queryByText("Package 05")).not.toBeInTheDocument();
    expect(screen.queryByTestId("staff-group-s-2")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Role"), { target: { value: "" } });

    fireEvent.change(screen.getByLabelText("Organisation"), { target: { value: "org-B" } });
    expect(within(screen.getByTestId("staff-group-s-1")).queryByText("Metro JV")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Organisation"), { target: { value: "" } });

    fireEvent.change(screen.getByLabelText("Search"), { target: { value: "vikram" } });
    expect(screen.queryByTestId("staff-group-s-1")).not.toBeInTheDocument();
  });

  it("creates one allocation per chosen project, each with the ticked permissions", async () => {
    await renderPage();
    fireEvent.click(screen.getByRole("button", { name: /New allocation/ }));
    fireEvent.change(screen.getByLabelText("Staff member"), { target: { value: "s-1" } });
    fireEvent.change(screen.getByLabelText("Organisation", { selector: "#alloc-org" }), { target: { value: "org-A" } });
    fireEvent.click(screen.getByLabelText("Package 05"));
    fireEvent.click(screen.getByLabelText("Package 06"));
    fireEvent.change(screen.getByLabelText("Role", { selector: "#alloc-role" }), { target: { value: "drafter" } });
    // The role fills in its usual permissions; unticking one narrows this allocation only.
    fireEvent.click(screen.getByLabelText("Submit Drafts for Review"));
    fireEvent.change(screen.getByLabelText("End date (optional)"), { target: { value: "2027-06-30" } });
    fireEvent.click(screen.getByRole("button", { name: "Create allocation" }));

    await waitFor(() => expect(api.createStaffAllocation).toHaveBeenCalledTimes(2));
    expect(stepUp.requestToken).toHaveBeenCalledWith("expert_allocation.manage", expect.any(String), expect.any(String));
    const [first, token] = api.createStaffAllocation.mock.calls[0];
    expect(token).toBe("step-up-token");
    expect(first).toMatchObject({
      expert_user_id: "s-1",
      organization_id: "org-A",
      project_id: "p-1",
      assignment_role: "drafter",
      permissions_granted: ["dms.document.view", "drafting.request.view", "drafting.draft.edit"],
      start_date: null,
    });
    // The end date is the last moment of the chosen day, sent as an instant.
    expect(new Date(first.end_date).getTime()).toBe(new Date(2027, 5, 30, 23, 59, 59, 999).getTime());
    expect(api.createStaffAllocation.mock.calls[1][0].project_id).toBe("p-2");
  });

  it("allocates the whole organisation with no project named", async () => {
    await renderPage();
    fireEvent.click(screen.getByRole("button", { name: /New allocation/ }));
    fireEvent.change(screen.getByLabelText("Staff member"), { target: { value: "s-1" } });
    fireEvent.change(screen.getByLabelText("Organisation", { selector: "#alloc-org" }), { target: { value: "org-B" } });
    fireEvent.click(screen.getByLabelText(/Whole organisation \(every project/));
    fireEvent.change(screen.getByLabelText("Role", { selector: "#alloc-role" }), { target: { value: "drafter" } });
    fireEvent.click(screen.getByRole("button", { name: "Create allocation" }));
    await waitFor(() => expect(api.createStaffAllocation).toHaveBeenCalledTimes(1));
    expect(api.createStaffAllocation.mock.calls[0][0]).toMatchObject({ organization_id: "org-B", project_id: null });
  });

  it("warns when the account role lacks a ticked permission or one person would sign two stages", async () => {
    await renderPage();
    fireEvent.click(screen.getByRole("button", { name: /New allocation/ }));
    fireEvent.change(screen.getByLabelText("Staff member"), { target: { value: "s-2" } });
    fireEvent.change(screen.getByLabelText("Role", { selector: "#alloc-role" }), { target: { value: "drafter" } });
    expect(screen.getByTestId("role-gap-warning")).toHaveTextContent("Edit Expert Drafts");
    expect(screen.queryByTestId("signing-warning")).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Approve Final Letters"));
    expect(screen.getByTestId("signing-warning")).toHaveTextContent("give final approval");
  });

  it("does not send an incomplete allocation and shows the server's refusal", async () => {
    await renderPage();
    fireEvent.click(screen.getByRole("button", { name: /New allocation/ }));
    fireEvent.click(screen.getByRole("button", { name: "Create allocation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Choose a staff member.");
    expect(api.createStaffAllocation).not.toHaveBeenCalled();

    api.createStaffAllocation.mockRejectedValueOnce({ response: { data: { detail: "This staff account already has an allocation for the same organisation and project." } } });
    fireEvent.change(screen.getByLabelText("Staff member"), { target: { value: "s-1" } });
    fireEvent.change(screen.getByLabelText("Organisation", { selector: "#alloc-org" }), { target: { value: "org-A" } });
    fireEvent.click(screen.getByLabelText("Package 05"));
    fireEvent.change(screen.getByLabelText("Role", { selector: "#alloc-role" }), { target: { value: "drafter" } });
    fireEvent.click(screen.getByRole("button", { name: "Create allocation" }));
    expect(await screen.findByText(/Package 05: This staff account already has an allocation/)).toBeInTheDocument();
  });

  it("suspends and revokes only with a reason, and resumes a suspended allocation", async () => {
    api.listStaffAllocations.mockResolvedValue([allocation(), allocation({ id: "a-9", project_id: "p-2", project_name: "Package 06", status: "inactive", state: "suspended" })]);
    await renderPage();
    const group = within(screen.getByTestId("staff-group-s-1"));
    fireEvent.click(group.getByRole("button", { name: "Suspend" }));
    const confirm = screen.getByRole("button", { name: "Suspend", hidden: false });
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByRole("button", { name: "Suspend" })).toBeDisabled();
    fireEvent.change(dialog.getByLabelText("Reason"), { target: { value: "On leave this week" } });
    fireEvent.click(dialog.getByRole("button", { name: "Suspend" }));
    await waitFor(() => expect(api.updateStaffAllocation).toHaveBeenCalledWith(
      "a-1", { status: "inactive", change_reason: "On leave this week" }, "step-up-token"));
    expect(confirm).toBeDefined();

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    fireEvent.click(within(screen.getByTestId("staff-group-s-1")).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(api.updateStaffAllocation).toHaveBeenCalledWith("a-9", { status: "active" }, "step-up-token"));

    fireEvent.click(within(screen.getByTestId("staff-group-s-1")).getAllByRole("button", { name: "Revoke" })[0]);
    const revoke = within(await screen.findByRole("dialog"));
    fireEvent.change(revoke.getByLabelText("Reason"), { target: { value: "Engagement ended" } });
    fireEvent.click(revoke.getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(api.updateStaffAllocation).toHaveBeenCalledWith(
      "a-1", { status: "revoked", change_reason: "Engagement ended" }, "step-up-token"));
  });

  it("offers no edit, suspend or revoke on a revoked allocation, only its history", async () => {
    api.getAllocationHistory.mockResolvedValue([
      { action: "created", at: "2026-12-18T06:52:00", actor_id: "u-1", actor_name: "Manish Pandey", reason: "Pilot", changes: [] },
      { action: "revoked", at: "2026-12-20T10:00:00", actor_id: "u-1", actor_name: "Manish Pandey", reason: "Engagement ended",
        changes: [{ field: "status", before: "active", after: "revoked" }] },
    ]);
    api.listStaffAllocations.mockResolvedValue([rows[3]]);
    await renderPage();
    const group = within(screen.getByTestId("staff-group-s-2"));
    expect(group.queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();
    expect(group.queryByRole("button", { name: "Revoke" })).not.toBeInTheDocument();
    expect(group.queryByRole("button", { name: "Resume" })).not.toBeInTheDocument();
    fireEvent.click(group.getByRole("button", { name: /History/ }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(await dialog.findByText("Reason: Engagement ended")).toBeInTheDocument();
    expect(dialog.getByText(/Status: active → revoked/)).toBeInTheDocument();
    expect(dialog.getAllByText(/Manish Pandey/).length).toBe(2);
  });

  it("says so when the allocations cannot be loaded instead of showing an empty list", async () => {
    api.listStaffAllocations.mockRejectedValue({ response: { data: { detail: "Not authorized" } } });
    render(<StaffAllocationsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Not authorized");
    expect(screen.queryByText(/No staff member has an allocation yet/)).not.toBeInTheDocument();
  });
});
