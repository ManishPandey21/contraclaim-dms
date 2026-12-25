import { describe, it, expect, vi, beforeEach } from "vitest";

const apiGet = vi.fn();
vi.mock("../api", () => ({ api: { get: (...args: any[]) => apiGet(...args) } }));

import { fetchBenchAvailability } from "../letter-bench-api";

describe("fetchBenchAvailability", () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiGet.mockResolvedValue({ data: { enabled: true, rollout_mode: "canary" } });
  });

  it("names the organisation being worked in, so a staff account with none of its own is answered for it", async () => {
    await fetchBenchAvailability("org-a");
    expect(apiGet).toHaveBeenCalledWith("/letters/bench/availability", { params: { organization_id: "org-a" } });
  });

  it("names nothing under All Organisations", async () => {
    await fetchBenchAvailability(undefined);
    expect(apiGet).toHaveBeenCalledWith("/letters/bench/availability", { params: undefined });
  });
});
