import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TenantScopeBar from "@/components/layout/TenantScopeBar";
import { activeScopeHeaders } from "@/services/active-scope";
import { ALL_ORGS, ALL_PROJECTS, TenantProvider } from "../TenantContext";

const { getCurrentUserProfile, listOrganizations, listProjects, getMyNavigationScope } =
  vi.hoisted(() => ({
    getCurrentUserProfile: vi.fn(),
    listOrganizations: vi.fn(),
    listProjects: vi.fn(),
    getMyNavigationScope: vi.fn(),
  }));

vi.mock("@/services/session-api", () => ({ getCurrentUserProfile }));
vi.mock("@/services/organizations-api", () => ({ listOrganizations }));
vi.mock("@/services/projects-api", () => ({ listProjects }));
vi.mock("@/services/navigation-scope-api", () => ({ getMyNavigationScope }));

const organizations = [
  { _id: "org-1", name: "Acme Infrastructure" },
  { _id: "org-2", name: "Borealis Metro" },
];
const projects = [
  { _id: "project-1", name: "North Corridor", organization_id: "org-1" },
  { _id: "project-2", name: "South Corridor", organization_id: "org-1" },
  { _id: "project-3", name: "Depot", organization_id: "org-2" },
];

function renderBar() {
  render(
    <TenantProvider>
      <TenantScopeBar />
    </TenantProvider>,
  );
}

const organisationSelect = () =>
  screen.findByRole("combobox", { name: "Select organisation" }) as Promise<HTMLSelectElement>;
const projectSelect = () =>
  screen.getByRole("combobox", { name: "Select project" }) as HTMLSelectElement;
const optionLabels = (select: HTMLSelectElement) =>
  Array.from(select.options).map((option) => option.textContent);

