import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const listMySessions = vi.fn();
const endMySession = vi.fn();
const endMyOtherSessions = vi.fn();
vi.mock("@/services/enhanced-api", () => ({
  default: {
    listMySessions: (...args: unknown[]) => listMySessions(...args),
    endMySession: (...args: unknown[]) => endMySession(...args),
    endMyOtherSessions: (...args: unknown[]) => endMyOtherSessions(...args),
  },
}));
const sessionMode = vi.fn();
vi.mock("@/services/session-manager", () => ({ sessionMode: () => sessionMode() }));
vi.mock("@/hooks/use-toast", () => ({ useToast: () => ({ toast: vi.fn() }) }));

import SessionsCard from "../SessionsCard";

const session = (id: string, current: boolean, active = true) => ({
  session_id: id,
  current,
  active,
  created_at: "2026-12-25T08:00:00",
  last_activity_at: "2026-12-25T09:00:00",
  idle_expires_at: "2026-12-25T09:30:00",
  absolute_expires_at: "2026-12-25T20:00:00",
  ip_last: "203.0.113.7",
});

beforeEach(() => {
  listMySessions.mockReset();
  endMySession.mockReset().mockResolvedValue({ ended: true });
  endMyOtherSessions.mockReset().mockResolvedValue({ ended: 1 });
  sessionMode.mockReset();
});

describe("the list of where you are signed in", () => {
  it("is not shown, and not asked for, under the earlier sign-in scheme", async () => {
    sessionMode.mockResolvedValue("earlier");
    const { container } = render(<SessionsCard />);
    await waitFor(() => expect(sessionMode).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
    expect(listMySessions).not.toHaveBeenCalled();
  });

  it("marks this browser, hides ended sessions and offers no button to end this one", async () => {
    sessionMode.mockResolvedValue("renewable");
    listMySessions.mockResolvedValue([session("a", true), session("b", false), session("c", false, false)]);
    render(<SessionsCard />);
    expect(await screen.findByText("This browser")).toBeInTheDocument();
    expect(screen.getAllByText(/^Signed in /)).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "End session" })).toHaveLength(1);
  });

  it("ends one other session, and all others at once", async () => {
    sessionMode.mockResolvedValue("renewable");
    listMySessions.mockResolvedValue([session("a", true), session("b", false)]);
    render(<SessionsCard />);
    await userEvent.click(await screen.findByRole("button", { name: "End session" }));
    await waitFor(() => expect(endMySession).toHaveBeenCalledWith("b"));
    await userEvent.click(screen.getByRole("button", { name: "Sign out everywhere else" }));
    await waitFor(() => expect(endMyOtherSessions).toHaveBeenCalledTimes(1));
  });
});
