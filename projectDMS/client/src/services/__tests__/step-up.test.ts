import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const post = vi.fn();
vi.mock("../api", () => ({ api: { post: (...args: unknown[]) => post(...args) } }));

import {
  clearCachedStepUpToken,
  getCachedStepUpToken,
  requestStepUpToken,
  runWithStepUp,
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

describe("a request the server may ask to be confirmed", () => {
  const stepUpRefusal = () =>
    new Error("Step-up verification is required for this action");

  beforeEach(() => {
    clearCachedStepUpToken();
    post.mockReset();
  });

  it("does not ask for a password when the server does not need one", async () => {
    const requestToken = vi.fn();
    const run = vi.fn().mockResolvedValue("saved");

    await expect(runWithStepUp(requestToken, "users.security_update", "Confirm", run)).resolves.toBe("saved");

    expect(run).toHaveBeenCalledTimes(1);
    expect(run).toHaveBeenCalledWith();
    expect(requestToken).not.toHaveBeenCalled();
  });

  it("asks once and repeats the request with the proof when the server needs one", async () => {
    const requestToken = vi.fn().mockResolvedValue("proof");
    const run = vi.fn().mockRejectedValueOnce(stepUpRefusal()).mockResolvedValue("saved");

    await expect(runWithStepUp(requestToken, "users.security_update", "Confirm", run)).resolves.toBe("saved");

    expect(requestToken).toHaveBeenCalledWith("users.security_update", "Confirm", expect.any(String));
    expect(run).toHaveBeenNthCalledWith(2, "proof");
    expect(run).toHaveBeenCalledTimes(2);
  });

  it("passes any other failure on without asking or repeating", async () => {
    const requestToken = vi.fn();
    const run = vi.fn().mockRejectedValue(new Error("User not found"));

    await expect(runWithStepUp(requestToken, "users.security_update", "Confirm", run)).rejects.toThrow("User not found");

    expect(run).toHaveBeenCalledTimes(1);
    expect(requestToken).not.toHaveBeenCalled();
  });

  it("does not send the request at all when the person cancels", async () => {
    const requestToken = vi.fn().mockRejectedValue(new Error("Step-up verification was cancelled."));
    const run = vi.fn().mockRejectedValueOnce(stepUpRefusal());

    await expect(runWithStepUp(requestToken, "users.security_update", "Confirm", run)).rejects.toThrow("cancelled");

    expect(run).toHaveBeenCalledTimes(1);
  });

  it("never sends it a third time, and forgets a proof the server refused", async () => {
    post.mockResolvedValue({ data: { step_up_token: "stale", expires_in: 300 } });
    await requestStepUpToken("users.security_update", "secret");
    const requestToken = vi.fn().mockResolvedValue("stale");
    const run = vi.fn().mockRejectedValue(stepUpRefusal());

    await expect(runWithStepUp(requestToken, "users.security_update", "Confirm", run)).rejects.toThrow("Step-up");

    expect(run).toHaveBeenCalledTimes(2);
    expect(getCachedStepUpToken("users.security_update")).toBeNull();
  });
});
