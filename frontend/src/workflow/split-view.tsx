import { PanelRightOpen } from "lucide-react";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent, PointerEvent, ReactNode } from "react";

import "./split-view.css";

const DEFAULT_RATIO = 50;
const MIN_RATIO = 18;
const COLLAPSE_THRESHOLD = 82;
const STORAGE_PREFIX = "specsync.split.v1.";

interface SplitViewProps {
  storageKey: string;
  primaryLabel: string;
  secondaryLabel: string;
  primary: ReactNode;
  secondary?: ReactNode;
  revealKey?: string | number;
  className?: string;
}

interface Drag {
  pointerId: number;
  handle: HTMLElement;
  startX: number;
  offset: number;
  handleWidth: number;
}

function storedRatio(key: string) {
  try {
    const value = Number(window.localStorage.getItem(STORAGE_PREFIX + key));
    if (Number.isFinite(value) && value >= MIN_RATIO && value <= COLLAPSE_THRESHOLD) return value;
  } catch {
    // Sizing still works when browser storage is unavailable.
  }
  return DEFAULT_RATIO;
}

export function SplitView({ storageKey, primaryLabel, secondaryLabel, primary, secondary, revealKey, className }: SplitViewProps) {
  const [ratio, setRatio] = useState(() => storedRatio(storageKey));
  const [draftRatio, setDraftRatio] = useState<number | null>(null);
  const [collapsedAt, setCollapsedAt] = useState<{ revealKey: SplitViewProps["revealKey"] } | null>(null);
  const grid = useRef<HTMLDivElement>(null);
  const separator = useRef<HTMLDivElement>(null);
  const reopen = useRef<HTMLButtonElement>(null);
  const drag = useRef<Drag | null>(null);
  const primaryId = useId();
  const secondaryId = useId();

  const hasSecondary = secondary != null && secondary !== false;
  const collapsed = hasSecondary && collapsedAt !== null && collapsedAt.revealKey === revealKey;
  const dragging = draftRatio !== null;
  const visibleRatio = draftRatio ?? ratio;
  const collapsePending = hasSecondary && dragging && visibleRatio > COLLAPSE_THRESHOLD;
  const layout = !hasSecondary ? "single" : collapsed ? "collapsed" : collapsePending ? "collapse-pending" : "split";
  const gridStyle = {
    "--split-primary": `${Math.min(visibleRatio, COLLAPSE_THRESHOLD)}fr`,
    "--split-secondary": `${100 - Math.min(visibleRatio, COLLAPSE_THRESHOLD)}fr`,
  } as CSSProperties;

  const clearDrag = useCallback((pointerId?: number) => {
    const active = drag.current;
    if (!active || (pointerId !== undefined && active.pointerId !== pointerId)) return null;
    drag.current = null;
    setDraftRatio(null);
    if (active.handle.hasPointerCapture(active.pointerId)) active.handle.releasePointerCapture(active.pointerId);
    return active;
  }, []);

  useEffect(() => {
    if (!dragging) return;
    function escape(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape" && clearDrag()) {
        event.preventDefault();
        event.stopPropagation();
      }
    }
    function cancel() { clearDrag(); }
    window.addEventListener("keydown", escape, true);
    window.addEventListener("blur", cancel);
    window.addEventListener("resize", cancel);
    return () => {
      window.removeEventListener("keydown", escape, true);
      window.removeEventListener("blur", cancel);
      window.removeEventListener("resize", cancel);
    };
  }, [clearDrag, dragging]);

  function commit(value: number) {
    if (value > COLLAPSE_THRESHOLD) {
      setCollapsedAt({ revealKey });
      requestAnimationFrame(() => reopen.current?.focus({ preventScroll: true }));
      return;
    }
    const next = Math.max(MIN_RATIO, Math.round(value * 10) / 10);
    setRatio(next);
    try {
      window.localStorage.setItem(STORAGE_PREFIX + storageKey, String(next));
    } catch {
      // Keep the current split ratio even if persistence fails.
    }
  }

  function startDrag(event: PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || drag.current) return;
    const handle = event.currentTarget;
    const bounds = handle.getBoundingClientRect();
    if (!bounds.width) return;
    handle.setPointerCapture(event.pointerId);
    event.preventDefault();
    handle.focus({ preventScroll: true });
    drag.current = {
      pointerId: event.pointerId,
      handle,
      startX: event.clientX,
      offset: event.clientX - bounds.left,
      handleWidth: bounds.width,
    };
    setDraftRatio(ratio);
  }

  function pointerRatio(active: Drag, clientX: number) {
    const bounds = grid.current?.getBoundingClientRect();
    if (!bounds || bounds.width <= active.handleWidth) return ratio;
    const value = (clientX - bounds.left - active.offset) / (bounds.width - active.handleWidth) * 100;
    return Math.min(100, Math.max(MIN_RATIO, value));
  }

  function moveDrag(event: PointerEvent<HTMLDivElement>) {
    const active = drag.current;
    if (active?.pointerId === event.pointerId) setDraftRatio(pointerRatio(active, event.clientX));
  }

  function finishDrag(event: PointerEvent<HTMLDivElement>) {
    const active = clearDrag(event.pointerId);
    if (active && Math.abs(active.startX - event.clientX) >= 1) commit(pointerRatio(active, event.clientX));
  }

  function handleKey(event: KeyboardEvent<HTMLDivElement>) {
    if (drag.current) return;
    const step = event.shiftKey ? 10 : 2;
    let next: number;
    switch (event.key) {
      case "ArrowLeft": next = ratio - step; break;
      case "ArrowRight": next = ratio + step; break;
      case "Home": next = MIN_RATIO; break;
      case "End":
      case "Enter": next = 100; break;
      default: return;
    }
    event.preventDefault();
    commit(next);
  }

  function reopenSecondary() {
    setCollapsedAt(null);
    requestAnimationFrame(() => {
      const handle = separator.current;
      if (handle?.getClientRects().length) handle.focus({ preventScroll: true });
      else document.getElementById(secondaryId)?.focus();
    });
  }

  return (
    <div className={["specsync-split-view", className].filter(Boolean).join(" ")}>
      <div ref={grid} className="specsync-split-grid" style={gridStyle} data-layout={layout} data-resizing={dragging || undefined}>
        {collapsed ? (
          <button ref={reopen} type="button" className="button secondary specsync-split-reopen" aria-controls={secondaryId} aria-expanded={false} onClick={reopenSecondary}>
            <PanelRightOpen size={16} aria-hidden="true" /> Reopen {secondaryLabel.toLowerCase()}
          </button>
        ) : null}
        <div id={primaryId} className="specsync-split-primary">{primary}</div>
        {hasSecondary ? (
          <div ref={separator} className="specsync-split-handle" role="separator" tabIndex={0} hidden={collapsed}
            aria-orientation="vertical" aria-label={`Resize ${primaryLabel.toLowerCase()}`} aria-controls={primaryId}
            aria-valuemin={MIN_RATIO} aria-valuemax={100} aria-valuenow={collapsePending ? 100 : Math.round(visibleRatio)}
            aria-valuetext={collapsePending ? `${secondaryLabel} collapsed` : `${Math.round(visibleRatio)}% ${primaryLabel.toLowerCase()}`}
            onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={finishDrag}
            onPointerCancel={(event) => clearDrag(event.pointerId)} onLostPointerCapture={(event) => clearDrag(event.pointerId)}
            onDoubleClick={() => commit(DEFAULT_RATIO)} onKeyDown={handleKey}>
            <span aria-hidden="true" />
          </div>
        ) : null}
        {hasSecondary ? (
          <div id={secondaryId} tabIndex={-1} className="specsync-split-secondary" hidden={collapsed || collapsePending}>
            {secondary}
            {dragging ? <div className="specsync-split-shield" aria-hidden="true" /> : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
