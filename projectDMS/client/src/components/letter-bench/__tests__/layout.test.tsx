import React, { useRef, useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  BENCH_SPLIT_DEFAULT,
  BENCH_SPLIT_MAX,
  BENCH_SPLIT_MIN,
  clampShare,
  useWorkspaceLayoutStore,
} from "@/stores/useWorkspaceLayoutStore";
import { BenchHeader } from "../BenchHeader";
import { PaneSplitter } from "../PaneSplitter";
import { needsWholeScreen, nextRegionIndex, splitRange } from "../benchLogic";
import { bench } from "./fixtures";

// The suite's setup replaces localStorage with bare mocks; give them a memory here.
const stored = new Map<string, string>();

beforeEach(() => {
  stored.clear();
  vi.mocked(localStorage.getItem).mockImplementation((key: string) => stored.get(key) ?? null);
  vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => {
    stored.set(key, String(value));
  });
  vi.mocked(localStorage.removeItem).mockImplementation((key: string) => {
    stored.delete(key);
  });
  useWorkspaceLayoutStore.setState({
    sidebarCollapsed: false,
    benchFocus: false,
    benchSplit: BENCH_SPLIT_DEFAULT,
    benchStack: 50,
  });
});

describe("Bench layout rules", () => {
  it("takes the whole screen on a phone or a short window, and only then", () => {
    expect(needsWholeScreen(390, 780)).toBe(true);
    // A 1366 x 768 laptop zoomed to 200 percent.
    expect(needsWholeScreen(683, 384)).toBe(true);
    expect(needsWholeScreen(1366, 768)).toBe(false);
    expect(needsWholeScreen(1024, 768)).toBe(false);
    // Not measured yet (server render, a hidden tab): leave the shell alone.
    expect(needsWholeScreen(0, 0)).toBe(false);
  });

  it("never lets the divider make a pane narrower than it can be read", () => {
    expect(splitRange(1600, 25, 75)).toEqual({ min: 25, max: 75 });
    // 320 px of 1000 is 32 percent: the fixed limits give way to it.
    expect(splitRange(1000, 25, 75)).toEqual({ min: 32, max: 68 });
    // Too narrow for two readable panes: the divider stays in the middle.
    expect(splitRange(600, 25, 75)).toEqual({ min: 50, max: 50 });
    expect(splitRange(0, 25, 75)).toEqual({ min: 25, max: 75 });
  });

  it("cycles regions in both directions", () => {
    expect(nextRegionIndex(-1, 3, false)).toBe(0);
    expect(nextRegionIndex(-1, 3, true)).toBe(2);
    expect(nextRegionIndex(2, 3, false)).toBe(0);
    expect(nextRegionIndex(0, 3, true)).toBe(2);
    expect(nextRegionIndex(0, 0, false)).toBe(-1);
  });
});

describe("workspace layout store", () => {
  it("keeps a share inside its limits and falls back on a value that is not a number", () => {
    expect(clampShare(10, 25, 75, 50)).toBe(25);
    expect(clampShare(90, 25, 75, 50)).toBe(75);
    expect(clampShare(Number.NaN, 25, 75, 50)).toBe(50);
    useWorkspaceLayoutStore.getState().setBenchSplit(999);
    expect(useWorkspaceLayoutStore.getState().benchSplit).toBe(BENCH_SPLIT_MAX);
    useWorkspaceLayoutStore.getState().setBenchSplit(-5);
    expect(useWorkspaceLayoutStore.getState().benchSplit).toBe(BENCH_SPLIT_MIN);
  });

  it("remembers the arrangement in the browser and nothing else", () => {
    useWorkspaceLayoutStore.getState().toggleSidebar();
    useWorkspaceLayoutStore.getState().setBenchSplit(62);
    const saved = JSON.parse(localStorage.getItem("contraclaim.workspace-layout") ?? "{}");
    expect(saved.state).toEqual({ sidebarCollapsed: true, benchFocus: false, benchSplit: 62, benchStack: 50 });
  });

  it("ignores a stored arrangement that is out of range", async () => {
    localStorage.setItem(
      "contraclaim.workspace-layout",
      JSON.stringify({ state: { sidebarCollapsed: "yes", benchSplit: 4000, benchStack: "x" }, version: 1 })
    );
    await useWorkspaceLayoutStore.persist.rehydrate();
    const state = useWorkspaceLayoutStore.getState();
    expect(state.sidebarCollapsed).toBe(false);
    expect(state.benchSplit).toBe(BENCH_SPLIT_MAX);
    expect(state.benchStack).toBe(50);
  });
});

