import { Component, lazy, Suspense, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { Minus, Plus, ScanLine, X } from "lucide-react";

import { ApiError, fetchSource } from "../api";
import { DocumentRecheck, type RecheckSource } from "./document-recheck";
import { OriginalButton } from "./original-download";
import { FileName } from "./filename";
import { columnName, ErrorNotice, EvidenceLocation, positiveCoordinate, PreviewRegion, route, useRead, workbookLineRange } from "./shared";
import type { WorkbookLineRange } from "./shared";
import type { PreviewAnchor } from "./types";

const PdfPreview = lazy(() => import("./pdf-preview"));

const CSV = "text/csv";
const XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const PDF = "application/pdf";
const PNG = "image/png";
const JPEG = "image/jpeg";
const MAX_INLINE_BYTES = 20 * 1024 * 1024;
const MAX_IMAGE_SIDE = 6_000;
const MAX_IMAGE_PIXELS = 12_000_000;
// Match Python splitlines(), including the control separators supported in spreadsheet cells.
// eslint-disable-next-line no-control-regex
const WORKBOOK_LINE_BREAK = /(\r\n|[\n\r\v\f\x1c-\x1e\u0085\u2028\u2029])/u;

interface SourceInfo {
  original_filename: string;
  content_type: string;
  byte_size: number;
}

interface SourceCell {
  column: number;
  text: string | null;
  kind: "blank" | "text" | "number" | "boolean" | "date" | "formula" | "error";
  truncated: boolean;
  number_format?: string | null;
}

interface SourceExcerpt {
  sheet: string | null;
  selected: { row: number; column: number };
  rows: { row: number; cells: SourceCell[] }[];
}

export function useOriginalComparison() {
  const [open, setOpen] = useState(false);
  const [anchor, setAnchor] = useState<PreviewAnchor | null>(null);
  const [request, setRequest] = useState(0);
  const panelId = useId();
  const opener = useRef<HTMLElement | null>(null);

  function show(location: PreviewAnchor | null = null) {
    const active = document.activeElement;
    if (active instanceof HTMLElement && !document.getElementById(panelId)?.contains(active)) opener.current = active;
    setAnchor(location);
    setOpen(true);
    setRequest((current) => current + 1);
  }

  function close() {
    setOpen(false);
    setAnchor(null);
    requestAnimationFrame(() => {
      if (opener.current?.isConnected) opener.current.focus();
    });
  }

  return { open, anchor, panelId, show, close, request, clearAnchor: () => setAnchor(null) };
}

export function PreviewButton({ open, panelId, onPreview }: { open: boolean; panelId: string; onPreview: () => void }) {
  return (
    <button type="button" className="button secondary"
      aria-controls={open ? panelId : undefined} onClick={onPreview}>
      <ScanLine size={16} aria-hidden="true" /> Preview original
    </button>
  );
}

function SourceCellText({ cell, lines }: { cell: SourceCell; lines: WorkbookLineRange | null }) {
  if (!cell.text || !lines) return <>{cell.text}{cell.truncated ? "…" : ""}</>;
  // Retain the original separators and match the supplier parser's one-based splitlines() positions.
  const parts = cell.text.split(WORKBOOK_LINE_BREAK);
  const lastVisibleLine = Math.ceil(parts.length / 2);
  return <>
    {parts.map((part, index) => {
      const line = index / 2 + 1;
      return part && index % 2 === 0 && line >= lines.first && line <= lines.last
        ? <mark key={index} className="wf-cited-cell-line">{part}</mark>
        : part;
    })}
    {cell.truncated ? "…" : ""}
    {cell.truncated && lines.last >= lastVisibleLine ? <small className="wf-cell-format">The cited line range may continue beyond this excerpt.</small> : null}
  </>;
}

function SourceTable({ fileId, mime, anchor, zoom }: {
  fileId: string; mime: string; anchor: PreviewAnchor | null; zoom: number;
}) {
  const row = positiveCoordinate(anchor?.locator.row) ?? (anchor ? null : 1);
  const column = positiveCoordinate(anchor?.locator.column) ?? (anchor ? null : 1);
  const sheet = typeof anchor?.locator.sheet === "string" ? anchor.locator.sheet : null;
  const path = row && column && (mime === CSV || sheet || !anchor) ? route("/source-files/" + fileId + "/tabular-excerpt", {
    row: String(row), column: String(column), sheet: mime === XLSX ? sheet : null,
  }) : null;
  const excerpt = useRead<SourceExcerpt>(path);
  const table = excerpt.data;
  const scroll = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const viewport = scroll.current;
    const selected = viewport?.querySelector('td[data-selected="true"]');
    if (!viewport || !selected) return;
    const bounds = viewport.getBoundingClientRect();
    const cell = selected.getBoundingClientRect();
    const limit = bounds.left + viewport.clientWidth;
    if (cell.right > limit) viewport.scrollLeft += cell.right - limit;
    if (cell.left < bounds.left) viewport.scrollLeft += cell.left - bounds.left;
    if (cell.bottom > bounds.top + viewport.clientHeight) viewport.scrollTop += cell.bottom - bounds.top - viewport.clientHeight;
    if (cell.top < bounds.top) viewport.scrollTop += cell.top - bounds.top;
  }, [table, zoom]);
  if (!path) return <p className="wf-muted">This evidence has no cell location. Download the original to inspect it.</p>;
  if (excerpt.loading) return <p className="wf-muted" role="status">Loading original cells…</p>;
  if (excerpt.error) {
    const busy = excerpt.error instanceof ApiError && excerpt.error.status === 429;
    return (
      <div className="wf-stack wf-dense">
        <ErrorNotice error={new Error(busy
          ? "The preview service is busy. Retry or download the original."
          : previewError(excerpt.error, "Inline preview is unavailable at this location. Download the original to inspect it."))} />
        {busy ? <button type="button" className="button secondary" onClick={excerpt.refresh}>Retry cell preview</button> : null}
      </div>
    );
  }
  if (!table) return null;
  const lines = mime === XLSX ? workbookLineRange(anchor?.locator) : null;
  return (
    <>
      <p className="wf-muted">{table.sheet ? table.sheet + " · " : ""}{anchor
        ? `Cell ${columnName(table.selected.column)}${table.selected.row}`
        : "Opening cells. Select evidence to inspect its exact location."}</p>
      <div className="wf-scroll" ref={scroll} tabIndex={0} role="region" aria-label="Spreadsheet viewport">
        <table className="wf-source-table" aria-label="Original cell excerpt" style={{ zoom: zoom / 100 }}>
          <thead><tr><th scope="col">Row</th>{table.rows[0]?.cells.map((cell) => <th scope="col" key={cell.column}>{columnName(cell.column)}</th>)}</tr></thead>
          <tbody>{table.rows.map((item) => (
            <tr key={item.row}>
              <th scope="row">{item.row}</th>
              {item.cells.map((cell) => {
                const selected = Boolean(anchor && item.row === table.selected.row && cell.column === table.selected.column);
                return <td key={cell.column} data-selected={selected ? "true" : undefined}>
                  <SourceCellText cell={cell} lines={selected ? lines : null} />
                  {cell.number_format ? <small className="wf-cell-format">Number format {cell.number_format}</small> : null}
                </td>;
              })}
            </tr>
          ))}</tbody>
        </table>
      </div>
    </>
  );
}

