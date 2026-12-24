import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
vi.mock("../api", () => ({ api: { post: (...args: unknown[]) => post(...args) } }));

import {
  clearCachedStepUpToken,
  getCachedStepUpToken,
  requestStepUpToken,
} from "../step-up";

const ACTION = "users.delete";

describe("step-up verification cache", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2027-01-04T09:00:00Z"));
    clearCachedStepUpToken();
    post.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("asks for the one action it is for", async () => {
    post.mockResolvedValue({ data: { step_up_token: "t", expires_in: 300 } });
    await requestStepUpToken(ACTION, "secret");
    expect(post).toHaveBeenCalledWith("/step-up", { action: ACTION, password: "secret" });
  });

  it("reuses a verification until shortly before the server stops honouring it", async () => {
    post.mockResolvedValue({ data: { step_up_token: "t", expires_in: 300 } });
    await requestStepUpToken(ACTION, "secret");

    vi.advanceTimersByTime(4 * 60 * 1000);
    expect(getCachedStepUpToken(ACTION)).toBe("t");
    vi.advanceTimersByTime(31 * 1000); // 4 min 31 s: inside the last 30 seconds
    expect(getCachedStepUpToken(ACTION)).toBeNull();
  });

  it("follows a shorter lifetime when the server grants one", async () => {
    post.mockResolvedValue({ data: { step_up_token: "t", expires_in: 120 } });
    await requestStepUpToken(ACTION, "secret");

    vi.advanceTimersByTime(89 * 1000);
    expect(getCachedStepUpToken(ACTION)).toBe("t");
    vi.advanceTimersByTime(2 * 1000);
    expect(getCachedStepUpToken(ACTION)).toBeNull();
  });

  it("never outlives five minutes when the server does not say", async () => {
    post.mockResolvedValue({ data: { step_up_token: "t" } });
    await requestStepUpToken(ACTION, "secret");

    vi.advanceTimersByTime(5 * 60 * 1000);
    expect(getCachedStepUpToken(ACTION)).toBeNull();
  });

  it("keeps a verification for one action away from another", async () => {
    post.mockResolvedValue({ data: { step_up_token: "t", expires_in: 300 } });
    await requestStepUpToken(ACTION, "secret");
    expect(getCachedStepUpToken("organizations.delete")).toBeNull();
  });
});
