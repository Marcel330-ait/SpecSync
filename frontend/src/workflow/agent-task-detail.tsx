import { ArrowRight, Pause, Play, RefreshCw, ScanLine, X } from "lucide-react";
import { useRef, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import type { SourceMetadata } from "../api";
import { agentRoles, resultId, resultObject, resultRows, taskIsActive, taskIsTerminal, taskKinds } from "./agent-types";
import type { AgentExecution, AgentTaskDetail } from "./agent-types";
import { CustomerReplyDraft, WishReview } from "./agent-sourcing";
import { FileName } from "./filename";
import { OriginalButton } from "./imports";
import { Empty, ErrorNotice, formatDate, route, Status, useMutation, useRead } from "./shared";
import { OriginalPreview, useOriginalComparison } from "./source-preview";
import { SplitView } from "./split-view";
import { TaskConversation } from "./task-conversation";
import { fieldName, formatValue, words } from "./types";
import type { Json, Supplier } from "./types";

type Resume = (input?: Record<string, Json>) => Promise<void>;
const proposalFields = new Set(["name", "description", "color_label", "material_details", "supplier_identifier", "skus"]);
const dollarCost = new Intl.NumberFormat("en", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
const stepRoles: Record<string, keyof typeof agentRoles> = {
  plan: "orchestrator", document: "document", catalog: "catalog", change: "change", check_change: "change",
  langgraph_product: "orchestrator", langgraph_sourcing: "orchestrator",
  communication: "communication", sourcing: "sourcing", supplier_followup: "sourcing", customer_reply: "communication", doctor: "doctor",
};

function roleName(role: string) {
  return agentRoles[role as keyof typeof agentRoles]?.title ?? words(role);
}

function AgentActivity({ executions }: { executions: AgentExecution[] }) {
  const latest = new Map<string, string>();
  for (const execution of [...executions].reverse()) {
    latest.set(execution.role, execution.status);
    for (const event of resultRows(execution.trace)) {
      if (event.kind === "node" && typeof event.role === "string" && typeof event.status === "string") {
        latest.set(event.role, event.status);
      }
    }
  }
  return <section className="panel wf-panel" aria-labelledby="agent-activity-heading">
    <div className="wf-section-heading"><div><h2 id="agent-activity-heading">Agent activity</h2><p>Recorded steps for this task.</p></div></div>
    <ul className="ai-agent-list">
      {Object.entries(agentRoles).map(([role, agent]) => {
        const status = latest.get(role);
        return <li key={role}>
          <div><strong>{agent.title}</strong><p>{agent.description}</p></div>
          {status ? <Status value={status} /> : <span className="wf-muted">No steps recorded</span>}
        </li>;
      })}
    </ul>
  </section>;
}

function ExecutionHistory({ executions }: { executions: AgentExecution[] }) {
  return <section className="panel wf-panel" aria-labelledby="agent-executions-heading">
    <div className="wf-section-heading"><h2 id="agent-executions-heading">Execution history</h2></div>
    {executions.length ? <ol className="ai-timeline">
      {executions.map((execution) => <li key={execution.execution_id}>
        <div><strong>{words(execution.step)}</strong><p>{roleName(execution.role)} · Attempt {execution.attempt}</p></div>
        <Status value={execution.status} />
        <small>{formatDate(execution.started_at)}</small>
        {execution.error_code ? <small className="ai-step-error">{words(execution.error_code)}</small> : null}
        <ExecutionTrace trace={execution.trace} />
      </li>)}
    </ol> : <Empty>No agent steps have been recorded.</Empty>}
  </section>;
}

function ExecutionTrace({ trace }: { trace: Json }) {
  const events = resultRows(trace);
  if (!events.length) return null;
  return <details className="ai-trace"><summary>Recorded operations</summary>
    <ul>
      {events.map((event, index) => <li key={index}>
        {typeof event.role === "string" ? `${roleName(event.role)} · ` : ""}
        {typeof event.name === "string" ? words(event.name) : formatValue(event.kind)} · {typeof event.status === "string" ? words(event.status) : "Recorded"}
        {event.provider === "fake" ? " · Deterministic test provider" : typeof event.model === "string" ? ` · ${event.model}` : ""}
        {typeof event.latency_ms === "number" ? ` · ${event.latency_ms} ms` : ""}
      </li>)}
    </ul>
  </details>;
}

function CandidateReview({ candidates, busy, resume, canSelect }: {
  candidates: Record<string, Json>[]; busy: boolean; resume: Resume; canSelect: boolean;
}) {
  return <div className="wf-stack wf-dense">
    <h3>{canSelect ? "Confirm the catalog match" : "Catalog matches"}</h3>
    <ul className="ai-candidates">
      {candidates.map((candidate) => {
        const productId = resultId(candidate.product_id);
        const variantId = resultId(candidate.variant_id);
        if (!productId) return null;
        const name = typeof candidate.name === "string" ? candidate.name : "Catalog product";
        return <li key={`${productId}:${variantId ?? "product"}`}>
          <div>
            <Link className="wf-text-link" to={`/products/${productId}`}>{name}</Link>
            {candidate.color_label ? <p>{formatValue(candidate.color_label)}</p> : null}
            {candidate.material && (!Array.isArray(candidate.material) || candidate.material.length > 0) ? <p>{formatValue(candidate.material)}</p> : null}
            {variantId ? <small className="wf-muted">Variant {variantId}</small> : null}
          </div>
          {canSelect ? <button type="button" className="button secondary" disabled={busy} onClick={() => void resume({ product_id: productId, ...(variantId ? { variant_id: variantId } : {}) })}>
            Use this match
          </button> : null}
        </li>;
      })}
    </ul>
  </div>;
}

function DraftReview({ drafts, jobId, requestedFields, busy, resume }: {
  drafts: Record<string, Json>[]; jobId: string; requestedFields: string[]; busy: boolean; resume: Resume;
}) {
  const [draftId, setDraftId] = useState("");
  const [fields, setFields] = useState<string[]>([]);
  const draft = drafts.find((item) => item.draft_id === draftId);
  const claims = resultRows(draft?.claims);
  const fieldNames = [...new Set(claims.flatMap((claim) => {
    const field = claim.attribute_path;
    if (typeof field !== "string" || !proposalFields.has(field) || (field === "material_details" && claim.extraction_method === "vision_ai")) return [];
    return [field];
  }))];
  const focus = new Set(requestedFields.map((field) => field === "supplier_code" ? "supplier_identifier" : field));
  fieldNames.sort((left, right) => Number(focus.has(right)) - Number(focus.has(left)));
  const canPropose = draft?.status === "pending_review" && fieldNames.includes("name");

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const selectedId = resultId(draftId);
    if (selectedId && canPropose && fields.includes("name")) void resume({ draft_id: selectedId, field_names: fields });
  }

  return <form className="wf-stack wf-dense" onSubmit={submit}>
    <div className="wf-section-heading"><div><h3>Prepare a change for review</h3><p>Select a draft and the fields to include in its proposal.</p></div></div>
    <label className="field wf-field"><span>Draft</span><select required value={draftId} onChange={(event) => { setDraftId(event.target.value); setFields([]); }}>
      <option value="">Choose a draft</option>
      {drafts.map((item) => {
        const id = resultId(item.draft_id);
        return id ? <option value={id} key={id}>Draft {formatValue(item.sequence)}{typeof item.status === "string" ? ` · ${words(item.status)}` : ""}</option> : null;
      })}
    </select></label>
    {draft ? <Link className="wf-text-link" to={route(`/imports/${jobId}/review`, { draft: draftId })}>Read draft and source evidence <ArrowRight size={15} aria-hidden="true" /></Link> : null}
    {canPropose ? <fieldset className="ai-checks"><legend>Fields to include</legend>
      {fieldNames.map((field) => <label key={field}><input type="checkbox" checked={fields.includes(field)}
        onChange={(event) => setFields((current) => event.target.checked ? [...current, field] : current.filter((item) => item !== field))} />{fieldName(field)}</label>)}
    </fieldset> : null}
    {draft && !canPropose ? <p className="wf-muted">Open batch review to resolve the product name or inspect the draft’s existing decision.</p> : null}
    {canPropose ? <button type="submit" className="button secondary" disabled={busy || !fields.includes("name")}>Prepare proposal</button> : null}
  </form>;
}

function Diagnosis({ report }: { report: Record<string, Json> }) {
  const target = resultId(report.target_task_id);
  return <div className="wf-stack wf-dense">
    <h3>Diagnosis</h3>
    {target ? <Link className="wf-text-link" to={`/ai/${target}`}>Open affected task <ArrowRight size={15} aria-hidden="true" /></Link> : null}
    <dl className="ai-detail-facts">
      {Object.entries(report).filter(([key]) => key !== "target_task_id").map(([key, value]) => <div key={key}>
        <dt>{words(key)}</dt><dd>{formatValue(value)}</dd>
      </div>)}
    </dl>
  </div>;
}

function SupplierOutcomes({ outcomes }: { outcomes: Record<string, Json>[] }) {
  const suppliers = useRead<Supplier[]>("/suppliers");
  const names = new Map(suppliers.data?.map((supplier) => [supplier.supplier_id, supplier.display_name]));

  return <div className="wf-stack wf-dense">
    <h3>Supplier outcomes</h3>
    <ul className="ai-candidates">
      {outcomes.map((outcome) => {
        const supplierId = resultId(outcome.supplier_id);
        if (!supplierId || typeof outcome.status !== "string") return null;
        return <li key={supplierId}>
          <div><Link className="wf-text-link" to={`/suppliers/${supplierId}`}>{names.get(supplierId) ?? supplierId}</Link>
            {outcome.status === "waiting_for_reply" && typeof outcome.deadline_at === "string" ? <p>Reply due {formatDate(outcome.deadline_at)}</p> : null}
          </div>
          <Status value={outcome.status} />
        </li>;
      })}
    </ul>
  </div>;
}

const unavailableRecheck = {
  title: "AI recheck unavailable",
  description: "The configured model could not process this request. Continue with the original import.",
};
const failedRecheck = {
  title: "AI recheck could not finish",
  description: "Open the original import to continue reviewing the document.",
};
const recheckNotices = new Map([
  ["no_supported_values", {
    title: "No clear values found",
    description: "Open the original import to review the source and any existing results.",
  }],
  ["model_unavailable", unavailableRecheck],
  ["model_provider_rejected", unavailableRecheck],
  ["model_transport", unavailableRecheck],
  ["model_timeout", unavailableRecheck],
  ["model_rate_limited", unavailableRecheck],
  ["model_operation_unsupported", unavailableRecheck],
  ["model_output_invalid", {
    title: "AI recheck returned unreadable results",
    description: "Review any existing results against the original document.",
  }],
  ["model_page_not_found", {
    title: "Source page unavailable",
    description: "Open the original import to check the available pages.",
  }],
  ["model_input_limit", failedRecheck],
  ["source_unreadable", failedRecheck],
]);

function TaskOutcome({ task, busy, resume, refresh, openSource }: {
  task: AgentTaskDetail; busy: boolean; resume: Resume; refresh: () => void; openSource: (id: string) => void;
}) {
  const result = task.result;
  const waiting = task.status === "waiting_for_review" || task.status === "waiting_for_input";
  const source = resultObject(result?.source);
  const jobId = resultId(result?.import_job_id) ?? resultId(source?.import_job_id);
  const modelJobId = resultId(result?.model_review_job_id);
  const originalJobId = resultId(result?.original_import_job_id);
  const changeId = resultId(result?.change_set_id);
  const wishId = resultId(result?.wish_id);
  const candidates = resultRows(result?.candidates);
  const drafts = resultRows(result?.drafts);
  const lookup = resultObject(result?.lookup);
  const matches = resultRows(lookup?.items);
  const supplierOutcomes = resultRows(result?.supplier_results);
  const diagnosis = resultObject(result?.diagnosis);
  const summary = resultObject(result?.summary);
  const hasBatchSummary = summary && typeof summary.draft_count === "number" && typeof summary.exception_count === "number";
  const modelReviewReady = Boolean(modelJobId && jobId === modelJobId && hasBatchSummary);
  const recheckCode = typeof result?.model_outcome === "string" ? result.model_outcome
    : task.status === "failed" ? task.error_code : null;
  const recheckNotice = task.kind === "product_ingestion" ? (
    modelReviewReady ? {
      title: "AI review batch ready",
      description: "Compare the suggested values with the original before confirming them.",
    } : modelJobId && task.status !== "failed" ? {
      title: "AI review batch created",
      description: "Open the batch details to check its processing status.",
    } : (recheckCode ? recheckNotices.get(recheckCode) : null) ??
      ((originalJobId || modelJobId) && task.status === "failed" ? failedRecheck : null)
  ) : null;
  const recheckOriginalId = originalJobId ?? (modelJobId ? null : jobId);
  const requestedFields = Array.isArray(result?.requested_fields)
    ? result.requested_fields.filter((field): field is string => typeof field === "string")
    : [];
  const reason = typeof result?.reason === "string" ? words(result.reason) : null;
  const replyDraft = typeof result?.customer_reply_draft === "string" ? result.customer_reply_draft : null;
  const replyNeedsReview = !!replyDraft && result?.customer_reply_status === "pending_review";
  const canSelectCandidate = waiting && task.kind === "catalog_edit" && !changeId;
  const canSelectDraft = waiting && task.kind === "product_ingestion" && !modelJobId && !changeId && jobId && drafts.length > 0;
  const processingFile = Boolean(jobId && task.kind === "product_ingestion" && taskIsActive(task.status) && !summary);

  if (!recheckNotice && !Object.keys(result ?? {}).length && !task.source_file_ids.length && !waiting) return null;
  return <section className="panel wf-panel" aria-labelledby="agent-outcome-heading">
    <div className="wf-section-heading"><h2 id="agent-outcome-heading">{processingFile ? "Preparing your results" : waiting || replyNeedsReview ? "Human review" : "Task result"}</h2></div>
    {processingFile && !recheckNotice ? <p role="status">Your original is saved. Processing continues if you leave this page.</p> : null}
    {requestedFields.length ? <p className="wf-muted">Requested focus: {requestedFields.map(fieldName).join(", ")}</p> : null}
    {hasBatchSummary ? <dl className="ai-detail-facts">
      <div><dt>Drafts</dt><dd>{formatValue(summary.draft_count)}</dd></div>
      <div><dt>Exceptions</dt><dd>{formatValue(summary.exception_count)}</dd></div>
    </dl> : null}
    {waiting && reason ? <p className="wf-muted">{reason}</p> : null}
    {recheckNotice ? <section className="wf-nested" aria-label="AI recheck result">
      <p className="wf-notice" role="status"><strong>{recheckNotice.title}.</strong> {recheckNotice.description}</p>
      {modelJobId || recheckOriginalId ? <div className="wf-actions">
        {modelReviewReady && modelJobId ? <Link className={changeId ? "button secondary" : "button primary"}
          to={`/imports/${modelJobId}/review`}>Open AI review batch</Link> : null}
        {modelJobId && !modelReviewReady ? <Link className="button secondary"
          to={`/imports/${modelJobId}`}>Open AI import details</Link> : null}
        {recheckOriginalId ? <Link className="button secondary"
          to={`/imports/${recheckOriginalId}`}>Open original import</Link> : null}
      </div> : null}
    </section> : null}
    {(jobId && !modelJobId && (hasBatchSummary || !recheckNotice)) || changeId ? <div className="wf-actions">
      {jobId && !modelJobId && hasBatchSummary ? <Link className={changeId ? "button secondary" : "button primary"} to={`/imports/${jobId}/review`}>Open batch review</Link> : null}
      {jobId && !modelJobId && !recheckNotice ? <Link className="button secondary" to={`/imports/${jobId}`}>Open import job</Link> : null}
      {changeId ? <Link className="button primary" to={`/changes/${changeId}`}>Open change review <ArrowRight size={15} aria-hidden="true" /></Link> : null}
    </div> : null}
    {changeId && waiting ? <p className="wf-muted">Publish or reject the proposal in Change review, then resume this task.</p> : null}
    {lookup && !matches.length ? <Empty>No catalog products matched the request.</Empty> : null}
    {matches.length ? <CandidateReview candidates={matches} canSelect={false} busy={busy} resume={resume} /> : null}
    {lookup?.next_cursor ? <Link className="wf-text-link" to="/products">Continue searching in Product catalog <ArrowRight size={15} aria-hidden="true" /></Link> : null}
    {candidates.length ? <CandidateReview candidates={candidates} canSelect={canSelectCandidate} busy={busy} resume={resume} /> : null}
    {canSelectDraft ? <DraftReview jobId={jobId} drafts={drafts} requestedFields={requestedFields} busy={busy} resume={resume} /> : null}
    {supplierOutcomes.length ? <SupplierOutcomes outcomes={supplierOutcomes} /> : null}
    {wishId ? <WishReview key={wishId} wishId={wishId} taskUpdatedAt={task.updated_at} /> : null}
    {wishId && replyDraft && typeof result?.customer_reply_status === "string" ? <CustomerReplyDraft wishId={wishId}
      taskId={task.task_id} body={replyDraft} status={result.customer_reply_status} refresh={refresh}
      canApprove={result.customer_reply_channel !== "gmail"} /> : null}
    {diagnosis ? <Diagnosis report={diagnosis} /> : null}
    {waiting && !Object.keys(result ?? {}).length ? <p className="wf-muted">Review the current step for the required input.</p> : null}
    {task.source_file_ids.length ? <TaskSources fileIds={task.source_file_ids} openSource={openSource} /> : null}
    {result && Object.keys(result).length ? <details className="ai-output"><summary>Recorded result</summary><pre>{JSON.stringify(result, null, 2)}</pre></details> : null}
  </section>;
}

function TaskSources({ fileIds, openSource }: { fileIds: string[]; openSource: (id: string) => void }) {
  const [open, setOpen] = useState(false);
  return <details onToggle={(event) => setOpen(event.currentTarget.open)}><summary>Original source files</summary>
    {open ? <ul className="ai-source-files">{fileIds.map((fileId) => <TaskSource key={fileId} fileId={fileId} openSource={openSource} />)}</ul> : null}
  </details>;
}

function TaskSource({ fileId, openSource }: { fileId: string; openSource: (id: string) => void }) {
  const source = useRead<SourceMetadata>(`/source-files/${fileId}/download`);
  return <li className="wf-stack wf-dense">
    {source.data ? <>
      <FileName name={source.data.original_filename} />
      <div className="wf-actions">
        <button type="button" className="button secondary" onClick={() => openSource(fileId)}>
          <ScanLine size={16} aria-hidden="true" /> Preview file
        </button>
        <OriginalButton fileId={fileId} metadata={source.data} />
      </div>
    </> : null}
    {source.loading ? <p className="wf-muted" role="status">Loading original…</p> : null}
    <ErrorNotice error={source.error} />
    {source.error ? <button className="button secondary" type="button" onClick={source.refresh}>Retry source details</button> : null}
  </li>;
}

export function TaskDetail({ task, refresh }: { task: AgentTaskDetail; refresh: () => void }) {
  const mutation = useMutation();
  const preview = useOriginalComparison();
  const previewButton = useRef<HTMLButtonElement>(null);
  const [defaultPreview, setDefaultPreview] = useState(true);
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [feedback, setFeedback] = useState("");
  const previewFile = selectedFile ?? task.source_file_ids[0];
  const showPreview = Boolean(previewFile && (defaultPreview || preview.open));

  function openSource(fileId: string) {
    setSelectedFile(fileId);
    preview.show();
  }

  function closeSource() {
    setDefaultPreview(false);
    preview.close();
    if (!preview.open) requestAnimationFrame(() => previewButton.current?.focus());
  }

  async function transition(action: "pause" | "resume" | "cancel", input?: Record<string, Json>) {
    const result = await mutation.send<AgentTaskDetail>(`/agent/tasks/${task.task_id}/${action}`, action === "resume" ? { input: input ?? {} } : undefined);
    if (result) {
      setConfirmCancel(false);
      setFeedback(action === "resume" ? "Task resumed." : action === "pause" ? "Task paused." : "Task cancelled.");
      refresh();
    }
  }

  const waiting = task.status === "waiting_for_review" || task.status === "waiting_for_input";
  const active = taskIsActive(task.status);
  const terminal = taskIsTerminal(task.status);
  const canResume = task.status === "paused" || (waiting && (task.kind === "sourcing" || task.kind === "diagnose" || Boolean(resultId(task.result?.change_set_id))));
  const assigned = task.executions.find((execution) => execution.step === task.current_step)?.role
    ?? (task.current_step ? stepRoles[task.current_step] : undefined);

  const conversation = <div className="wf-stack">
    <section className="panel wf-panel ai-task-overview" aria-labelledby="agent-task-heading">
      <div className="wf-section-heading wf-split">
        <h2 id="agent-task-heading">{taskKinds[task.kind]}</h2>
        <Status value={task.status} />
      </div>
      <TaskConversation task={task} />
      <details className="ai-execution-details"><summary>Execution details</summary><dl className="ai-detail-facts">
        <div><dt>Workflow engine</dt><dd>{task.execution_engine === "langgraph" ? "LangGraph" : "Baseline"}</dd></div>
        <div><dt>Current step</dt><dd>{task.current_step ? words(task.current_step) : "—"}</dd></div>
        <div><dt>Responsible agent</dt><dd>{assigned ? roleName(assigned) : "—"}</dd></div>
        <div><dt>Last updated</dt><dd>{formatDate(task.updated_at)}</dd></div>
        <div><dt>Steps recorded</dt><dd>{task.budget.steps_used}</dd></div>
        <div><dt>Tool calls</dt><dd>{task.budget.tool_calls_used}</dd></div>
        <div><dt>Model calls</dt><dd>{task.budget.model_calls_used}</dd></div>
        <div><dt>Tokens reserved</dt><dd>{task.budget.tokens_used}</dd></div>
        <div><dt>Reserved model budget</dt><dd>{dollarCost.format(task.budget.cost_micros_used / 1_000_000)}</dd></div>
      </dl></details>
      <ErrorNotice error={mutation.error} />
      {feedback ? <p className="wf-muted" role="status">{feedback}</p> : null}
      <div className="wf-actions">
        <button type="button" className="button secondary wf-icon-button" onClick={refresh} aria-label="Refresh task"><RefreshCw size={16} aria-hidden="true" /></button>
        {previewFile ? <button ref={previewButton} type="button" className="button secondary"
          aria-controls={showPreview ? preview.panelId : undefined} onClick={() => openSource(previewFile)}>
          <ScanLine size={16} aria-hidden="true" /> Preview original
        </button> : null}
        {active ? <button type="button" className="button secondary" disabled={mutation.busy} onClick={() => void transition("pause")}><Pause size={15} aria-hidden="true" /> Pause</button> : null}
        {canResume ? <button type="button" className="button primary" disabled={mutation.busy} onClick={() => void transition("resume")}><Play size={15} aria-hidden="true" /> {waiting && task.kind !== "sourcing" ? "Resume after review" : "Resume"}</button> : null}
        {!terminal && !confirmCancel ? <button type="button" className="button secondary" disabled={mutation.busy} onClick={() => { setConfirmCancel(true); setFeedback(""); }}>Cancel task</button> : null}
      </div>
      {confirmCancel && !terminal ? <div className="ai-action-confirm">
        <p>Cancel this task?</p>
        <div className="wf-actions">
          <button type="button" className="button secondary wf-danger" disabled={mutation.busy} onClick={() => void transition("cancel")}><X size={15} aria-hidden="true" /> Confirm cancellation</button>
          <button type="button" className="button secondary" disabled={mutation.busy} onClick={() => setConfirmCancel(false)}>Keep task</button>
        </div>
      </div> : null}
    </section>
    <TaskOutcome task={task} busy={mutation.busy} resume={(input) => transition("resume", input)} refresh={refresh}
      openSource={openSource} />
  </div>;

  return <div className="wf-stack">
    <SplitView storageKey="ai-workspace" primaryLabel="Task conversation" secondaryLabel="Original file"
      revealKey={preview.request} primary={conversation}
      secondary={showPreview && previewFile ? <OriginalPreview key={previewFile} fileId={previewFile}
        anchor={null} panelId={preview.panelId} onClose={closeSource} autoFocus={preview.open} focusKey={preview.request} /> : null}
    />
    <AgentActivity executions={task.executions} />
    <ExecutionHistory executions={task.executions} />
  </div>;
}
