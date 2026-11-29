import { useId, useState, type FormEvent } from "react";
import { Link } from "react-router-dom";

import { useSession } from "../session";
import { resultId, uuidPattern } from "./agent-types";
import { ErrorNotice, formatDate, Status, useMutation, useRead } from "./shared";
import type { ImportEntry, Page, Supplier } from "./types";
import { useRequestEnter } from "./use-request-enter";

interface MockChannel {
  connection_id: string;
  provider: string;
  external_account_id: string;
  status: string;
}

interface Customer {
  customer_id: string;
  display_name: string;
}

interface Consent {
  supplier_id: string;
  opted_in: boolean;
}

interface InboundReceipt {
  message_id: string;
  conversation_id: string;
}

const maxSelectedSuppliers = 6;

export function MockRequestForm({ onSaved, autoSourcing = false }: {
  onSaved: (receipt: InboundReceipt, attachmentIds: string[]) => void;
  autoSourcing?: boolean;
}) {
  const messageId = useId();
  const [connection, setConnection] = useState("");
  const [customer, setCustomer] = useState("");
  const [newCustomer, setNewCustomer] = useState("");
  const [request, setRequest] = useState("");
  const [catalogQuery, setCatalogQuery] = useState("");
  const [manualReview, setManualReview] = useState(false);
  const [supplierIds, setSupplierIds] = useState<string[]>([]);
  const [attachment, setAttachment] = useState("");
  const [providerMessageId, setProviderMessageId] = useState(() => crypto.randomUUID());
  const channels = useRead<MockChannel[]>("/connections");
  const customers = useRead<Customer[]>("/customers");
  const suppliers = useRead<Supplier[]>("/suppliers");
  const imports = useRead<Page<ImportEntry>>("/imports?limit=100");
  const scopes = useRead<Consent[]>(connection ? `/connections/${connection}/supplier-consents` : null);
  const mutation = useMutation();
  const channelOptions = (channels.data ?? []).filter((channel) => channel.provider === "mock" && channel.status === "active");
  const consentedIds = new Set(scopes.data?.filter((scope) => scope.opted_in).map((scope) => scope.supplier_id));
  const supplierOptions = suppliers.data?.filter((item) => consentedIds.has(item.supplier_id)) ?? [];
  const original = imports.data?.items.find((item) => item.file_id === attachment);
  const hasReferenceImage = original?.content_type === "image/png" || original?.content_type === "image/jpeg";
  const launchSourcing = autoSourcing && !manualReview;
  const needsQuery = supplierIds.some((supplierId) => consentedIds.has(supplierId)) || (launchSourcing && !hasReferenceImage);
  const canSubmit = !mutation.busy && Boolean(connection && customer && request.trim() && (!needsQuery || catalogQuery.trim()));
  const requestEnter = useRequestEnter(canSubmit);

  async function createConnection() {
    const account = channels.data?.some((item) => item.provider === "mock" && item.external_account_id === "specsync-mock")
      ? `specsync-mock-${providerMessageId.slice(0, 8)}` : "specsync-mock";
    const created = await mutation.send<MockChannel>("/connections/mock", { external_account_id: account });
    channels.refresh();
    if (created) setConnection(created.connection_id);
  }

  async function addCustomer() {
    if (!newCustomer.trim()) return;
    const created = await mutation.send<Customer>("/customers", { display_name: newCustomer.trim() });
    if (created) { setCustomer(created.customer_id); setNewCustomer(""); customers.refresh(); }
  }

  async function record(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSubmit) return;
    const attachmentIds = attachment ? [attachment] : [];
    const selectedSuppliers = supplierIds.filter((supplierId) => consentedIds.has(supplierId));
    const receipt = await mutation.send<InboundReceipt>(`/connections/${connection}/mock/inbound`, {
      provider_message_id: providerMessageId,
      external_thread_id: customer,
      customer_id: customer,
      body_text: request.trim(),
      attachment_file_ids: attachmentIds,
      ...(launchSourcing ? { auto_sourcing: true } : {}),
      ...(catalogQuery.trim() ? { catalog_query: catalogQuery.trim() } : {}),
      ...(selectedSuppliers.length ? { supplier_ids: selectedSuppliers } : {}),
    });
    if (receipt) { setProviderMessageId(crypto.randomUUID()); setRequest(""); onSaved(receipt, attachmentIds); }
  }

  return <section className="panel wf-panel" aria-labelledby="mock-request-heading">
    <div className="wf-section-heading"><div><h2 id="mock-request-heading">Record mock customer request</h2><p>{autoSourcing
      ? "Enter a style number or catalog term, or choose a saved PNG or JPEG up to 4 MiB. Replies stay in this local workspace."
      : "Use this channel to test sourcing with local message records."}</p></div></div>
    {channels.data && !channelOptions.length ? <div className="wf-actions">
      <button type="button" className="button secondary" disabled={mutation.busy} onClick={() => void createConnection()}>Create mock channel</button>
    </div> : null}
    <form className="wf-stack wf-dense" onSubmit={(event) => void record(event)}>
      <label className="field wf-field"><span>Mock channel</span><select required value={connection} onChange={(event) => { setConnection(event.target.value); setSupplierIds([]); }}>
        <option value="">Choose a channel</option>
        {channelOptions.map((item) => <option key={item.connection_id} value={item.connection_id}>{item.external_account_id}</option>)}
      </select></label>
      <label className="field wf-field"><span>Customer</span><select required value={customer} onChange={(event) => setCustomer(event.target.value)}>
        <option value="">Choose a customer</option>
        {customers.data?.map((item) => <option key={item.customer_id} value={item.customer_id}>{item.display_name}</option>)}
      </select></label>
      <details><summary>Add a customer record</summary>
        <div className="wf-stack wf-dense ai-target-fields">
          <label className="field wf-field"><span>Customer name</span><input maxLength={200} value={newCustomer} onChange={(event) => setNewCustomer(event.target.value)} /></label>
          <button className="button secondary" type="button" disabled={mutation.busy || !newCustomer.trim()} onClick={() => void addCustomer()}>Add customer</button>
        </div>
      </details>
      <div className="field wf-field">
        <label htmlFor={messageId}>Customer message</label>
        <textarea {...requestEnter} id={messageId} required maxLength={4000} rows={3} value={request} onChange={(event) => setRequest(event.target.value)} />
      </div>
      {autoSourcing ? <label className="ai-checkbox"><input type="checkbox" checked={manualReview} onChange={(event) => {
        setManualReview(event.target.checked);
        setSupplierIds([]);
      }} /> Hold for manual review</label> : null}
      <label className="field wf-field"><span>Catalog search term{needsQuery ? "" : " (optional)"}</span><input required={needsQuery} maxLength={200} value={catalogQuery} onChange={(event) => setCatalogQuery(event.target.value)} /></label>
      <label className="field wf-field"><span>Saved reference file (optional)</span><select value={attachment} onChange={(event) => setAttachment(event.target.value)}>
        <option value="">Choose a source file</option>
        {imports.data?.items.map((item) => <option key={item.job_id} value={item.file_id}>{item.original_filename ?? item.file_id}</option>)}
      </select></label>
      {!manualReview && supplierOptions.length ? <fieldset className="ai-checks">
        <legend>Authorized mock suppliers (up to {maxSelectedSuppliers})</legend>
        {supplierOptions.map((item) => {
          const selected = supplierIds.includes(item.supplier_id);
          return <label key={item.supplier_id}>
            <input type="checkbox" checked={selected} disabled={!selected && supplierIds.length >= maxSelectedSuppliers}
              onChange={(event) => {
                const checked = event.target.checked;
                setSupplierIds((current) => checked ? [...current, item.supplier_id] : current.filter((id) => id !== item.supplier_id));
              }} />
            {item.display_name}
          </label>;
        })}
      </fieldset> : null}
      <ErrorNotice error={mutation.error || channels.error || customers.error || imports.error || scopes.error || suppliers.error} />
      <div className="wf-actions"><button className={autoSourcing ? "button primary" : "button secondary"} type="submit" disabled={!canSubmit}>
        {mutation.busy ? "Saving…" : manualReview ? "Save for manual review" : autoSourcing ? "Save and start sourcing" : "Save mock request"}
      </button></div>
    </form>
  </section>;
}

