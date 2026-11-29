import { ArrowRight, FileUp, Plus, RefreshCw } from "lucide-react";
import { useEffect, useId, useState, type FormEvent } from "react";
import { Link, NavLink, useLocation, useNavigate, useParams } from "react-router-dom";

import { useSession } from "../session";
import { MockRequestForm } from "./agent-sourcing";
import { TaskDetail } from "./agent-task-detail";
import { resultId, taskShouldPoll, taskKinds, uuidPattern } from "./agent-types";
import type { AgentTask, AgentTaskDetail, AgentTaskKind } from "./agent-types";
import { UploadPanel } from "./imports";
import { QuickStart } from "./quick-start";
import { Empty, ErrorNotice, formatDate, PageHeading, Pager, route, Status, useMutation, usePages, useRead } from "./shared";
import type { ImportCreated, ImportEntry, Json, Page, Supplier } from "./types";
import { useRequestEnter } from "./use-request-enter";
import "./agent-tasks.css";

const TASKS = "/agent/tasks";
const POLL_INTERVAL = 2500;
const goals: Record<AgentTaskKind, string> = {
  product_ingestion: "Review the supplier file and prepare a catalog update for approval.",
  catalog_edit: "Find product A6326",
  sourcing: "Find catalog options for the customer request and prepare a reply for review.",
  diagnose: "Investigate the task failure and explain the available recovery actions.",
};
const catalogExamples = [
  { label: "Find a product", goal: goals.catalog_edit },
  { label: "Edit a description", goal: "Update the description of A6326 to Water-resistant field jacket." },
  { label: "Edit a variant color", goal: "Change the color of the black cotton variant of A6326 to Navy." },
];

function useTaskRefresh(active: boolean, refresh: () => void) {
  useEffect(() => {
    if (!active) return;
    const interval = window.setInterval(() => { if (document.visibilityState === "visible") refresh(); }, POLL_INTERVAL);
    return () => window.clearInterval(interval);
  }, [active, refresh]);
}

interface Conversation {
  conversation_id: string;
  customer_id: string | null;
  external_thread_id?: string;
}

interface Message {
  message_id: string;
  direction: string;
  created_at: string;
  body_text: string;
  attachment_file_ids: string[];
}

function SourcingMessage({ value, initialConversation, onChange }: { value: string; initialConversation: string; onChange: (value: string, attachmentIds?: string[]) => void }) {
  const [conversation, setConversation] = useState(initialConversation);
  const conversations = useRead<Conversation[]>("/conversations");
  const customers = (conversations.data ?? []).filter((item) => item.customer_id);
  const messages = useRead<Message[]>(conversation ? `/conversations/${conversation}/messages` : null);
  const inbound = (messages.data ?? []).filter((message) => message.direction === "inbound");
  return <div className="wf-stack wf-dense">
    {customers.length ? <label className="field wf-field"><span>Customer conversation</span>
      <select value={conversation} onChange={(event) => { setConversation(event.target.value); onChange(""); }}>
        <option value="">Choose a conversation</option>
        {customers.map((item) => <option value={item.conversation_id} key={item.conversation_id}>{item.external_thread_id || item.conversation_id}</option>)}
      </select></label> : null}
    {inbound.length ? <label className="field wf-field"><span>Incoming message</span>
      <select value={value} required onChange={(event) => {
        const selected = inbound.find((item) => item.message_id === event.target.value);
        onChange(event.target.value, selected?.attachment_file_ids);
      }}>
        <option value="">Choose a message</option>
        {inbound.map((item) => <option value={item.message_id} key={item.message_id}>{item.body_text.slice(0, 90)} · {formatDate(item.created_at)}</option>)}
      </select></label> : <label className="field wf-field"><span>Incoming message ID</span>
        <input required pattern={uuidPattern} value={value} onChange={(event) => onChange(event.target.value)} />
      </label>}
    <ErrorNotice error={conversations.error || messages.error} />
  </div>;
}