function safeRasterDimensions(header: DataView, mime: string): boolean {
  function bounded(width: number, height: number) {
    return width > 0 && height > 0 && width <= MAX_IMAGE_SIDE && height <= MAX_IMAGE_SIDE && width * height <= MAX_IMAGE_PIXELS;
  }

  if (mime === PNG) {
    return header.byteLength >= 24 && header.getUint32(0) === 0x89504e47 && header.getUint32(4) === 0x0d0a1a0a &&
      header.getUint32(8) === 13 && header.getUint32(12) === 0x49484452 &&
      bounded(header.getUint32(16), header.getUint32(20));
  }

  if (header.byteLength < 4 || header.getUint16(0) !== 0xffd8) return false;
  const sizeMarkers = new Set([0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf]);
  let offset = 2;
  while (offset + 3 < header.byteLength && header.getUint8(offset++) === 0xff) {
    while (offset < header.byteLength && header.getUint8(offset) === 0xff) offset++;
    if (offset + 2 >= header.byteLength) return false;
    const marker = header.getUint8(offset++);
    const length = header.getUint16(offset);
    if (marker === 0xd9 || marker === 0xda || length < 2 || offset + length > header.byteLength) return false;
    if (sizeMarkers.has(marker)) return length >= 8 && bounded(header.getUint16(offset + 5), header.getUint16(offset + 3));
    offset += length;
  }
  return false;
}

