import { AlertCircle, ArrowLeft, ArrowRight, Check, ClipboardList, History, RefreshCw, Send } from "lucide-react";
import { useState } from "react";
import type { FormEvent } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";

import { useSession } from "../session";
import { OriginalButton } from "./imports";
import { catalogValue } from "./proposal";
import { OriginalPreview, PreviewButton, useOriginalComparison } from "./source-preview";
import { SplitView } from "./split-view";
import { ClaimCard, Empty, ErrorNotice, formatDate, IssueCard, PageHeading, Pager, route, Status, useMutation, usePages, useRead } from "./shared";
import type {
  Category, Change, Draft, ImportJob, LocateSource, Operation, Page, ProductDetail, ProductVersion, PublishResult, ReviewDecision, ReviewIssue,
} from "./types";
import { changeName, changeNames, fieldName, formatFieldValue, formatValue, words } from "./types";
import "./reviews.css";

const statuses = ["proposed", "approved", "published", "rejected", "conflicted"];

function ChangeList({ jobId }: { jobId: string | null }) {
  const [status, setStatus] = useState("");
  const pages = usePages();
  const list = useRead<Page<Change>>(route("/changesets", { job_id: jobId, status, limit: "20", cursor: pages.cursor }));
  const nextCursor = list.data?.next_cursor;
  return (
    <>
      {jobId ? <Link className="wf-back" to={`/imports/${jobId}/review`}><ArrowLeft size={16} aria-hidden="true" /> Batch review</Link> : null}
      <PageHeading title="Change review" description="Review proposed catalog updates, record decisions, and publish approved changes." />
      <section className="panel wf-panel specsync-change-queue" aria-label="Change queue">
        <div className="wf-section-heading wf-split">
          <div><h2>{jobId ? "Changes from this import" : "Change queue"}</h2>{jobId ? <Link to="/changes" className="wf-text-link">View all changes</Link> : null}</div>
          <div className="wf-actions">
            <label className="field wf-inline-field"><span>Status</span>
              <select value={status} onChange={(event) => { setStatus(event.target.value); pages.reset(); }}>
                <option value="">All statuses</option>
                {statuses.map((value) => <option key={value} value={value}>{words(value)}</option>)}
              </select>
            </label>
            <button type="button" className="button secondary wf-icon-button" onClick={list.refresh} aria-label="Refresh changes"><RefreshCw size={16} aria-hidden="true" /></button>
          </div>
        </div>
        <ErrorNotice error={list.error} />
        {list.error ? <button type="button" className="button secondary" onClick={list.refresh}>Retry change list</button> : null}
        {list.loading ? <p className="wf-muted" role="status">Loading changes…</p> : null}
        {list.data ? list.data.items.length ? (
          <div className="wf-scroll"><table className="data-table wf-table">
            <thead><tr><th scope="col">Change</th><th scope="col">Type</th><th scope="col">Status</th><th scope="col">Updated</th><th scope="col">Review</th></tr></thead>
            <tbody>{list.data.items.map((change) => (
              <tr key={change.change_set_id}>
                <td><Link to={route(`/changes/${change.change_set_id}`, { job: change.job_id ?? jobId })}>{changeName(change)}</Link></td>
                <td>{changeNames[change.change_kind]}</td>
                <td><Status value={change.status} /></td>
                <td>{formatDate(change.published_at ?? change.approved_at ?? change.created_at)}</td>
                <td><Link className="wf-text-link" to={route(`/changes/${change.change_set_id}`, { job: change.job_id ?? jobId })}>Review <ArrowRight size={14} aria-hidden="true" /></Link></td>
              </tr>
            ))}</tbody>
          </table></div>
        ) : <Empty>{status ? "No changes match this status." : "Product updates appear here after they are submitted for approval."}</Empty> : null}
        <Pager page={pages.page} onBack={pages.page > 1 ? pages.back : undefined} onNext={nextCursor ? () => pages.next(nextCursor) : undefined} />
      </section>
    </>
  );
}

