import { expect, Page, Route, test } from "@playwright/test";

/**
 * Master Contractual Event Register: browser workflow against a STATEFUL mock
 * of `/api/**`, with invented data.
 *
 * It proves that the screen reads the register through the reading and view a
 * person chooses, shows each entry as its party's statement, sends the review
 * steps to the routes the server serves and shows the server's refusal as it
 * was given. It is a mocked suite, so it proves the screen and not a
 * deployment: `playwright.config.ts` excludes it from deployed-stack runs.
 *
 * The mock keeps the server's rules that the screen depends on: an entry is in
 * the reviewed reading only after one person checked it and in the
 * evidence-grade reading only after a second, different person did, and the
 * person who made the first check is refused the second.
 */

const ORG = { _id: "org-A", id: "org-A", name: "Aurora Engineering" };
const PROJECT = { _id: "proj-A1", id: "proj-A1", name: "Metro Package A1", organization_id: "org-A" };
const PERMISSIONS = ["dms.chronology.view", "dms.chronology.edit", "dms.chronology.verify", "dms.chronology.export", "dms.document.view",
  "dms.claim.view", "dms.claim.assess"];
const CONTRACTOR = { party_role: "contractor", party_label: "Sample Builders Ltd" };
const ENGINEER = { party_role: "engineer", party_label: "Sample Consultants" };

type Row = Record<string, any>;

class RegisterState {
  actor = "u-first";
  requests: Array<{ method: string; path: string; query: string }> = [];
  developments: Row[] = [
    { development_id: "d1", event_uuid: "e1", kind: "notice", stance: "alleges", development_date: "2026-03-01",
      summary: "The Contractor gives notice that access to the Station 4 area was handed over late.", asserted_by: CONTRACTOR,
      citation: { document_id: "doc-1", page_number: 2 }, origin: "rule", review_state: "unreviewed", reviewed_by: null,
      review_flags: [], state: "active" },
    { development_id: "d2", event_uuid: "e1", kind: "response", stance: "denies", development_date: "2026-03-10",
      summary: "The Engineer denies that the handover was late and refers to the agreed programme.", asserted_by: ENGINEER,
      citation: { document_id: "doc-2", page_number: 1 }, origin: "rule", review_state: "unreviewed", reviewed_by: null,
      review_flags: [], state: "active" },
    { development_id: "d3", event_uuid: "e2", kind: "request", stance: "requests", development_date: "2026-03-18",
      summary: "The Contractor requests release of the retention money for Section 1.", asserted_by: CONTRACTOR,
      citation: { document_id: "doc-3", page_number: 1 }, origin: "ai_model", review_state: "unreviewed", reviewed_by: null,
      review_flags: ["ambiguous_date"], state: "active" },
  ];
  potential: Row[] = [];
  events: Row[] = [
    { event_uuid: "e1", event_code: "EVT-A1-000001", title: "Late handover of the Station 4 area", category: "delay",
      review_state: "unreviewed", revision: 1, record_links: [], obligations: [] },
    { event_uuid: "e2", event_code: "EVT-A1-000002", title: "Release of retention money, Section 1", category: "payment",
      review_state: "unreviewed", revision: 1, record_links: [], obligations: [] },
  ];
}

const LABELS: Record<string, string> = {
  unreviewed: "Unreviewed suggestion", reviewed: "Party position, checked against the page", verified: "Party position, verified against the page",
};

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

function read(state: RegisterState, reading: string) {
  const allowed = reading === "live_working" ? ["unreviewed", "reviewed", "verified"] : reading === "reviewed" ? ["reviewed", "verified"] : ["verified"];
  const events = state.events
    .map((event) => {
      const developments = state.developments
        .filter((item) => item.event_uuid === event.event_uuid && item.state === "active" && allowed.includes(item.review_state))
        .map((item) => ({ ...item, label: { standing: "party_position", label: LABELS[item.review_state], open_flags: item.review_flags,
          unreviewed: item.review_state === "unreviewed", second_person_verified: item.review_state === "verified",
          page_cited: true, source_current: true, is_party_position: true } }));
      return { ...event, developments, unreviewed_developments: developments.filter((item) => item.review_state === "unreviewed").length };
    })
    .filter((event) => event.developments.length > 0);
  return { view: "master", reading, as_of_date: null, groups: [{ key: "all", label: "All", events, total: events.length }], total: events.length };
}

