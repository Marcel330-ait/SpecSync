import { AlertCircle, ChevronLeft, ChevronRight, FileText, ScanLine } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";

import { api } from "../api";
import type { EvidenceClaim, Json, LocateSource, PreviewAnchor, ReviewIssue } from "./types";
import { fieldName, formatValue, words } from "./types";

export function useRead<T>(path: string | null, revision?: string) {
  const [generation, setGeneration] = useState(0);
  const [result, setResult] = useState<{ path: string; data: T } | null>(null);
  const [failure, setFailure] = useState<{ path: string; error: unknown } | null>(null);
  const refresh = useCallback(() => setGeneration((value) => value + 1), []);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    api<T>(path, { signal: controller.signal })
      .then((data) => {
        if (controller.signal.aborted) return;
        setResult({ path, data });
        setFailure(null);
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) setFailure({ path, error });
      });
    return () => controller.abort();
  }, [path, generation, revision]);

  const data = result?.path === path ? result.data : null;
  const error = failure?.path === path ? failure.error : null;
  return { data, error, refresh, loading: path !== null && data === null && error === null };
}

export function useVisibleRefresh(active: boolean, refresh: () => void, delay: number) {
  useEffect(() => {
    if (!active) return;
    function refreshWhenVisible() {
      if (!document.hidden) refresh();
    }
    const timer = window.setInterval(refreshWhenVisible, delay);
    document.addEventListener("visibilitychange", refreshWhenVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", refreshWhenVisible);
    };
  }, [active, refresh, delay]);
}

export function useMutation() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const pending = useRef(false);
  const keys = useRef(new Map<string, string>());
  async function send<T>(path: string, body?: unknown): Promise<T | undefined> {
    if (pending.current) return undefined;
    const serialized = body === undefined ? undefined : JSON.stringify(body);
    const action = `${path} ${serialized ?? ""}`;
    const idempotencyKey = keys.current.get(action) ?? crypto.randomUUID();
    keys.current.set(action, idempotencyKey);
    pending.current = true;
    setBusy(true);
    setError(undefined);
    try {
      const result = await api<T>(path, { method: "POST", body: serialized, idempotencyKey });
      keys.current.delete(action);
      return result;
    } catch (failure) {
      setError(failure);
      return undefined;
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }
  return { busy, error, send, clearError: () => setError(undefined) };
}

const dateTime = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "short" });

export function formatDate(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : dateTime.format(date);
}

const statuses: Record<string, string> = {
  pending: "Queued",
  running: "Processing",
  ready_for_review: "Ready for review",
  pending_review: "Awaiting review",
  reviewing: "In review",
  failed_final: "Exception",
};

export function Status({ value }: { value: string }) {
  return <span className="status-pill wf-status" data-state={value}>{statuses[value] ?? words(value)}</span>;
}

export function ErrorNotice({ error }: { error: unknown }) {
  if (!error) return null;
  const message = error instanceof Error ? error.message : "The request could not be completed.";
  return <div className="error-banner wf-error" role="alert"><AlertCircle size={16} aria-hidden="true" /><span>{message}</span></div>;
}

export function PageHeading({ title, description, actions }: { title: ReactNode; description?: string; actions?: ReactNode }) {
  return (
    <header className="wf-heading">
      <div>
        <h1 className="page-title">{title}</h1>
        {description ? <p className="page-subtitle">{description}</p> : null}
      </div>
      {actions ? <div className="wf-actions">{actions}</div> : null}
    </header>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty-state wf-empty"><FileText size={20} aria-hidden="true" /><p>{children}</p></div>;
}

export function Pager({ onBack, onNext, page }: { onBack?: () => void; onNext?: () => void; page: number }) {
  if (!onBack && !onNext) return null;
  return (
    <nav className="wf-pager" aria-label="Pagination">
      <button className="button secondary" type="button" disabled={!onBack} onClick={onBack}><ChevronLeft size={16} aria-hidden="true" /> Previous</button>
      <span>Page {page}</span>
      <button className="button secondary" type="button" disabled={!onNext} onClick={onNext}>Next <ChevronRight size={16} aria-hidden="true" /></button>
    </nav>
  );
}

export function usePages() {
  const [trail, setTrail] = useState<(string | null)[]>([null]);
  return {
    cursor: trail[trail.length - 1],
    page: trail.length,
    next: (cursor: string) => setTrail((pages) => [...pages, cursor]),
    back: () => setTrail((pages) => pages.length > 1 ? pages.slice(0, -1) : pages),
    reset: () => setTrail([null]),
  };
}

export function route(path: string, filters: Record<string, string | null | undefined>): string {
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(filters)) {
    if (value) query.set(name, value);
  }
  const suffix = query.toString();
  return suffix ? `${path}?${suffix}` : path;
}

export function columnName(column: number): string {
  let name = "";
  for (let current = column; current > 0; current = Math.floor((current - 1) / 26)) {
    name = String.fromCharCode(65 + ((current - 1) % 26)) + name;
  }
  return name;
}

export function positiveCoordinate(value: unknown): number | null {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : null;
}

export type WorkbookLineRange = { first: number; last: number };

export function workbookLineRange(locator: Record<string, Json> | undefined): WorkbookLineRange | null {
  const first = positiveCoordinate(locator?.cell_line);
  if (first === null) return null;
  const last = positiveCoordinate(locator?.cell_line_end) ?? first;
  return { first, last: Math.max(first, last) };
}