function issueDisposition(issue: ReviewIssue, operation: Operation | undefined): ReviewDecision["disposition"] {
  if (issue.field_path == null) return "acknowledge";
  return operation ? "confirm_proposed_value" : "leave_unknown";
}

const dispositionLabel: Record<ReviewDecision["disposition"], string> = {
  acknowledge: "Acknowledge observation",
  confirm_proposed_value: "Confirm proposed value",
  leave_unknown: "Leave field unknown",
};

function DecideIssues({
  issues, change, busy, onApprove, onLocate,
}: { issues: ReviewIssue[]; change: Change; busy: boolean; onApprove: (decisions: ReviewDecision[]) => void; onLocate?: LocateSource }) {
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [notes, setNotes] = useState<Record<string, string>>({});
  const operations = new Map(change.operations.map((operation) => [operation.field_path, operation]));
  const allowed = issues.every((issue) => selected[issue.issue_id]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!allowed) return;
    onApprove(issues.map((issue) => ({
      issue_id: issue.issue_id,
      disposition: issueDisposition(issue, issue.field_path ? operations.get(issue.field_path) : undefined),
      ...(notes[issue.issue_id]?.trim() ? { note: notes[issue.issue_id].trim() } : {}),
    })));
  }

  return (
    <form onSubmit={submit} className="wf-stack wf-dense">
      {issues.length ? <div className="wf-issue-list">
        {issues.map((issue) => {
          const operation = issue.field_path ? operations.get(issue.field_path) : undefined;
          const disposition = issueDisposition(issue, operation);
          const needNote = Boolean(operation && !operation.source_claim_ids.length && disposition === "confirm_proposed_value");
          return (
            <IssueCard key={issue.issue_id} issue={issue} onLocate={onLocate}>
              {operation ? <p className="wf-issue-value">{fieldName(operation.field_path)} · <strong>{formatValue(operation.new_value)}</strong></p> : null}
              <label className="wf-check">
                <input type="checkbox" checked={!!selected[issue.issue_id]} onChange={(event) => setSelected((state) => ({ ...state, [issue.issue_id]: event.target.checked }))} />
                <span>{dispositionLabel[disposition]}</span>
              </label>
              <label className="field wf-field">
                <span>{needNote ? "Required correction explanation" : "Decision note (optional)"}</span>
                <textarea value={notes[issue.issue_id] ?? ""} maxLength={1000} required={needNote && !!selected[issue.issue_id]} rows={2} onChange={(event) => setNotes((state) => ({ ...state, [issue.issue_id]: event.target.value }))} />
              </label>
            </IssueCard>
          );
        })}
      </div> : null}
      <button type="submit" className="button primary" disabled={busy || !allowed}><Check size={17} aria-hidden="true" /> Approve change</button>
    </form>
  );
}

function snapshotValue(snapshot: ProductVersion["snapshot"] | undefined, variantId: string | null, operation: Operation) {
  if (!snapshot) return undefined;
  const variants = snapshot.variants;
  const variant = variantId && Array.isArray(variants) ? variants.find((entry) => (
    entry && typeof entry === "object" && !Array.isArray(entry) && entry.variant_id === variantId
  )) : null;
  if (operation.field_path === "supplier_identifier") {
    const identifiers = snapshot.supplier_identifiers;
    return Array.isArray(identifiers) ? identifiers.filter((entry) => (
      entry && typeof entry === "object" && !Array.isArray(entry) && (entry.variant_id ?? null) === variantId
    )) : undefined;
  }
  if (variant && typeof variant === "object" && !Array.isArray(variant) && operation.field_path in variant) return variant[operation.field_path];
  return snapshot[operation.field_path];
}

