import { AlertCircle, ArrowLeft, ArrowRight, Check, ClipboardList, FileText, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import { api } from "../api";
import { useSession } from "../session";
import { FileName } from "./filename";
import { JobStats } from "./imports";
import { OriginalButton } from "./original-download";
import { ProposalForm } from "./proposal";
import { OriginalPreview, PreviewButton, useOriginalComparison } from "./source-preview";
import { SplitView } from "./split-view";
import { ClaimCard, Empty, ErrorNotice, IssueCard, PageHeading, Pager, route, Status, useMutation, usePages, useRead } from "./shared";
import type { BatchReview, BatchSummary, Draft, ImportException, ImportJob, LocateSource } from "./types";
import { canReview, draftName, fieldName, formatValue, isInProgress, words } from "./types";
import { WorkbookImageGallery } from "./workbook-images";
import "./reviews.css";

const draftStates: [string, string][] = [
  ["pending_review", "Awaiting review"], ["approved", "Approved"], ["rejected", "Rejected"], ["superseded", "Superseded"],
];

const count = new Intl.NumberFormat("en");

function sourcePosition(locator: string): string {
  const sheet = /^sheet=("(?:\\.|[^"\\])*");/.exec(locator)?.[1];
  const row = /(?:^|;)row=(\d+)/.exec(locator)?.[1];
  const column = /(?:^|;)group=([A-Z]+)/.exec(locator)?.[1];
  const page = /^page=(\d+)/.exec(locator)?.[1];
  const line = /(?:^|;)line=(\d+)/.exec(locator)?.[1];
  if (sheet && row) {
    try {
      const cell = column ? `Cell ${column}${row}` : `Row ${row}`;
      return `${JSON.parse(sheet) as string} · ${cell}`;
    } catch {
      return locator;
    }
  }
  if (page) return `Page ${page}${line ? ` · Line ${line}` : row ? ` · Table row ${row}` : ""}`;
  return row ? `Row ${row}` : locator;
}

function ReviewMetrics({ summary }: { summary: BatchSummary }) {
  const statuses = summary.draft_status_counts;
  return (
    <dl className="specsync-review-metrics">
      <div><dt>Extracted drafts</dt><dd>{count.format(summary.draft_count)}</dd></div>
      <div><dt>Awaiting review</dt><dd>{count.format(statuses.pending_review)}</dd></div>
      <div><dt>Import exceptions</dt><dd>{count.format(summary.exception_count)}</dd></div>
      <div><dt>Approved drafts</dt><dd>{count.format(statuses.approved)}</dd></div>
    </dl>
  );
}

function ExceptionDetail({ item, onLocate }: { item: ImportException; onLocate?: LocateSource }) {
  return (
    <article className="wf-exception">
      <div className="wf-section-heading wf-split">
        <div><h3>{item.error_code ? words(item.error_code) : "Import exception"}</h3><p>{item.reason}</p></div>
        <Status value="failed_final" />
      </div>
      <p className="wf-muted">{sourcePosition(item.item_locator)}</p>
      {item.review_issues?.map((issue) => <IssueCard issue={issue} key={issue.issue_id} onLocate={onLocate} />)}
    </article>
  );
}

