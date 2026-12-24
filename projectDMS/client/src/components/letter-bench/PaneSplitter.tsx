import React, { useCallback, useRef, useState } from "react";
import { GripHorizontal, GripVertical } from "lucide-react";

import { cn } from "@/lib/utils";

interface PaneSplitterProps {
  /** "vertical" is a bar between a left and a right pane; "horizontal" between an upper and a lower one. */
  orientation: "vertical" | "horizontal";
  /** Share of the container given to the first pane, in percent. */
  value: number;
  min: number;
  max: number;
  defaultValue: number;
  /** The element the two panes share; the share is measured against it. */
  containerRef: React.RefObject<HTMLElement>;
  /** id of the pane this bar resizes. */
  controls: string;
  label: string;
  onChange: (value: number) => void;
  testId?: string;
}

const KEY_STEP = 2;
const KEY_STEP_LARGE = 10;

/**
 * A window splitter (WAI-ARIA "separator" with a value): drag it, or focus it
 * and use the arrow keys. Home and End go to the limits; Enter or a double
 * click returns to the default.
 */
export const PaneSplitter: React.FC<PaneSplitterProps> = ({
  orientation,
  value,
  min,
  max,
  defaultValue,
  containerRef,
  controls,
  label,
  onChange,
  testId,
}) => {
  const [dragging, setDragging] = useState(false);
  const pointerId = useRef<number | null>(null);
  const vertical = orientation === "vertical";

  const shareAt = useCallback(
    (event: { clientX: number; clientY: number }) => {
      const box = containerRef.current?.getBoundingClientRect();
      if (!box) return null;
      const size = vertical ? box.width : box.height;
      if (size <= 0) return null;
      const offset = vertical ? event.clientX - box.left : event.clientY - box.top;
      return Math.min(max, Math.max(min, (offset / size) * 100));
    },
    [containerRef, max, min, vertical]
  );

  const stop = (event: React.PointerEvent<HTMLDivElement>) => {
    if (pointerId.current === null) return;
    if (event.currentTarget.hasPointerCapture?.(pointerId.current)) {
      event.currentTarget.releasePointerCapture(pointerId.current);
    }
    pointerId.current = null;
    setDragging(false);
    document.body.style.removeProperty("user-select");
    document.body.style.removeProperty("cursor");
  };

  return (
    <div
      role="separator"
      tabIndex={0}
      aria-orientation={orientation}
      aria-controls={controls}
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={Math.round(value)}
      aria-valuetext={`${Math.round(value)} percent`}
      title={`${label}. Drag, or use the arrow keys. Double-click to reset.`}
      data-testid={testId}
      data-dragging={dragging || undefined}
      onPointerDown={(event) => {
        if (event.button !== 0) return;
        event.preventDefault();
        event.currentTarget.focus();
        event.currentTarget.setPointerCapture?.(event.pointerId);
        pointerId.current = event.pointerId;
        setDragging(true);
        // No text selection and one steady cursor while the bar is being dragged.
        document.body.style.userSelect = "none";
        document.body.style.cursor = vertical ? "col-resize" : "row-resize";
      }}
      onPointerMove={(event) => {
        if (pointerId.current !== event.pointerId) return;
        const next = shareAt(event);
        if (next !== null) onChange(next);
      }}
      onPointerUp={stop}
      onPointerCancel={stop}
      onDoubleClick={() => onChange(defaultValue)}
      onKeyDown={(event) => {
        const step = event.shiftKey ? KEY_STEP_LARGE : KEY_STEP;
        const less = vertical ? "ArrowLeft" : "ArrowUp";
        const more = vertical ? "ArrowRight" : "ArrowDown";
        let next: number | null = null;
        if (event.key === less) next = value - step;
        else if (event.key === more) next = value + step;
        else if (event.key === "Home") next = min;
        else if (event.key === "End") next = max;
        else if (event.key === "Enter") next = defaultValue;
        if (next === null) return;
        event.preventDefault();
        onChange(Math.min(max, Math.max(min, next)));
      }}
      className={cn(
        "group relative z-10 flex shrink-0 touch-none items-center justify-center bg-border text-muted-foreground",
        "transition-colors hover:bg-primary hover:text-primary-foreground",
        "focus-visible:bg-primary focus-visible:text-primary-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-1",
        "data-[dragging]:bg-primary data-[dragging]:text-primary-foreground",
        vertical ? "w-3 cursor-col-resize" : "h-3 cursor-row-resize"
      )}
    >
      {vertical ? (
        <GripVertical className="h-5 w-3" aria-hidden="true" />
      ) : (
        <GripHorizontal className="h-3 w-5" aria-hidden="true" />
      )}
    </div>
  );
};

export default PaneSplitter;
