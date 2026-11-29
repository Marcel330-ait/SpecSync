import { ArrowLeft, ArrowRight, CheckCircle2, CloudUpload, FileUp, RefreshCw, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import type { ChangeEvent, DragEvent } from "react";
import { Link, useLocation, useParams, useSearchParams } from "react-router-dom";

import { api, XLSX_UPLOAD_MIB } from "../api";
import { FileName } from "./filename";
import { OriginalButton } from "./original-download";
import { OriginalPreview, PreviewButton, useOriginalComparison } from "./source-preview";
import { SplitView } from "./split-view";
import { Empty, ErrorNotice, formatDate, PageHeading, Pager, route, Status, useMutation, usePages, useRead } from "./shared";
import type { ImportCreated, ImportEntry, ImportJob, Page, Supplier } from "./types";
import { canReview, isInProgress } from "./types";
import { WorkbookImageGallery } from "./workbook-images";
import { sourceFileProblem, sourceFileTypes } from "./source-files";
import "../operations.css";
import "./imports.css";

export { OriginalButton } from "./original-download";

const statusOptions: [string, string][] = [
  ["pending", "Queued"], ["running", "Processing"], ["ready_for_review", "Ready for review"],
  ["reviewing", "In review"], ["completed", "Completed"], ["failed", "Failed"], ["cancelled", "Cancelled"],
];

interface QueuedFile {
  key: string;
  file: File;
  supplierId: string;
  state: "queued" | "sending" | "accepted" | "error" | "invalid";
  error?: string;
  jobId?: string;
}

export function UploadPanel({ onAccepted, preferredSupplierId }: { onAccepted: (job: ImportCreated, filename: string) => void; preferredSupplierId?: string | null }) {
  const suppliers = useRead<Supplier[]>("/suppliers");
  const [selectedSupplierId, setSupplierId] = useState<string | null>(null);
  const [queue, setQueue] = useState<QueuedFile[]>([]);
  const [busy, setBusy] = useState(false);
  const [dragging, setDragging] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const operation = useRef<AbortController | null>(null);
  useEffect(() => () => operation.current?.abort(), []);
  const supplierNames = new Map((suppliers.data ?? []).map((supplier) => [supplier.supplier_id, supplier.display_name]));
  const supplierId = selectedSupplierId ?? (preferredSupplierId && supplierNames.has(preferredSupplierId) ? preferredSupplierId : "");

  function addFiles(files: FileList) {
    const entries: QueuedFile[] = Array.from(files, (file) => {
      const error = sourceFileProblem(file);
      return { key: crypto.randomUUID(), file, supplierId, state: error ? "invalid" : "queued", error };
    });
    setQueue((current) => current.concat(entries));
  }

  function choose(event: ChangeEvent<HTMLInputElement>) {
    if (event.currentTarget.files) addFiles(event.currentTarget.files);
    event.currentTarget.value = "";
  }

  function drop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragging(false);
    if (!busy) addFiles(event.dataTransfer.files);
  }

  function update(key: string, next: Partial<QueuedFile>) {
    setQueue((current) => current.map((entry) => entry.key === key ? { ...entry, ...next } : entry));
  }

  async function upload(entries: QueuedFile[]) {
    if (operation.current || !entries.length) return;
    const controller = new AbortController();
    operation.current = controller;
    setBusy(true);
    try {
      for (const entry of entries) {
        if (controller.signal.aborted) break;
        update(entry.key, { state: "sending", error: undefined });
        const body = new FormData();
        body.set("file", entry.file);
        if (entry.supplierId) body.set("supplier_id", entry.supplierId);
        try {
          const job = await api<ImportCreated>("/imports", {
            method: "POST", body, signal: controller.signal, idempotencyKey: entry.key,
          });
          if (!controller.signal.aborted) {
            update(entry.key, { state: "accepted", jobId: job.job_id });
            onAccepted(job, entry.file.name);
          }
        } catch (error) {
          if (!controller.signal.aborted) {
            update(entry.key, {
              state: "error", error: error instanceof Error ? error.message : "The upload result could not be confirmed.",
            });
          }
        }
      }
    } finally {
      operation.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  const waiting = queue.filter((entry) => entry.state === "queued");
  const savedCount = queue.filter((entry) => entry.state === "accepted").length;
  return (
    <section className="panel wf-panel wf-upload ops-upload" aria-labelledby="wf-upload-heading">
      <div className="wf-section-heading">
        <div><h2 id="wf-upload-heading">Upload originals</h2><p>Add line sheets, product PDFs, and supplier photos.</p></div>
      </div>
      <div className="ops-upload-grid">
        <div className="ops-upload-settings">
          <label className="field wf-field">
            <span>Supplier for newly added files</span>
            <select value={supplierId} onChange={(event) => setSupplierId(event.target.value)} disabled={busy} aria-describedby="supplier-upload-hint">
              <option value="">No supplier selected</option>
              {suppliers.data?.map((supplier) => <option key={supplier.supplier_id} value={supplier.supplier_id}>{supplier.display_name}</option>)}
            </select>
          </label>
          <p className="wf-muted" id="supplier-upload-hint">Select a supplier before adding files, or leave the files unassigned.</p>
          {suppliers.loading ? <p className="wf-muted" role="status">Loading suppliers…</p> : null}
          {suppliers.error ? <div className="wf-inline-error"><ErrorNotice error={suppliers.error} /><button type="button" className="button secondary" onClick={suppliers.refresh}>Retry suppliers</button></div> : null}
          {suppliers.data?.length === 0 ? <Link className="wf-text-link" to="/suppliers">Add a supplier <ArrowRight size={14} aria-hidden="true" /></Link> : null}
        </div>
        <div
          className="wf-drop ops-drop"
          data-dragging={dragging}
          onDragOver={(event) => { event.preventDefault(); if (!busy) setDragging(true); }}
          onDragLeave={(event) => {
            const next = event.relatedTarget;
            if (!(next instanceof Node) || !event.currentTarget.contains(next)) setDragging(false);
          }}
          onDrop={drop}
        >
          <span className="ops-drop-icon"><CloudUpload size={23} strokeWidth={1.55} aria-hidden="true" /></span>
          <p>Drag and drop source files</p>
          <span>XLSX up to {XLSX_UPLOAD_MIB} MiB · CSV up to 50 MiB · PDF, PNG, and JPEG up to 20 MiB</span>
          <input ref={input} type="file" aria-label="Source files" accept={sourceFileTypes} multiple hidden onChange={choose} />
          <button type="button" className="button secondary" disabled={busy} onClick={() => input.current?.click()}><FileUp size={15} aria-hidden="true" /> Choose files</button>
        </div>
      </div>
      {queue.length ? (
        <ul className="wf-queue" aria-label="Upload queue">
          {queue.map((entry) => (
            <li key={entry.key}>
              <div className="wf-queue-file">
                <strong><FileName name={entry.file.name} /></strong>
                <span>{supplierNames.get(entry.supplierId) ?? (entry.supplierId ? "Selected supplier" : "No supplier")}</span>
                {entry.error ? <p role="alert">{entry.error}</p> : null}
              </div>
              <div className="wf-actions">
                {entry.state === "accepted" ? <span className="ops-saved"><CheckCircle2 size={15} aria-hidden="true" /> Saved</span> : null}
                {entry.jobId ? <Link className="wf-text-link" to={`/imports/${entry.jobId}`}>View job <ArrowRight size={14} aria-hidden="true" /></Link> : null}
                {entry.state === "queued" ? <Status value="pending" /> : null}
                {entry.state === "sending" ? <span role="status" className="wf-muted">Uploading…</span> : null}
                {entry.state === "error" ? <button className="button secondary" disabled={busy} onClick={() => void upload([entry])}>Retry upload</button> : null}
                {(entry.state === "queued" || entry.state === "invalid" || entry.state === "error")
                  ? <button type="button" className="button secondary wf-icon-button" aria-label={`Remove ${entry.file.name} from queue`} disabled={busy} onClick={() => setQueue((current) => current.filter((item) => item.key !== entry.key))}><X size={16} aria-hidden="true" /></button>
                  : null}
              </div>
            </li>
          ))}
        </ul>
      ) : null}
      <div className="ops-upload-footer">
        <p className="wf-muted" role="status">
          {busy ? "Keep this tab open until the files are saved." : savedCount ? `${savedCount} ${savedCount === 1 ? "file saved" : "files saved"}. Follow the status in Import jobs.` : "Once saved, each file can continue processing in the background."}
        </p>
        <button type="button" className="button primary" disabled={busy || !waiting.length} onClick={() => void upload(waiting)}>
          <CloudUpload size={16} aria-hidden="true" />{busy ? "Uploading…" : waiting.length ? `Upload ${waiting.length} ${waiting.length === 1 ? "file" : "files"}` : "Upload files"}
        </button>
      </div>
    </section>
  );
}

function JobList() {
  const [status, setStatus] = useState("");
  const [searchParams] = useSearchParams();
  const pages = usePages();
  const jobs = useRead<Page<ImportEntry>>(route("/imports", { limit: "20", cursor: pages.cursor, status }));
  const { refresh } = jobs;
  const active = Boolean(jobs.data?.items.some((job) => isInProgress(job.status)));
  useEffect(() => {
    if (!active) return;
    const interval = window.setInterval(refresh, 4000);
    return () => window.clearInterval(interval);
  }, [active, refresh]);
  return (
    <>
      <div className="ops-anchor" id="new-import"><UploadPanel onAccepted={refresh} preferredSupplierId={searchParams.get("supplier_id")} /></div>
      <section className="panel wf-panel wf-jobs ops-anchor" id="history" aria-labelledby="wf-jobs-heading">
        <div className="wf-section-heading wf-split">
          <div><h2 id="wf-jobs-heading">Import jobs</h2><p>Open an import marked Ready for review to check its drafts and source evidence.</p></div>
          <div className="wf-actions">
            <label className="field wf-inline-field"><span>Status</span><select value={status} onChange={(event) => { setStatus(event.target.value); pages.reset(); }}>
              <option value="">All statuses</option>
              {statusOptions.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select></label>
            <button className="button secondary wf-icon-button" onClick={refresh} aria-label="Refresh import jobs"><RefreshCw size={16} aria-hidden="true" /></button>
          </div>
        </div>
        <ErrorNotice error={jobs.error} />
        {jobs.loading ? <p className="wf-muted" role="status">Loading import jobs…</p> : null}
        {jobs.data?.items.length ? (
          <div className="wf-scroll"><table className="data-table wf-table wf-import-history">
            <thead><tr><th scope="col">Original</th><th scope="col">Status</th><th scope="col">Items</th><th scope="col">Submitted</th><th scope="col">Job</th></tr></thead>
            <tbody>{jobs.data.items.map((job) => (
              <tr key={job.job_id}>
                <td><Link to={`/imports/${job.job_id}`}>{job.original_filename ? <FileName name={job.original_filename} /> : "Import original"}</Link></td>
                <td><Status value={job.status} /></td>
                <td>{job.expected_items ?? "—"}</td>
                <td>{formatDate(job.created_at)}</td>
                <td><Link className="wf-text-link" to={`/imports/${job.job_id}${canReview(job.status) ? "/review" : ""}`}>{canReview(job.status) ? "Open review" : "View job"} <ArrowRight size={14} aria-hidden="true" /></Link></td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : jobs.data ? <Empty>{status ? "No imports match this status." : "No files have been uploaded yet."}</Empty> : null}
        <Pager page={pages.page} onBack={pages.page > 1 ? pages.back : undefined} onNext={jobs.data?.next_cursor ? () => pages.next(jobs.data!.next_cursor!) : undefined} />
      </section>
    </>
  );
}

export function JobStats({ job }: { job: ImportJob }) {
  return (
    <dl className="wf-metrics">
      <div><dt>Registered</dt><dd>{job.registered_items}</dd></div>
      <div><dt>Extracted</dt><dd>{job.succeeded_items}</dd></div>
      <div><dt>Exceptions</dt><dd>{job.failed_final_items}</dd></div>
      <div><dt>Active items</dt><dd>{job.active_items}</dd></div>
    </dl>
  );
}

function JobDetail({ jobId }: { jobId: string }) {
  const preview = useOriginalComparison();
  const job = useRead<ImportJob>(`/imports/${jobId}`);
  const { refresh } = job;
  const active = job.data ? isInProgress(job.data.status) : false;
  const total = job.data?.expected_items ?? 0;
  const processed = job.data ? job.data.succeeded_items + job.data.failed_final_items : 0;
  const retry = useMutation();
  const [retryMarker, setRetryMarker] = useState<string | null>(null);
  const failureMarker = job.data ? `${job.data.status}:${job.data.error_code}:${job.data.updated_at}` : null;
  const retrySent = retryMarker !== null && (retryMarker === failureMarker || active);
  useEffect(() => {
    if (!active) return;
    const interval = window.setInterval(refresh, 3500);
    return () => window.clearInterval(interval);
  }, [active, refresh]);

  async function retryJob() {
    const result = await retry.send<ImportCreated>(`/imports/${jobId}/retry`);
    if (result) { setRetryMarker(failureMarker); refresh(); }
  }

  return (
    <>
      <Link className="wf-back" to="/imports"><ArrowLeft size={16} aria-hidden="true" /> Import workspace</Link>
      <PageHeading title={job.data?.original_filename ? <FileName name={job.data.original_filename} /> : "Import job"} description="Review the status and open the saved original." actions={
        <>
          <button className="button secondary wf-icon-button" onClick={refresh} aria-label="Refresh job"><RefreshCw size={16} aria-hidden="true" /></button>
          {job.data && !preview.open ? <OriginalButton fileId={job.data.file_id} /> : null}
          {job.data ? <PreviewButton open={preview.open} panelId={preview.panelId} onPreview={() => preview.show()} /> : null}
        </>
      } />
      <ErrorNotice error={job.error} />
      {job.loading ? <p role="status">Loading import job…</p> : null}
      {job.data ? <SplitView storageKey="import-details" primaryLabel="Import details" secondaryLabel="Original preview"
        revealKey={preview.request}
        secondary={preview.open ? <OriginalPreview key={job.data.file_id} fileId={job.data.file_id}
          anchor={preview.anchor} panelId={preview.panelId} focusKey={preview.request} onClose={preview.close}
          recheckJobId={canReview(job.data.status) || job.data.status === "failed" ? jobId : undefined} /> : null}
        primary={
        <section className="panel wf-panel" aria-label="Import status">
          <div className="wf-section-heading wf-split">
            <div>
              <h2>Processing status</h2>
              <p>{job.data.discovery_complete ? "Source file checked" : job.data.status === "failed" ? "Source file could not be processed" : job.data.status === "cancelled" ? "Processing cancelled" : "Waiting to read the source file"}{job.data.expected_items != null ? ` · ${job.data.expected_items.toLocaleString("en")} expected items` : ""}</p>
            </div>
            <Status value={job.data.status} />
          </div>
          {active && total > 0 ? <progress className="ops-progress" value={Math.min(processed, total)} max={total} aria-label="File processing progress" /> : null}
          <JobStats job={job.data} />
          <p className="wf-muted">Last updated {formatDate(job.data.updated_at)}</p>
          {job.data.error_detail ? <div className="error-banner" role="alert">{job.data.error_detail}</div> : null}
          <ErrorNotice error={retry.error} />
          {retrySent ? <p className="wf-notice" role="status">Retry accepted using the saved original.</p> : null}
          <div className="wf-actions">
            {job.data.can_retry ? <button className="button secondary" disabled={retry.busy || retrySent} onClick={() => void retryJob()}><RefreshCw size={16} aria-hidden="true" /> Retry saved original</button> : null}
            {canReview(job.data.status) ? <Link className="button primary" to={`/imports/${jobId}/review`}>Open batch review <ArrowRight size={16} aria-hidden="true" /></Link> : null}
            {job.data.status === "failed" && !job.data.can_retry ? <Link className="wf-text-link" to="/imports#new-import">Return to uploads <ArrowRight size={14} aria-hidden="true" /></Link> : null}
          </div>
          <details className="ops-support"><summary>Support details</summary><dl className="wf-metadata"><div><dt>Job ID</dt><dd><code>{jobId}</code></dd></div></dl></details>
        </section>
        } /> : null}
      {job.data ? <WorkbookImageGallery key={job.data.file_id} fileId={job.data.file_id} /> : null}
    </>
  );
}

export function ImportsPage() {
  const { jobId } = useParams();
  const { hash } = useLocation();
  useEffect(() => {
    if (!jobId && (hash === "#new-import" || hash === "#history")) {
      document.getElementById(hash.slice(1))?.scrollIntoView();
    }
  }, [hash, jobId]);
  return (
    <div className="workflow wf-stack ops-imports">
      {jobId
        ? <JobDetail key={jobId} jobId={jobId} />
        : <><PageHeading title="Import workspace" description="Upload supplier files, track their progress, and open product drafts for review." /><JobList /></>}
    </div>
  );
}
