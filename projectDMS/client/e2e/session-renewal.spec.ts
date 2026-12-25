/**
 * Renewable sessions in a real browser, against a mocked network.
 *
 * Component evidence only: the server's answers are fixtures in the shape the
 * real routes return. It shows what the page does with them: one renewal for
 * two tabs, no sign-out while the server is busy, and a sign-in prompt over
 * the page, with what was typed still there, when the server ends the session.
 * Excluded from deployed-stack runs by `playwright.config.ts`.
 */
import { expect, test, type BrowserContext, type Page, type Route } from "@playwright/test";

const USER = {
  id: "user-1",
  email: "pat@example.test",
  organization_id: "org-A",
  roles: ["orgadmin"],
  permissions: ["dms.dashboard.view"],
};

/** The access cookie is "about to run out", so the page renews about 15 seconds in. */
const SESSION = {
  session_id: "s1",
  tier: "standard",
  access_expires_in: 1,
  idle_timeout_seconds: 1800,
  idle_expires_at: "2099-01-01T00:30:00Z",
  absolute_expires_at: "2099-01-01T12:00:00Z",
  server_time: "2099-01-01T00:00:00Z",
};

type Server = {
  renewals: { idle_seconds?: number }[];
  signIns: { email?: string; password?: string }[];
  earlierCalls: string[];
  renewal: (count: number) => { status: number; body: unknown };
};

async function json(route: Route, body: unknown, status = 200) {
  await route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

async function mockServer(context: BrowserContext, renewal: Server["renewal"]): Promise<Server> {
  const server: Server = { renewals: [], signIns: [], earlierCalls: [], renewal };
  await context.route("**/api/**", (route) => json(route, {}));
  await context.route("**/api/me", (route) => json(route, USER));
  await context.route("**/api/security-terms/status", (route) =>
    json(route, { requires_acceptance: false, active_version: null, accepted_acceptance: null })
  );
  await context.route("**/api/auth/session", (route) => json(route, { user: USER, session: SESSION }));
  await context.route("**/api/auth/refresh", async (route) => {
    server.renewals.push(route.request().postDataJSON());
    const answer = server.renewal(server.renewals.length);
    await json(route, answer.body, answer.status);
  });
  await context.route("**/api/auth/login", async (route) => {
    server.signIns.push(route.request().postDataJSON());
    await json(route, { user: USER, session: { ...SESSION, access_expires_in: 600 } });
  });
  for (const path of ["**/api/login", "**/api/refresh"]) {
    await context.route(path, async (route) => {
      server.earlierCalls.push(route.request().url());
      await json(route, { detail: "Gone" }, 410);
    });
  }
  return server;
}

const dialog = (page: Page) => page.getByTestId("session-ended-dialog");
const searchBox = (page: Page) => page.getByPlaceholder("Search...").first();

test.describe("renewable sessions in the browser", () => {
  test.setTimeout(90_000);

  test("two tabs renew once between them, and report idle time", async ({ context }) => {
    const server = await mockServer(context, () => ({ status: 200, body: { ...SESSION, access_expires_in: 600 } }));
    const first = await context.newPage();
    const second = await context.newPage();
    await first.goto("/overview");
    await second.goto("/overview");

    await expect.poll(() => server.renewals.length, { timeout: 40_000 }).toBe(1);
    // Long enough for the second tab's own timer to have fired as well.
    await first.waitForTimeout(8_000);
    expect(server.renewals).toHaveLength(1);
    expect(typeof server.renewals[0].idle_seconds).toBe("number");
    expect(server.earlierCalls).toHaveLength(0);
    await expect(dialog(first)).toHaveCount(0);
    await expect(dialog(second)).toHaveCount(0);
  });

  test("a busy server signs nobody out", async ({ context }) => {
    const server = await mockServer(context, () => ({ status: 503, body: { detail: "busy" } }));
    const page = await context.newPage();
    await page.goto("/overview");
    await searchBox(page).fill("half-written text");

    await expect.poll(() => server.renewals.length, { timeout: 40_000 }).toBeGreaterThan(0);
    await page.waitForTimeout(2_000);
    await expect(dialog(page)).toHaveCount(0);
    expect(new URL(page.url()).pathname).toBe("/overview");
    await expect(searchBox(page)).toHaveValue("half-written text");
  });

  test("an ended session asks for the password over the page and keeps what was typed", async ({ context }) => {
    const server = await mockServer(context, () => ({
      status: 401,
      body: { code: "session_idle", detail: "You were signed out after a period of inactivity" },
    }));
    const page = await context.newPage();
    await page.goto("/overview");
    await searchBox(page).fill("half-written text");

    await expect(dialog(page)).toBeVisible({ timeout: 40_000 });
    await expect(dialog(page)).toContainText("inactivity");
    await expect(dialog(page)).toContainText(USER.email);
    expect(new URL(page.url()).pathname).toBe("/overview");

    await page.getByLabel("Password").fill("the-password");
    await page.getByRole("button", { name: "Sign in", exact: true }).click();

    await expect(dialog(page)).toHaveCount(0);
    expect(server.signIns).toEqual([{ email: USER.email, password: "the-password" }]);
    expect(server.earlierCalls).toHaveLength(0);
    expect(new URL(page.url()).pathname).toBe("/overview");
    await expect(searchBox(page)).toHaveValue("half-written text");

    // Nothing that authenticates was left where script can read it.
    const stored = await page.evaluate(() =>
      JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])
    );
    expect(stored).not.toContain("the-password");
    expect(stored.toLowerCase()).not.toContain("token");
  });
});
