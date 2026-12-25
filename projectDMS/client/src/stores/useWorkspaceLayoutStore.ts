import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

// How a person has arranged their working area. Kept in the browser so the
// arrangement is still there on the next visit; nothing here is sent to the
// server and nothing here changes what a person may see or do.

/** Share of the Bench width given to the incoming letter, in percent. */
export const BENCH_SPLIT_DEFAULT = 50;
export const BENCH_SPLIT_MIN = 25;
export const BENCH_SPLIT_MAX = 75;
/** Share of the right-hand column given to Positions once a reply exists, in percent. */
export const BENCH_STACK_DEFAULT = 50;
export const BENCH_STACK_MIN = 20;
export const BENCH_STACK_MAX = 80;

export function clampShare(value: number, min: number, max: number, fallback: number): number {
  if (!Number.isFinite(value)) return fallback;
  return Math.min(max, Math.max(min, Math.round(value * 10) / 10));
}

interface WorkspaceLayoutState {
  sidebarCollapsed: boolean;
  /** The Letter Bench takes the whole window: no app sidebar, no top bar. */
  benchFocus: boolean;
  benchSplit: number;
  benchStack: number;
  setSidebarCollapsed: (collapsed: boolean) => void;
  toggleSidebar: () => void;
  setBenchFocus: (focus: boolean) => void;
  setBenchSplit: (share: number) => void;
  setBenchStack: (share: number) => void;
}

export const useWorkspaceLayoutStore = create<WorkspaceLayoutState>()(
  persist(
    (set) => ({
      sidebarCollapsed: false,
      benchFocus: false,
      benchSplit: BENCH_SPLIT_DEFAULT,
      benchStack: BENCH_STACK_DEFAULT,
      setSidebarCollapsed: (collapsed) => set({ sidebarCollapsed: collapsed }),
      toggleSidebar: () => set((state) => ({ sidebarCollapsed: !state.sidebarCollapsed })),
      setBenchFocus: (focus) => set({ benchFocus: focus }),
      setBenchSplit: (share) =>
        set({ benchSplit: clampShare(share, BENCH_SPLIT_MIN, BENCH_SPLIT_MAX, BENCH_SPLIT_DEFAULT) }),
      setBenchStack: (share) =>
        set({ benchStack: clampShare(share, BENCH_STACK_MIN, BENCH_STACK_MAX, BENCH_STACK_DEFAULT) }),
    }),
    {
      name: "contraclaim.workspace-layout",
      version: 1,
      storage: createJSONStorage(() => localStorage),
      partialize: ({ sidebarCollapsed, benchFocus, benchSplit, benchStack }) => ({
        sidebarCollapsed,
        benchFocus,
        benchSplit,
        benchStack,
      }),
      // A stored value is only a preference: anything out of range falls back.
      merge: (stored, current) => {
        const saved = (stored ?? {}) as Partial<WorkspaceLayoutState>;
        return {
          ...current,
          sidebarCollapsed: saved.sidebarCollapsed === true,
          benchFocus: saved.benchFocus === true,
          benchSplit: clampShare(Number(saved.benchSplit), BENCH_SPLIT_MIN, BENCH_SPLIT_MAX, BENCH_SPLIT_DEFAULT),
          benchStack: clampShare(Number(saved.benchStack), BENCH_STACK_MIN, BENCH_STACK_MAX, BENCH_STACK_DEFAULT),
        };
      },
    }
  )
);
