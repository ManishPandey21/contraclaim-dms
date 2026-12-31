import { Building2, FolderKanban } from "lucide-react";
import { ALL_ORGS, ALL_PROJECTS, useTenant } from "@/contexts/TenantContext";

// A fixed width: a select otherwise sizes itself to its longest option, so the bar grew and
// shrank with the choice ("All Organisations" lists longer project labels) and pushed the
// search field onto a second row. It may still give way when the bar itself runs out of room.
const selectClassName =
  "w-56 min-w-0 shrink truncate rounded-md border border-blue-200 bg-white px-2 py-1 text-sm font-semibold text-slate-900 shadow-sm outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-200";

const TenantScopeBar = () => {
  const {
    organizations,
    projectOptions,
    selectedOrganization,
    selectedProject,
    organizationSelectValue,
    projectSelectValue,
    canSwitchOrganization,
    canSwitchProject,
    canSelectAllScope,
    loading,
    error,
    selectOrganization,
    selectProject,
  } = useTenant();

  if (loading) {
    return (
      <div aria-label="Loading organisation and project" className="h-9 w-80 animate-pulse rounded-md bg-slate-100" />
    );
  }

  if (error) {
    return <p className="text-sm font-medium text-red-700">{error}</p>;
  }

  return (
    <div
      aria-label="Selected organisation and project"
      className="flex min-w-0 flex-wrap items-center gap-x-4 gap-y-2 xl:flex-nowrap rounded-lg border border-blue-100 bg-blue-50/70 px-3 py-2"
    >
      <div className="flex min-w-0 items-center gap-2">
        <Building2 aria-hidden="true" className="h-4 w-4 shrink-0 text-blue-700" />
        <span className="shrink-0 text-xs font-semibold uppercase tracking-wide text-slate-500">
          Organisation
        </span>
        {canSwitchOrganization ? (
          <select
            aria-label="Select organisation"
            className={selectClassName}
            title={selectedOrganization?.name || "All Organisations"}
            value={organizationSelectValue}
            onChange={(event) => selectOrganization(event.target.value)}
          >
            {canSelectAllScope ? <option value={ALL_ORGS}>All Organisations</option> : null}
            {organizations.map((organization) => (
              <option key={organization._id} value={organization._id}>
                {organization.name}
              </option>
            ))}
          </select>
        ) : (
          <strong className="max-w-56 truncate text-sm text-slate-900" title={selectedOrganization?.name}>
            {selectedOrganization?.name || "Not selected"}
          </strong>
        )}
      </div>

      <div className="hidden h-6 w-px shrink-0 bg-blue-200 sm:block" aria-hidden="true" />

      <div className="flex min-w-0 items-center gap-2">
        <FolderKanban aria-hidden="true" className="h-4 w-4 shrink-0 text-blue-700" />
        <span className="shrink-0 text-xs font-semibold uppercase tracking-wide text-slate-500">
          Project
        </span>
        {canSwitchProject ? (
          <select
            aria-label="Select project"
            className={selectClassName}
            title={selectedProject?.name || "All Projects"}
            value={projectSelectValue}
            onChange={(event) => selectProject(event.target.value)}
          >
            {canSelectAllScope ? <option value={ALL_PROJECTS}>All Projects</option> : null}
            {projectOptions.map((project) => (
              <option key={project.id} value={project.id}>
                {project.label}
              </option>
            ))}
          </select>
        ) : (
          <strong className="max-w-56 truncate text-sm text-slate-900" title={selectedProject?.name}>
            {selectedProject?.name || "Not selected"}
          </strong>
        )}
      </div>
    </div>
  );
};

export default TenantScopeBar;