function SourceImage({ blob, mime, anchor, zoom, recheck }: {
  blob: Blob; mime: string; anchor: PreviewAnchor | null; zoom: number; recheck?: RecheckSource;
}) {
  const [image, setImage] = useState<{ url: string } | { error: Error } | null>(null);
  useEffect(() => {
    let stopped = false;
    let objectUrl: string | undefined;
    async function loadImage() {
      try {
        const header = new DataView(await blob.slice(0, 1024 * 1024).arrayBuffer());
        if (stopped) return;
        if (!safeRasterDimensions(header, mime)) throw new Error("Invalid image dimensions");
        objectUrl = URL.createObjectURL(blob);
        setImage({ url: objectUrl });
      } catch {
        if (!stopped) setImage({ error: new Error("This image could not be previewed within the image size limits.") });
      }
    }
    void loadImage();
    return () => {
      stopped = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [blob, mime]);
  if (!image) return <p className="wf-muted" role="status">Opening original image…</p>;
  if ("error" in image) return <ErrorNotice error={image.error} />;
  const showRegion = mime === PNG || anchor?.locator.coordinate_space === "oriented_image";
  return (
    <>
      {recheck ? <DocumentRecheck source={recheck} page={1} image /> : null}
      <div className="wf-preview-viewport" tabIndex={0} role="region" aria-label="Image viewport">
        <div className="wf-preview-frame" style={{ "--preview-zoom": `${zoom}%` } as CSSProperties}>
          <img src={image.url} alt="Original image preview" onError={() => { URL.revokeObjectURL(image.url); setImage({ error: new Error("This image could not be decoded.") }); }} />
          {showRegion ? <PreviewRegion anchor={anchor} /> : null}
        </div>
      </div>
    </>
  );
}

class PdfErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  render() {
    return this.state.failed
      ? <ErrorNotice error={new Error("The PDF viewer could not load. Download the original to inspect it.")} />
      : this.props.children;
  }
}

function BinarySource({ fileId, mime, anchor, zoom, recheck }: {
  fileId: string; mime: string; anchor: PreviewAnchor | null; zoom: number; recheck?: RecheckSource;
}) {
  const [result, setResult] = useState<{ blob: Blob } | { error: unknown } | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    fetchSource(fileId, { signal: controller.signal, maxBytes: MAX_INLINE_BYTES }).then(({ blob }) => {
      if (blob.type !== mime) throw new Error("The original file type changed. Download the original to inspect it.");
      if (!controller.signal.aborted) setResult({ blob });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setResult({ error });
    });
    return () => controller.abort();
  }, [fileId, mime, attempt]);

  if (!result) return <p className="wf-muted" role="status">Loading original file…</p>;
  if ("error" in result) return <div className="wf-stack wf-dense">
    <ErrorNotice error={new Error(previewError(result.error, "The original could not be previewed. Download the original or retry."))} />
    <button type="button" className="button secondary" onClick={() => { setResult(null); setAttempt((previous) => previous + 1); }}>Retry original preview</button>
  </div>;
  if (mime === PDF) return (
    <PdfErrorBoundary>
      <Suspense fallback={<p className="wf-muted" role="status">Loading local PDF viewer…</p>}>
        <PdfPreview blob={result.blob} anchor={anchor} zoom={zoom} recheck={recheck} />
      </Suspense>
    </PdfErrorBoundary>
  );
  return <SourceImage blob={result.blob} mime={mime} anchor={anchor} zoom={zoom} recheck={recheck} />;
}

