import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  resolveSidebarIdentity,
  resolveSidebarRoleLabel,
  useSidebarIdentity,
} from "../useSidebarIdentity";

const { getProfile, getCurrentUserProfile } = vi.hoisted(() => ({
  getProfile: vi.fn(),
  getCurrentUserProfile: vi.fn(),
}));

vi.mock("@/services/enhanced-api", () => ({
  enhancedApi: { getProfile },
}));
vi.mock("@/services/session-api", () => ({ getCurrentUserProfile }));

function IdentityProbe() {
  const identity = useSidebarIdentity();
  return (
    <div>
      <span>{identity.displayName}</span>
      <span>{identity.initials}</span>
      <span data-testid="role-names">{JSON.stringify(identity.roleNames)}</span>
    </div>
  );
}

describe("useSidebarIdentity", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(window.localStorage.getItem).mockReturnValue(
      JSON.stringify({ full_name: "Arvind Tingloo" }),
    );
    getProfile.mockResolvedValue({
      first_name: "Manish",
      last_name: "Pandey",
      email: "superadmin@example.com",
    });
    getCurrentUserProfile.mockResolvedValue({
      first_name: "Manish",
      last_name: "Pandey",
      email: "superadmin@example.com",
    });
  });

  it("uses the authenticated profile instead of a stale local cache", async () => {
    render(<IdentityProbe />);

    expect(await screen.findByText("Manish Pandey")).toBeInTheDocument();
    expect(screen.queryByText("Arvind Tingloo")).not.toBeInTheDocument();
    expect(screen.getByText("MP")).toBeInTheDocument();
  });

  it("refreshes from the live profile after a profile update event", async () => {
    render(<IdentityProbe />);
    await screen.findByText("Manish Pandey");

    getProfile.mockResolvedValue({
      first_name: "Manish Kumar",
      last_name: "Pandey",
      email: "superadmin@example.com",
    });
    window.dispatchEvent(new CustomEvent("profile-updated"));

    await waitFor(() => {
      expect(screen.getByText("Manish Kumar Pandey")).toBeInTheDocument();
    });
  });

  it("falls back to the session name before using an email address", () => {
    expect(
      resolveSidebarIdentity(
        { email: "superadmin@example.com" },
        { full_name: "Manish Pandey", email: "superadmin@example.com" },
      ),
    ).toMatchObject({ displayName: "Manish Pandey", initials: "MP" });
  });

  it("passes on the role names the session reports for custom roles", async () => {
    getCurrentUserProfile.mockResolvedValue({
      first_name: "Saptarshi",
      last_name: "Mandal",
      roles: ["6b23bf0c273ba417a00681ad"],
      role_names: { "6B23BF0C273BA417A00681AD": " Letter Drafter - System " },
    });

    render(<IdentityProbe />);

    await waitFor(() => {
      expect(screen.getByTestId("role-names")).toHaveTextContent(
        '{"6b23bf0c273ba417a00681ad":"Letter Drafter - System"}',
      );
    });
  });
});

describe("resolveSidebarRoleLabel", () => {
  const customRoleId = "6b23bf0c273ba417a00681ad";

  it("shows a custom role by its name, not by its id", () => {
    expect(
      resolveSidebarRoleLabel([customRoleId], {
        [customRoleId]: "Letter Drafter - System",
      }),
    ).toBe("Letter Drafter - System");
  });

  it("never shows a raw role id when the name is unknown", () => {
    expect(resolveSidebarRoleLabel([customRoleId], {})).toBe("User");
    expect(resolveSidebarRoleLabel([customRoleId])).toBe("User");
  });

  it("keeps the built-in labels and their order of preference", () => {
    expect(resolveSidebarRoleLabel(["projectuser", "superadmin"])).toBe(
      "Super Admin",
    );
    expect(
      resolveSidebarRoleLabel(["orgadmin"], { orgadmin: "orgadmin" }),
    ).toBe("Organization Admin");
  });

  it("prefers a built-in role over a custom one held alongside it", () => {
    expect(
      resolveSidebarRoleLabel([customRoleId, "orgadmin"], {
        [customRoleId]: "Letter Drafter - System",
      }),
    ).toBe("Organization Admin");
  });

  it("still words an unlisted role key as before", () => {
    expect(resolveSidebarRoleLabel(["site_engineer"])).toBe("Site Engineer");
  });

  it("says User when there is no role at all", () => {
    expect(resolveSidebarRoleLabel([])).toBe("User");
  });
});