type SavedImport = Pick<ImportEntry, "job_id" | "file_id" | "original_filename" | "content_type">;

function NewTask({ tasks, onStarted }: { tasks: AgentTask[]; onStarted: () => void }) {
  const navigate = useNavigate();
  const goalId = useId();
  const { user } = useSession();
  const mutation = useMutation();
  const [kind, setKind] = useState<AgentTaskKind>("product_ingestion");
  const [goal, setGoal] = useState("");
  const [jobId, setJobId] = useState("");
  const [uploaded, setUploaded] = useState<SavedImport[]>([]);
  const [showUpload, setShowUpload] = useState(false);
  const [modelAssist, setModelAssist] = useState(false);
  const [modelPage, setModelPage] = useState("1");
  const [productId, setProductId] = useState("");
  const [variantId, setVariantId] = useState("");
  const [supplierId, setSupplierId] = useState("");
  const [messageId, setMessageId] = useState("");
  const [messageAttachments, setMessageAttachments] = useState<string[]>([]);
  const [mockConversation, setMockConversation] = useState("");
  const [showMockRequest, setShowMockRequest] = useState(false);
  const [targetTaskId, setTargetTaskId] = useState("");
  const [retry, setRetry] = useState(false);
  const requestEnter = useRequestEnter(!mutation.busy && Boolean(goal.trim()));
  const imports = useRead<Page<ImportEntry>>(kind === "product_ingestion" || kind === "catalog_edit" ? "/imports?limit=100" : null);
  const suppliers = useRead<Supplier[]>(kind === "catalog_edit" ? "/suppliers" : null);
  const originals = new Map<string, SavedImport>();
  for (const item of uploaded) originals.set(item.job_id, item);
  for (const item of imports.data?.items ?? []) originals.set(item.job_id, item);
  const selectedImport = originals.get(jobId);
  const canAssist = /\.(pdf|png|jpe?g)$/i.test(selectedImport?.original_filename ?? "");
  const isPdf = /\.pdf$/i.test(selectedImport?.original_filename ?? "");

  function accept(job: ImportCreated, filename: string) {
    setUploaded((current) => [...current, { job_id: job.job_id, file_id: job.file_id, original_filename: filename }]);
    setJobId(job.job_id);
    imports.refresh();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!goal.trim()) return;
    const input: Record<string, Json> = {};
    const sourceFileIds: string[] = [];
    switch (kind) {
      case "product_ingestion": {
        const original = originals.get(jobId);
        if (!original) return;
        input.import_job_id = original.job_id;
        input.model_assist = modelAssist && canAssist;
        if (modelAssist && isPdf) input.model_page = Number(modelPage);
        sourceFileIds.push(original.file_id);
        break;
      }
      case "catalog_edit":
        if (productId) input.product_id = productId;
        if (variantId) input.variant_id = variantId;
        if (supplierId) input.supplier_id = supplierId;
        if (selectedImport) {
          input.import_job_id = selectedImport.job_id;
          sourceFileIds.push(selectedImport.file_id);
        }
        break;
      case "sourcing":
        input.message_id = messageId;
        sourceFileIds.push(...messageAttachments);
        break;
      case "diagnose":
        input.target_task_id = targetTaskId;
        input.retry = retry;
        break;
    }
    const task = await mutation.send<AgentTaskDetail>(TASKS, { kind, goal: goal.trim(), input, source_file_ids: sourceFileIds });
    if (task) {
      onStarted();
      navigate(`/ai/${task.task_id}`);
    }
  }

  return <div className="wf-stack">
    <section className="panel wf-panel" aria-labelledby="agent-new-heading">
      <div className="wf-section-heading"><div><h2 id="agent-new-heading">New agent task</h2><p>Describe the work and select the records the agents should use.</p></div></div>
      <form className="wf-stack wf-dense" onSubmit={(event) => void submit(event)}>
        <label className="field wf-field"><span>Task type</span>
          <select value={kind} onChange={(event) => { setKind(event.target.value as AgentTaskKind); mutation.clearError(); }}>
            {Object.entries(taskKinds).filter(([key]) => key !== "diagnose" || user?.role === "owner").map(([key, title]) => <option key={key} value={key}>{title}</option>)}
          </select>
        </label>
        <div className="field wf-field">
          <label htmlFor={goalId}>What would you like to do?</label>
          <textarea {...requestEnter} id={goalId} required maxLength={4000} rows={4} value={goal} onChange={(event) => setGoal(event.target.value)} placeholder={goals[kind]} />
        </div>
        {kind === "product_ingestion" ? <div className="wf-stack wf-dense">
          <label className="field wf-field"><span>Saved import</span>
            <select required value={jobId} onChange={(event) => setJobId(event.target.value)}>
              <option value="">Choose a saved import</option>
              {[...originals.values()].map((item) => <option key={item.job_id} value={item.job_id}>{item.original_filename || item.job_id}</option>)}
            </select>
          </label>
          <div className="wf-actions"><button className="button secondary" type="button" aria-expanded={showUpload} onClick={() => setShowUpload((open) => !open)}>
            <FileUp size={16} aria-hidden="true" />{showUpload ? "Hide source upload" : "Upload source files"}
          </button></div>
          {canAssist ? <label className="ai-checkbox"><input type="checkbox" checked={modelAssist} onChange={(event) => setModelAssist(event.target.checked)} /> Request configured model assistance</label> : null}
          {modelAssist && isPdf ? <label className="field wf-field"><span>PDF page for model assistance</span>
            <input required type="number" min={1} max={100} value={modelPage} onChange={(event) => setModelPage(event.target.value)} />
          </label> : null}
          <ErrorNotice error={imports.error} />
        </div> : null}
        {kind === "catalog_edit" ? <details>
          <summary>Use an example request</summary>
          <div className="wf-actions ai-target-fields">
            {catalogExamples.map((example) => <button key={example.label} className="button secondary" type="button" onClick={() => setGoal(example.goal)}>{example.label}</button>)}
          </div>
        </details> : null}
        {kind === "catalog_edit" ? <details>
          <summary>Specify a catalog target</summary>
          <div className="wf-stack wf-dense ai-target-fields">
            <label className="field wf-field"><span>Supplier</span><select value={supplierId} onChange={(event) => setSupplierId(event.target.value)}>
              <option value="">Search across suppliers</option>
              {suppliers.data?.map((supplier) => <option value={supplier.supplier_id} key={supplier.supplier_id}>{supplier.display_name}</option>)}
            </select></label>
            <label className="field wf-field"><span>Product ID</span><input pattern={uuidPattern} value={productId} onChange={(event) => setProductId(event.target.value)} /></label>
            <label className="field wf-field"><span>Variant ID</span><input pattern={uuidPattern} value={variantId} onChange={(event) => setVariantId(event.target.value)} /></label>
            <label className="field wf-field"><span>Saved import for source evidence</span><select value={jobId} onChange={(event) => setJobId(event.target.value)}>
              <option value="">No source import selected</option>
              {[...originals.values()].map((item) => <option value={item.job_id} key={item.job_id}>{item.original_filename || item.job_id}</option>)}
            </select></label>
            <ErrorNotice error={suppliers.error || imports.error} />
          </div>
        </details> : null}
        {kind === "sourcing" ? <div className="wf-stack wf-dense">
          <SourcingMessage key={mockConversation} value={messageId} initialConversation={mockConversation} onChange={(value, attachments = []) => {
            setMessageId(value); setMessageAttachments(attachments);
          }} />
          {user?.role === "owner" ? <div className="wf-actions"><button className="button secondary" type="button" aria-expanded={showMockRequest} onClick={() => setShowMockRequest((open) => !open)}>
            {showMockRequest ? "Hide mock request form" : "Record mock request"}
          </button></div> : null}
        </div> : null}
        {kind === "diagnose" ? <div className="wf-stack wf-dense">
          <label className="field wf-field"><span>Affected task ID</span>
            <input required pattern={uuidPattern} list="agent-diagnose-targets" value={targetTaskId} onChange={(event) => setTargetTaskId(event.target.value)} />
          </label>
          <datalist id="agent-diagnose-targets">{tasks.filter((task) => task.kind !== "diagnose").map((task) => <option value={task.task_id} key={task.task_id}>{task.goal}</option>)}</datalist>
          <label className="ai-checkbox"><input type="checkbox" checked={retry} onChange={(event) => setRetry(event.target.checked)} /> Permit a retry if the recovery policy allows it</label>
        </div> : null}
        <ErrorNotice error={mutation.error} />
        <div className="wf-actions"><button type="submit" className="button primary" disabled={mutation.busy || !goal.trim()}>
          {mutation.busy ? "Starting task…" : "Start task"} <ArrowRight size={16} aria-hidden="true" />
        </button></div>
      </form>
    </section>
    {kind === "product_ingestion" && showUpload ? <UploadPanel onAccepted={accept} /> : null}
    {kind === "sourcing" && user?.role === "owner" && showMockRequest ? <MockRequestForm onSaved={(receipt, attachments) => {
      setMockConversation(receipt.conversation_id);
      setMessageId(receipt.message_id);
      setMessageAttachments(attachments);
      setShowMockRequest(false);
    }} /> : null}
  </div>;
}

