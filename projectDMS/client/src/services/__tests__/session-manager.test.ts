import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  SESSION_ENDED_EVENT,
  adoptSession,
  csrfToken,
  idleSeconds,
  knownSessionMode,
  lastRenewalOutcome,
  renewSession,
  resetSessionManagerForTests,
  sessionEnded,
  sessionMode,
  sessionSignedOut,
  startSessionManager,
} from "../session-manager";

type Reply = { status: number; body?: unknown } | Error;

const STATE = {
  session_id: "s1",
  tier: "standard",
  access_expires_in: 600,
  idle_timeout_seconds: 1800,
  idle_expires_at: "2026-12-25T10:30:00Z",
  absolute_expires_at: "2026-12-25T22:00:00Z",
  server_time: "2026-12-25T10:00:00Z",
};

function serve(replies: Record<string, Reply[]>) {
  const calls: { path: string; method: string; body: any; headers: Record<string, string> }[] = [];
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*\/api/, "");
    calls.push({
      path,
      method: String(init?.method || "GET"),
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
      headers: (init?.headers || {}) as Record<string, string>,
    });
    const queue = replies[path] || [];
    const reply = queue.length > 1 ? queue.shift()! : queue[0];
    if (!reply) throw new Error(`unexpected request ${path}`);
    if (reply instanceof Error) throw reply;
    return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), {
      status: reply.status,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

const renewals = <T extends { path: string }>(calls: T[]) => calls.filter((call) => call.path === "/auth/refresh");

function clearCookies() {
  for (const part of document.cookie.split(";")) {
    const name = part.split("=")[0].trim();
    if (name) document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
  }
}

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-12-25T10:00:00Z") });
  resetSessionManagerForTests();
  clearCookies();
});