function previewError(error: unknown, fallback: string) {
  if (error instanceof ApiError) {
    if (error.status === 401) return "Sign in again to preview the original.";
    if (error.status === 403) return "You do not have permission to view this original.";
    if (error.status === 404) return "This original is unavailable or you do not have access.";
  }
  return fallback;
}

export function OriginalPreview({
  fileId, anchor, panelId, onClose, autoFocus = true, focusKey, children, recheckJobId,
}: {
  fileId: string; anchor: PreviewAnchor | null; panelId: string; onClose: () => void;
  autoFocus?: boolean; focusKey?: number; children?: ReactNode; recheckJobId?: string;
}) {
  const info = useRead<SourceInfo>("/source-files/" + fileId + "/download");
  const mime = info.data?.content_type?.split(";")[0].trim().toLowerCase();
  const [zoom, setZoom] = useState(100);
  const tabular = mime === CSV || mime === XLSX;
  const binary = mime === PDF || mime === PNG || mime === JPEG;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (autoFocus) heading.current?.focus({ preventScroll: !window.matchMedia("(max-width: 900px)").matches });
  }, [anchor, autoFocus, focusKey]);

  return (
    <aside id={panelId} className="panel wf-panel wf-original-preview" aria-label="Original preview"
      onKeyDown={(event) => { if (event.key === "Escape" && !event.defaultPrevented) { event.stopPropagation(); onClose(); } }}>
      <div className="wf-section-heading wf-preview-heading">
        <h2 ref={heading} tabIndex={-1}>Original preview</h2>
        <button type="button" className="button secondary wf-icon-button" aria-label="Close original preview" onClick={onClose}>
          <X size={18} aria-hidden="true" />
        </button>
      </div>
      {info.data?.original_filename ? <div className="wf-preview-filename"><FileName name={info.data.original_filename} /></div> : null}
      <OriginalButton fileId={fileId} metadata={info.data ?? undefined} />
      {(tabular || (binary && info.data && info.data.byte_size <= MAX_INLINE_BYTES)) ? (
        <div className="wf-zoom" role="group" aria-label="Preview zoom">
          <button type="button" className="icon-button" aria-label="Zoom out" disabled={zoom <= 75}
            onClick={() => setZoom((value) => value - 25)}><Minus size={16} aria-hidden="true" /></button>
          <button type="button" className="wf-zoom-reset" aria-label={`Zoom ${zoom}%. Reset to 100%`}
            onClick={() => setZoom(100)}>{zoom}%</button>
          <button type="button" className="icon-button" aria-label="Zoom in" disabled={zoom >= 200}
            onClick={() => setZoom((value) => value + 25)}><Plus size={16} aria-hidden="true" /></button>
        </div>
      ) : null}
      {anchor ? <div className="wf-preview-anchor"><strong>{anchor.label}</strong><EvidenceLocation locator={anchor.locator} /></div> : null}
      {info.loading ? <p className="wf-muted" role="status">Loading source details…</p> : null}
      {info.error ? <div className="wf-stack wf-dense">
        <ErrorNotice error={new Error(previewError(info.error, "Source details could not be loaded. Retry to open the original."))} />
        <button type="button" className="button secondary" onClick={info.refresh}>Retry source details</button>
      </div> : null}
      {info.data ? tabular
        ? <SourceTable fileId={fileId} mime={mime} anchor={anchor} zoom={zoom} />
        : binary
          ? info.data.byte_size > MAX_INLINE_BYTES
            ? <p className="wf-muted">This original exceeds the 20 MiB preview limit. Download the original to inspect it.</p>
            : <BinarySource key={fileId + mime} fileId={fileId} mime={mime} anchor={anchor} zoom={zoom}
              recheck={recheckJobId ? { jobId: recheckJobId, fileId } : undefined} />
          : <p className="wf-muted">Inline preview is unavailable for this format. Download the original to inspect it.</p>
      : null}
      {children}
    </aside>
  );
}
