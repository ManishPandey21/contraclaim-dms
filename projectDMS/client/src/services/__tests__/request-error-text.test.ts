import { describe, expect, it } from "vitest";

import { requestErrorText } from "@/services/active-scope";

const refused = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

describe("requestErrorText", () => {
  it("names the navbar when the server asks for a selection", () => {
    const error = refused(400, { code: "selection_required", message: "Select a project in the navbar to continue." });
    expect(requestErrorText(error, "Failed to update letter", "letter")).toBe(
      "Select a project in the navbar to open or change this letter.",
    );
  });

  it("says the record is in another project when the selection excludes it", () => {
    const error = refused(403, { code: "context_forbidden", message: "This record is not available." });
    expect(requestErrorText(error, "Failed to update status", "task")).toBe(
      "This task is not in the project selected in the navbar.",
    );
  });

  it("never returns an object for a structured refusal", () => {
    const error = refused(409, { code: "stale_draft", message: "The draft changed." });
    expect(requestErrorText(error, "Failed")).toBe("The draft changed.");
    expect(typeof requestErrorText(refused(422, [{ loc: ["body"], msg: "bad" }]), "Failed")).toBe("string");
    expect(requestErrorText(refused(422, [{ loc: ["body"], msg: "bad" }]), "Failed")).toBe("Failed");
  });

  it("keeps the server's own sentence, then the fallback", () => {
    expect(requestErrorText(refused(403, "Only Contract Managers can assign"), "Failed")).toBe(
      "Only Contract Managers can assign",
    );
    expect(requestErrorText(refused(500, undefined), "Failed to load letters")).toBe("Failed to load letters");
    expect(requestErrorText(new Error("Network Error"), "Failed")).toBe("Network Error");
    expect(requestErrorText(undefined, "Failed")).toBe("Failed");
  });
});