function DraftDetail({ jobId, draftId, allowRejection, onChanged, onLocate }: {
  jobId: string; draftId: string; allowRejection: boolean; onChanged: () => void; onLocate?: LocateSource;
}) {
  const base = `/imports/${jobId}/drafts/${draftId}`;
  const draft = useRead<Draft>(base);
  const reject = useMutation();
  const [reason, setReason] = useState("");
  const [rejected, setRejected] = useState(false);
  const [extra, setExtra] = useState<Draft[]>([]);
  const [moreError, setMoreError] = useState<unknown>();
  const claimRequest = useRef<AbortController | null>(null);
  const [loadingClaims, setLoadingClaims] = useState(false);
  useEffect(() => () => claimRequest.current?.abort(), []);

  const currentDraft = draft.data;
  const values = Object.entries(currentDraft?.draft_payload ?? {}).filter(([field]) => field !== "name");
  const cursor = extra.length ? extra[extra.length - 1].next_claim_cursor : currentDraft?.next_claim_cursor;
  const claims = [...new Map(
    [...(currentDraft?.claims ?? []), ...extra.flatMap((page) => page.claims)].map((claim) => [claim.claim_id, claim]),
  ).values()];

  async function loadClaims() {
    if (!cursor || claimRequest.current) return;
    const controller = new AbortController();
    claimRequest.current = controller;
    setLoadingClaims(true);
    setMoreError(undefined);
    try {
      const page = await api<Draft>(route(base, { claim_cursor: cursor }), { signal: controller.signal });
      if (!controller.signal.aborted) setExtra((current) => [...current, page]);
    } catch (error) {
      if (!controller.signal.aborted) setMoreError(error);
    } finally {
      claimRequest.current = null;
      if (!controller.signal.aborted) setLoadingClaims(false);
    }
  }

  async function rejectDraft() {
    const result = await reject.send<{ status: string }>(`${base}/reject`, { reason: reason.trim() });
    if (result) {
      setRejected(true);
      draft.refresh();
      onChanged();
    }
  }

  return (
    <section className="panel wf-panel wf-draft-detail" aria-label="Draft detail">
      <ErrorNotice error={draft.error} />
      {draft.loading ? <p className="wf-muted" role="status">Loading draft and source evidence…</p> : null}
      {draft.error ? <button type="button" className="button secondary" onClick={draft.refresh}>Retry draft detail</button> : null}
      {currentDraft ? (
        <>
          <div className="wf-section-heading wf-split specsync-review-detail-heading">
            <div><h2>{draftName(currentDraft)}</h2>{currentDraft.item_locator ? <p>{sourcePosition(currentDraft.item_locator)}</p> : null}</div>
            <Status value={rejected ? "rejected" : currentDraft.status} />
          </div>
          {currentDraft.rejection_reason ? <p className="wf-notice">{currentDraft.rejection_reason}</p> : null}
          {values.length ? (
            <dl className="wf-draft-values">
              {values.map(([field, value]) => <div key={field}><dt>{fieldName(field)}</dt><dd>{formatValue(value)}</dd></div>)}
            </dl>
          ) : null}
          {currentDraft.review_issues?.length ? (
            <section className="wf-nested" aria-label="Review issues">
              <h3>Items to verify</h3>
              {currentDraft.review_issues.map((issue) => <IssueCard issue={issue} key={issue.issue_id} onLocate={onLocate} />)}
            </section>
          ) : null}
          <details className="wf-evidence specsync-review-evidence" open>
            <summary>Source evidence <span className="wf-muted">({claims.length}{cursor ? "+" : ""})</span></summary>
            {claims.length ? <div className="wf-claim-grid">{claims.map((claim) => <ClaimCard claim={claim} key={claim.claim_id} onLocate={onLocate} />)}</div> : <p className="wf-muted">No extracted values are available. Check the supplier file and any items flagged for review.</p>}
            <ErrorNotice error={moreError} />
            {cursor ? <button type="button" className="button secondary" disabled={loadingClaims} onClick={() => void loadClaims()}>{loadingClaims ? "Loading evidence…" : "Load more evidence"}</button> : null}
          </details>
          {currentDraft.status === "pending_review" && !rejected ? (
            <ProposalForm draft={{ ...currentDraft, claims }} jobId={jobId} />
          ) : (
            <Link className="wf-text-link" to={route("/changes", { job: jobId })}>View batch changes <ArrowRight size={15} aria-hidden="true" /></Link>
          )}
          {allowRejection && currentDraft.status === "pending_review" && !rejected ? (
            <details className="wf-evidence">
              <summary>Reject draft</summary>
              <form onSubmit={(event) => { event.preventDefault(); void rejectDraft(); }} className="wf-stack wf-dense">
                <label className="field wf-field"><span>Rejection reason</span><textarea required maxLength={1000} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
                <ErrorNotice error={reject.error} />
                <button type="submit" className="button secondary wf-danger" disabled={reject.busy || !reason.trim()}>Reject draft</button>
              </form>
            </details>
          ) : null}
        </>
      ) : null}
    </section>
  );
}

