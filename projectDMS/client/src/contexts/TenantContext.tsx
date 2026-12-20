import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { normalizeRoleId } from "@/config/rolePermissions";
import {
  listOrganizations,
  type Organization,
} from "@/services/organizations-api";
import { listProjects, type Project } from "@/services/projects-api";
import { getCurrentUserProfile } from "@/services/session-api";
import { setActiveScope } from "@/services/active-scope";

const ORGANIZATION_STORAGE_KEY = "org_id";
const PROJECT_STORAGE_KEY = "proj_id";

/**
 * Navbar-only sentinels for the two synthetic options offered to the global
 * roles. They are dropdown values, never ids: they are not persisted, not sent
 * to the backend and not exposed as `selectedOrganizationId` /
 * `selectedProjectId`. "All" is the absence of a selection, which the backend
 * already answers for these roles (no `X-Org-Id` / `X-Proj-Id`: lists span the
 * principal's entitlement, record-level operations ask for a project).
 */
export const ALL_ORGS = "ALL_ORGS";
export const ALL_PROJECTS = "ALL_PROJECTS";

/**
 * Who may select "All Organisations" / "All Projects": the global roles Super
 * Admin and Super User, and ContraClaim Staff accounts ("system users"), which
 * are identified by account type rather than by role and usually have no
 * organisation of their own.
 */
const ALL_SCOPE_ROLES = ["superadmin", "superuser"];
const STAFF_ACCOUNT_TYPE = "contraclaim_staff";

function mayViewAllScope(roles: string[], accountType: unknown): boolean {
  return (
    roles.some((role) => ALL_SCOPE_ROLES.includes(role)) ||
    String(accountType || "").trim().toLowerCase() === STAFF_ACCOUNT_TYPE
  );
}

type TenantContextValue = {
  organizations: Organization[];
  projects: Project[];
  selectedOrganization: Organization | null;
  selectedProject: Project | null;
  selectedOrganizationId: string;
  selectedProjectId: string;
  canSwitchOrganization: boolean;
  canSwitchProject: boolean;
  /** True for the global roles: the navbar offers the two "All" options. */
  canSelectAllScope: boolean;
  /** The organisation dropdown's value: an organisation id, or `ALL_ORGS`. */
  organizationSelectValue: string;
  /** The project dropdown's value: a project id, or `ALL_PROJECTS`. */
  projectSelectValue: string;
  loading: boolean;
  error: string | null;
  selectOrganization: (organizationId: string) => void;
  selectProject: (projectId: string) => void;
};

const TenantContext = createContext<TenantContextValue | null>(null);

function roleList(value: string[] | string | undefined): string[] {
  const values = Array.isArray(value) ? value : String(value || "").split(",");
  return values.map((role) => normalizeRoleId(String(role))).filter(Boolean);
}

function storedValue(key: string): string {
  return typeof window === "undefined" ? "" : window.localStorage.getItem(key) || "";
}

// Until the tenant scope loads, requests carry the persisted selection; the
// backend validates it. TenantContext is the only writer of the active scope.
setActiveScope({
  organizationId: storedValue(ORGANIZATION_STORAGE_KEY),
  projectId: storedValue(PROJECT_STORAGE_KEY),
});

