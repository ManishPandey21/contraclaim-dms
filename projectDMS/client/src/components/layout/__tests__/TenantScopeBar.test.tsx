import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import TenantScopeBar from "../TenantScopeBar";

const tenant = vi.hoisted(() => ({
  value: {} as Record<string, unknown>,
}));

vi.mock("@/contexts/TenantContext", () => ({
  ALL_ORGS: "ALL_ORGS",
  ALL_PROJECTS: "ALL_PROJECTS",
  useTenant: () => tenant.value,
}));

const base = {
  organizations: [{ _id: "o1", name: "GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE" }],
  selectedOrganization: null,
  selectedProject: null,
  canSwitchOrganization: true,
  canSwitchProject: true,
  canSelectAllScope: true,
  loading: false,
  error: null,
  selectOrganization: vi.fn(),
  selectProject: vi.fn(),
};

describe("TenantScopeBar", () => {
  it("keeps both selectors the same width whatever the options are", () => {
    // The bar used to grow with the longest option, which pushed the search field onto a
    // second row under "All Organisations" (longer project labels).
    tenant.value = {
      ...base,
      projectOptions: [
        { id: "p1", label: "GUL-SAM JV KNPCC05 (GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE)" },
      ],
      organizationSelectValue: "ALL_ORGS",
      projectSelectValue: "ALL_PROJECTS",
    };
    const { rerender } = render(<TenantScopeBar />);
    const widthClasses = () =>
      ["Select organisation", "Select project"].map((name) =>
        screen.getByRole("combobox", { name }).className.split(" ").filter((c) => /^(w-|max-w-|min-w-)/.test(c)).join(" "),
      );
    const underAll = widthClasses();
    expect(underAll).toEqual(["w-56 min-w-0", "w-56 min-w-0"]);

    tenant.value = {
      ...base,
      projectOptions: [{ id: "p1", label: "KNPCC05" }],
      selectedOrganization: base.organizations[0],
      organizationSelectValue: "o1",
      projectSelectValue: "ALL_PROJECTS",
    };
    rerender(<TenantScopeBar />);
    expect(widthClasses()).toEqual(underAll);
  });

  it("shows the full name of a cut-off selection on hover", () => {
    tenant.value = {
      ...base,
      projectOptions: [{ id: "p1", label: "KNPCC05" }],
      selectedOrganization: base.organizations[0],
      selectedProject: { name: "GUL-SAM JV KNPCC05" },
      organizationSelectValue: "o1",
      projectSelectValue: "p1",
    };
    render(<TenantScopeBar />);
    expect(screen.getByRole("combobox", { name: "Select organisation" })).toHaveAttribute(
      "title",
      "GULERMAK-SAM INDIA KANPUR METRO JOINT VENTURE",
    );
    expect(screen.getByRole("combobox", { name: "Select project" })).toHaveAttribute("title", "GUL-SAM JV KNPCC05");
  });
});
