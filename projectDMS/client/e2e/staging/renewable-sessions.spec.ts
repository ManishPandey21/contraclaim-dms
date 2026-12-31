/**
 * Renewable sessions, in a real browser against a real server.
 *
 * Unmocked. It applies only to a stack whose server has renewable sessions
 * switched on, so it also needs `E2E_RENEWABLE_SESSIONS=1`; on any other stack
 * it skips, because the routes it exercises answer 404 there by design.
 *
 * What it reads off the running system:
 *   - signing in through the page leaves the tokens in HttpOnly cookies and
 *     nothing that authenticates in browser storage;
 *   - the earlier sign-in route is closed;
 *   - the page renews by itself and the refresh cookie changes when it does;
 *   - an unsafe request needs the session's own CSRF value;
 *   - a refresh token used twice ends the session, and the page then asks for
 *     the password over itself, with what was typed still there;
 *   - leaving the browser alone past the idle limit signs it out, although the
 *     page kept renewing in the background;
 *   - signing out ends the session on the server.
 *
 * The renewal, replay and idle tests wait for real time to pass. They need the
 * stack's access lifetime to be 120 seconds or less and its idle limit 300
 * seconds or less (`AUTH_SESSION_ACCESS_TTL_SECONDS`, `AUTH_SESSION_IDLE_SECONDS`);
 * with longer settings they skip and say so.
 */
import { expect, test, type BrowserContext, type Cookie, type Page } from "@playwright/test";

import { acceptSecurityTermsIfPresented } from "./security-terms";
import { CREDENTIAL_VARS, requireStagingEnvironment } from "./staging-target";

const ENABLED = ["1", "true", "yes", "on"].includes(
  (process.env.E2E_RENEWABLE_SESSIONS ?? "").trim().toLowerCase()
);

type SessionState = { session_id: string; access_expires_in: number; idle_timeout_seconds: number };

function environment(): Record<string, string> {
  const env = requireStagingEnvironment(...CREDENTIAL_VARS);
  test.skip(!ENABLED, "Set E2E_RENEWABLE_SESSIONS=1 for a stack with renewable sessions switched on.");
  return env;
}

/** The cookie under either name: prefixed over HTTPS, bare over plain HTTP. */
async function cookie(context: BrowserContext, bare: string): Promise<Cookie | undefined> {
  const all = await context.cookies();
  return all.find((entry) => entry.name === bare || entry.name.endsWith(`-${bare}`));
}

async function signIn(page: Page, env: Record<string, string>): Promise<void> {
  await page.goto("/login");
  await page.getByLabel("Work email").fill(env.E2E_STAGING_EMAIL);
  await page.getByLabel("Password", { exact: true }).fill(env.E2E_STAGING_PASSWORD);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL((url) => !url.pathname.startsWith("/login"), { timeout: 30_000 });
}

async function sessionState(page: Page): Promise<SessionState> {
  const response = await page.request.get("/api/auth/session");
  expect(response.status()).toBe(200);
  return (await response.json()).session as SessionState;
}

const searchBox = (page: Page) => page.getByPlaceholder("Search...").first();

/** Signed in and on a working page, past the security terms if the account has not accepted them. */
async function openWorkspace(page: Page, env: Record<string, string>): Promise<void> {
  await signIn(page, env);
  await page.goto("/overview");
  await acceptSecurityTermsIfPresented(page, "/overview", searchBox(page));
  await expect(searchBox(page)).toBeVisible();
}

const dialog = (page: Page) => page.getByTestId("session-ended-dialog");

/** Something a person does, so the page counts them as present. */
async function stayActive(page: Page): Promise<void> {
  // A key that types nothing and follows no link, so the page stays as it is.
  await page.keyboard.press("Shift");
}

