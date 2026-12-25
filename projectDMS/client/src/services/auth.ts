/**
 * Auth helpers for JWT expiry checks, refresh, and redirect-on-expire.
 */

import { navigateTo } from "../lib/router";
import { extractErrorMessage, logError } from "../lib/error-logger";
import { publicApi } from "./http";
import { clearSessionProfileCache, forgetLastKnownUser } from "./session-api";
import {
  SESSION_ENDED_EVENT,
  type SessionEndedDetail,
  knownSessionMode,
  lastRenewalOutcome,
  renewSession,
  sessionEnded,
  sessionMode,
  sessionSignedOut,
} from "./session-manager";

/** The server could not be reached or was busy; the session itself may be fine. */
export class SessionUnavailableError extends Error {
  constructor() {
    super("The server could not be reached. You are still signed in; please try again.");
    this.name = "SessionUnavailableError";
  }
}

/** The server ended the session, and said why. */
export class SessionEndedError extends Error {
  code: string;
  constructor(code: string, message: string) {
    super(message);
    this.name = "SessionEndedError";
    this.code = code;
  }
}

let unavailableNoticeAt = 0;

let refreshInFlight: Promise<string> | null = null;

export function decodeJwt<T = any>(token: string): T | null {
  try {
    const payload = token.split(".")[1];
    const json = atob(payload.replace(/-/g, "+").replace(/_/g, "/"));
    return JSON.parse(decodeURIComponent(escape(json)));
  } catch {
    return null;
  }
}

export function secondsUntilExpiry(token: string): number {
  const payload = decodeJwt<{ exp?: number }>(token);
  if (!payload?.exp) return Number.MAX_SAFE_INTEGER;
  const now = Math.floor(Date.now() / 1000);
  return payload.exp - now;
}

export async function refreshToken(): Promise<string> {
  if (refreshInFlight) {
    return refreshInFlight;
  }

  // Renewable sessions: the session manager owns renewal. The earlier scheme
  // below is untouched and is what runs while the server has them switched off.
  if ((await sessionMode()) !== "earlier") {
    const outcome = await renewSession();
    if (outcome.status === "renewed") return "";
    if (outcome.status === "ended") throw new SessionEndedError(outcome.code, outcome.message);
    if (outcome.status === "unavailable") throw new SessionUnavailableError();
  }
  if (refreshInFlight) {
    return refreshInFlight;
  }

  refreshInFlight = (async () => {
    const { data } = await publicApi.post<{ access_token?: string }>(
      "/refresh",
      undefined,
      { withCredentials: true }
    );

    const newToken = data?.access_token;
    if (!newToken) throw new Error("No access_token in refresh response");

    // The backend refreshes the HttpOnly auth cookie. Keep the returned token
    // out of localStorage to avoid turning XSS into session theft. Refreshing
    // the same session must not dispatch auth-state-changed, otherwise every
    // authenticated API call can fan out into /me refresh loops.
    return newToken;
  })();

  try {
    return await refreshInFlight;
  } catch (error) {
    throw new Error(extractErrorMessage(error, "Unable to refresh session."));
  } finally {
    refreshInFlight = null;
  }
}

export function clearSession() {
  try {
    clearSessionProfileCache();
    forgetLastKnownUser();
    window.localStorage.removeItem("accessToken");
    // Also clear demo headers if they were set
    window.localStorage.removeItem("user_id");
    window.localStorage.removeItem("user_roles");
    window.localStorage.removeItem("org_id");
    window.localStorage.removeItem("proj_id");
    window.localStorage.removeItem("profile_cache");
  } catch {
    // no-op
  }
}

export function logoutAndRedirect(redirectPath: string = "/") {
  try {
    clearSession();
  } finally {
    // Prefer SPA navigation (fallback handled inside navigateTo)
    navigateTo(redirectPath, { replace: true });
  }
}

/** True when the last attempt to keep the session failed only because the server was out of reach. */
export function sessionIsOnlyUnreachable(): boolean {
  return knownSessionMode() !== "earlier" && lastRenewalOutcome()?.status === "unavailable";
}

/** The error to show for a request that could not be authenticated just now. */
export function sessionRecoveryError(): Error {
  if (sessionIsOnlyUnreachable()) return new SessionUnavailableError();
  const ended = sessionEnded();
  if (ended) return new SessionEndedError(ended.code, ended.message);
  return new Error("Session expired. Redirecting to login.");
}

/**
 * What every "the session could not be kept" path ends in.
 *
 * Earlier scheme: sign out and go to the sign-in page, as before.
 * Renewable sessions: an unreachable server signs nobody out, and an ended
 * session opens the sign-in prompt over the page, so unsaved work stays put.
 */
export function redirectToLoginAfterSessionExpiry() {
  if (knownSessionMode() === "earlier") {
    logoutAndRedirect("/login");
    return;
  }
  if (sessionIsOnlyUnreachable()) {
    const now = Date.now();
    if (now - unavailableNoticeAt > 10_000) {
      unavailableNoticeAt = now;
      void import("sonner").then(({ toast }) =>
        toast.error("Can't reach the server", {
          description: "You are still signed in and nothing on this page is lost. Please try again in a moment.",
        })
      );
    }
    return;
  }
  // Only an end the server itself reported opens the prompt. A request that
  // failed for another reason after a good renewal is that request's error.
  const detail = sessionEnded();
  if (!detail || typeof window === "undefined") return;
  clearSessionProfileCache();
  window.dispatchEvent(new CustomEvent<SessionEndedDetail>(SESSION_ENDED_EVENT, { detail }));
}

/** Where a sign-out request goes under the scheme in use. */
export function signOutPath(): string {
  return knownSessionMode() === "renewable" ? "/auth/logout" : "/logout";
}

export async function logout(): Promise<void> {
  try {
    await publicApi.post(signOutPath(), undefined, { withCredentials: true });
    sessionSignedOut();
  } catch (error) {
    logError(error, {
      scope: "auth",
      action: "logout",
    });
  } finally {
    logoutAndRedirect("/");
  }
}

/**
 * Ensure token is valid. If it's expiring within thresholdSec, refresh silently.
 * On refresh failure, redirect to login.
 */
export async function ensureValidToken(
  thresholdSec: number = 120
): Promise<void> {
  void thresholdSec;
  // With HttpOnly cookie auth the client cannot safely inspect token expiry.
  // Authenticated API wrappers handle expiry by refreshing once after a 401.
  // Proactive refresh here would run before every API call and can create
  // /refresh -> auth-state -> /me request storms.
}