afterEach(() => {
  resetSessionManagerForTests();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("which scheme the server runs", () => {
  it("is the earlier one when the server does not offer renewable sessions", async () => {
    const calls = serve({ "/auth/session": [{ status: 404 }] });
    expect(await sessionMode()).toBe("earlier");
    expect(await sessionMode()).toBe("earlier");
    expect(calls).toHaveLength(1);
  });

  it("is renewable when the server answers, signed in or not", async () => {
    serve({ "/auth/session": [{ status: 401 }] });
    expect(await sessionMode()).toBe("renewable");
  });

  it("is the earlier one when something other than the real route answers 200", async () => {
    serve({ "/auth/session": [{ status: 200, body: {} }] });
    expect(await sessionMode()).toBe("earlier");
  });

  it("stays unknown, and asks again, while the server cannot be reached", async () => {
    const calls = serve({ "/auth/session": [new TypeError("offline"), { status: 404 }] });
    expect(await sessionMode()).toBe("unknown");
    expect(await sessionMode()).toBe("earlier");
    expect(calls).toHaveLength(2);
  });

  it("is taken as renewable from the session cookie before the server is asked", () => {
    document.cookie = "cc_csrf=abc; path=/";
    expect(knownSessionMode()).toBe("renewable");
  });
});

describe("the value echoed against cross-site requests", () => {
  it("prefers the session-bound cookie over the earlier one", () => {
    document.cookie = "cc_csrf_token=old; path=/";
    expect(csrfToken()).toBe("old");
    document.cookie = "cc_csrf=bound; path=/";
    expect(csrfToken()).toBe("bound");
  });
});

describe("a page that cannot read the cookie (served from another host than the API)", () => {
  it("uses the value the server reports with a sign-in", () => {
    adoptSession({ ...STATE, csrf_token: "reported" });
    expect(csrfToken()).toBe("reported");
  });

  it("asks for the value when a signed-in page loads without one", async () => {
    const calls = serve({
      "/auth/session": [{ status: 200, body: { session: STATE } }],
      "/auth/csrf": [{ status: 200, body: { csrf_token: "asked" } }],
    });
    expect(await sessionMode()).toBe("renewable");
    expect(calls.map((call) => call.path)).toEqual(["/auth/session", "/auth/csrf"]);
    expect(csrfToken()).toBe("asked");
  });

  it("takes the new value from a renewal and sends it with the next one", async () => {
    const calls = serve({ "/auth/refresh": [{ status: 200, body: { ...STATE, csrf_token: "renewed" } }] });
    await renewSession();
    vi.setSystemTime(new Date("2026-12-25T10:09:00Z"));
    await renewSession();
    expect(renewals(calls)[1].headers["X-CSRF-Token"]).toBe("renewed");
  });

  it("forgets the value at sign-out", () => {
    adoptSession({ ...STATE, csrf_token: "reported" });
    sessionSignedOut();
    expect(csrfToken()).toBeNull();
  });
});

describe("renewing", () => {
  it("shares one request between callers in the same tab", async () => {
    const calls = serve({ "/auth/refresh": [{ status: 200, body: STATE }] });
    const [first, second] = await Promise.all([renewSession(), renewSession()]);
    expect(first).toEqual({ status: "renewed" });
    expect(second).toEqual({ status: "renewed" });
    expect(renewals(calls)).toHaveLength(1);
  });

  it("reports how long the person has been idle and sends the session-bound value", async () => {
    document.cookie = "cc_csrf=bound; path=/";
    const calls = serve({ "/auth/refresh": [{ status: 200, body: STATE }] });
    startSessionManager();
    await vi.advanceTimersByTimeAsync(0);
    calls.length = 0;
    vi.setSystemTime(new Date("2026-12-25T10:07:00Z"));
    await renewSession();
    expect(calls[0].body).toEqual({ idle_seconds: 420 });
    expect(calls[0].headers["X-CSRF-Token"]).toBe("bound");
  });

  it("counts a key press or a click as activity, and a renewal as none", async () => {
    serve({ "/auth/session": [{ status: 401 }], "/auth/refresh": [{ status: 200, body: STATE }] });
    startSessionManager();
    vi.setSystemTime(new Date("2026-12-25T10:05:00Z"));
    await renewSession();
    expect(idleSeconds()).toBe(300);
    window.dispatchEvent(new Event("keydown"));
    expect(idleSeconds()).toBe(0);
  });

  it("does not ask again when another tab has just renewed", async () => {
    const calls = serve({ "/auth/refresh": [{ status: 200, body: STATE }] });
    adoptSession(STATE);
    expect(await renewSession()).toEqual({ status: "renewed" });
    expect(renewals(calls)).toHaveLength(0);
    vi.setSystemTime(new Date("2026-12-25T10:00:06Z"));
    await renewSession();
    expect(renewals(calls)).toHaveLength(1);
  });

  it("renews by itself shortly before the access cookie runs out", async () => {
    const calls = serve({ "/auth/refresh": [{ status: 200, body: STATE }] });
    adoptSession(STATE);
    await vi.advanceTimersByTimeAsync(8 * 60 * 1000);
    expect(renewals(calls)).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(60 * 1000);
    expect(renewals(calls)).toHaveLength(1);
  });

  it("tries once more, quickly, when the answer is lost on the way", async () => {
    const calls = serve({ "/auth/refresh": [new TypeError("network"), { status: 200, body: STATE }] });
    const pending = renewSession();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(await pending).toEqual({ status: "renewed" });
    expect(renewals(calls)).toHaveLength(2);
  });

  it("signs nobody out when the server cannot be reached", async () => {
    const ended = vi.fn();
    window.addEventListener(SESSION_ENDED_EVENT, ended);
    serve({ "/auth/refresh": [new TypeError("network")] });
    const pending = renewSession();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(await pending).toEqual({ status: "unavailable" });
    expect(sessionEnded()).toBeNull();
    expect(ended).not.toHaveBeenCalled();
    window.removeEventListener(SESSION_ENDED_EVENT, ended);
  });

  it.each([503, 502, 429])("signs nobody out on a %s, and tries again later", async (status) => {
    const calls = serve({ "/auth/refresh": [{ status }, { status: 200, body: STATE }] });
    expect(await renewSession()).toEqual({ status: "unavailable" });
    expect(sessionEnded()).toBeNull();
    expect(lastRenewalOutcome()).toEqual({ status: "unavailable" });
    await vi.advanceTimersByTimeAsync(2 * 60 * 1000);
    expect(renewals(calls)).toHaveLength(2);
  });

  it.each([
    ["session_idle", "inactivity"],
    ["session_expired", "time limit"],
    ["credentials_changed", "password was changed"],
    ["reuse_detected", "for your security"],
    ["session_revoked", "has been ended"],
  ])("says why when the server ends the session (%s)", async (code, phrase) => {
    const heard: any[] = [];
    const listener = (event: Event) => heard.push((event as CustomEvent).detail);
    window.addEventListener(SESSION_ENDED_EVENT, listener);
    serve({ "/auth/refresh": [{ status: 401, body: { code, detail: "ignored" } }] });
    const outcome = await renewSession();
    expect(outcome.status).toBe("ended");
    expect(sessionEnded()?.code).toBe(code);
    expect(sessionEnded()?.message).toContain(phrase);
    expect(heard).toHaveLength(1);
    window.removeEventListener(SESSION_ENDED_EVENT, listener);
  });

  it("keeps the first reason and does not ask the server again once the session has ended", async () => {
    const calls = serve({
      "/auth/refresh": [{ status: 401, body: { code: "reuse_detected" } }, { status: 401, body: { code: "no_session" } }],
    });
    await renewSession();
    const again = await renewSession();
    expect(again).toMatchObject({ status: "ended", code: "reuse_detected" });
    expect(sessionEnded()?.code).toBe("reuse_detected");
    expect(renewals(calls)).toHaveLength(1);
  });

  it("stops renewing once the session has ended", async () => {
    const calls = serve({ "/auth/refresh": [{ status: 401, body: { code: "session_idle" } }] });
    adoptSession(STATE);
    vi.setSystemTime(new Date("2026-12-25T10:00:10Z"));
    await renewSession();
    await vi.advanceTimersByTimeAsync(60 * 60 * 1000);
    expect(renewals(calls)).toHaveLength(1);
  });

  it("falls back to the earlier scheme when the server has renewable sessions switched off", async () => {
    serve({ "/auth/refresh": [{ status: 404 }] });
    expect(await renewSession()).toEqual({ status: "earlier" });
    expect(knownSessionMode()).toBe("earlier");
    expect(sessionEnded()).toBeNull();
  });
});

describe("what the browser keeps", () => {
  it("is nothing in local or session storage", async () => {
    serve({ "/auth/session": [{ status: 200, body: { session: STATE } }], "/auth/refresh": [{ status: 200, body: STATE }] });
    const local = vi.spyOn(window.localStorage, "setItem");
    const session = vi.spyOn(window.sessionStorage, "setItem");
    startSessionManager();
    await sessionMode();
    vi.setSystemTime(new Date("2026-12-25T10:00:10Z"));
    await renewSession();
    expect(local).not.toHaveBeenCalled();
    expect(session).not.toHaveBeenCalled();
  });
});
