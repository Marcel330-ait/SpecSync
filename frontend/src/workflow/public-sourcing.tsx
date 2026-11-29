import { ArrowUpRight, Copy, Factory } from "lucide-react";
import { useEffect, useId, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import { Loading } from "../components";
import { taskIsActive, type AgentTask } from "./agent-types";
import { ErrorNotice, route, Status, useMutation, useRead, useVisibleRefresh } from "./shared";

interface UnitBudget {
  max_unit_price: string;
  currency: string;
}

interface PublicSourceInput {
  title: string;
  url: string;
  description?: string | null;
  reference_unit_price?: string | null;
  currency?: string | null;
  price_basis?: "listed_unit" | "starting_at";
}

interface PublicSource extends PublicSourceInput {
  price_status: "within_budget" | "above_budget" | "unconfirmed";
}

interface CatalogSource {
  product_id: string;
  title: string;
  match: "style_code" | "name";
}

interface PublicSourcingRound {
  query: string;
  budget: UnitBudget | null;
  stage: "awaiting_budget" | "reply_pending_review";
  sources: PublicSource[];
  draft: string;
  updated_at: string;
  mode: "search" | "manual" | "agent";
  task_id?: string | null;
  agent_sources?: PublicSource[] | null;
  agent_search?: { model: string; web_search_calls: number } | null;
  catalog_checked?: boolean;
  catalog_sources?: CatalogSource[];
  web_search_state?: "not_needed" | "completed" | "unavailable";
}

interface PublicSourcingView {
  wish_id: string;
  search_available: boolean;
  latest: PublicSourcingRound | null;
  search_preview?: PublicSource[] | null;
  agent_search_available?: boolean;
  hosted_search_available?: boolean;
  agent_task_id?: string | null;
}

const positivePrice = (value: string) => /^\d+(?:\.\d{1,4})?$/.test(value) && value.replace(".", "").length <= 12 && Number(value) > 0;
const currencyCode = (value: string) => /^[A-Z]{3}$/.test(value);
const sourceLimit = 8;

function isWebLink(value: string) {
  try { return new URL(value).protocol === "https:"; }
  catch { return false; }
}

function SourcePrice({ source }: { source: PublicSource }) {
  const pricePrefix = source.price_basis === "starting_at" ? "From " : "";
  const reference = source.reference_unit_price && source.currency && `${pricePrefix}${source.currency} ${source.reference_unit_price} per unit`;
  if (source.price_status !== "unconfirmed") {
    return <p className="wf-muted">{reference} · {source.price_status === "within_budget" ? "Within budget" : "Above budget"}</p>;
  }
  return <p className="wf-muted">{reference ? `${reference} · Reference price` : "Price to verify"}</p>;
}

function SourceList({ sources, preview = false }: { sources: PublicSource[]; preview?: boolean }) {
  return <ul className="inbox-public-results">
    {sources.map((source) => <li key={source.url}>
      {isWebLink(source.url) ? <a className="wf-text-link" href={source.url} target="_blank" rel="noopener noreferrer">
        {source.title} <ArrowUpRight size={14} aria-hidden="true" />
      </a> : <strong>{source.title}</strong>}
      {!preview ? <SourcePrice source={source} /> : null}
      {source.description ? <p className="wf-muted">{source.description}</p> : null}
    </li>)}
  </ul>;
}

function PublicResults({ round, preview }: { round: PublicSourcingRound; preview?: PublicSource[] | null }) {
  return <div className="wf-stack wf-dense">
    {round.catalog_checked ? <section className="wf-stack wf-dense" aria-label="Catalog matches">
      <h3>Catalog matches</h3>
      {round.catalog_sources?.length ? <ul className="inbox-public-results">
        {round.catalog_sources.map((source) => <li key={source.product_id}>
          <Link className="wf-text-link" to={`/products/${source.product_id}`}>{source.title} <ArrowUpRight size={14} aria-hidden="true" /></Link>
          <p className="wf-muted">Matched by {source.match === "style_code" ? "style code" : "product name"}</p>
        </li>)}
      </ul> : <p className="wf-muted">No matching products in your catalog.</p>}
    </section> : null}
    {round.web_search_state === "unavailable" ? <p className="wf-muted">Web search was unavailable for this request.</p> : null}
    {round.agent_search || round.agent_sources?.length ? <section className="wf-stack wf-dense" aria-label="Agent web sources">
      <div className="wf-section-heading wf-split">
        <h3>Agent web sources</h3>
        {round.agent_search ? <span className="wf-muted">{round.agent_search.model} · {round.agent_search.web_search_calls} web {round.agent_search.web_search_calls === 1 ? "search" : "searches"}</span> : null}
      </div>
      {round.agent_sources?.length ? <>
        <SourceList sources={round.agent_sources} />
        <p className="wf-muted">Review the cited listings before quoting prices, availability, or lead times.</p>
      </> : <p className="wf-muted">The Agent did not return cited product listings for this search.</p>}
    </section> : null}
    {preview ? <section className="wf-stack wf-dense" aria-label="Public search results">
      <h3>Public search results</h3>
      {preview.length ? <>
        <p className="wf-muted">Open a result to check the product and unit price, then record the source below.</p>
        <SourceList sources={preview} preview />
      </> : <p className="wf-muted">No results returned for this search.</p>}
    </section> : null}
    {round.sources.length ? <section className="wf-stack wf-dense" aria-label="Recorded public sources">
      <div className="wf-section-heading wf-split">
        <h3>Recorded public sources</h3>
        {round.budget ? <span className="wf-muted">Budget {round.budget.currency} {round.budget.max_unit_price} per unit</span> : null}
      </div>
      <SourceList sources={round.sources} />
    </section> : null}
  </div>;
}

function AgentSourcingProgress({ taskId, task, error, refresh }: {
  taskId: string;
  task: AgentTask | null;
  error: unknown;
  refresh: () => void;
}) {
  return <section className="wf-stack wf-dense" aria-label="Agent sourcing progress">
    <div className="wf-section-heading wf-split">
      <h3>Agent task</h3>
      <div aria-live="polite">{task ? <Status value={task.status} /> : null}</div>
    </div>
    {task?.status === "failed" ? <p className="wf-muted" role="alert">The Agent could not finish the search. Open its work log for details or run the search again.</p> : null}
    {!task && !error ? <Loading>Loading search progress…</Loading> : null}
    <ErrorNotice error={error} />
    <div className="wf-actions">
      <Link className="button secondary" to={route("/workshop", { task: taskId })}><Factory size={15} aria-hidden="true" /> Open sourcing in Agent workshop</Link>
      {error ? <button className="button secondary" type="button" onClick={refresh}>Retry loading search progress</button> : null}
    </div>
  </section>;
}

function PublicReplyDraft({ round }: { round: PublicSourcingRound }) {
  const [notice, setNotice] = useState("");
  const title = round.stage === "awaiting_budget" ? "Budget clarification draft" : "Customer reply draft";

  async function copyDraft() {
    try {
      await navigator.clipboard.writeText(round.draft);
      setNotice("Draft copied.");
    } catch {
      setNotice("Select the draft text to copy it.");
    }
  }

  return <section className="ai-action-confirm" aria-label={title}>
    <div className="wf-section-heading wf-split"><h3>{title}</h3><Status value="pending_review" /></div>
    <p className="ai-reply-draft">{round.draft}</p>
    <p className="wf-muted">Saved for review in SpecSync. Gmail is connected in read-only mode.</p>
    <div className="wf-actions">
      <button className="button secondary" type="button" onClick={() => void copyDraft()}>
        <Copy size={15} aria-hidden="true" /> Copy draft
      </button>
      {notice ? <span className="wf-muted" role="status">{notice}</span> : null}
    </div>
  </section>;
}

function RecordPublicSource({ canSubmit, disabled, record }: {
  canSubmit: boolean;
  disabled: boolean;
  record: (source: PublicSourceInput) => Promise<boolean>;
}) {
  const [title, setTitle] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");
  const [price, setPrice] = useState("");
  const [currency, setCurrency] = useState("");
  const [priceBasis, setPriceBasis] = useState<PublicSourceInput["price_basis"]>("listed_unit");
  const priceBasisId = useId();
  const priceComplete = (!price && !currency) || (positivePrice(price) && currencyCode(currency));

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit || disabled || !title.trim() || !isWebLink(url) || !priceComplete) return;
    const saved = await record({
      title: title.trim(), url: url.trim(),
      ...(description.trim() ? { description: description.trim() } : {}),
      ...(price ? { reference_unit_price: price, currency, price_basis: priceBasis } : {}),
    });
    if (saved) { setTitle(""); setUrl(""); setDescription(""); setPrice(""); setCurrency(""); setPriceBasis("listed_unit"); }
  }

  return <details className="inbox-public-source-entry">
    <summary>Add a public source</summary>
    <form className="wf-stack wf-dense" onSubmit={(event) => void submit(event)}>
      <label className="field wf-field"><span>Source title</span>
        <input required maxLength={300} value={title} onChange={(event) => setTitle(event.target.value)} />
      </label>
      <label className="field wf-field"><span>Source link (HTTPS)</span>
        <input required type="url" maxLength={2000} value={url} onChange={(event) => setUrl(event.target.value)} />
      </label>
      <label className="field wf-field"><span>Source notes (optional)</span>
        <textarea maxLength={600} rows={2} value={description} onChange={(event) => setDescription(event.target.value)} />
      </label>
      <div className="inbox-unit-price">
        <label className="field wf-field"><span>Observed unit price (optional)</span>
          <input inputMode="decimal" maxLength={13} value={price} onChange={(event) => setPrice(event.target.value)} />
        </label>
        <label className="field wf-field"><span>Source currency</span>
          <input autoCapitalize="characters" maxLength={3} placeholder="USD" value={currency} onChange={(event) => setCurrency(event.target.value.toUpperCase())} />
        </label>
      </div>
      {price ? <div className="field wf-field">
        <label htmlFor={priceBasisId}>Price type</label>
        <select id={priceBasisId} value={priceBasis} onChange={(event) => setPriceBasis(event.target.value === "starting_at" ? "starting_at" : "listed_unit")}>
          <option value="listed_unit">Listed unit price</option>
          <option value="starting_at">Starting price</option>
        </select>
      </div> : null}
      <div className="wf-actions">
        <button className="button secondary" type="submit" disabled={!canSubmit || disabled || !title.trim() || !isWebLink(url) || !priceComplete}>Record public source</button>
      </div>
    </form>
  </details>;
}