async function mockApi(page: Page, state: RegisterState) {
  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api/, "") || "/";
    const method = request.method();
    if (path.startsWith("/event-register")) state.requests.push({ method, path, query: url.search });

    if (path === "/csrf-token") return json(route, { csrf_token: "test-csrf" });
    if (path === "/me" || path === "/users/me") {
      return json(route, { id: state.actor, email: `${state.actor}@example.test`, roles: ["orgadmin"], permissions: PERMISSIONS,
        organization_id: ORG.id, projects: [PROJECT._id] });
    }
    if (path === "/security-terms/status") return json(route, { requires_acceptance: false });
    if (path === "/organizations") return json(route, { organizations: [ORG] });
    if (path === "/projects") return json(route, [PROJECT]);

    if (path === "/event-register/views" && method === "GET") {
      return json(route, { readings: ["evidence_grade", "live_working", "reviewed"], items: [
        { key: "master", title: "Master project chronology", reads: "", parameter: null },
        { key: "pending", title: "Pending action and deadline register", reads: "", parameter: null },
      ] });
    }
    const view = path.match(/^\/event-register\/views\/([a-z_]+)$/);
    if (view && method === "GET") {
      const reading = url.searchParams.get("reading") ?? "live_working";
      if (view[1] === "pending") {
        const open = state.developments.filter((item) => item.stance === "requests");
        return json(route, { view: "pending", reading, as_of_date: null, total: open.length, groups: [{ key: "all", label: "All", total: open.length,
          items: open.map((item) => ({ kind: "open_request", event_code: "EVT-A1-000002", event_uuid: item.event_uuid,
            date: item.development_date, due_date: null, summary: item.summary, stated_by: item.asserted_by })) }] });
      }
      return json(route, read(state, reading));
    }
    const step = path.match(/^\/event-register\/developments\/([^/]+)\/(review|verify|reject)$/);
    if (step && method === "POST") {
      const item = state.developments.find((candidate) => candidate.development_id === step[1]);
      if (!item) return json(route, { detail: "No such development in this project" }, 404);
      if (step[2] === "review") Object.assign(item, { review_state: "reviewed", reviewed_by: state.actor });
      if (step[2] === "verify") {
        if (item.reviewed_by === state.actor) {
          return json(route, { detail: "The person who reviewed an entry cannot verify it; a second, different person must" }, 409);
        }
        Object.assign(item, { review_state: "verified", verified_by: state.actor });
      }
      if (step[2] === "reject") item.state = "withdrawn";
      return json(route, item);
    }
    if (path === "/event-register/potential-claims" && method === "GET") {
      return json(route, { represented_party_recorded: true, represented_party: "contractor",
        notice: "Assessments prepared for the represented party. Not submitted, determined or adjudicated claims.",
        prepared_under_an_earlier_record: 0, items: state.potential, total: state.potential.length });
    }
    if (path === "/event-register/potential-claims" && method === "POST") {
      const body = request.postDataJSON() as Row;
      const made = { potential_claim_uuid: `p${state.potential.length + 1}`, title: body.title, perspective: "contractor_claim",
        event_uuids: body.event_references ?? [], potential_time_exposure: body.potential_time_exposure ?? [],
        potential_cost_exposure: body.potential_cost_exposure ?? [], supporting_development_ids: [], contrary_development_ids: [],
        evidence_gaps: body.evidence_gaps ?? [], recommended_actions: body.recommended_actions ?? [], linked_claim_id: null,
        review_state: "unreviewed", revision: 1, created_by: state.actor, prepared_under_current_record: true,
        what_this_is: "An assessment prepared for the represented party. Not a submitted, determined, settled or adjudicated claim." };
      state.potential.push(made);
      return json(route, made);
    }
    const assessed = path.match(/^\/event-register\/potential-claims\/([^/]+)\/review$/);
    if (assessed && method === "POST") {
      const item = state.potential.find((candidate) => candidate.potential_claim_uuid === assessed[1]);
      if (!item) return json(route, { detail: "No such potential claim in this project" }, 404);
      if (item.created_by === state.actor) return json(route, { detail: "A review is by a different person from the author" }, 409);
      item.review_state = "reviewed";
      return json(route, item);
    }
    // Shell noise (notifications, dashboards and so on) answers empty.
    return json(route, method === "GET" ? [] : {});
  });
}

