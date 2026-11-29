import { useEffect, useRef, useState, type CSSProperties } from "react";
import { AnnotationMode, getDocument, GlobalWorkerOptions } from "pdfjs-dist";
import type { PDFDocumentLoadingTask, PDFDocumentProxy, RenderTask } from "pdfjs-dist";
import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";
import { ChevronLeft, ChevronRight } from "lucide-react";

import { DocumentRecheck, type RecheckSource } from "./document-recheck";
import { ErrorNotice, PreviewRegion, positiveCoordinate } from "./shared";
import type { PreviewAnchor } from "./types";

GlobalWorkerOptions.workerSrc = workerUrl;

const MAX_PAGES = 100;
const MAX_CANVAS_SIDE = 1800;
const MAX_CANVAS_PIXELS = 2_800_000;

function PdfPage({
  original, page, anchor, total, zoom,
}: { original: PDFDocumentProxy; page: number; anchor: PreviewAnchor | null; total: number; zoom: number }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [result, setResult] = useState<{ upright: boolean } | null>(null);
  const [error, setError] = useState<Error>();
  useEffect(() => {
    const target = canvas.current;
    if (!target) return;
    let stopped = false;
    let rendering: RenderTask | undefined;
    async function draw(element: HTMLCanvasElement) {
      try {
        const source = await original.getPage(page);
        if (stopped) return;
        const { width, height } = source.getViewport({ scale: 1 });
        if (!Number.isFinite(width) || !Number.isFinite(height) || width <= 0 || height <= 0) {
          throw new Error("Invalid page dimensions");
        }
        const scale = Math.min(2, MAX_CANVAS_SIDE / Math.max(width, height), Math.sqrt(MAX_CANVAS_PIXELS / (width * height)));
        const viewport = source.getViewport({ scale });
        element.width = Math.max(1, Math.floor(viewport.width));
        element.height = Math.max(1, Math.floor(viewport.height));
        rendering = source.render({ canvas: element, viewport, annotationMode: AnnotationMode.DISABLE });
        await rendering.promise;
        if (!stopped) setResult({ upright: source.rotate === 0 });
      } catch {
        if (!stopped) setError(new Error("This PDF page could not be previewed. Download the original to inspect it."));
      }
    }
    void draw(target);
    return () => {
      stopped = true;
      rendering?.cancel();
    };
  }, [original, page]);
  const requested = positiveCoordinate(anchor?.locator.page);
  return (
    <>
      {error ? <ErrorNotice error={error} /> : !result ? <p className="wf-muted" role="status">Rendering PDF page…</p> : null}
      <div className="wf-preview-viewport" hidden={!result} tabIndex={0} role="region" aria-label="PDF viewport">
        <div className="wf-preview-frame" style={{ "--preview-zoom": `${zoom}%` } as CSSProperties}>
          <canvas ref={canvas} role="img" aria-label={`Original PDF, page ${page} of ${total}`} />
          {result?.upright && page === requested ? <PreviewRegion anchor={anchor} /> : null}
        </div>
      </div>
    </>
  );
}

export default function PdfPreview({ blob, anchor, zoom, recheck }: {
  blob: Blob; anchor: PreviewAnchor | null; zoom: number; recheck?: RecheckSource;
}) {
  const [state, setState] = useState<{ original: PDFDocumentProxy } | { error: Error } | null>(null);
  const [manual, setManual] = useState<{ anchor: PreviewAnchor | null; page: number } | null>(null);

  useEffect(() => {
    let cancelled = false;
    let loading: PDFDocumentLoadingTask | undefined;
    async function load() {
      try {
        const buffer = await blob.arrayBuffer();
        if (cancelled) return;
        loading = getDocument({
          data: new Uint8Array(buffer),
          enableXfa: false,
          stopAtErrors: true,
          useWasm: false,
          useWorkerFetch: false,
          maxImageSize: 12_000_000,
          canvasMaxAreaInBytes: 12_000_000,
        });
        const original = await loading.promise;
        if (original.numPages > MAX_PAGES) {
          throw new Error("This PDF has more than 100 pages. Download the original for full review.");
        }
        if (!cancelled) setState({ original });
      } catch (error) {
        if (!cancelled) {
          const message = error instanceof Error && error.message.startsWith("This PDF has more than 100")
            ? error.message
            : "This PDF could not be previewed. Download the original to inspect it.";
          setState({ error: new Error(message) });
        }
        await loading?.destroy().catch(() => undefined);
      }
    }
    void load();
    return () => {
      cancelled = true;
      void loading?.destroy().catch(() => undefined);
    };
  }, [blob]);

  if (!state) return <p className="wf-muted" role="status">Opening original PDF…</p>;
  if ("error" in state) return <ErrorNotice error={state.error} />;

  const total = state.original.numPages;
  const requested = positiveCoordinate(anchor?.locator.page);
  const page = manual && manual.anchor === anchor ? manual.page : requested && requested <= total ? requested : 1;
  return (
    <>
      <nav className="wf-preview-controls" aria-label="PDF pages">
        <button type="button" className="button secondary wf-icon-button" aria-label="Previous PDF page" disabled={page <= 1}
          onClick={() => setManual({ anchor, page: page - 1 })}><ChevronLeft size={17} aria-hidden="true" /></button>
        <output aria-live="polite">Page {page} of {total}</output>
        <button type="button" className="button secondary wf-icon-button" aria-label="Next PDF page" disabled={page >= total}
          onClick={() => setManual({ anchor, page: page + 1 })}><ChevronRight size={17} aria-hidden="true" /></button>
      </nav>
      {requested && requested > total ? <p className="wf-muted" role="status">The recorded source page is outside this PDF.</p> : null}
      {recheck ? <DocumentRecheck source={recheck} page={page} /> : null}
      <PdfPage key={page} original={state.original} page={page} anchor={anchor} total={total} zoom={zoom} />
    </>
  );
}