function SelectedTask({ taskId, onRefreshed }: { taskId: string; onRefreshed: () => void }) {
  const task = useRead<AgentTaskDetail>(resultId(taskId) ? `${TASKS}/${taskId}` : null);
  const status = task.data?.status;
  const active = !!task.data && taskShouldPoll(task.data);
  useTaskRefresh(active, task.refresh);
  useEffect(() => {
    if (status && !active) onRefreshed();
  }, [active, status, onRefreshed]);
  if (!resultId(taskId)) return <section className="panel wf-panel"><Empty>This task ID is invalid.</Empty></section>;
  return <div className="wf-stack">
    {task.loading ? <p className="wf-muted" role="status">Loading task…</p> : null}
    {task.error ? <section className="panel wf-panel"><ErrorNotice error={task.error} /><button className="button secondary" type="button" onClick={task.refresh}>Retry task</button></section> : null}
    {task.data ? <TaskDetail task={task.data} refresh={() => { task.refresh(); onRefreshed(); }} /> : null}
  </div>;
}

interface TokenUsage {
  window_days: number;
  known_total_tokens: number;
  known_input_tokens: number;
  known_output_tokens: number;
  model_calls: number;
  calls_without_usage: number;
}

const usageNumber = new Intl.NumberFormat("en");

function MyTokenUsage({ revision }: { revision?: string }) {
  const headingId = useId();
  const { data, error, loading, refresh } = useRead<TokenUsage>("/agent/usage", revision);
  const hasReportedUsage = data && data.model_calls > data.calls_without_usage;
  const formatTokens = (tokens: number) => hasReportedUsage ? usageNumber.format(tokens) : "—";

  return <section className="panel wf-panel ai-token-usage" aria-labelledby={headingId}>
    <div className="wf-section-heading wf-split">
      <div>
        <h2 id={headingId}>My token usage</h2>
        {data && !error ? <p>Last {data.window_days} days · This workspace</p> : null}
      </div>
      <button type="button" className="button secondary wf-icon-button" onClick={refresh} disabled={loading}
        aria-label="Refresh token usage"><RefreshCw size={16} aria-hidden="true" /></button>
    </div>
    {loading ? <p className="wf-muted" role="status">Loading token usage…</p> : null}
    {error ? <p className="wf-muted" role="alert">Token usage is temporarily unavailable.</p> : null}
    {data && !error ? data.model_calls === 0 ? <p className="wf-muted">No model calls recorded in this period.</p> : <>
      <dl className="ai-detail-facts">
        <div><dt>Total tokens</dt><dd>{formatTokens(data.known_total_tokens)}</dd></div>
        <div><dt>Input tokens</dt><dd>{formatTokens(data.known_input_tokens)}</dd></div>
        <div><dt>Output tokens</dt><dd>{formatTokens(data.known_output_tokens)}</dd></div>
        <div><dt>Model calls</dt><dd>{usageNumber.format(data.model_calls)}</dd></div>
      </dl>
      {data.calls_without_usage > 0 ? <p className="wf-muted">
        {data.calls_without_usage === 1
          ? "1 model call did not report token counts."
          : usageNumber.format(data.calls_without_usage) + " model calls did not report token counts."}
      </p> : null}
    </> : null}
  </section>;
}


