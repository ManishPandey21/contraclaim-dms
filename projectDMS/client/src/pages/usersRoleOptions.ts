/**
 * Role choices for the Add / Edit User form.
 *
 * The form used to offer a fixed list of six roles, so a role created on the
 * Roles page could never be given to anyone from the application. The six
 * built-in roles keep their existing behaviour (the access type decides which
 * backend role is sent); every other active role is offered by its own name
 * and sent to the server by its id, which the server resolves exactly.
 */

export type AccessType = "superUser" | "organization" | "project";

export type AccountType = "client_user" | "contraclaim_staff";

export const ACCOUNT_TYPE_LABELS: Record<AccountType, string> = {
  client_user: "Client user",
  contraclaim_staff: "ContraClaim staff",
};

export const BUILT_IN_ROLE_LABELS = [
  "Super Admin",
  "Organization Admin",
  "Organization User",
  "Project Admin",
  "Project User",
  "Document Controller",
] as const;

/** Every spelling under which the server stores or names a built-in role. */
const BUILT_IN_ROLE_KEYS = new Set([
  "superadmin",
  "superuser",
  "orgadmin",
  "organizationadmin",
  "orguser",
  "organizationuser",
  "projectadmin",
  "projectuser",
  "doccontroller",
  "documentcontroller",
]);

export interface ServerRole {
  id?: string;
  _id?: string;
  name?: string;
  scope?: string | null;
  is_active?: boolean | null;
}

export interface CustomRoleOption {
  /** What the dropdown shows and what the form state holds. */
  label: string;
  /** What is sent to the server in `roles`. */
  backendRole: string;
  accessType: AccessType;
}

export const normalizeRoleValue = (role?: string): string =>
  (role || "").toLowerCase().replace(/[\s_-]+/g, "");

export const accessTypeForScope = (scope?: string | null): AccessType => {
  const normalized = (scope || "").trim().toLowerCase();
  if (normalized === "project") return "project";
  if (normalized === "organization") return "organization";
  return "superUser";
};

/** Active server roles that are not one of the six built-in roles. */
export const buildCustomRoleOptions = (
  serverRoles: ServerRole[] | null | undefined
): CustomRoleOption[] => {
  const seen = new Set<string>();
  const options: CustomRoleOption[] = [];
  for (const role of serverRoles || []) {
    const label = (role?.name || "").trim();
    const backendRole = String(role?.id || role?._id || label).trim();
    if (!label || !backendRole) continue;
    if (role.is_active === false) continue;
    if (
      BUILT_IN_ROLE_KEYS.has(normalizeRoleValue(label)) ||
      BUILT_IN_ROLE_KEYS.has(normalizeRoleValue(backendRole))
    ) {
      continue;
    }
    if (seen.has(label)) continue;
    seen.add(label);
    options.push({
      label,
      backendRole,
      accessType: accessTypeForScope(role.scope),
    });
  }
  return options.sort((a, b) => a.label.localeCompare(b.label));
};

/** The custom role a form value or a stored role reference names, if any. */
export const findCustomRole = (
  options: CustomRoleOption[],
  value?: string
): CustomRoleOption | undefined => {
  const raw = (value || "").trim();
  if (!raw) return undefined;
  return options.find(
    (option) => option.label === raw || option.backendRole === raw
  );
};

export const normalizeAccountType = (value?: string | null): AccountType =>
  value === "contraclaim_staff" ? "contraclaim_staff" : "client_user";

/** Role id (as stored on a user) to the name shown on the Roles page. */
export const buildRoleNameIndex = (
  serverRoles: ServerRole[] | null | undefined
): Record<string, string> => {
  const index: Record<string, string> = {};
  for (const role of serverRoles || []) {
    const name = (role?.name || "").trim();
    if (!name) continue;
    for (const key of [role.id, role._id]) {
      const id = String(key || "").trim();
      if (id) index[id] = name;
    }
  }
  return index;
};

/**
 * What the Users table shows for a stored role reference: the role's name when
 * the server knows the id, otherwise the reference as stored. A user's roles
 * are stored as role ids, so without this a custom role shows as a raw id.
 */
export const roleDisplayNames = (
  roles: string[] | null | undefined,
  nameById: Record<string, string>
): string => {
  const names = (roles || [])
    .map((role) => String(role || "").trim())
    .filter(Boolean)
    .map((role) => nameById[role] || role);
  return names.length ? names.join(", ") : "N/A";
};