/** Set E2E_SCREENSHOT_DIR to keep review screenshots of the workflow. */
async function shot(page: Page, name: string) {
  const directory = process.env.E2E_SCREENSHOT_DIR;
  if (directory) await page.screenshot({ path: `${directory}/${name}.png`, fullPage: true });
}

async function openRegister(page: Page) {
  await page.goto("/event-register");
  await expect(page.getByRole("heading", { name: "Event register", level: 1 })).toBeVisible();
}

test.describe("Event register workflow", () => {
  test.describe.configure({ timeout: 90_000 });

  test("an entry reaches each reading only by one check and then a second person's", async ({ page }) => {
    const state = new RegisterState();
    await mockApi(page, state);
    await openRegister(page);

    const card = page.getByTestId("event-EVT-A1-000001");
    await expect(card).toContainText("2026-03-01 to 2026-03-10");
    await expect(card).toContainText("2 not checked");
    await card.getByRole("button", { expanded: false }).click();
    const entry = card.getByTestId("development-d1");
    await expect(entry).toContainText("Statement of Sample Builders Ltd (contractor)");
    await expect(entry).toContainText("Page 2");
    await expect(card.getByTestId("development-d2")).toContainText("Statement of Sample Consultants (engineer)");
    // Nothing on the screen lets a person say who is right.
    for (const name of [/establish/i, /admit/i, /mark as true/i, /responsib/i, /approve/i]) {
      await expect(page.getByRole("button", { name })).toHaveCount(0);
    }
    await shot(page, "01-live-working-event-open");

    // First check.
    await entry.getByRole("button", { name: "Matches the source" }).click();
    await expect(page.getByRole("dialog")).toContainText("It does not say the statement is true.");
    await shot(page, "02-first-check-dialog");
    await page.getByRole("dialog").getByRole("button", { name: "Record check" }).click();
    await expect(entry).toContainText("Checked against the source");

    // The same person is refused the second check, in the server's words.
    await entry.getByRole("button", { name: "Second check" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Record second check" }).click();
    await expect(page.getByRole("dialog").getByRole("alert")).toContainText("a second, different person must");
    await shot(page, "03-second-check-refused");
    await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();

    // Reviewed reading: only the checked entry. Evidence-grade: nothing yet.
    await page.getByLabel("Reading", { exact: true }).selectOption("reviewed");
    await expect(page.getByTestId("reading-note")).toContainText("Not yet verified by a second person");
    await expect(page.getByTestId("event-EVT-A1-000001")).toContainText("1 entry");
    await expect(page.getByTestId("event-EVT-A1-000002")).toHaveCount(0);
    await page.getByLabel("Reading", { exact: true }).selectOption("evidence_grade");
    await expect(page.getByText("Nothing in this view has reached the evidence-grade reading yet.")).toBeVisible();
    await shot(page, "04-evidence-grade-empty");

    // A second person verifies; the entry is now evidence-grade, still as the Contractor's statement.
    // The event stays open while the reading changes.
    state.actor = "u-second";
    await page.getByLabel("Reading", { exact: true }).selectOption("reviewed");
    await page.getByTestId("development-d1").getByRole("button", { name: "Second check" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Record second check" }).click();
    await expect(page.getByTestId("development-d1")).toContainText("Checked by two people");
    await page.getByLabel("Reading", { exact: true }).selectOption("evidence_grade");
    await expect(page.getByTestId("development-d1")).toContainText("Statement of Sample Builders Ltd (contractor)");
    await shot(page, "05-evidence-grade-one-entry");

    const posts = state.requests.filter((item) => item.method === "POST").map((item) => item.path);
    expect(posts).toEqual([
      "/event-register/developments/d1/review", "/event-register/developments/d1/verify", "/event-register/developments/d1/verify"]);
    expect(state.requests.some((item) => item.query.includes("reading=evidence_grade"))).toBe(true);
  });

  test("a potential claim is prepared as an assessment and reviewed only by a second person", async ({ page }) => {
    const state = new RegisterState();
    await mockApi(page, state);
    await page.goto("/potential-claims");
    await expect(page.getByRole("heading", { name: "Potential Claims Register", level: 1 })).toBeVisible();
    await expect(page.getByTestId("register-notice")).toContainText("Prepared for the contractor.");
    await expect(page.getByText("No potential claim has been prepared yet.")).toBeVisible();

    await page.getByRole("button", { name: "Prepare a potential claim" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByLabel(/perspective/i)).toHaveCount(0);
    await dialog.getByLabel("Title").fill("Prolongation from late handover of the Station 4 area");
    await dialog.getByLabel(/Event IDs it rests on/).fill("EVT-A1-000001");
    await dialog.getByLabel(/Potential time exposure/).fill("45 days");
    await dialog.getByLabel(/Gaps in the evidence/).fill("No site diary for the first week of March");
    await dialog.getByRole("button", { name: "Save assessment" }).click();

    const entry = page.getByTestId("potential-p1");
    await expect(entry).toContainText("Contractor's potential claim");
    await expect(entry).toContainText("Not reviewed");
    await expect(entry).toContainText("Not a submitted, determined, settled or adjudicated claim");
    await expect(entry).toContainText("45 days");
    await shot(page, "07-potential-claim-prepared");

    // The author is refused the review; the server's words are shown as given.
    await entry.getByRole("button", { name: "Review", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Record review" }).click();
    await expect(page.getByRole("dialog").getByRole("alert")).toContainText("A review is by a different person from the author");
    await page.keyboard.press("Escape");

    state.actor = "u-second";
    await entry.getByRole("button", { name: "Review", exact: true }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Record review" }).click();
    await expect(entry).toContainText("Reviewed by a second person");
    await expect(entry.getByRole("button", { name: "Review", exact: true })).toHaveCount(0);
    await shot(page, "08-potential-claim-reviewed");
  });

  test("the pending view lists a request nobody has answered, and the steps stay on screen on a phone", async ({ page }) => {
    const state = new RegisterState();
    await mockApi(page, state);
    await page.setViewportSize({ width: 390, height: 844 });
    await openRegister(page);
    // The application's menu stays open at this width until a person collapses it; the page is checked beside the collapsed menu.
    await page.getByRole("button", { name: "Collapse the menu" }).click();
    await page.getByLabel("View", { exact: true }).selectOption("pending");
    await expect(page.getByText("Request without a reply")).toBeVisible();
    await expect(page.getByText("Awaiting a reply")).toBeVisible();
    await page.getByLabel("View", { exact: true }).selectOption("master");
    await page.getByTestId("event-EVT-A1-000002").getByRole("button", { expanded: false }).click();
    await expect(page.getByTestId("development-d3")).toContainText("ambiguous date");
    // Every step of the open entry is on screen without scrolling sideways.
    const viewport = page.viewportSize()!.width;
    for (const name of ["Matches the source", "Reject", "Move to another event"]) {
      const box = await page.getByTestId("development-d3").getByRole("button", { name }).boundingBox();
      expect(box && box.x >= 0 && box.x + box.width <= viewport, name).toBe(true);
    }
    await shot(page, "06-phone-event-open");
  });

  test("the menu's Event Register link opens the register", async ({ page }) => {
    const state = new RegisterState();
    await mockApi(page, state);
    await page.goto("/overview");
    const link = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Event Register" });
    await link.click();
    await expect(page).toHaveURL(/\/event-register$/);
    await expect(page.getByRole("heading", { name: "Event register", level: 1 })).toBeVisible();
    await expect(link).toHaveAttribute("aria-current", "page");
    await expect(page.getByTestId("event-EVT-A1-000001")).toBeVisible();
    await link.scrollIntoViewIfNeeded();
    await page.getByRole("heading", { name: "Event register", level: 1 }).hover();
    await shot(page, "09-menu-link-register-open");
  });

  test("on a project where the register is off, the link opens a page that says so", async ({ page }) => {
    const state = new RegisterState();
    await mockApi(page, state);
    // The server's own answer while the switch is off for the selected project.
    await page.route("**/api/event-register/**", (route) =>
      json(route, { detail: "The event register is not switched on for this project" }, 404));
    await page.goto("/overview");
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Event Register" }).click();
    await expect(page.getByRole("status")).toContainText("The event register is not switched on for this project.");
    await shot(page, "10-menu-link-register-off");
  });
});
