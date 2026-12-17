import { describe, expect, it } from "vitest";
import {
  accessTypeForScope,
  buildCustomRoleOptions,
  buildRoleNameIndex,
  findCustomRole,
  normalizeAccountType,
  roleDisplayNames,
} from "../usersRoleOptions";

const serverRoles = [
  { id: "superadmin", name: "Super Admin", scope: "system" },
  { id: "orgadmin", name: "Organization-Admin", scope: "organization" },
  { id: "orguser", name: "Organization-User", scope: "organization" },
  { id: "projectadmin", name: "Project-Admin", scope: "project" },
  { id: "projectuser", name: "Project - User", scope: "project" },
  { id: "doccontroller", name: "Document Controller", scope: "organization" },
  { id: "reporter", name: "Contract Experts- System", scope: "organization" },
  { id: "6761a1", name: "Letter Drafter - System", scope: "system" },
  { id: "6761a2", name: "Letter Reviewer - System", scope: "system" },
  { id: "6761a3", name: "Retired Role", scope: "project", is_active: false },
];

describe("user form role options", () => {
  it("offers every active role from the Roles page that is not built in", () => {
    const labels = buildCustomRoleOptions(serverRoles).map((o) => o.label);
    expect(labels).toEqual([
      "Contract Experts- System",
      "Letter Drafter - System",
      "Letter Reviewer - System",
    ]);
  });

  it("sends a custom role by its id, not by a built-in fallback", () => {
    const options = buildCustomRoleOptions(serverRoles);
    expect(findCustomRole(options, "Letter Drafter - System")?.backendRole).toBe(
      "6761a1"
    );
    // An edited user's stored role id finds the same option.
    expect(findCustomRole(options, "6761a2")?.label).toBe(
      "Letter Reviewer - System"
    );
  });

  it("does not treat a built-in role as custom", () => {
    const options = buildCustomRoleOptions(serverRoles);
    expect(findCustomRole(options, "Organization Admin")).toBeUndefined();
    expect(findCustomRole(options, "projectuser")).toBeUndefined();
    expect(findCustomRole(options, "")).toBeUndefined();
  });

  it("takes the access type from the role's scope", () => {
    expect(accessTypeForScope("system")).toBe("superUser");
    expect(accessTypeForScope("organization")).toBe("organization");
    expect(accessTypeForScope("project")).toBe("project");
    expect(accessTypeForScope(undefined)).toBe("superUser");
    const options = buildCustomRoleOptions(serverRoles);
    expect(findCustomRole(options, "Letter Drafter - System")?.accessType).toBe(
      "superUser"
    );
  });

  it("survives a missing or malformed role list", () => {
    expect(buildCustomRoleOptions(undefined)).toEqual([]);
    expect(buildCustomRoleOptions([{ name: "" }, {} as any])).toEqual([]);
  });

  it("treats anything but staff as a client user", () => {
    expect(normalizeAccountType("contraclaim_staff")).toBe("contraclaim_staff");
    expect(normalizeAccountType("client_user")).toBe("client_user");
    expect(normalizeAccountType(undefined)).toBe("client_user");
    expect(normalizeAccountType("system_service")).toBe("client_user");
  });

  it("shows a role's name in the Users table, not its stored id", () => {
    const names = buildRoleNameIndex(serverRoles);
    expect(roleDisplayNames(["6761a1"], names)).toBe("Letter Drafter - System");
    expect(roleDisplayNames(["orgadmin", "6761a2"], names)).toBe(
      "Organization-Admin, Letter Reviewer - System"
    );
    // An id the server does not list is shown as stored, never hidden.
    expect(roleDisplayNames(["unknown-role"], names)).toBe("unknown-role");
    expect(roleDisplayNames([], names)).toBe("N/A");
    expect(roleDisplayNames(undefined, {})).toBe("N/A");
  });
});