function PublicSourcingControls({ endpoint, view, refreshView }: {
  endpoint: string; view: PublicSourcingView; refreshView: () => void;
}) {
  const mutation = useMutation();
  const [queryEdit, setQuery] = useState<string>();
  const [priceEdit, setPrice] = useState<string>();
  const [currencyEdit, setCurrency] = useState<string>();
  const [queued, setQueued] = useState<{ taskId: string; previousId?: string | null }>();
  const [manualView, setManualView] = useState<PublicSourcingView>();
  const agentTaskId = queued && view.agent_task_id === queued.previousId ? queued.taskId : view.agent_task_id;
  const round = manualView?.latest && (!view.latest || manualView.latest.updated_at > view.latest.updated_at) ? manualView.latest : view.latest;
  const preview = manualView?.latest?.query === round?.query ? manualView?.search_preview : null;
  const query = queryEdit ?? round?.query ?? "";
  const price = priceEdit ?? round?.budget?.max_unit_price ?? "";
  const currency = currencyEdit ?? round?.budget?.currency ?? "";
  const task = useRead<AgentTask>(agentTaskId ? `/agent/tasks/${agentTaskId}` : null);
  const refreshTask = task.refresh;
  const taskStatus = task.data?.status;
  const taskRunning = Boolean(agentTaskId && (task.loading || (taskStatus && taskIsActive(taskStatus))));
  useVisibleRefresh(Boolean(agentTaskId) && (taskRunning || Boolean(task.error)), refreshTask, 2200);
  useEffect(() => {
    if (taskStatus === "succeeded") refreshView();
  }, [taskStatus, agentTaskId, refreshView]);

  const busy = mutation.busy || taskRunning;
  const queryText = query.trim();
  const queryIsPublic = Boolean(queryText && !queryText.includes("@") && !queryText.includes("://"));
  const canSave = queryIsPublic && ((!price && !currency) || (positivePrice(price) && currencyCode(currency)));
  const recorded = round?.query === queryText ? round.sources : [];
  const budget = price ? { max_unit_price: price, currency } : undefined;

  async function launchAgent(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!view.agent_search_available || !canSave || busy) return;
    const response = await mutation.send<{ task_id: string }>(`${endpoint}/agent`, { query: queryText, budget });
    if (response) {
      setQueued({ taskId: response.task_id, previousId: view.agent_task_id });
      if (response.task_id === agentTaskId) refreshTask();
      refreshView();
    }
  }

  async function save(mode: "search" | "manual", source?: PublicSourceInput) {
    if (!canSave || busy) return false;
    const sources: PublicSourceInput[] = recorded.filter((item) => item.url !== source?.url).map(({ title, url, description, reference_unit_price, currency, price_basis }) => ({
      title, url, description, reference_unit_price, currency, price_basis,
    }));
    if (source) sources.push(source);
    const response = await mutation.send<PublicSourcingView>(endpoint, {
      query: queryText, mode, budget,
      ...(mode === "manual" ? { sources } : {}),
    });
    if (response) {
      setManualView((previous) => ({
        ...response,
        search_preview: mode === "manual" && previous?.latest?.query === response.latest?.query ? previous?.search_preview : response.search_preview,
      }));
      refreshView();
    }
    return Boolean(response);
  }

  return <>
    <p className="wf-muted">The Agent checks your catalog first. If there’s no match, it searches public listings when web search is available and prepares a reply for review.</p>
    {view.hosted_search_available === false ? <p className="wf-muted">Public web search is unavailable. Catalog matching is available for open requests.</p> : null}
    <form className="wf-stack wf-dense" onSubmit={(event) => void launchAgent(event)}>
      <label className="field wf-field"><span>Product description or style code</span>
        <input required maxLength={200} value={query} onChange={(event) => setQuery(event.target.value)} />
      </label>
      <div className="inbox-unit-price">
        <label className="field wf-field"><span>Maximum unit price (optional)</span>
          <input inputMode="decimal" maxLength={13} value={price} onChange={(event) => setPrice(event.target.value)} />
        </label>
        <label className="field wf-field"><span>Budget currency</span>
          <input autoCapitalize="characters" maxLength={3} placeholder="USD" value={currency} onChange={(event) => setCurrency(event.target.value.toUpperCase())} />
        </label>
      </div>
      <div className="wf-actions">
        <button className="button primary" type="submit" disabled={!view.agent_search_available || !canSave || busy}>
          {mutation.busy ? "Updating…" : taskRunning ? "Sourcing in progress" : "Find products with Agent"}
        </button>
      </div>
    </form>
    {agentTaskId ? <AgentSourcingProgress taskId={agentTaskId} task={task.data} error={task.error} refresh={refreshTask} /> : null}
    {round ? <>
      {taskRunning && round.task_id !== agentTaskId ? <p className="wf-muted">Previous results are shown while this search runs.</p> : null}
      <PublicResults round={round} preview={preview} />
      <PublicReplyDraft key={round.updated_at} round={round} />
    </> : null}
    <details className="inbox-public-source-entry">
      <summary>Manual research tools</summary>
      <div className="wf-stack wf-dense">
        <p className="wf-muted">Use a product description without contact details. Record the customer’s budget once they confirm it.</p>
        <div className="wf-actions">
          {view.search_available ? <button className="button secondary" type="button" disabled={!canSave || busy} onClick={() => void save("search")}>Preview public search</button> : null}
          <button className="button secondary" type="button" disabled={!canSave || busy} onClick={() => void save("manual")}>Save draft</button>
        </div>
        {recorded.length < sourceLimit ? <RecordPublicSource canSubmit={canSave} disabled={busy} record={(source) => save("manual", source)} /> : null}
      </div>
    </details>
    <ErrorNotice error={mutation.error} />
  </>;
}

export function PublicSourcing({ wishId }: { wishId: string }) {
  const endpoint = `/wishes/${wishId}/public-sourcing`;
  const request = useRead<PublicSourcingView>(endpoint);
  useVisibleRefresh(true, request.refresh, 4000);

  return <section className="inbox-sourcing" aria-label="Agent sourcing">
    <h3>Agent sourcing</h3>
    {request.loading ? <Loading>Loading sourcing request…</Loading> : null}
    <ErrorNotice error={request.error} />
    {request.error ? <button className="button secondary" type="button" onClick={request.refresh}>Retry loading sourcing request</button> : null}
    {request.data ? <PublicSourcingControls key={wishId} endpoint={endpoint} view={request.data} refreshView={request.refresh} /> : null}
  </section>;
}