const Harness: React.FC<{ onChange?: (value: number) => void }> = ({ onChange }) => {
  const ref = useRef<HTMLDivElement>(null);
  const [value, setValue] = useState(50);
  return (
    <div ref={ref}>
      <PaneSplitter
        orientation="vertical"
        value={value}
        min={25}
        max={75}
        defaultValue={50}
        containerRef={ref}
        controls="pane"
        label="Resize the letter and positions panels"
        onChange={(next) => {
          setValue(next);
          onChange?.(next);
        }}
      />
    </div>
  );
};

describe("PaneSplitter", () => {
  it("is a focusable separator that says where it stands", () => {
    render(<Harness />);
    const bar = screen.getByRole("separator", { name: "Resize the letter and positions panels" });
    expect(bar).toHaveAttribute("tabindex", "0");
    expect(bar).toHaveAttribute("aria-orientation", "vertical");
    expect(bar).toHaveAttribute("aria-valuemin", "25");
    expect(bar).toHaveAttribute("aria-valuemax", "75");
    expect(bar).toHaveAttribute("aria-valuenow", "50");
    expect(bar).toHaveAttribute("aria-controls", "pane");
  });

  it("moves with the arrow keys, jumps with Home and End, and resets with Enter", () => {
    const onChange = vi.fn();
    render(<Harness onChange={onChange} />);
    const bar = screen.getByRole("separator");
    fireEvent.keyDown(bar, { key: "ArrowRight" });
    expect(bar).toHaveAttribute("aria-valuenow", "52");
    fireEvent.keyDown(bar, { key: "ArrowLeft", shiftKey: true });
    expect(bar).toHaveAttribute("aria-valuenow", "42");
    fireEvent.keyDown(bar, { key: "Home" });
    expect(bar).toHaveAttribute("aria-valuenow", "25");
    fireEvent.keyDown(bar, { key: "ArrowLeft" });
    expect(bar).toHaveAttribute("aria-valuenow", "25");
    fireEvent.keyDown(bar, { key: "End" });
    expect(bar).toHaveAttribute("aria-valuenow", "75");
    fireEvent.keyDown(bar, { key: "Enter" });
    expect(bar).toHaveAttribute("aria-valuenow", "50");
    // Keys that are not its own are left for the page.
    onChange.mockClear();
    fireEvent.keyDown(bar, { key: "ArrowDown" });
    fireEvent.keyDown(bar, { key: "a" });
    expect(onChange).not.toHaveBeenCalled();
  });

  it("returns to the default on a double click", () => {
    render(<Harness />);
    const bar = screen.getByRole("separator");
    fireEvent.keyDown(bar, { key: "End" });
    fireEvent.doubleClick(bar);
    expect(bar).toHaveAttribute("aria-valuenow", "50");
  });
});

describe("BenchHeader full view", () => {
  const renderHeader = (props: Partial<React.ComponentProps<typeof BenchHeader>>) =>
    render(
      <MemoryRouter>
        <BenchHeader bench={bench()} onRole={vi.fn()} onDeadline={vi.fn()} {...props} />
      </MemoryRouter>
    );

  it("offers the whole window as a pressed/unpressed button", () => {
    const onFocus = vi.fn();
    const view = renderHeader({ focus: false, onFocus });
    const button = screen.getByRole("button", { name: "Full view" });
    expect(button).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(button);
    expect(onFocus).toHaveBeenCalledWith(true);
    view.unmount();
    renderHeader({ focus: true, onFocus });
    expect(screen.getByRole("button", { name: "Exit full view" })).toHaveAttribute("aria-pressed", "true");
  });

  it("does not offer it where the Bench already fills the screen", () => {
    renderHeader({});
    expect(screen.queryByRole("button", { name: /full view/i })).not.toBeInTheDocument();
  });
});
