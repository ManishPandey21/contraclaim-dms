/**
 * Keeps a renewable session going while the person is working, and says
 * plainly why it stopped when it stops.
 *
 * The browser holds the session in HttpOnly cookies, so nothing here ever sees
 * a token. This module only decides WHEN to ask the server for a renewal and
 * what to do with the answer:
 *
 * - one renewal at a time, in this tab and across tabs;
 * - a renewal reports how long the person has been idle, and is not itself
 *   activity, so an open tab left alone still runs into the idle limit;
 * - a server that cannot be reached is not a sign-out;
 * - a refusal carries a reason, which is shown instead of a bare redirect.
 *
 * The server decides which scheme is in use. While renewable sessions are
 * switched off there, every function here reports "earlier" and the rest of
 * the client behaves exactly as it did before.
 */

import { API_BASE_URL } from "../config/api";

export type SessionMode = "renewable" | "earlier" | "unknown";

export type SessionEndCode =
  | "no_session"
  | "invalid_token"
  | "session_expired"
  | "session_idle"
  | "session_revoked"
  | "reuse_detected"
  | "credentials_changed"
  | "account_inactive";

export type RenewalOutcome =
  | { status: "renewed" }
  | { status: "ended"; code: SessionEndCode; message: string }
  | { status: "unavailable" }
  | { status: "earlier" };

export interface SessionState {
  session_id: string;
  tier: string;
  access_expires_in: number;
  idle_timeout_seconds: number;
  idle_expires_at: string;
  absolute_expires_at: string;
  server_time: string;
  /** Given whenever the server issues a new CSRF value. */
  csrf_token?: string | null;
}

export interface SessionEndedDetail {
  code: SessionEndCode;
  message: string;
}

export const SESSION_ENDED_EVENT = "contraclaim:session-ended";
export const SESSION_RENEWED_EVENT = "contraclaim:session-renewed";

const CHANNEL_NAME = "contraclaim-session";
const RENEW_LOCK = "contraclaim-session-renew";
/** Renew this long before the access cookie runs out. */
const RENEW_AHEAD_MS = 60_000;
const MIN_RENEW_DELAY_MS = 20_000;
/**
 * The server accepts the previous token once more for a few seconds after a
 * renewal, for the case where its answer was lost on the way. One retry has to
 * land inside that, so the request is cut short and repeated quickly, once.
 */
const RENEW_TIMEOUT_MS = 6_000;
const RENEW_RETRY_DELAY_MS = 1_000;
/** A renewal another tab finished this recently covers this tab too. */
const SHARED_RENEWAL_MS = 5_000;
const LOCK_WAIT_NOTICED_MS = 20;
const PEER_NEWS_MS = 250;
const ACTIVITY_EVENTS = ["pointerdown", "keydown", "wheel", "touchstart"] as const;
const ACTIVITY_BROADCAST_MS = 5_000;

const END_MESSAGES: Record<SessionEndCode, string> = {
  no_session: "You are not signed in.",
  invalid_token: "You are not signed in.",
  session_expired: "Your session has reached its time limit. Please sign in again.",
  session_idle: "You were signed out after a period of inactivity.",
  session_revoked: "This session has been ended. Please sign in again.",
  reuse_detected: "This session was ended for your security. Please sign in again.",
  credentials_changed: "Your password was changed. Please sign in again.",
  account_inactive: "This account is not active.",
};

type ChannelMessage =
  | { type: "activity"; at: number }
  | { type: "renewed"; at: number; accessExpiresIn: number }
  | { type: "ended"; code: SessionEndCode; message: string };

let mode: SessionMode = "unknown";
let modeInFlight: Promise<SessionMode> | null = null;
let renewalInFlight: Promise<RenewalOutcome> | null = null;
let renewTimer: ReturnType<typeof setTimeout> | null = null;
let lastActivityAt = Date.now();
let lastActivityBroadcastAt = 0;
let lastRenewedAt = 0;
let lastOutcome: RenewalOutcome | null = null;
let ended: SessionEndedDetail | null = null;
let channel: BroadcastChannel | null = null;
let started = false;

