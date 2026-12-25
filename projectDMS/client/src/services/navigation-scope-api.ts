import { api } from "./api";
import type { Organization } from "./organizations-api";
import type { Project } from "./projects-api";

export type NavigationScope = { organizations: Organization[]; projects: Project[] };

/**
 * The organisations and projects a ContraClaim Staff account may pick in the
 * navbar: the ones its own live expert allocations name, as the server reads
 * them. A staff account has no organisation of its own, so `/organizations` and
 * `/projects` refuse it; this is its only source. Any other account gets two
 * empty lists.
 */
export async function getMyNavigationScope(): Promise<NavigationScope> {
  const { data } = await api.get("/rbac-monetization/expert-allocations/my-navigation-scope");
  const rows = (value: unknown) => (Array.isArray(value) ? value : []);
  return {
    organizations: rows(data?.organizations).map((row) => ({
      _id: String(row?._id ?? ""),
      name: String(row?.name ?? ""),
    })),
    projects: rows(data?.projects).map((row) => ({
      _id: String(row?._id ?? ""),
      name: String(row?.name ?? ""),
      organization_id: String(row?.organization_id ?? ""),
    })),
  };
}
