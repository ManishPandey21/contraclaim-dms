import { publicApi } from "./http";
import { adoptSession, sessionMode, type SessionState } from "./session-manager";

export interface LoginPayload {
  email: string;
  password: string;
}

export interface LoginResponse {
  /** Earlier scheme only. Renewable sessions never hand a token to script. */
  access_token?: string;
  token_type?: string;
  /** True once the browser holds the session cookies. */
  signed_in?: boolean;
  user?: { id?: string; email?: string };
}

export interface SessionProfile {
  id?: string;
  username?: string;
  email?: string;
  first_name?: string;
  last_name?: string;
  firstName?: string;
  lastName?: string;
  name?: string;
  full_name?: string;
  roles?: string[] | string;
  /** Role id -> role name, for the custom roles among `roles`. */
  role_names?: Record<string, string>;
  permissions?: string[] | string;
  organization_id?: string | null;
  projects?: string[];
  /** `client_user` or `contraclaim_staff`. */
  account_type?: string;
}

const SESSION_PROFILE_CACHE_MS = 5000;

let profileCache:
  | {
      value: SessionProfile;
      cachedAt: number;
    }
  | null = null;
let profileInFlight: Promise<SessionProfile> | null = null;

let lastKnown: { id?: string; email?: string } | null = null;

/**
 * Who was last seen signed in on this page, kept in memory only. It outlives
 * the profile cache so that the sign-in prompt can name the account after the
 * session has ended; a deliberate sign-out forgets it.
 */
export function lastKnownUser(): { id?: string; email?: string } | null {
  return lastKnown;
}

export function forgetLastKnownUser() {
  lastKnown = null;
}

export function clearSessionProfileCache() {
  profileCache = null;
  profileInFlight = null;
}

export async function loginWithPassword(
  payload: LoginPayload
): Promise<LoginResponse> {
  clearSessionProfileCache();
  if ((await sessionMode()) === "renewable") {
    const { data } = await publicApi.post<{ user?: LoginResponse["user"]; session: SessionState }>(
      "/auth/login",
      payload
    );
    clearSessionProfileCache();
    adoptSession(data.session);
    return { signed_in: true, user: data.user };
  }
  const { data } = await publicApi.post<LoginResponse>("/login", payload);
  clearSessionProfileCache();
  return { ...data, signed_in: Boolean(data?.access_token) };
}

export async function getCurrentUserProfile(options?: {
  force?: boolean;
}): Promise<SessionProfile> {
  const force = Boolean(options?.force);
  if (!force && profileCache) {
    const ageMs = Date.now() - profileCache.cachedAt;
    if (ageMs < SESSION_PROFILE_CACHE_MS) {
      return profileCache.value;
    }
  }

  if (!force && profileInFlight) {
    return profileInFlight;
  }

  profileInFlight = (async () => {
    const { data } = await publicApi.get<SessionProfile>("/me", {
      withCredentials: true,
    });

    lastKnown = { id: data?.id, email: data?.email };
    profileCache = {
      value: data,
      cachedAt: Date.now(),
    };

    return data;
  })();

  try {
    return await profileInFlight;
  } catch (error) {
    profileCache = null;
    throw error;
  } finally {
    profileInFlight = null;
  }
}