function ReviewLayout({ jobId }: { jobId: string }) {
  const { user } = useSession();
  const preview = useOriginalComparison();
  const owner = user?.role === "owner";
  const job = useRead<ImportJob>(`/imports/${jobId}`);
  const jobData = job.data;
  const ready = !!jobData && canReview(jobData.status);
  const active = !!jobData && isInProgress(jobData.status);
  const { refresh: refreshJob } = job;
  const [searchParams, setSearchParams] = useSearchParams();
  const tab = searchParams.get("tab") === "exceptions" ? "exceptions" : "drafts";
  const [status, setStatus] = useState("");
  const [errorCode, setErrorCode] = useState("");
  const pages = usePages();
  const base = `/imports/${jobId}/review`;
  const summary = useRead<BatchSummary>(ready ? `${base}/summary` : null);
  const batches = useRead<BatchReview>(
    ready ? route(base, {
      cursor: pages.cursor, limit: "25", kind: tab,
      status: tab === "drafts" ? status : null,
      error_code: tab === "exceptions" ? errorCode : null,
      include_evidence: tab === "exceptions" ? "true" : "false",
    }) : null,
  );
  const complete = useMutation();
  const [completed, setCompleted] = useState(false);
  const selected = tab === "drafts" ? searchParams.get("draft") || batches.data?.drafts[0]?.draft_id : null;
  useEffect(() => {
    if (!active) return;
    const interval = window.setInterval(refreshJob, 3500);
    return () => window.clearInterval(interval);
  }, [active, refreshJob]);

  function refreshAll() {
    refreshJob();
    summary.refresh();
    batches.refresh();
  }

  function chooseTab(value: "drafts" | "exceptions") {
    preview.clearAnchor();
    setSearchParams(value === "exceptions" ? { tab: value } : {}, { replace: true });
    pages.reset();
  }

  function pageChange(move: () => void) {
    preview.clearAnchor();
    move();
    setSearchParams(tab === "exceptions" ? { tab } : {}, { replace: true });
  }

  async function closeBatch() {
    const result = await complete.send<{ status: string }>(`/imports/${jobId}/complete`);
    if (result) { setCompleted(true); refreshAll(); }
  }

  return (
    <div className="workflow wf-stack specsync-review">
      <Link className="wf-back" to={`/imports/${jobId}`}><ArrowLeft size={16} aria-hidden="true" /> Import details</Link>
      <PageHeading title="Batch review" description="Verify product details against the supplier file before submitting them for approval." actions={
        <>
          <button type="button" className="button secondary wf-icon-button" onClick={refreshAll} aria-label="Refresh batch"><RefreshCw size={16} aria-hidden="true" /></button>
          {jobData && !preview.open ? <OriginalButton fileId={jobData.file_id} /> : null}
          {ready ? <PreviewButton open={preview.open} panelId={preview.panelId} onPreview={() => preview.show()} /> : null}
          {ready ? <Link className="button secondary" to={route("/changes", { job: jobId })}><ClipboardList size={16} aria-hidden="true" /> Batch changes</Link> : null}
        </>
      } />
      <ErrorNotice error={job.error} />
      {job.loading ? <p role="status">Loading batch…</p> : null}
      {jobData ? (
        <section className="panel wf-panel specsync-review-overview" aria-label="Batch status">
          <div className="wf-section-heading wf-split">
            <div className="specsync-review-file">
              <span className="wf-section-icon"><FileText size={19} aria-hidden="true" /></span>
              <div><h2>{jobData.original_filename ? <FileName name={jobData.original_filename} /> : "Supplier file"}</h2>{jobData.original_filename ? <p>Supplier file</p> : null}</div>
            </div>
            <Status value={completed ? "completed" : jobData.status} />
          </div>
          {summary.data ? <ReviewMetrics summary={summary.data} /> : <JobStats job={jobData} />}
          {!ready && active ? <p className="wf-muted" role="status">Review will open when processing finishes.</p> : null}
          {!ready && !active && job.error == null ? <p className="wf-muted">Open the import details to check the processing result.</p> : null}
          <ErrorNotice error={summary.error} />
          {summary.error ? <button type="button" className="button secondary" onClick={summary.refresh}>Retry batch summary</button> : null}
          <ErrorNotice error={complete.error} />
          {owner && ready && jobData.status !== "completed" && !completed ? (
            <div className="wf-actions">
              <button type="button" className="button secondary" disabled={complete.busy || !summary.data || summary.data.draft_status_counts.pending_review > 0} onClick={() => void closeBatch()}>
                <Check size={16} aria-hidden="true" /> Complete batch
              </button>
              {(summary.data?.draft_status_counts.pending_review ?? 0) > 0 ? <span className="wf-muted">Resolve the remaining drafts before completing the batch.</span> : null}
            </div>
          ) : null}
        </section>
      ) : null}
      {jobData ? <WorkbookImageGallery key={jobData.file_id} fileId={jobData.file_id} /> : null}
      {ready ? (
        <>
          <div className="wf-review-tabs" role="group" aria-label="Review section">
            <button className="button" type="button" aria-pressed={tab === "drafts"} onClick={() => chooseTab("drafts")}>Drafts {summary.data ? <span>{count.format(summary.data.draft_count)}</span> : null}</button>
            <button className="button" type="button" aria-pressed={tab === "exceptions"} onClick={() => chooseTab("exceptions")}><AlertCircle size={15} aria-hidden="true" /> Exceptions {summary.data ? <span>{count.format(summary.data.exception_count)}</span> : null}</button>
          </div>
          <SplitView className="specsync-review-split" storageKey="batch-review" primaryLabel="Batch review" secondaryLabel="Original preview" revealKey={preview.request}
            secondary={preview.open && jobData ? <OriginalPreview key={jobData.file_id} fileId={jobData.file_id} anchor={preview.anchor} panelId={preview.panelId} focusKey={preview.request} onClose={preview.close} recheckJobId={jobId} /> : null}
            primary={<div className={tab === "drafts" ? "wf-review-grid" : "wf-stack"}>
            <section className="panel wf-panel wf-review-list" aria-label={tab === "drafts" ? "Drafts list" : "Exceptions list"}>
              <div className="wf-section-heading"><h2>{tab === "drafts" ? "Review queue" : "Import exceptions"}</h2></div>
              <label className="field wf-field">
                <span>{tab === "drafts" ? "Draft status" : "Exception type"}</span>
                {tab === "drafts"
                  ? <select value={status} onChange={(event) => { setStatus(event.target.value); pageChange(pages.reset); }}>
                      <option value="">All statuses</option>
                      {draftStates.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                    </select>
                  : <select value={errorCode} onChange={(event) => { setErrorCode(event.target.value); pageChange(pages.reset); }}>
                      <option value="">All exceptions</option>
                      {summary.data?.exception_code_counts.filter((item) => item.error_code != null).map((item) => (
                        <option key={item.error_code} value={item.error_code ?? ""}>{words(item.error_code ?? "")} ({item.count})</option>
                      ))}
                    </select>}
              </label>
              <ErrorNotice error={batches.error} />
              {batches.error ? <button type="button" className="button secondary" onClick={batches.refresh}>Retry review list</button> : null}
              {batches.loading ? <p className="wf-muted" role="status">Loading review items…</p> : null}
              {tab === "drafts" && batches.data ? (
                batches.data.drafts.length ? <ul className="wf-draft-list">
                  {batches.data.drafts.map((draft) => (
                    <li key={draft.draft_id}>
                      <button type="button" aria-pressed={selected === draft.draft_id} onClick={() => { if (selected !== draft.draft_id) preview.clearAnchor(); setSearchParams({ draft: draft.draft_id }, { replace: true }); }}>
                        <strong>{draftName(draft)}</strong><Status value={draft.status} />
                        {draft.item_locator ? <span className="specsync-review-locator">{sourcePosition(draft.item_locator)}</span> : null}
                      </button>
                    </li>
                  ))}
                </ul> : <Empty>{status ? "No drafts match this status." : "This import contains no product drafts."}</Empty>
              ) : null}
              {tab === "exceptions" && batches.data ? (
                batches.data.exceptions.length ? <div className="wf-stack wf-dense">{batches.data.exceptions.map((item) => <ExceptionDetail item={item} key={item.item_id} onLocate={preview.show} />)}</div> : <Empty>{errorCode ? "No exceptions match this type." : "No exceptions were reported for this import."}</Empty>
              ) : null}
              <Pager page={pages.page} onBack={pages.page > 1 ? () => pageChange(pages.back) : undefined} onNext={batches.data?.next_cursor ? () => pageChange(() => pages.next(batches.data!.next_cursor!)) : undefined} />
            </section>
            {selected ? <DraftDetail key={selected} jobId={jobId} draftId={selected} allowRejection={owner && jobData?.status !== "completed"} onChanged={refreshAll} onLocate={preview.show} /> : null}
            </div>}
          />
        </>
      ) : null}
    </div>
  );
}

export function BatchReviewPage() {
  const { jobId } = useParams();
  return jobId ? <ReviewLayout key={jobId} jobId={jobId} /> : <Empty>No import job was selected.</Empty>;
}