export function TenantProvider({ children }: React.PropsWithChildren) {
  const [organizations, setOrganizations] = useState<Organization[]>([]);
  const [projects, setProjects] = useState<Project[]>([]);
  const [roles, setRoles] = useState<string[]>([]);
  const [canSelectAllScope, setCanSelectAllScope] = useState(false);
  const [selectedOrganizationId, setSelectedOrganizationId] = useState("");
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;

    async function loadTenantScope() {
      setLoading(true);
      setError(null);
      try {
        const [profile, availableOrganizations, availableProjects] = await Promise.all([
          getCurrentUserProfile(),
          listOrganizations(),
          listProjects(),
        ]);
        if (!active) return;

        const nextRoles = roleList(profile.roles);
        const profileOrganizationId = String(profile.organization_id || "");
        const persistedOrganizationId = storedValue(ORGANIZATION_STORAGE_KEY);
        const persistedProjectId = storedValue(PROJECT_STORAGE_KEY);
        const isSystemAdmin = nextRoles.includes("superadmin");
        const mayViewAll = mayViewAllScope(nextRoles, profile.account_type);

        const organizationIds = new Set(
          availableOrganizations.map((organization) => String(organization._id)),
        );
        const projectById = new Map(
          availableProjects.map((project) => [String(project._id), project]),
        );

        // A global role starts on "All Organisations" / "All Projects" (login
        // clears the persisted keys) and afterwards keeps whatever it picked:
        // a persisted organisation, and within it a persisted project or all.
        const organizationId = mayViewAll
          ? organizationIds.has(persistedOrganizationId)
            ? persistedOrganizationId
            : ""
          : (isSystemAdmin && organizationIds.has(persistedOrganizationId)
              ? persistedOrganizationId
              : "") ||
            (organizationIds.has(profileOrganizationId) ? profileOrganizationId : "") ||
            (organizationIds.has(persistedOrganizationId) ? persistedOrganizationId : "") ||
            String(availableOrganizations[0]?._id || "");

        const projectsInOrganization = availableProjects.filter(
          (project) => String(project.organization_id) === organizationId,
        );
        const assignedProjectIds = new Set(
          (profile.projects || []).map((projectId) => String(projectId)),
        );
        const persistedProject = projectById.get(persistedProjectId);
        const persistedProjectIsValid =
          persistedProject && String(persistedProject.organization_id) === organizationId;
        const assignedProject = projectsInOrganization.find((project) =>
          assignedProjectIds.has(String(project._id)),
        );
        const projectId = persistedProjectIsValid
          ? persistedProjectId
          : mayViewAll
            ? ""
            : String(assignedProject?._id || projectsInOrganization[0]?._id || "");

        setRoles(nextRoles);
        setCanSelectAllScope(mayViewAll);
        setOrganizations(availableOrganizations);
        setProjects(availableProjects);
        setActiveScope({ organizationId, projectId });
        setSelectedOrganizationId(organizationId);
        setSelectedProjectId(projectId);
      } catch {
        if (active) {
          setError("Organisation and project details could not be loaded.");
        }
      } finally {
        if (active) setLoading(false);
      }
    }

    void loadTenantScope();
    return () => {
      active = false;
    };
  }, []);

  useEffect(() => {
    if (!selectedOrganizationId) {
      // "All Organisations": nothing is persisted, so pages that seed their own
      // filters from these keys start unfiltered too.
      if (canSelectAllScope && !loading) {
        window.localStorage.removeItem(ORGANIZATION_STORAGE_KEY);
        window.localStorage.removeItem(PROJECT_STORAGE_KEY);
      }
      return;
    }
    window.localStorage.setItem(ORGANIZATION_STORAGE_KEY, selectedOrganizationId);
    if (selectedProjectId) {
      window.localStorage.setItem(PROJECT_STORAGE_KEY, selectedProjectId);
    } else {
      window.localStorage.removeItem(PROJECT_STORAGE_KEY);
    }
  }, [canSelectAllScope, loading, selectedOrganizationId, selectedProjectId]);

  const projectsForSelectedOrganization = useMemo(
    () =>
      projects.filter(
        (project) =>
          String(project.organization_id) === String(selectedOrganizationId),
      ),
    [projects, selectedOrganizationId],
  );

  // A global role can always switch: "All" is itself a second option.
  const canSwitchOrganization =
    canSelectAllScope || (roles.includes("superadmin") && organizations.length > 1);
  const canSwitchProject =
    canSelectAllScope ||
    (roles.some((role) => ["superadmin", "orgadmin", "orguser"].includes(role)) &&
      projectsForSelectedOrganization.length > 1);

  const selectOrganization = useCallback(
    (organizationId: string) => {
      if (!canSwitchOrganization) return;
      if (organizationId === ALL_ORGS) {
        if (!canSelectAllScope || !selectedOrganizationId) return;
        window.localStorage.removeItem(ORGANIZATION_STORAGE_KEY);
        window.localStorage.removeItem(PROJECT_STORAGE_KEY);
        // Synchronously, before the routed page remounts and fetches.
        setActiveScope({ organizationId: "", projectId: "" });
        setSelectedOrganizationId("");
        setSelectedProjectId("");
        return;
      }
      if (organizationId === selectedOrganizationId) return;
      if (!organizations.some((organization) => String(organization._id) === organizationId)) {
        return;
      }
      // A global role lands on "All Projects" of the organisation it picks.
      const firstProject = canSelectAllScope
        ? undefined
        : projects.find((project) => String(project.organization_id) === organizationId);
      const firstProjectId = String(firstProject?._id || "");
      window.localStorage.setItem(ORGANIZATION_STORAGE_KEY, organizationId);
      if (firstProjectId) {
        window.localStorage.setItem(PROJECT_STORAGE_KEY, firstProjectId);
      } else {
        window.localStorage.removeItem(PROJECT_STORAGE_KEY);
      }
      // Synchronously, before the routed page remounts and fetches.
      setActiveScope({ organizationId, projectId: firstProjectId });
      setSelectedOrganizationId(organizationId);
      setSelectedProjectId(firstProjectId);
    },
    [canSelectAllScope, canSwitchOrganization, organizations, projects, selectedOrganizationId],
  );

  const selectProject = useCallback(
    (projectId: string) => {
      if (!canSwitchProject) return;
      if (projectId === ALL_PROJECTS) {
        if (!canSelectAllScope || !selectedProjectId) return;
        window.localStorage.removeItem(PROJECT_STORAGE_KEY);
        // Synchronously, before the routed page remounts and fetches.
        setActiveScope({ organizationId: selectedOrganizationId, projectId: "" });
        setSelectedProjectId("");
        window.dispatchEvent(
          new CustomEvent("tenant-context-changed", {
            detail: { organizationId: selectedOrganizationId, projectId: "" },
          }),
        );
        return;
      }
      if (projectId === selectedProjectId) return;
      const project = projectsForSelectedOrganization.find(
        (candidate) => String(candidate._id) === projectId,
      );
      if (!project) return;
      // Persist before changing React state. MainLayout remounts the routed page
      // on the state change, and many existing pages initialize their filters
      // synchronously from these storage keys.
      window.localStorage.setItem(ORGANIZATION_STORAGE_KEY, selectedOrganizationId);
      window.localStorage.setItem(PROJECT_STORAGE_KEY, projectId);
      // Synchronously, before the routed page remounts and fetches.
      setActiveScope({ organizationId: selectedOrganizationId, projectId });
      setSelectedProjectId(projectId);
      window.dispatchEvent(
        new CustomEvent("tenant-context-changed", {
          detail: { organizationId: selectedOrganizationId, projectId },
        }),
      );
    },
    [
      canSelectAllScope,
      canSwitchProject,
      projectsForSelectedOrganization,
      selectedOrganizationId,
      selectedProjectId,
    ],
  );

  const value = useMemo<TenantContextValue>(
    () => ({
      organizations,
      projects: projectsForSelectedOrganization,
      selectedOrganization:
        organizations.find(
          (organization) => String(organization._id) === selectedOrganizationId,
        ) || null,
      selectedProject:
        projectsForSelectedOrganization.find(
          (project) => String(project._id) === selectedProjectId,
        ) || null,
      selectedOrganizationId,
      selectedProjectId,
      canSwitchOrganization,
      canSwitchProject,
      canSelectAllScope,
      organizationSelectValue:
        canSelectAllScope && !selectedOrganizationId ? ALL_ORGS : selectedOrganizationId,
      projectSelectValue:
        canSelectAllScope && !selectedProjectId ? ALL_PROJECTS : selectedProjectId,
      loading,
      error,
      selectOrganization,
      selectProject,
    }),
    [
      canSelectAllScope,
      canSwitchOrganization,
      canSwitchProject,
      error,
      loading,
      organizations,
      projectsForSelectedOrganization,
      selectOrganization,
      selectProject,
      selectedOrganizationId,
      selectedProjectId,
    ],
  );

  return <TenantContext.Provider value={value}>{children}</TenantContext.Provider>;
}

/** The navbar selection, or `null` outside `TenantProvider` (isolated page tests). */
export function useOptionalTenant(): TenantContextValue | null {
  return useContext(TenantContext);
}

export function useTenant(): TenantContextValue {
  const context = useContext(TenantContext);
  if (!context) throw new Error("useTenant must be used within TenantProvider");
  return context;
}
