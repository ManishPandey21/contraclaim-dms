import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import Sidebar from "../Sidebar";

const rbac = vi.hoisted(() => ({ permissions: [] as string[], roles: [] as string[] }));

vi.mock("@/hooks/useRBAC", () => ({
  default: () => ({
    roles: rbac.roles,
    permissions: new Set(rbac.permissions),
    can: (permission: string) => rbac.permissions.includes(permission),
    loading: false,
    error: null,
  }),
}));
vi.mock("@/hooks/useSidebarIdentity", () => ({
  resolveSidebarRoleLabel: () => "Sample Role",
  useSidebarIdentity: () => ({ displayName: "Sample Person", initials: "SP", profilePhotoUrl: null, roleNames: {} }),
}));
vi.mock("@/stores/useWorkspaceLayoutStore", () => ({
  useWorkspaceLayoutStore: (pick: (state: { sidebarCollapsed: boolean; toggleSidebar: () => void }) => unknown) =>
    pick({ sidebarCollapsed: false, toggleSidebar: () => undefined }),
}));

function renderSidebar(permissions: string[], path = "/overview") {
  rbac.permissions = permissions;
  render(
    <MemoryRouter initialEntries={[path]}>
      <Sidebar />
    </MemoryRouter>,
  );
  return within(screen.getByRole("navigation", { name: "Main" }));
}

describe("Sidebar: Event Register link", () => {
  beforeEach(() => {
    rbac.permissions = [];
    rbac.roles = [];
  });

  it("offers the Event Register to a person who may view the chronology", () => {
    const menu = renderSidebar(["dms.chronology.view"]);
    expect(menu.getByRole("link", { name: "Event Register" })).toHaveAttribute("href", "/event-register");
  });

  it("places it straight after the Chronology Builder", () => {
    const menu = renderSidebar(["dms.chronology.view"]);
    const labels = menu.getAllByRole("link").map((link) => link.textContent);
    expect(labels.indexOf("Event Register")).toBe(labels.indexOf("Chronology Builder") + 1);
  });

  it("hides it from a person without that permission", () => {
    const menu = renderSidebar(["dms.document.view", "dms.claim.view"]);
    expect(menu.queryByRole("link", { name: "Event Register" })).not.toBeInTheDocument();
  });

  it("marks it as the current page on /event-register", () => {
    const menu = renderSidebar(["dms.chronology.view"], "/event-register");
    expect(menu.getByRole("link", { name: "Event Register" })).toHaveAttribute("aria-current", "page");
  });
});
