import { describe, it, expect, vi, beforeEach } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";

const apiGet = vi.fn();
vi.mock("@/services/api", () => ({ api: { get: (...args: any[]) => apiGet(...args), post: vi.fn(), put: vi.fn(), patch: vi.fn() } }));

const profile = vi.fn();
vi.mock("@/services/session-api", () => ({ getCurrentUserProfile: () => profile() }));

const navigationScope = vi.fn();
vi.mock("@/services/navigation-scope-api", () => ({ getMyNavigationScope: () => navigationScope() }));

vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

import { useLetterWorkflow } from "../useLetterWorkflow";

describe("useLetterWorkflow for a ContraClaim Staff drafter", () => {
  beforeEach(() => {
    apiGet.mockReset();
    apiGet.mockImplementation((url: string) => {
      if (url === "/letters") return Promise.resolve({ data: [] });
      return Promise.reject(Object.assign(new Error("forbidden"), { response: { status: 403 } }));
    });
    profile.mockReset();
    navigationScope.mockReset();
  });

  it("offers the organisations and projects its allocation names and never asks the routes that refuse it", async () => {
    profile.mockResolvedValue({ id: "staff1", roles: ["contraclaim_expert_drafter"], account_type: "contraclaim_staff" });
    navigationScope.mockResolvedValue({
      organizations: [{ _id: "org-a", name: "Pilot JV" }],
      projects: [{ _id: "proj-a", name: "KNPCC05", organization_id: "org-a" }],
    });

    const { result } = renderHook(() => useLetterWorkflow());

    await waitFor(() => expect(result.current.organizations).toHaveLength(1));
    expect(result.current.organizations[0]).toMatchObject({ id: "org-a", name: "Pilot JV" });
    expect(result.current.projects).toEqual([
      expect.objectContaining({ id: "proj-a", name: "KNPCC05", organizationId: "org-a" }),
    ]);
    const asked = apiGet.mock.calls.map((call) => call[0]);
    expect(asked).not.toContain("/organizations");
    expect(asked).not.toContain("/users");
    expect(asked).not.toContain("/projects");
    // It drafts for itself: the only assignee offered is the signed-in account.
    expect(result.current.users.map((u: any) => u.id)).toEqual(["staff1"]);
  });

  it("keeps the earlier lists for a client account", async () => {
    profile.mockResolvedValue({ id: "u1", roles: ["orgadmin"], account_type: "client_user", organization_id: "org-a" });
    apiGet.mockImplementation((url: string) => {
      if (url === "/organizations") return Promise.resolve({ data: { organizations: [{ _id: "org-a", name: "Pilot JV" }] } });
      if (url === "/projects") return Promise.resolve({ data: [{ _id: "proj-a", name: "KNPCC05", organization_id: "org-a" }] });
      if (url === "/users") return Promise.resolve({ data: [] });
      return Promise.resolve({ data: [] });
    });

    const { result } = renderHook(() => useLetterWorkflow());

    await waitFor(() => expect(result.current.organizations).toHaveLength(1));
    expect(navigationScope).not.toHaveBeenCalled();
    expect(apiGet.mock.calls.map((call) => call[0])).toContain("/organizations");
  });
});