interface WishDetail {
  wish_id: string;
  status: string;
  description: string;
  inventory_status: string;
  price_status: string;
  candidates: { candidate_id: string; product_id: string | null; notes: string | null; status: string; suggested_by_user: string | null }[];
  inquiries: { inquiry_id: string; supplier_id: string; status: string; sent_at: string | null }[];
  quotes: { quote_id: string; price_amount: string; currency: string; verification_status: string }[];
}

export function WishReview({ wishId, taskUpdatedAt }: { wishId: string; taskUpdatedAt: string }) {
  const { user } = useSession();
  const wish = useRead<WishDetail>(`/wishes/${wishId}`, taskUpdatedAt);
  const mutation = useMutation();
  const [productId, setProductId] = useState("");
  const [notes, setNotes] = useState("");

  async function propose(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!resultId(productId) && !notes.trim()) return;
    const result = await mutation.send(`/wishes/${wishId}/candidates`, { product_id: productId || null, notes: notes.trim() || null });
    if (result) { setProductId(""); setNotes(""); wish.refresh(); }
  }

  async function reviewQuote(quoteId: string, decision: "verified" | "rejected") {
    const result = await mutation.send(`/wishes/${wishId}/quotes/${quoteId}/review`, { decision });
    if (result) wish.refresh();
  }

  return <div className="wf-stack wf-dense">
    <div className="wf-section-heading wf-split"><h3>Sourcing request</h3>
      <button className="button secondary" type="button" onClick={wish.refresh}>Refresh sourcing</button>
    </div>
    <ErrorNotice error={wish.error || mutation.error} />
    {wish.loading ? <p className="wf-muted" role="status">Loading sourcing request…</p> : null}
    {wish.data ? <>
      <div className="wf-section-heading wf-split"><p>{wish.data.description}</p><Status value={wish.data.status} /></div>
      <dl className="ai-detail-facts">
        <div><dt>Inventory</dt><dd>{wish.data.inventory_status}</dd></div>
        <div><dt>Price</dt><dd>{wish.data.price_status}</dd></div>
      </dl>
      <ul className="ai-candidates" aria-label="Sourcing candidates">
        {wish.data.candidates.map((candidate) => <li key={candidate.candidate_id}>
          <div>{candidate.product_id ? <Link className="wf-text-link" to={`/products/${candidate.product_id}`}>Open catalog candidate</Link> : null}
            {candidate.notes ? <p>{candidate.notes}</p> : null}<small>{candidate.suggested_by_user ? "Employee suggestion" : "Agent suggestion"}</small></div>
          <Status value={candidate.status} />
        </li>)}
      </ul>
      {wish.data.inquiries.length ? <ul className="ai-candidates" aria-label="Supplier inquiries">
        {wish.data.inquiries.map((inquiry) => <li key={inquiry.inquiry_id}>
          <div><Link className="wf-text-link" to={`/suppliers/${inquiry.supplier_id}`}>Supplier inquiry</Link><p>{formatDate(inquiry.sent_at)}</p></div>
          <Status value={inquiry.status} />
        </li>)}
      </ul> : null}
      {wish.data.quotes.length ? <ul className="ai-candidates" aria-label="Supplier quotes">
        {wish.data.quotes.map((quote) => <li key={quote.quote_id}>
          <div><strong>{quote.price_amount} {quote.currency}</strong><p>Supplier-reported quote</p></div>
          <Status value={quote.verification_status} />
          {user?.role === "owner" && quote.verification_status === "unverified" ? <div className="wf-actions">
            <button type="button" className="button secondary" disabled={mutation.busy} onClick={() => void reviewQuote(quote.quote_id, "verified")}>Verify quote</button>
            <button type="button" className="button secondary wf-danger" disabled={mutation.busy} onClick={() => void reviewQuote(quote.quote_id, "rejected")}>Reject quote</button>
          </div> : null}
        </li>)}
      </ul> : null}
      <details><summary>Add a sourcing candidate</summary>
        <form className="wf-stack wf-dense ai-target-fields" onSubmit={(event) => void propose(event)}>
          <label className="field wf-field"><span>Catalog product ID (optional)</span><input pattern={uuidPattern} value={productId} onChange={(event) => setProductId(event.target.value)} /></label>
          <label className="field wf-field"><span>Candidate notes</span><textarea maxLength={4000} rows={2} value={notes} onChange={(event) => setNotes(event.target.value)} /></label>
          <div className="wf-actions"><button className="button secondary" type="submit" disabled={mutation.busy || (!notes.trim() && !resultId(productId))}>Add candidate</button></div>
        </form>
      </details>
    </> : null}
  </div>;
}