function ChangeDiff({
  change, product, history, loadedDraft, categories, onLocate,
}: { change: Change; product: ProductDetail | null; history: ProductVersion[] | null; loadedDraft: Draft | null; categories: Category[] | null; onLocate?: LocateSource }) {
  const baseRevision = change.expected_product_revision;
  const selectedVariant = product?.variants.find((variant) => variant.variant_id === change.variant_id);
  const baseVersion = history?.find((version) => version.revision === baseRevision);
  const historical = !!baseRevision && !!product && product.revision !== baseRevision;
  const claimMap = new Map((loadedDraft?.claims ?? []).map((claim) => [claim.claim_id, claim]));
  const categoryNames = new Map((categories ?? []).map((category) => [category.category_id, category.name]));

  function beforeValue(operation: Operation) {
    if (change.change_kind === "create_product") return "New product";
    if (change.change_kind === "create_variant") return "New variant";
    if (historical && !baseVersion) return "Base revision unavailable";
    const value = historical
      ? snapshotValue(baseVersion?.snapshot, change.variant_id, operation)
      : catalogValue(product, selectedVariant, operation.field_path);
    return formatFieldValue(operation.field_path, value, categoryNames);
  }

  return (
    <section className="panel wf-panel specsync-change-diff" aria-labelledby="wf-change-diff">
      <div className="wf-section-heading">
        <div><h2 id="wf-change-diff">Field comparison</h2><p>{baseRevision ? `Based on catalog revision ${baseRevision}${change.expected_variant_revision ? ` and variant revision ${change.expected_variant_revision}` : ""}.` : "Review each proposed value before approval."}</p></div>
      </div>
      <div className="wf-scroll" role="region" aria-label="Field comparison table" tabIndex={0}><table className="data-table wf-table wf-diff">
        <thead><tr><th scope="col">Field</th><th scope="col">Before</th><th scope="col">Proposed</th><th scope="col">Source</th></tr></thead>
        <tbody>{change.operations.map((operation) => (
          <tr key={operation.field_path}>
            <th scope="row">{fieldName(operation.field_path)}</th>
            <td className="specsync-change-before">{beforeValue(operation)}</td>
            <td className="specsync-change-proposal">{formatFieldValue(operation.field_path, operation.new_value, categoryNames)}</td>
            <td>
              {operation.source_claim_ids.length ? (
                <details className="wf-cited">
                  <summary>{operation.source_claim_ids.length} cited {operation.source_claim_ids.length === 1 ? "claim" : "claims"}</summary>
                  {operation.source_claim_ids.map((claimId) => {
                    const claim = claimMap.get(claimId);
                    return claim
                      ? <ClaimCard claim={claim} key={claimId} onLocate={onLocate} />
                      : <details key={claimId} className="specsync-change-missing-source"><summary>Evidence reference</summary><code>{claimId}</code></details>;
                  })}
                </details>
              ) : <span className="wf-muted">Manual value</span>}
            </td>
          </tr>
        ))}</tbody>
      </table></div>
    </section>
  );
}