test.describe("renewable sessions against a running server", () => {
  test("signing in leaves the tokens in HttpOnly cookies and nothing in browser storage", async ({ page, context }) => {
    const env = environment();
    await signIn(page, env);

    const access = await cookie(context, "cc_access");
    const refresh = await cookie(context, "cc_refresh");
    const csrf = await cookie(context, "cc_csrf");
    expect(access?.httpOnly).toBe(true);
    expect(refresh?.httpOnly).toBe(true);
    expect(refresh?.path).toBe("/api/auth");
    expect(access?.sameSite).toBe("Lax");
    expect(refresh?.sameSite).toBe("Lax");
    expect(csrf?.httpOnly).toBe(false);
    if (new URL(page.url()).protocol === "https:") {
      expect(access?.name).toBe("__Host-cc_access");
      expect(refresh?.name).toBe("__Secure-cc_refresh");
      expect(access?.secure && refresh?.secure).toBe(true);
    }

    const stored = await page.evaluate(() =>
      JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])
    );
    for (const secret of [access!.value, refresh!.value, env.E2E_STAGING_PASSWORD]) {
      expect(stored).not.toContain(secret);
    }
    expect(await page.evaluate(() => document.cookie)).not.toContain(access!.value);

    expect((await page.request.get("/api/me")).status()).toBe(200);
  });

  test("the earlier sign-in and renewal routes are closed", async ({ request }) => {
    const env = environment();
    const login = await request.post("/api/login", {
      data: { email: env.E2E_STAGING_EMAIL, password: env.E2E_STAGING_PASSWORD },
    });
    expect(login.status()).toBe(410);
    expect((await request.post("/api/refresh")).status()).toBe(410);
  });

  test("an unsafe request needs this session's own CSRF value", async ({ page, context, browser }) => {
    const env = environment();
    await signIn(page, env);
    const csrf = (await cookie(context, "cc_csrf"))!.value;
    const origin = new URL(page.url()).origin;

    const missing = await page.request.post("/api/auth/logout-others", { headers: { Origin: origin } });
    expect(missing.status()).toBe(403);

    // A value that is genuine, but for another session of the same person.
    const other = await browser.newContext();
    const otherPage = await other.newPage();
    await signIn(otherPage, env);
    const foreign = (await cookie(other, "cc_csrf"))!.value;
    expect(foreign).not.toBe(csrf);
    const borrowed = await page.request.post("/api/auth/logout-others", {
      headers: { Origin: origin, "X-CSRF-Token": foreign },
    });
    expect(borrowed.status()).toBe(403);
    // Refused, so the other session is still alive.
    expect((await otherPage.request.get("/api/me")).status()).toBe(200);

    const own = await page.request.post("/api/auth/logout-others", {
      headers: { Origin: origin, "X-CSRF-Token": csrf },
    });
    expect(own.status()).toBe(200);
    expect((await own.json()).ended).toBeGreaterThanOrEqual(1);
    expect((await otherPage.request.get("/api/me")).status()).toBe(401);
    await other.close();
  });

  test("the page renews by itself, and a refresh token used twice ends the session without losing the page", async ({
    page,
    context,
    playwright,
  }) => {
    const env = environment();
    await openWorkspace(page, env);
    const state = await sessionState(page);
    test.skip(state.access_expires_in > 120, `Access lifetime is ${state.access_expires_in}s; this test needs 120s or less.`);
    test.setTimeout((state.access_expires_in + 90) * 1000 + 120_000);

    const first = (await cookie(context, "cc_refresh"))!.value;
    const search = searchBox(page);
    await search.fill("half-written text");

    // The person keeps working; the page renews before the access cookie runs out.
    await expect
      .poll(
        async () => {
          await stayActive(page);
          return (await cookie(context, "cc_refresh"))?.value;
        },
        { timeout: (state.access_expires_in + 30) * 1000, intervals: [2_000] }
      )
      .not.toBe(first);
    expect((await page.request.get("/api/me")).status()).toBe(200);
    await expect(dialog(page)).toHaveCount(0);

    // Someone else presents the token the browser has already used, after the
    // short allowance for a lost answer has passed.
    await page.waitForTimeout(12_000);
    const origin = new URL(page.url()).origin;
    const thief = await playwright.request.newContext({ baseURL: origin });
    const csrf = (await cookie(context, "cc_csrf"))!;
    const replay = await thief.post("/api/auth/refresh", {
      headers: {
        Origin: origin,
        "X-CSRF-Token": csrf.value,
        Cookie: `${(await cookie(context, "cc_refresh"))!.name}=${first}; ${csrf.name}=${csrf.value}`,
      },
      data: {},
    });
    expect(replay.status()).toBe(401);
    expect((await replay.json()).code).toBe("reuse_detected");
    await thief.dispose();

    // The real browser is signed out too, is told why, and keeps its page.
    await expect(dialog(page)).toBeVisible({ timeout: (state.access_expires_in + 30) * 1000 });
    await expect(dialog(page)).toContainText("for your security");
    await expect(search).toHaveValue("half-written text");

    await page.getByLabel("Password").fill(env.E2E_STAGING_PASSWORD);
    await page.getByRole("button", { name: "Sign in", exact: true }).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(search).toHaveValue("half-written text");
    expect((await page.request.get("/api/me")).status()).toBe(200);
  });

  test("a browser left alone is signed out at the idle limit, although the page kept renewing", async ({
    page,
    context,
  }) => {
    const env = environment();
    await openWorkspace(page, env);
    const state = await sessionState(page);
    test.skip(
      state.idle_timeout_seconds > 300 || state.access_expires_in > 120,
      `Idle limit for this account is ${state.idle_timeout_seconds}s and access lifetime ${state.access_expires_in}s; this test needs 300s and 120s or less (an administrator account has its own idle setting).`
    );
    test.setTimeout((state.idle_timeout_seconds + state.access_expires_in) * 1000 + 120_000);

    const first = (await cookie(context, "cc_refresh"))!.value;
    let renewed = false;
    const started = Date.now();
    // Nobody touches the page. Polling cookies is not activity.
    await expect
      .poll(
        async () => {
          if ((await cookie(context, "cc_refresh"))?.value !== first) renewed = true;
          return dialog(page).isVisible();
        },
        { timeout: (state.idle_timeout_seconds + state.access_expires_in + 60) * 1000, intervals: [5_000] }
      )
      .toBe(true);
    await expect(dialog(page)).toContainText("inactivity");
    expect(renewed).toBe(true);
    expect(Date.now() - started).toBeGreaterThanOrEqual((state.idle_timeout_seconds - state.access_expires_in) * 1000);
    expect((await page.request.get("/api/me")).status()).toBe(401);
  });

  test("signing out ends the session on the server", async ({ page, context, playwright }) => {
    const env = environment();
    await signIn(page, env);
    const access = (await cookie(context, "cc_access"))!;
    const csrf = (await cookie(context, "cc_csrf"))!.value;
    const origin = new URL(page.url()).origin;

    const out = await page.request.post("/api/auth/logout", { headers: { Origin: origin, "X-CSRF-Token": csrf } });
    expect(out.status()).toBe(200);
    expect(await cookie(context, "cc_access")).toBeUndefined();
    expect(await cookie(context, "cc_refresh")).toBeUndefined();

    // A copy of the access cookie taken before signing out is worth nothing now.
    const copy = await playwright.request.newContext({ baseURL: origin });
    const replay = await copy.get("/api/me", { headers: { Cookie: `${access.name}=${access.value}` } });
    expect(replay.status()).toBe(401);
    await copy.dispose();
  });
});