export function CustomerReplyDraft({ wishId, taskId, body, status, refresh, canApprove = true }: {
  wishId: string; taskId: string; body: string; status: string; refresh: () => void; canApprove?: boolean;
}) {
  const { user } = useSession();
  const mutation = useMutation();
  const [confirm, setConfirm] = useState(false);

  async function approve() {
    const accepted = await mutation.send(`/wishes/${wishId}/customer-reply/approve`, { task_id: taskId });
    if (accepted) { setConfirm(false); refresh(); }
  }

  return <section className="ai-action-confirm" aria-label="Customer reply draft">
    <div className="wf-section-heading wf-split"><h3>Customer reply draft</h3><Status value={status} /></div>
    <p className="ai-reply-draft">{body}</p>
    <ErrorNotice error={mutation.error} />
    {!canApprove ? <p className="wf-muted">Draft saved in SpecSync. Gmail access is read-only.</p> : null}
    {canApprove && status === "pending_review" && user?.role === "owner" ? <div className="wf-actions">
      {confirm ? <>
        <button className="button primary" type="button" disabled={mutation.busy} onClick={() => void approve()}>Confirm mock send</button>
        <button className="button secondary" type="button" disabled={mutation.busy} onClick={() => setConfirm(false)}>Keep draft</button>
      </> : <button className="button secondary" type="button" onClick={() => setConfirm(true)}>Approve mock reply</button>}
    </div> : null}
  </section>;
}
