import { useCallback, useEffect, useState } from "react";
import { enhancedApi as api } from "@/services/enhanced-api";
import { getCurrentUserProfile } from "@/services/session-api";
import {
  ROLE_LABELS,
  labelForRole,
  normalizeRoleId,
} from "@/config/rolePermissions";

export type IdentityRecord = {
  id?: string | null;
  email?: string | null;
  username?: string | null;
  first_name?: string | null;
  firstName?: string | null;
  last_name?: string | null;
  lastName?: string | null;
  full_name?: string | null;
  name?: string | null;
  profile_photo_url?: string | null;
  /** Role id -> role name, as the session reports it for custom roles. */
  role_names?: Record<string, string> | null;
};

const SIDEBAR_ROLE_PRIORITY = [
  "superadmin",
  "orgadmin",
  "projectadmin",
  "contraclaim_billing_admin",
  "contraclaim_drafting_manager",
  "doccontroller",
  "reporter",
  "settings_manager",
  "orguser",
  "projectuser",
  "limited_user",
];

// A custom role is stored on the user by its database id (24 hex characters).
const ROLE_DOCUMENT_ID = /^[0-9a-f]{24}$/;

function cleanRoleNames(
  roleNames?: Record<string, string> | null,
): Record<string, string> {
  const cleaned: Record<string, string> = {};
  Object.entries(roleNames || {}).forEach(([id, name]) => {
    const key = normalizeRoleId(id);
    const value = String(name || "").trim();
    if (key && value) cleaned[key] = value;
  });
  return cleaned;
}

/**
 * The line under the person's name in the sidebar. Built-in roles keep their
 * fixed labels; a custom role is shown by the name the session reports for it,
 * and never by its raw id.
 */
export function resolveSidebarRoleLabel(
  roles: string[],
  roleNames?: Record<string, string> | null,
): string {
  const held = (roles || []).map((role) => normalizeRoleId(role)).filter(Boolean);
  const selected =
    SIDEBAR_ROLE_PRIORITY.find((role) => held.includes(role)) || held[0];
  if (!selected) return "User";
  if (ROLE_LABELS[selected]) return ROLE_LABELS[selected];
  const named = cleanRoleNames(roleNames)[selected];
  if (named) return named;
  if (ROLE_DOCUMENT_ID.test(selected)) return "User";
  return labelForRole(selected);
}

export function resolveSidebarIdentity(
  profile?: IdentityRecord | null,
  session?: IdentityRecord | null,
) {
  const clean = (value: unknown) => String(value || "").trim();
  const fullName = (record?: IdentityRecord | null) => {
    if (!record) return "";
    const first = clean(record.first_name ?? record.firstName);
    const last = clean(record.last_name ?? record.lastName);
    return (
      `${first} ${last}`.trim() ||
      clean(record.full_name) ||
      clean(record.name) ||
      clean(record.username)
    );
  };

  const displayName =
    fullName(profile) ||
    fullName(session) ||
    clean(profile?.email) ||
    clean(session?.email) ||
    clean(session?.id) ||
    "User";
  const parts = displayName.split(/\s+/).filter(Boolean);
  const initials =
    ((parts[0]?.[0] || "U") +
      (parts[1]?.[0] || parts[0]?.[1] || ""))
      .toUpperCase()
      .slice(0, 2);

  return {
    displayName,
    initials,
    profilePhotoUrl: clean(profile?.profile_photo_url),
    roleNames: cleanRoleNames(session?.role_names),
  };
}

export function useSidebarIdentity() {
  const [identity, setIdentity] = useState(() => resolveSidebarIdentity());

  const load = useCallback(async () => {
    const [profileResult, sessionResult] = await Promise.allSettled([
      api.getProfile(),
      getCurrentUserProfile(),
    ]);
    setIdentity(
      resolveSidebarIdentity(
        profileResult.status === "fulfilled"
          ? (profileResult.value as IdentityRecord)
          : null,
        sessionResult.status === "fulfilled"
          ? (sessionResult.value as IdentityRecord)
          : null,
      ),
    );
  }, []);

  useEffect(() => {
    void load();
    const refresh = () => void load();
    window.addEventListener("profile-updated", refresh);
    return () => window.removeEventListener("profile-updated", refresh);
  }, [load]);

  return identity;
}