const hasWindow = (): boolean => typeof window !== "undefined";

const url = (path: string): string => `${API_BASE_URL}${path}`;

function readCookie(name: string): string | null {
  if (typeof document === "undefined") return null;
  const prefix = `${name}=`;
  const found = document.cookie
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith(prefix));
  return found ? decodeURIComponent(found.slice(prefix.length)) : null;
}

/** The session-bound CSRF cookie, under the name the connection allows. */
export function sessionCsrfToken(): string | null {
  return readCookie("__Host-cc_csrf") || readCookie("cc_csrf") || issuedCsrfToken;
}

/**
 * The CSRF value as the server last reported it. A page served from another
 * host of this site than the API cannot read the cookie that carries it, so
 * the value is also kept here, in memory only, for as long as the page lives.
 */
let issuedCsrfToken: string | null = null;

function rememberCsrfToken(value: string | null | undefined): void {
  if (value) issuedCsrfToken = value;
}

/** The CSRF value to echo on a changing request, whichever scheme set it. */
export function csrfToken(): string | null {
  return sessionCsrfToken() || readCookie("cc_csrf_token");
}

export function endMessage(code: string | undefined, fallback?: string): string {
  return END_MESSAGES[code as SessionEndCode] || fallback || END_MESSAGES.no_session;
}

/** What is known right now, without asking the server. */
export function knownSessionMode(): SessionMode {
  if (mode === "unknown" && sessionCsrfToken()) return "renewable";
  return mode;
}

export function lastRenewalOutcome(): RenewalOutcome | null {
  return lastOutcome;
}

export function sessionEnded(): SessionEndedDetail | null {
  return ended;
}

function post(message: ChannelMessage): void {
  try {
    channel?.postMessage(message);
  } catch {
    // Another tab not hearing about it only costs that tab one request.
  }
}

function clearRenewTimer(): void {
  if (renewTimer !== null) {
    clearTimeout(renewTimer);
    renewTimer = null;
  }
}

function scheduleRenewal(accessExpiresInSeconds: number): void {
  clearRenewTimer();
  if (!hasWindow() || !Number.isFinite(accessExpiresInSeconds) || accessExpiresInSeconds <= 0) return;
  // Tabs opened together would otherwise all wake in the same second.
  const jitter = Math.floor(Math.random() * 5_000);
  const delay = Math.max(MIN_RENEW_DELAY_MS, accessExpiresInSeconds * 1000 - RENEW_AHEAD_MS) - jitter;
  renewTimer = setTimeout(() => {
    renewTimer = null;
    void renewSession();
  }, delay);
}

function markEnded(code: SessionEndCode, message: string, broadcast: boolean): void {
  clearRenewTimer();
  const first = ended === null;
  // The first reason is the real one. A later attempt only finds the cookies
  // gone and would replace "ended for your security" with "not signed in".
  if (first) ended = { code, message };
  if (broadcast && first) post({ type: "ended", code, message });
  if (first && hasWindow()) {
    window.dispatchEvent(new CustomEvent<SessionEndedDetail>(SESSION_ENDED_EVENT, { detail: ended }));
  }
}

function markRenewed(accessExpiresInSeconds: number, at: number, broadcast: boolean): void {
  lastRenewedAt = at;
  ended = null;
  scheduleRenewal(accessExpiresInSeconds);
  if (broadcast) post({ type: "renewed", at, accessExpiresIn: accessExpiresInSeconds });
  if (hasWindow()) window.dispatchEvent(new Event(SESSION_RENEWED_EVENT));
}

function noteActivity(): void {
  const now = Date.now();
  lastActivityAt = now;
  if (now - lastActivityBroadcastAt >= ACTIVITY_BROADCAST_MS) {
    lastActivityBroadcastAt = now;
    post({ type: "activity", at: now });
  }
}

