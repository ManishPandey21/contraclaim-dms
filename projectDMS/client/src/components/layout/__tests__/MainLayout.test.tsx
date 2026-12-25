import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import MainLayout from "../MainLayout";

vi.mock("../Sidebar", () => ({ default: () => <nav>Sidebar</nav> }));
vi.mock("../Navbar", () => ({
  default: ({ compact }: { compact?: boolean }) => <header data-compact={compact || undefined}>Navbar</header>,
}));
vi.mock("@/contexts/TenantContext", () => ({
  TenantProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useTenant: () => ({ selectedOrganizationId: "org-1", selectedProjectId: "proj-1" }),
}));

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route element={<MainLayout />}>
          <Route path="/documentviewer/:id" element={<p>viewer page</p>} />
          <Route path="/overview" element={<p>overview page</p>} />
          <Route path="/letters/:id/bench" element={<p>bench page</p>} />
          <Route path="/letters/:id/review" element={<p>review page</p>} />
        </Route>
      </Routes>
    </MemoryRouter>
  );
  const main = screen.getByRole("main");
  return { main, shell: main.parentElement!.parentElement!, outlet: main.firstElementChild! };
}

describe("MainLayout height contract", () => {
  it("bounds the shell to the viewport on the Document Viewer route", () => {
    const { main, shell, outlet } = renderAt("/documentviewer/doc-1");

    expect(shell).toHaveClass("h-screen", "overflow-hidden");
    expect(shell).not.toHaveClass("min-h-screen");
    // <main> takes the height left under the Navbar and stays the fallback
    // scroller for short windows; the page shell itself never scrolls.
    expect(main).toHaveClass("min-h-0", "overflow-auto");
    expect(outlet).toHaveClass("h-full", "min-h-0");
  });

  it("bounds the shell and tightens the top bar for the Letter Bench, and for no other letter page", () => {
    const { main, shell } = renderAt("/letters/abc123/bench");
    expect(shell).toHaveClass("h-screen", "overflow-hidden");
    expect(main).toHaveClass("min-h-0", "overflow-auto");
    expect(screen.getByRole("banner")).toHaveAttribute("data-compact", "true");
  });

  it("leaves the letter review page on the ordinary shell", () => {
    const { shell } = renderAt("/letters/abc123/review");
    expect(shell).toHaveClass("min-h-screen");
    expect(screen.getByRole("banner")).not.toHaveAttribute("data-compact");
  });

  it("keeps the page-scrolling shell on every other route", () => {
    const { main, shell, outlet } = renderAt("/overview");

    expect(shell).toHaveClass("min-h-screen");
    expect(shell).not.toHaveClass("h-screen");
    expect(main).toHaveClass("overflow-auto");
    expect(main).not.toHaveClass("min-h-0");
    expect(outlet).not.toHaveClass("h-full");
  });
});