describe("All Organisations / All Projects", () => {
  beforeEach(() => {
    const storage = new Map<string, string>();
    vi.mocked(window.localStorage.getItem).mockImplementation(
      (key) => storage.get(key) ?? null,
    );
    vi.mocked(window.localStorage.setItem).mockImplementation((key, value) => {
      storage.set(key, String(value));
    });
    vi.mocked(window.localStorage.removeItem).mockImplementation((key) => {
      storage.delete(key);
    });
    vi.mocked(window.localStorage.clear).mockImplementation(() => storage.clear());
    window.localStorage.clear();
    vi.clearAllMocks();
    listOrganizations.mockResolvedValue(organizations);
    listProjects.mockResolvedValue(projects);
    getMyNavigationScope.mockResolvedValue({ organizations, projects });
  });

  it.each([
    ["a Super Admin", { roles: ["superadmin"], organization_id: "org-1" }],
    ["a Super User", { roles: ["superuser"], organization_id: "org-1" }],
    [
      "a ContraClaim Staff account",
      { roles: ["Letter Drafter - System"], account_type: "contraclaim_staff" },
    ],
  ])(
    "defaults %s to both All options after login and sends no scope headers",
    async (_label, profile) => {
      getCurrentUserProfile.mockResolvedValue(profile);
      renderBar();

      const organisation = await organisationSelect();
      expect(organisation.value).toBe(ALL_ORGS);
      expect(optionLabels(organisation)).toEqual([
        "All Organisations",
        "Acme Infrastructure",
        "Borealis Metro",
      ]);
      expect(projectSelect().value).toBe(ALL_PROJECTS);
      // Under "All Organisations" the projects of every authorised organisation
      // are offered, each labelled with its organisation.
      expect(optionLabels(projectSelect())).toEqual([
        "All Projects",
        "North Corridor (Acme Infrastructure)",
        "South Corridor (Acme Infrastructure)",
        "Depot (Borealis Metro)",
      ]);
      expect(activeScopeHeaders()).toEqual({});
      expect(window.localStorage.getItem("org_id")).toBeNull();
      expect(window.localStorage.getItem("proj_id")).toBeNull();
    },
  );

  it("moves between All, an organisation and a project, never sending a sentinel", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: ["superadmin"] });
    renderBar();

    fireEvent.change(await organisationSelect(), { target: { value: "org-1" } });
    await waitFor(() => expect(projectSelect().value).toBe(ALL_PROJECTS));
    expect(optionLabels(projectSelect())).toEqual([
      "All Projects",
      "North Corridor",
      "South Corridor",
    ]);
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1" });
    expect(window.localStorage.getItem("org_id")).toBe("org-1");
    expect(window.localStorage.getItem("proj_id")).toBeNull();

    fireEvent.change(projectSelect(), { target: { value: "project-2" } });
    await waitFor(() => expect(projectSelect().value).toBe("project-2"));
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1", "X-Proj-Id": "project-2" });
    expect(window.localStorage.getItem("proj_id")).toBe("project-2");

    fireEvent.change(projectSelect(), { target: { value: ALL_PROJECTS } });
    await waitFor(() => expect(projectSelect().value).toBe(ALL_PROJECTS));
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1" });
    expect(window.localStorage.getItem("proj_id")).toBeNull();

    fireEvent.change(await organisationSelect(), { target: { value: ALL_ORGS } });
    await waitFor(async () => expect((await organisationSelect()).value).toBe(ALL_ORGS));
    expect(activeScopeHeaders()).toEqual({});
    expect(window.localStorage.getItem("org_id")).toBeNull();
  });

  it("selects a project's organisation with it when picked under All Organisations", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: ["superadmin"] });
    renderBar();
    await organisationSelect();

    fireEvent.change(projectSelect(), { target: { value: "project-3" } });
    await waitFor(async () => expect((await organisationSelect()).value).toBe("org-2"));
    expect(projectSelect().value).toBe("project-3");
    expect(optionLabels(projectSelect())).toEqual(["All Projects", "Depot"]);
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-2", "X-Proj-Id": "project-3" });
    expect(window.localStorage.getItem("org_id")).toBe("org-2");
    expect(window.localStorage.getItem("proj_id")).toBe("project-3");
  });

  it("builds a ContraClaim Staff account's lists from its allocations only", async () => {
    getCurrentUserProfile.mockResolvedValue({
      roles: ["Letter Drafter - System"],
      account_type: "contraclaim_staff",
    });
    getMyNavigationScope.mockResolvedValue({
      organizations: [organizations[1]],
      projects: [projects[2]],
    });
    renderBar();

    expect(optionLabels(await organisationSelect())).toEqual([
      "All Organisations",
      "Borealis Metro",
    ]);
    expect(optionLabels(projectSelect())).toEqual(["All Projects", "Depot (Borealis Metro)"]);
    // The client-membership lists refuse a staff account; they are never asked.
    expect(listOrganizations).not.toHaveBeenCalled();
    expect(listProjects).not.toHaveBeenCalled();
  });

  it("lets a staff account allocated in two organisations move between them", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: [], account_type: "contraclaim_staff" });
    // Allocated to both Acme projects and to one Borealis project.
    getMyNavigationScope.mockResolvedValue({ organizations, projects });
    renderBar();

    expect(optionLabels(await organisationSelect())).toEqual([
      "All Organisations",
      "Acme Infrastructure",
      "Borealis Metro",
    ]);
    expect(optionLabels(projectSelect())).toEqual([
      "All Projects",
      "North Corridor (Acme Infrastructure)",
      "South Corridor (Acme Infrastructure)",
      "Depot (Borealis Metro)",
    ]);
    expect(activeScopeHeaders()).toEqual({});

    fireEvent.change(await organisationSelect(), { target: { value: "org-1" } });
    await waitFor(() =>
      expect(optionLabels(projectSelect())).toEqual([
        "All Projects",
        "North Corridor",
        "South Corridor",
      ]),
    );
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1" });

    fireEvent.change(await organisationSelect(), { target: { value: "org-2" } });
    await waitFor(() => expect(optionLabels(projectSelect())).toEqual(["All Projects", "Depot"]));
    fireEvent.change(projectSelect(), { target: { value: "project-3" } });
    await waitFor(() => expect(projectSelect().value).toBe("project-3"));
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-2", "X-Proj-Id": "project-3" });
  });

  it("shows a staff account with no live allocation only the two All options", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: [], account_type: "contraclaim_staff" });
    getMyNavigationScope.mockResolvedValue({ organizations: [], projects: [] });
    renderBar();

    expect(optionLabels(await organisationSelect())).toEqual(["All Organisations"]);
    expect(optionLabels(projectSelect())).toEqual(["All Projects"]);
    expect(activeScopeHeaders()).toEqual({});
  });

  it("does not ask for allocation scope for a client account", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: ["orgadmin"], organization_id: "org-1" });
    renderBar();
    await screen.findByText("Acme Infrastructure");
    expect(getMyNavigationScope).not.toHaveBeenCalled();
  });

  it("keeps a global role's own choice across a reload", async () => {
    window.localStorage.setItem("org_id", "org-2");
    window.localStorage.setItem("proj_id", "project-3");
    getCurrentUserProfile.mockResolvedValue({ roles: ["superadmin"] });
    renderBar();

    expect((await organisationSelect()).value).toBe("org-2");
    expect(projectSelect().value).toBe("project-3");
  });

  it.each(["orgadmin", "orguser"])(
    "offers a %s client account no All option and pre-selects a real project",
    async (role) => {
      getCurrentUserProfile.mockResolvedValue({
        roles: [role],
        organization_id: "org-1",
        account_type: "client_user",
      });
      renderBar();

      expect(await screen.findByText("Acme Infrastructure")).toBeInTheDocument();
      expect(screen.queryByRole("combobox", { name: "Select organisation" })).toBeNull();
      expect(projectSelect().value).toBe("project-1");
      expect(optionLabels(projectSelect())).toEqual(["North Corridor", "South Corridor"]);
      expect(screen.queryByText("All Organisations")).toBeNull();
      expect(screen.queryByText("All Projects")).toBeNull();
      expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1", "X-Proj-Id": "project-1" });
    },
  );

  it("ignores a sentinel from a role that may not select All", async () => {
    getCurrentUserProfile.mockResolvedValue({ roles: ["orgadmin"], organization_id: "org-1" });
    renderBar();
    await screen.findByText("Acme Infrastructure");

    fireEvent.change(projectSelect(), { target: { value: ALL_PROJECTS } });
    expect(projectSelect().value).toBe("project-1");
    expect(activeScopeHeaders()).toEqual({ "X-Org-Id": "org-1", "X-Proj-Id": "project-1" });
  });
});