export function AgentsPage() {
  const { taskId } = useParams();
  const { hash } = useLocation();
  const [advanced, setAdvanced] = useState(false);
  const pages = usePages();
  const listing = useRead<Page<AgentTask>>(route(TASKS, { limit: "20", cursor: pages.cursor }));
  const tasks = listing.data?.items ?? [];
  const usageRevision = tasks.reduce<string | undefined>(
    (latest, task) => !latest || task.updated_at > latest ? task.updated_at : latest,
    undefined,
  );
  useTaskRefresh(tasks.some(taskShouldPoll), listing.refresh);
  useEffect(() => {
    if (hash === "#task-history") document.getElementById("task-history")?.scrollIntoView();
  }, [hash]);

  function refreshNewTask() {
    pages.reset();
    listing.refresh();
  }

  return <div className="workflow wf-stack">
    <PageHeading title="AI workspace" actions={<>
      <Link to={taskId ? `/workshop?task=${taskId}` : "/workshop"} className="button secondary">Open agent workshop</Link>
      {taskId ? <Link to="/ai" className="button primary"><Plus size={16} aria-hidden="true" /> New task</Link> : null}
    </>} />
    {taskId ? null : <>
      <QuickStart onStarted={refreshNewTask} />
      <details className="panel ai-advanced" onToggle={(event) => { if (event.currentTarget.open) setAdvanced(true); }}>
        <summary>Advanced workflows</summary>
        {advanced ? <NewTask tasks={tasks} onStarted={refreshNewTask} /> : null}
      </details>
    </>}
    <MyTokenUsage revision={usageRevision} />
    <div className="wf-stack ai-history">
      {taskId ? <SelectedTask key={taskId} taskId={taskId} onRefreshed={listing.refresh} /> : null}
      <section className="panel wf-panel ai-task-list" id="task-history" aria-labelledby="agent-list-heading">
        <div className="wf-section-heading wf-split"><h2 id="agent-list-heading">Task history</h2>
          <button type="button" className="button secondary wf-icon-button" onClick={listing.refresh} aria-label="Refresh tasks"><RefreshCw size={16} aria-hidden="true" /></button>
        </div>
        {listing.loading ? <p className="wf-muted" role="status">Loading tasks…</p> : null}
        <ErrorNotice error={listing.error} />
        {tasks.length ? <ul className="ai-task-items">
          {tasks.map((task) => <li key={task.task_id}>
            <NavLink to={`/ai/${task.task_id}`} className="ai-task-link">
              <div><strong>{taskKinds[task.kind]}</strong><Status value={task.status} /></div>
              <p>{task.goal}</p>
              <small>{formatDate(task.updated_at)}</small>
            </NavLink>
          </li>)}
        </ul> : listing.data ? <Empty>Tasks appear here after you submit them.</Empty> : null}
        <Pager page={pages.page} onBack={pages.page > 1 ? pages.back : undefined}
          onNext={listing.data?.next_cursor ? () => { if (listing.data?.next_cursor) pages.next(listing.data.next_cursor); } : undefined} />
      </section>
    </div>
  </div>;
}
