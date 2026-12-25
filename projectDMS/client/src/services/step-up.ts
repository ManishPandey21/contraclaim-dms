import { api } from "./api";

// A verification is reused for the same action until shortly before the
// server stops honouring it. The server says how long that is; the fallback
// is for a response that does not.
const STEP_UP_FALLBACK_SECONDS = 300;
const STEP_UP_SAFETY_MARGIN_MS = 30 * 1000;

const cacheLifetimeMs = (expiresInSeconds: unknown) => {
  const seconds =
    typeof expiresInSeconds === "number" && expiresInSeconds > 0
      ? expiresInSeconds
      : STEP_UP_FALLBACK_SECONDS;
  return Math.max(0, seconds * 1000 - STEP_UP_SAFETY_MARGIN_MS);
};

type CachedStepUpToken = {
  token: string;
  expiresAt: number;
};

const tokenCache = new Map<string, CachedStepUpToken>();

export const STEP_UP_REQUIRED_MESSAGE =
  "Step-up verification is required for this action";

export const isStepUpRequiredError = (error: unknown) => {
  const message =
    error instanceof Error ? error.message : String((error as any)?.message || "");
  const detail = String((error as any)?.response?.data?.detail || "");
  return `${message} ${detail}`.toLowerCase().includes("step-up verification");
};

export const getCachedStepUpToken = (action: string) => {
  const cached = tokenCache.get(action);
  if (!cached || cached.expiresAt <= Date.now()) {
    tokenCache.delete(action);
    return null;
  }
  return cached.token;
};

export const clearCachedStepUpToken = (action?: string) => {
  if (action) tokenCache.delete(action);
  else tokenCache.clear();
};

export const requestStepUpToken = async (
  action: string,
  password: string
): Promise<string> => {
  const { data } = await api.post<{ step_up_token: string; expires_in?: number }>(
    "/step-up",
    { action, password }
  );
  const token = data.step_up_token;
  tokenCache.set(action, {
    token,
    expiresAt: Date.now() + cacheLifetimeMs(data.expires_in),
  });
  return token;
};

/** The action name of the last signature on a letter, on whichever route records it. */
export const LETTER_FINAL_APPROVAL_ACTION = "letters.final_approve";

/** True when the person closed the password prompt without answering it. */
export const isStepUpCancelled = (error: unknown) =>
  String((error as { message?: unknown })?.message || "").includes("Step-up verification was cancelled");

type RequestToken = (
  action: string,
  title?: string,
  description?: string
) => Promise<string>;

/**
 * Runs a request; if the server answers that it needs a password re-check,
 * asks for the password and runs the request once more with the proof.
 *
 * Only for requests the server refuses before changing anything, which is
 * what a step-up refusal is. Any other failure is passed on untouched, and
 * the request is never sent a third time.
 */
export const runWithStepUp = async <T>(
  requestToken: RequestToken,
  action: string,
  title: string,
  run: (stepUpToken?: string) => Promise<T>,
  description = "Enter your password to confirm this change."
): Promise<T> => {
  try {
    return await run();
  } catch (error) {
    if (!isStepUpRequiredError(error)) throw error;
  }
  const token = await requestToken(action, title, description);
  try {
    return await run(token);
  } catch (error) {
    // A proof the server no longer honours must not be offered again.
    if (isStepUpRequiredError(error)) clearCachedStepUpToken(action);
    throw error;
  }
};
