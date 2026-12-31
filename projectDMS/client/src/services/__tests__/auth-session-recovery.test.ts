import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const navigateTo = vi.fn();
vi.mock("../../lib/router", () => ({ navigateTo: (...args: unknown[]) => navigateTo(...args) }));
const post = vi.fn();
vi.mock("../http", () => ({ publicApi: { post: (...args: unknown[]) => post(...args), get: vi.fn() } }));
const toastError = vi.fn();
vi.mock("sonner", () => ({ toast: { error: (...args: unknown[]) => toastError(...args) } }));

import {
  SessionEndedError,
  SessionUnavailableError,
  redirectToLoginAfterSessionExpiry,
  refreshToken,
  signOutPath,
} from "../auth";
import { SESSION_ENDED_EVENT, resetSessionManagerForTests } from "../session-manager";

function serve(replies: Record<string, { status: number; body?: unknown }>) {
  const paths: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).replace(/^.*\/api/, "");
      paths.push(path);
      const reply = replies[path];
      if (!reply) throw new TypeError("network");
      return new Response(reply.body === undefined ? null : JSON.stringify(reply.body), { status: reply.status });
    })
  );
  return paths;
}

beforeEach(() => {
  resetSessionManagerForTests();
  navigateTo.mockReset();
  post.mockReset();
  toastError.mockReset();
});

afterEach(() => {
  resetSessionManagerForTests();
  vi.unstubAllGlobals();
});

describe("while the server runs the earlier scheme", () => {
  it("renews through /refresh and signs out to the sign-in page, exactly as before", async () => {
    serve({ "/auth/session": { status: 404 } });
    post.mockResolvedValue({ data: { access_token: "t" } });
    expect(await refreshToken()).toBe("t");
    expect(post).toHaveBeenCalledWith("/refresh", undefined, { withCredentials: true });
    expect(signOutPath()).toBe("/logout");

    redirectToLoginAfterSessionExpiry();
    expect(navigateTo).toHaveBeenCalledWith("/login", { replace: true });
  });
});

describe("with renewable sessions", () => {
  it("renews through the session manager and never calls /refresh", async () => {
    const paths = serve({
      "/auth/session": { status: 401 },
      "/auth/refresh": { status: 200, body: { access_expires_in: 600 } },
    });
    expect(await refreshToken()).toBe("");
    expect(paths).toContain("/auth/refresh");
    expect(post).not.toHaveBeenCalled();
    expect(signOutPath()).toBe("/auth/logout");
  });

  it("does not sign out when the server is busy", async () => {
    serve({ "/auth/session": { status: 401 }, "/auth/refresh": { status: 503 } });
    const ended = vi.fn();
    window.addEventListener(SESSION_ENDED_EVENT, ended);
    await expect(refreshToken()).rejects.toBeInstanceOf(SessionUnavailableError);

    redirectToLoginAfterSessionExpiry();
    await vi.waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError.mock.calls[0][0]).toBe("Can't reach the server");
    expect(navigateTo).not.toHaveBeenCalled();
    expect(ended).not.toHaveBeenCalled();
    window.removeEventListener(SESSION_ENDED_EVENT, ended);
  });

  it("asks for a new sign-in over the page, without leaving it, when the server ends the session", async () => {
    serve({ "/auth/session": { status: 401 }, "/auth/refresh": { status: 401, body: { code: "session_idle" } } });
    const heard: any[] = [];
    const listener = (event: Event) => heard.push((event as CustomEvent).detail);
    window.addEventListener(SESSION_ENDED_EVENT, listener);
    await expect(refreshToken()).rejects.toBeInstanceOf(SessionEndedError);

    redirectToLoginAfterSessionExpiry();
    expect(navigateTo).not.toHaveBeenCalled();
    expect(heard.at(-1)).toMatchObject({ code: "session_idle" });
    window.removeEventListener(SESSION_ENDED_EVENT, listener);
  });

  it("leaves the page alone when a request fails for another reason after a good renewal", async () => {
    serve({ "/auth/session": { status: 401 }, "/auth/refresh": { status: 200, body: { access_expires_in: 600 } } });
    await refreshToken();
    const ended = vi.fn();
    window.addEventListener(SESSION_ENDED_EVENT, ended);
    redirectToLoginAfterSessionExpiry();
    expect(ended).not.toHaveBeenCalled();
    expect(navigateTo).not.toHaveBeenCalled();
    window.removeEventListener(SESSION_ENDED_EVENT, ended);
  });
});
