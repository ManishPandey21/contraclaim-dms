import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import LetterInitiationForm from "@/components/letter-workflow/LetterInitiationForm";

const tenant = vi.hoisted(() => ({
  value: null as null | { selectedOrganizationId: string; selectedProjectId: string },
}));

vi.mock("@/contexts/TenantContext", () => ({ useOptionalTenant: () => tenant.value }));

const organizations = [
  { id: "org-A", name: "Organisation A" },
  { id: "org-B", name: "Organisation B" },
];
const projects = [
  { id: "proj-A1", name: "Project A1", organizationId: "org-A" },
  { id: "proj-A2", name: "Project A2", organizationId: "org-A" },
  { id: "proj-B1", name: "Project B1", organizationId: "org-B" },
];
const users = [{ id: "u-1", name: "Drafter", email: "drafter@example.com" }];

async function submitted(): Promise<Record<string, unknown>> {
  const onSubmit = vi.fn();
  const view = render(
    <LetterInitiationForm
      onSubmit={onSubmit}
      onCancel={() => {}}
      organizations={organizations as never}
      projects={projects as never}
      users={users as never}
      prefillData={{ subject: "Notice of delay", recipient: "The Engineer" }}
    />,
  );
  const title = view.container.querySelector('input[name="title"]') as HTMLInputElement;
  fireEvent.change(title, { target: { value: "Delay notice" } });
  fireEvent.submit(view.container.querySelector("form") as HTMLFormElement);
  await waitFor(() => expect(onSubmit).toHaveBeenCalled());
  return onSubmit.mock.calls[0][0];
}

describe("LetterInitiationForm and the navbar selection", () => {
  beforeEach(() => {
    tenant.value = null;
  });

  it("starts the letter in the project selected in the navbar, not the first one listed", async () => {
    tenant.value = { selectedOrganizationId: "org-B", selectedProjectId: "proj-B1" };
    const payload = await submitted();
    expect(payload.organization_id).toBe("org-B");
    expect(payload.project_id).toBe("proj-B1");
    expect(screen.queryByTestId("letter-scope-hint")).toBeNull();
  });

  it("says a project must be selected in the navbar while All Projects is selected", () => {
    tenant.value = { selectedOrganizationId: "", selectedProjectId: "" };
    render(
      <LetterInitiationForm
        onSubmit={() => {}}
        onCancel={() => {}}
        organizations={organizations as never}
        projects={projects as never}
        users={users as never}
      />,
    );
    expect(screen.getByTestId("letter-scope-hint").textContent).toContain("Select the project in the navbar first");
  });

  it("is unchanged where there is no navbar", async () => {
    const payload = await submitted();
    expect(payload.organization_id).toBe("org-A");
    expect(payload.project_id).toBe("proj-A1");
  });
});