export function PreviewRegion({ anchor }: { anchor: PreviewAnchor | null }) {
  const bounds = anchor?.locator.bbox_xyxy;
  if (
    anchor?.locator.coordinate_unit !== "normalized" || !Array.isArray(bounds) || bounds.length !== 4 ||
    !bounds.every((point) => typeof point === "number" && Number.isFinite(point) && point >= 0 && point <= 1)
  ) return null;
  const [left, top, right, bottom] = bounds as number[];
  if (left >= right || top >= bottom) return null;
  return <span className="wf-preview-highlight" aria-hidden="true" style={{
    left: `${left * 100}%`, top: `${top * 100}%`, width: `${(right - left) * 100}%`, height: `${(bottom - top) * 100}%`,
  }} />;
}

export function EvidenceLocation({ locator }: { locator: Record<string, Json> }) {
  const { sheet, row, column, page, block, line, label, bbox_xyxy: bbox } = locator;
  const workbook = locator.format === "xlsx" || typeof sheet === "string";
  const cellRow = positiveCoordinate(row);
  const cellColumn = positiveCoordinate(column);
  const cell = workbook && cellRow && cellColumn ? `${columnName(cellColumn)}${cellRow}` : null;
  const lines = cell ? workbookLineRange(locator) : null;
  const location = [
    typeof sheet === "string" ? sheet : "",
    cell ? `Cell ${cell}` : row != null ? `Row ${formatValue(row)}` : "",
    !cell && column != null ? `Column ${formatValue(column)}` : "",
    workbook && typeof locator.column_name === "string" ? locator.column_name : "",
    lines ? lines.first === lines.last ? `Line ${lines.first}` : `Lines ${lines.first}–${lines.last}` : "",
    page != null ? `Page ${formatValue(page)}` : "",
    block != null ? `Block ${formatValue(block)}` : "",
    line != null ? `Line ${formatValue(line)}` : "",
    typeof label === "string" ? label : "",
  ].filter(Boolean);
  return (
    <div className="wf-location">
      {location.length ? <div>{location.join(" · ")}</div> : null}
      {Array.isArray(bbox) && bbox.length === 4 && bbox.every((point) => typeof point === "number")
        ? <div>Region {bbox.map((point) => `${Math.round(Number(point) * 100)}%`).join(", ")}</div>
        : null}
      {Object.keys(locator).length ? (
        <details><summary>Source coordinates</summary><pre>{JSON.stringify(locator, null, 2)}</pre></details>
      ) : <span>Source position unavailable</span>}
    </div>
  );
}

export function IssueCard({ issue, children, onLocate }: { issue: ReviewIssue; children?: ReactNode; onLocate?: LocateSource }) {
  return (
    <article className="wf-issue">
      <header><strong>{issue.field_path ? fieldName(issue.field_path) : words(issue.code)}</strong><span>{issue.message}</span></header>
      {issue.observations.length ? (
        <details>
          <summary>{issue.observations.length} source {issue.observations.length === 1 ? "observation" : "observations"}</summary>
          <ol className="wf-observations">{issue.observations.map((observation, index) => (
            <li key={index}>
              {observation.raw_text ? <blockquote>{observation.raw_text}</blockquote> : null}
              <EvidenceLocation locator={observation.locator} />
              {onLocate ? <button type="button" className="button secondary wf-source-action"
                onClick={() => onLocate({ label: `Observation ${index + 1}`, locator: observation.locator })}>
                <ScanLine size={15} aria-hidden="true" /> View observation {index + 1} in original
              </button> : null}
            </li>
          ))}</ol>
        </details>
      ) : null}
      {children}
    </article>
  );
}

export function ClaimCard({ claim, onLocate }: { claim: EvidenceClaim; onLocate?: LocateSource }) {
  const valueScore = claim.locator.ocr_value_confidence;
  const threshold = claim.locator.ocr_review_threshold;
  const percent = (value: number) => new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 2 }).format(value);
  return (
    <article className="wf-claim">
      <header>
        <strong>{fieldName(claim.attribute_path)}</strong>
        <span>{claim.review_only ? "Review option" : words(claim.verification_status)}</span>
      </header>
      <div className="wf-claim-value">{formatValue(claim.proposed_value)}</div>
      {claim.raw_text ? <blockquote>{claim.raw_text}</blockquote> : null}
      <EvidenceLocation locator={claim.locator} />
      {onLocate ? <button type="button" className="button secondary wf-source-action"
        onClick={() => onLocate({ label: fieldName(claim.attribute_path), locator: claim.locator })}>
        <ScanLine size={15} aria-hidden="true" /> View {fieldName(claim.attribute_path)} in original
      </button> : null}
      <div className="wf-muted">{words(claim.extraction_method)}{claim.confidence != null && typeof valueScore !== "number" ? ` · ${Math.round(claim.confidence * 100)}% ${claim.extraction_method === "ocr" ? "line confidence" : "confidence"}` : ""}</div>
      {typeof valueScore === "number" ? (
        <p className="wf-ocr-value"><strong>OCR value score {percent(valueScore)}</strong>
          {typeof threshold === "number" ? <span>Manual review threshold {percent(threshold)}</span> : null}
          <span>Verify the value against the original.</span>
        </p>
      ) : null}
      <details className="wf-location"><summary>Evidence IDs</summary><code>{claim.evidence_id}</code><br /><code>{claim.claim_id}</code></details>
    </article>
  );
}