/** Seconds since the person last did something in any tab of this browser. */
export function idleSeconds(): number {
  return Math.max(0, Math.floor((Date.now() - lastActivityAt) / 1000));
}

function onChannelMessage(event: MessageEvent<ChannelMessage>): void {
  const message = event.data;
  if (!message || typeof message !== "object") return;
  if (message.type === "activity" && typeof message.at === "number") {
    lastActivityAt = Math.max(lastActivityAt, message.at);
  } else if (message.type === "renewed") {
    mode = "renewable";
    markRenewed(message.accessExpiresIn, message.at, false);
  } else if (message.type === "ended") {
    markEnded(message.code, message.message, false);
  }
}

async function request(path: string, init: RequestInit, timeoutMs: number): Promise<Response> {
  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    return await fetch(url(path), { ...init, credentials: "include", signal: controller?.signal });
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

async function readJson<T>(response: Response): Promise<T | null> {
  try {
    return (await response.json()) as T;
  } catch {
    return null;
  }
}

/**
 * Ask the server which scheme it runs. 404 means renewable sessions are
 * switched off; anything the server did not answer clearly stays "unknown"
 * and is asked again next time.
 */
export async function sessionMode(): Promise<SessionMode> {
  if (mode !== "unknown") return mode;
  if (modeInFlight) return modeInFlight;
  modeInFlight = (async () => {
    try {
      const response = await request("/auth/session", { method: "GET" }, RENEW_TIMEOUT_MS);
      if (response.status === 404) {
        mode = "earlier";
      } else if (response.status === 200) {
        // Only the real route answers with a session. Anything else that
        // says 200 here (a catch-all page, a stub) is not renewable sessions.
        const body = await readJson<{ session?: SessionState }>(response);
        if (body?.session?.session_id) {
          mode = "renewable";
          if (!sessionCsrfToken()) await fetchCsrfToken();
          // A reading of the state, not a renewal: other tabs are not told.
          if (Date.now() - lastRenewedAt >= SHARED_RENEWAL_MS) scheduleRenewal(body.session.access_expires_in);
        } else {
          mode = "earlier";
        }
      } else if (response.status === 401) {
        mode = "renewable";
      }
    } catch {
      // Unreachable: say so by staying "unknown".
    }
    return knownSessionMode();
  })();
  try {
    return await modeInFlight;
  } finally {
    modeInFlight = null;
  }
}

/** Ask for this session's CSRF value when the page cannot read it from the cookie. */
async function fetchCsrfToken(): Promise<void> {
  try {
    const response = await request("/auth/csrf", { method: "GET" }, RENEW_TIMEOUT_MS);
    if (response.ok) rememberCsrfToken((await readJson<{ csrf_token?: string }>(response))?.csrf_token);
  } catch {
    // The next sign-in or renewal reports it again.
  }
}

/** Start the renewal clock from a state the server has just reported. */
export function adoptSession(state: SessionState): void {
  rememberCsrfToken(state.csrf_token);
  mode = "renewable";
  lastActivityAt = Date.now();
  markRenewed(state.access_expires_in, Date.now(), true);
}

async function renewOnce(): Promise<RenewalOutcome> {
  // Another tab may have renewed while this one waited its turn; the cookies
  // are shared, so that renewal is this tab's too.
  if (Date.now() - lastRenewedAt < SHARED_RENEWAL_MS) return { status: "renewed" };

  const send = () => {
    const headers: Record<string, string> = { "Content-Type": "application/json" };
    const csrf = sessionCsrfToken();
    if (csrf) headers["X-CSRF-Token"] = csrf;
    return request(
      "/auth/refresh",
      { method: "POST", headers, body: JSON.stringify({ idle_seconds: idleSeconds() }) },
      RENEW_TIMEOUT_MS
    );
  };

  let response: Response;
  try {
    response = await send();
  } catch {
    await new Promise((resolve) => setTimeout(resolve, RENEW_RETRY_DELAY_MS));
    try {
      response = await send();
    } catch {
      return { status: "unavailable" };
    }
  }

  if (response.ok) {
    const state = await readJson<SessionState>(response);
    rememberCsrfToken(state?.csrf_token);
    mode = "renewable";
    markRenewed(state?.access_expires_in ?? 0, Date.now(), true);
    return { status: "renewed" };
  }
  if (response.status === 404) {
    mode = "earlier";
    clearRenewTimer();
    return { status: "earlier" };
  }
  if (response.status === 401 || response.status === 403) {
    const body = await readJson<{ code?: string; detail?: string }>(response);
    const code = (body?.code && body.code in END_MESSAGES ? body.code : "no_session") as SessionEndCode;
    const message = endMessage(code, typeof body?.detail === "string" ? body.detail : undefined);
    markEnded(code, message, true);
    return { status: "ended", code, message };
  }
  // 429, 5xx: the session may well be fine. Try again later; sign nobody out.
  scheduleRenewal(RENEW_AHEAD_MS / 1000 + MIN_RENEW_DELAY_MS / 1000 + 30);
  return { status: "unavailable" };
}

/**
 * Renew the session. Callers in this tab share one request; tabs take turns,
 * and a tab whose turn comes just after another's renewal does not ask again.
 */
export function renewSession(): Promise<RenewalOutcome> {
  if (renewalInFlight) return renewalInFlight;
  // Over is over until the person signs in again; asking the server once more
  // cannot bring the session back.
  if (ended) return Promise.resolve({ status: "ended", ...ended });
  const flight: Promise<RenewalOutcome> = (async () => {
    try {
      const locks = typeof navigator !== "undefined" ? navigator.locks : undefined;
      const askedAt = Date.now();
      const outcome: RenewalOutcome = locks?.request
        ? await locks.request(RENEW_LOCK, async () => {
            // Having had to wait means another tab was renewing. Its news
            // travels separately from the lock, so give it a moment to land.
            if (Date.now() - askedAt > LOCK_WAIT_NOTICED_MS) {
              await new Promise((resolve) => setTimeout(resolve, PEER_NEWS_MS));
            }
            return renewOnce();
          })
        : await renewOnce();
      lastOutcome = outcome;
      return outcome;
    } finally {
      if (renewalInFlight === flight) renewalInFlight = null;
    }
  })();
  renewalInFlight = flight;
  return flight;
}

/** After a deliberate sign-out: stop renewing and tell the other tabs. */
export function sessionSignedOut(): void {
  clearRenewTimer();
  ended = null;
  issuedCsrfToken = null;
  lastRenewedAt = 0;
  lastOutcome = null;
  post({ type: "ended", code: "no_session", message: END_MESSAGES.no_session });
}

/** Listen for activity and for other tabs. Safe to call more than once. */
export function startSessionManager(): void {
  if (started || !hasWindow()) return;
  started = true;
  for (const name of ACTIVITY_EVENTS) {
    window.addEventListener(name, noteActivity, { passive: true, capture: true });
  }
  if (typeof BroadcastChannel !== "undefined") {
    channel = new BroadcastChannel(CHANNEL_NAME);
    channel.addEventListener("message", onChannelMessage);
  }
  void sessionMode();
}

/** For tests only. */
export function resetSessionManagerForTests(): void {
  clearRenewTimer();
  if (hasWindow()) {
    for (const name of ACTIVITY_EVENTS) {
      window.removeEventListener(name, noteActivity, { capture: true });
    }
  }
  channel?.close();
  channel = null;
  started = false;
  mode = "unknown";
  issuedCsrfToken = null;
  modeInFlight = null;
  renewalInFlight = null;
  lastActivityAt = Date.now();
  lastActivityBroadcastAt = 0;
  lastRenewedAt = 0;
  lastOutcome = null;
  ended = null;
}