function ChangeDetail({ changeId, fallbackJob }: { changeId: string; fallbackJob: string | null }) {
  const { user } = useSession();
  const preview = useOriginalComparison();
  const authorized = user?.role === "owner" || user?.role === "manager";
  const change = useRead<Change>(`/changesets/${changeId}`);
  const [result, setResult] = useState<Change | null>(null);
  const [publication, setPublication] = useState<PublishResult | null>(null);
  const [reason, setReason] = useState("");
  const current = result ?? change.data;
  const categories = useRead<Category[]>(current?.operations.some((operation) => operation.field_path === "category_id") ? "/categories" : null);
  const jobId = current?.job_id ?? (current?.draft_id ? fallbackJob : null);
  const productId = publication?.product_id ?? current?.published_product_id ?? current?.product_id;
  const product = useRead<ProductDetail>(productId ? `/products/${productId}` : null);
  const historical = !!product.data && !!current?.expected_product_revision && product.data.revision !== current.expected_product_revision;
  const variantRevision = product.data?.variants.find((variant) => variant.variant_id === current?.variant_id)?.revision;
  const variantChanged = current?.expected_variant_revision != null && variantRevision != null && variantRevision !== current.expected_variant_revision;
  const versions = useRead<ProductVersion[]>(productId && historical ? `/products/${productId}/versions` : null);
  const importJob = useRead<ImportJob>(jobId ? `/imports/${jobId}` : null);
  const fileId = importJob.data?.file_id;
  const locate = fileId ? preview.show : undefined;
  const draft = useRead<Draft>(jobId && current?.draft_id
    ? route(`/imports/${jobId}/drafts/${current.draft_id}`, { claim_limit: "200" }) : null);
  const approve = useMutation();
  const reject = useMutation();
  const publish = useMutation();
  const busy = approve.busy || reject.busy || publish.busy;
  const sourceReady = !current?.draft_id || !!draft.data;
  const actionable = !!current && ["proposed", "approved", "conflicted"].includes(current.status);

  function refresh() {
    setResult(null);
    change.refresh();
    draft.refresh();
    product.refresh();
    versions.refresh();
  }

  async function approveChange(decisions: ReviewDecision[]) {
    if (busy) return;
    const next = await approve.send<Change>(`/changesets/${changeId}/approve`, { review_decisions: decisions });
    if (next) setResult(next);
  }

  async function rejectChange(event: FormEvent) {
    event.preventDefault();
    if (busy || !reason.trim()) return;
    const next = await reject.send<Change>(`/changesets/${changeId}/reject`, { reason: reason.trim() });
    if (next) setResult(next);
  }

  async function publishChange() {
    if (busy) return;
    const published = await publish.send<PublishResult>(`/changesets/${changeId}/publish`);
    if (published && current) {
      setPublication(published);
      setResult({ ...current, status: "published", product_id: published.product_id });
      product.refresh();
    }
  }

  return (
    <>
      <Link className="wf-back" to={route("/changes", { job: jobId })}><ArrowLeft size={16} aria-hidden="true" /> Change queue</Link>
      <PageHeading title={current ? changeName(current) : "Change review"} description={current ? changeNames[current.change_kind] : undefined} actions={
        <>
          <button type="button" className="button secondary wf-icon-button" aria-label="Refresh change" onClick={refresh}><RefreshCw size={16} aria-hidden="true" /></button>
          {jobId && current?.draft_id ? <Link className="button secondary" to={route(`/imports/${jobId}/review`, { draft: current.draft_id })}><ClipboardList size={16} aria-hidden="true" /> Original draft</Link> : null}
          {fileId && !preview.open ? <OriginalButton fileId={fileId} /> : null}
          {fileId ? <PreviewButton open={preview.open} panelId={preview.panelId} onPreview={() => preview.show()} /> : null}
        </>
      } />
      <ErrorNotice error={change.error} />
      {change.loading ? <p className="wf-muted" role="status">Loading the proposed change…</p> : null}
      {current ? (
        <>
          <section className="panel wf-panel specsync-change-status" aria-label="Change status">
            <div className="wf-section-heading wf-split">
              <h2>Change summary</h2>
              <Status value={current.status} />
            </div>
            <dl className="specsync-change-metadata">
              <div><dt>Proposed fields</dt><dd>{current.operations.length}</dd></div>
              {current.created_at ? <div><dt>Submitted</dt><dd>{formatDate(current.created_at)}</dd></div> : null}
              {current.approved_at ? <div><dt>Approved</dt><dd>{formatDate(current.approved_at)}</dd></div> : null}
              {current.published_at ? <div><dt>Published</dt><dd>{formatDate(current.published_at)}</dd></div> : null}
              {productId ? <div><dt>Catalog record</dt><dd><Link className="wf-text-link" to={`/products/${productId}`}>{product.data?.name || "Open product"}</Link></dd></div> : null}
            </dl>
            {current.rejection_reason ? <p className="wf-notice"><strong>Rejection reason</strong> {current.rejection_reason}</p> : null}
            {publication ? <p className="wf-notice" role="status">Published catalog revision {publication.new_product_revision}{publication.new_variant_revision ? ` · Variant revision ${publication.new_variant_revision}` : ""}.</p> : null}
            {actionable && (historical || variantChanged || current.status === "conflicted") ? (
              <p className="wf-notice specsync-change-conflict"><AlertCircle size={17} aria-hidden="true" /><span><strong>Version conflict.</strong> The catalog record changed after this proposal. Compare the latest version before continuing.</span></p>
            ) : null}
            {productId ? <Link className="wf-text-link" to={route(`/products/${productId}`, { tab: "versions" })}><History size={16} aria-hidden="true" /> Product version history</Link> : null}
          </section>
          <ErrorNotice error={product.error} />
          <ErrorNotice error={versions.error} />
          <ErrorNotice error={draft.error} />
          <SplitView className="specsync-review-split" storageKey="change-review" primaryLabel="Change review" secondaryLabel="Original preview" revealKey={preview.request}
            secondary={preview.open && fileId ? <OriginalPreview key={fileId} fileId={fileId} anchor={preview.anchor} panelId={preview.panelId} focusKey={preview.request} onClose={preview.close} /> : null}
            primary={<div className="wf-stack">
          <ChangeDiff change={current} product={product.data} history={versions.data} loadedDraft={draft.data} categories={categories.data} onLocate={locate} />
          {current.review_decisions?.length ? (
            <section className="panel wf-panel" aria-label="Recorded decisions">
              <h2>Recorded decisions</h2>
              <ul className="wf-decisions">
                {current.review_decisions.map((decision) => {
                  const issue = draft.data?.review_issues.find((entry) => entry.issue_id === decision.issue_id);
                  return <li key={decision.issue_id}><strong>{issue?.field_path ? fieldName(issue.field_path) : issue ? words(issue.code) : decision.issue_id}</strong><span>{dispositionLabel[decision.disposition]}</span>{decision.note ? <p>{decision.note}</p> : null}</li>;
                })}
              </ul>
            </section>
          ) : null}
          {(authorized && actionable) ? (
            <section className="panel wf-panel specsync-change-actions" aria-label="Review actions">
              <div className="wf-section-heading"><div><h2>Review actions</h2><p>{current.status === "approved" ? "Publishing applies this approved update to the catalog." : current.status === "conflicted" ? "Review the latest catalog version before drafting a replacement." : "Verify the proposed values and source details before approving."}</p></div></div>
              <ErrorNotice error={approve.error} /><ErrorNotice error={reject.error} /><ErrorNotice error={publish.error} />
              {current.status === "proposed" ? (
                sourceReady ? <DecideIssues key={current.change_set_id} issues={draft.data?.review_issues ?? []} change={current} busy={busy} onApprove={(decisions) => void approveChange(decisions)} onLocate={locate} />
                  : <div><p className="wf-muted" role="status">{draft.loading ? "Loading source details for review…" : "Source details are unavailable. Load them before approving this change."}</p>{draft.error ? <button type="button" className="button secondary" onClick={draft.refresh}>Retry source details</button> : null}</div>
              ) : null}
              {current.status === "approved" ? <button type="button" className="button primary" disabled={busy} onClick={() => void publishChange()}><Send size={16} aria-hidden="true" /> Publish to catalog</button> : null}
              <details className="wf-evidence">
                <summary>Reject change</summary>
                <form className="wf-stack wf-dense" onSubmit={(event) => void rejectChange(event)}>
                  <label className="field wf-field"><span>Rejection reason</span><textarea rows={3} required maxLength={1000} value={reason} onChange={(event) => setReason(event.target.value)} /></label>
                  <button type="submit" className="button secondary wf-danger" disabled={busy || !reason.trim()}>Reject change</button>
                </form>
              </details>
            </section>
          ) : !authorized && actionable ? (
            <p className="wf-notice">A company owner or authorized manager handles approval and publication.</p>
          ) : null}
            </div>}
          />
        </>
      ) : null}
    </>
  );
}

export function ChangeReviewPage() {
  const { changeId } = useParams();
  const [search] = useSearchParams();
  const jobId = search.get("job");
  return (
    <div className="workflow wf-stack specsync-review">
      {changeId ? <ChangeDetail key={changeId} changeId={changeId} fallbackJob={jobId} /> : <ChangeList key={jobId ?? "all"} jobId={jobId} />}
    </div>
  );
}
