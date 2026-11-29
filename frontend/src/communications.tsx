import { ArrowUpRight, Factory, FlaskConical, Mail, MessageCircle, Paperclip, Plus, RefreshCw } from "lucide-react";
import { useEffect, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";

import { fetchGmailReferenceImage } from "./api";
import { Loading } from "./components";
import { useSession } from "./session";
import { CustomerReplyDraft, MockRequestForm } from "./workflow/agent-sourcing";
import { resultId, taskShouldPoll, type AgentTask } from "./workflow/agent-types";
import { OriginalButton } from "./workflow/original-download";
import { PublicSourcing } from "./workflow/public-sourcing";
import { Empty, ErrorNotice, formatDate, PageHeading, route, Status, useMutation, useRead, useVisibleRefresh } from "./workflow/shared";
import type { Supplier } from "./workflow/types";
import "./communications.css";

interface Channel {
  connection_id: string;
  provider: string;
  status: string;
}

interface Customer {
  customer_id: string;
  display_name: string;
}

interface Conversation {
  conversation_id: string;
  connection_id: string;
  external_thread_id: string;
  customer_id: string | null;
  supplier_id: string | null;
  contact_name?: string | null;
  last_message_at?: string | null;
}

interface ProviderAttachment {
  filename: string | null;
  mime_type: string;
  size_bytes: number | null;
}

interface Message {
  message_id: string;
  conversation_id: string;
  direction: "inbound" | "outbound";
  body_text: string;
  attachment_file_ids: string[];
  subject?: string | null;
  provider_attachments?: ProviderAttachment[];
  created_at: string;
  task_id?: string | null;
  wish_id?: string | null;
}

interface GmailStatus {
  status: "disabled" | "needs_authorization" | "ready" | "connected" | "reauthorization_required";
  label_name: string;
  account?: string | null;
  auto_sync_enabled?: boolean;
}

interface GmailSync {
  imported: number;
  duplicate: number;
  skipped: number;
  has_more: boolean;
  latest_conversation_id: string | null;
}

const providers = [
  { key: "gmail", label: "Gmail", icon: Mail, idle: "Needs setup", active: "Connected" },
  { key: "whatsapp", label: "WhatsApp Business", icon: MessageCircle, idle: "Needs setup", active: "Connected" },
  { key: "mock", label: "Local simulation", icon: FlaskConical, idle: "Ready to set up", active: "Active" },
];

const gmailStatuses: Record<GmailStatus["status"], string> = {
  disabled: "Unavailable in this workspace",
  needs_authorization: "Authorization required",
  ready: "Ready to sync",
  connected: "Connected · Read-only",
  reauthorization_required: "Reconnect required",
};

function GmailChannelCard({ owner, status, error, onSynced }: {
  owner: boolean;
  status: GmailStatus | null;
  error: unknown;
  onSynced: (conversation: string | null) => void;
}) {
  const [summary, setSummary] = useState<GmailSync | null>(null);
  const mutation = useMutation();
  const canSync = owner && (status?.status === "ready" || status?.status === "connected");
  const needsAuthorization = status?.status === "needs_authorization" || status?.status === "reauthorization_required";

  async function sync() {
    setSummary(null);
    const result = await mutation.send<GmailSync>("/connections/gmail/sync", {});
    if (result) {
      setSummary(result);
      onSynced(result.latest_conversation_id);
    }
  }

  return <li className="inbox-channel inbox-channel-gmail">
    <div className="inbox-channel-identity">
      <span className="inbox-channel-icon"><Mail size={18} strokeWidth={1.65} aria-hidden="true" /></span>
      <div>
        <strong>Gmail</strong>
        <small>{!owner ? "Owner access" : error ? "Status unavailable" : status ? gmailStatuses[status.status] : "Checking…"}</small>
      </div>
    </div>
    {status?.account ? <small className="inbox-gmail-account">{status.account}</small> : null}
    {needsAuthorization ? <small>Run <code>Connect-GmailPilot.ps1</code> in PowerShell, then refresh Communications.</small> : null}
    {canSync ? <div className="inbox-gmail-actions">
      <small>Start with <strong>{status?.label_name}</strong>. Replies in those conversations are picked up without another label.</small>
      {status?.auto_sync_enabled ? <small>Automatic sync is enabled.</small> : null}
      <button className="button secondary" type="button" disabled={mutation.busy} onClick={() => void sync()}>
        <RefreshCw size={15} aria-hidden="true" /> {mutation.busy ? "Syncing Gmail…" : "Sync Gmail"}
      </button>
    </div> : null}
    <ErrorNotice error={error || mutation.error} />
    {summary ? <small className="inbox-gmail-summary" role="status">
      {summary.imported} {summary.imported === 1 ? "message" : "messages"} imported. {summary.duplicate} {summary.duplicate === 1 ? "duplicate" : "duplicates"}. {summary.skipped} skipped.
      {summary.has_more ? " Only the latest batch was checked." : ""}
    </small> : null}
  </li>;
}

function StartHeldSourcing({ wishId, refreshThread }: { wishId: string; refreshThread: () => void }) {
  const [query, setQuery] = useState("");
  const [queued, setQueued] = useState(false);
  const mutation = useMutation();

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (queued || !query.trim()) return;
    const accepted = await mutation.send(`/wishes/${wishId}/start-sourcing`, { catalog_query: query.trim() });
    if (accepted) {
      setQueued(true);
      refreshThread();
    }
  }

  return <form className="wf-stack wf-dense" onSubmit={(event) => void start(event)}>
    <label className="field wf-field"><span>Confirmed catalog search term</span>
      <input required maxLength={200} value={query} disabled={queued || mutation.busy} onChange={(event) => setQuery(event.target.value)} />
    </label>
    <ErrorNotice error={mutation.error} />
    {queued ? <p role="status">Sourcing queued.</p> : <button className="button primary" type="submit" disabled={mutation.busy || !query.trim()}>
      {mutation.busy ? "Starting…" : "Start sourcing"}
    </button>}
  </form>;
}

function SourcingProgress({ message, provider, refreshThread }: {
  message: Message; provider?: string; refreshThread: () => void;
}) {
  const { user } = useSession();
  const taskId = resultId(message.task_id);
  const wishId = resultId(message.wish_id);
  const task = useRead<AgentTask>(taskId ? `/agent/tasks/${taskId}` : null);
  const gmail = provider === "gmail";
  const wish = useRead<{ status: string }>(wishId && !taskId && !gmail ? `/wishes/${wishId}` : null);
  const result = task.data?.result;
  const reply = result?.customer_reply_draft;
  const replyStatus = result?.customer_reply_status;
  const replyWishId = resultId(result?.wish_id) ?? wishId;
  const status = task.data?.status ?? wish.data?.status;
  const canSource = provider === "mock" || gmail;
  const active = Boolean(task.data && taskShouldPoll(task.data));
  useVisibleRefresh(active || replyStatus === "pending_review", task.refresh, active ? 2500 : 5000);
  useVisibleRefresh(Boolean(wish.data?.status && ["new", "searching", "waiting_for_supplier"].includes(wish.data.status)), wish.refresh, 4000);

  function refresh() {
    task.refresh();
    refreshThread();
  }

  const progress = <>
    <div className="wf-section-heading wf-split">
      {!gmail ? <h3>Sourcing progress</h3> : null}
      {status ? <Status value={status} /> : null}
    </div>
    <ErrorNotice error={task.error || wish.error} />
    {task.loading || wish.loading ? <Loading>Loading sourcing progress…</Loading> : null}
    {taskId ? <div className="wf-actions">
      <Link className="button secondary" to={`/ai/${taskId}`}><ArrowUpRight size={15} aria-hidden="true" /> Open sourcing task</Link>
      <Link className="button secondary" to={route("/workshop", { task: taskId })}><Factory size={15} aria-hidden="true" /> Open in Agent workshop</Link>
    </div> : null}
    {!taskId && status === "new" ? <>
      <p className="wf-muted">This request is awaiting review before sourcing.</p>
      {wishId && provider === "mock" && user?.role === "owner" ? <StartHeldSourcing wishId={wishId} refreshThread={refreshThread} /> : null}
    </> : null}
    {canSource && taskId && replyWishId && typeof reply === "string" && typeof replyStatus === "string" ? <CustomerReplyDraft
      wishId={replyWishId} taskId={taskId} body={reply} status={replyStatus} refresh={refresh} canApprove={provider === "mock"} /> : null}
  </>;

  if (gmail) return <>
    {wishId && user?.role === "owner" ? <PublicSourcing wishId={wishId} /> : null}
    {taskId ? <details className="inbox-sourcing inbox-public-source-entry">
      <summary>Earlier catalog task</summary>
      <div className="wf-stack wf-dense">{progress}</div>
    </details> : null}
  </>;

  return <section className="inbox-sourcing" aria-label="Sourcing progress">{progress}</section>;
}

function MessageAttachments({ fileIds }: { fileIds: string[] }) {
  const [open, setOpen] = useState(false);
  return <details className="inbox-attachments" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary><Paperclip size={14} aria-hidden="true" /> {fileIds.length} {fileIds.length === 1 ? "attachment" : "attachments"}</summary>
    {open ? <ul>{fileIds.map((id, index) => <li key={id}><OriginalButton fileId={id} label={`Download attachment ${index + 1}`} /></li>)}</ul> : null}
  </details>;
}

function GmailReferenceImage({ messageId, index }: { messageId: string; index: number }) {
  const [visible, setVisible] = useState(false);
  const [preview, setPreview] = useState<{ url: string } | { error: unknown }>();

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let objectUrl: string | undefined;
    void fetchGmailReferenceImage(messageId, index, controller.signal).then((blob) => {
      if (controller.signal.aborted) return;
      objectUrl = URL.createObjectURL(blob);
      setPreview({ url: objectUrl });
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setPreview({ error });
    });
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [visible, messageId, index]);

  function togglePreview() {
    setPreview(undefined);
    setVisible((current) => !current);
  }

  let imageContent = null;
  if (visible && !preview) imageContent = <Loading>Opening reference image…</Loading>;
  if (visible && preview && "error" in preview) imageContent = <ErrorNotice error={preview.error} />;
  if (visible && preview && "url" in preview) {
    imageContent = <img alt="Gmail reference image" src={preview.url}
      onError={() => setPreview({ error: new Error("The Gmail image could not be displayed.") })} />;
  }

  return <div className="inbox-reference-image">
    <button className="button secondary" type="button" aria-expanded={visible} onClick={togglePreview}>
      {visible ? "Close reference image" : "View reference image"}
    </button>
    {imageContent}
  </div>;
}

function AttachmentDetails({ attachments, gmailMessageId }: { attachments: ProviderAttachment[]; gmailMessageId?: string }) {
  return <details className="inbox-attachments">
    <summary><Paperclip size={14} aria-hidden="true" /> {attachments.length} {attachments.length === 1 ? "attachment" : "attachments"}</summary>
    <ul>{attachments.map((attachment, index) => <li key={index}>
      {attachment.filename ?? "Attachment"} · {attachment.mime_type}
      {typeof attachment.size_bytes === "number" ? ` · ${attachment.size_bytes.toLocaleString()} bytes` : ""}
      {gmailMessageId && ["image/jpeg", "image/png"].includes(attachment.mime_type.toLowerCase()) ? <GmailReferenceImage messageId={gmailMessageId} index={index} /> : null}
    </li>)}</ul>
  </details>;
}

export default function CommunicationsPage() {
  const { user } = useSession();
  const [params, setParams] = useSearchParams();
  const [showMock, setShowMock] = useState(false);
  const owner = user?.role === "owner";
  const channels = useRead<Channel[]>("/connections");
  const gmail = useRead<GmailStatus>(owner ? "/connections/gmail/status" : null);
  const customers = useRead<Customer[]>("/customers");
  const suppliers = useRead<Supplier[]>(owner ? "/suppliers" : null);
  const list = useRead<Conversation[]>("/conversations");
  const requested = params.get("conversation");
  const selected = requested ? list.data?.find((item) => item.conversation_id === requested) : list.data?.[0];
  const conversationId = selected?.conversation_id ?? resultId(requested);
  const messages = useRead<Message[]>(conversationId ? `/conversations/${conversationId}/messages` : null);
  const thread = messages.data ?? [];
  const requestMessage = params.get("message");
  const requests = thread.filter((message) => message.task_id || message.wish_id);
  const tracked = requests.find((message) => message.message_id === requestMessage) ?? requests[0];
  const channelNames = new Map(channels.data?.map((item) => [item.connection_id, item.provider]));
  const customerNames = new Map(customers.data?.map((item) => [item.customer_id, item.display_name]));
  const supplierNames = new Map(suppliers.data?.map((item) => [item.supplier_id, item.display_name]));
  const provider = selected ? channelNames.get(selected.connection_id) : undefined;
  const newestRequest = requests[0];
  const olderGmailRequest = provider === "gmail" && newestRequest && tracked?.message_id !== newestRequest.message_id;
  useVisibleRefresh(Boolean(conversationId), messages.refresh, 4000);
  useVisibleRefresh(owner, list.refresh, 5000);
  useVisibleRefresh(owner, gmail.refresh, 15000);

  function channelLabel(value?: string) {
    return providers.find((item) => item.key === value)?.label ?? "Channel";
  }

  function conversationLabel(item: Conversation) {
    if (item.contact_name) return item.contact_name;
    if (item.customer_id) return customerNames.get(item.customer_id) ?? "Customer";
    return item.supplier_id ? supplierNames.get(item.supplier_id) ?? "Supplier" : "Conversation";
  }

  function refresh() {
    list.refresh();
    channels.refresh();
    customers.refresh();
    suppliers.refresh();
    messages.refresh();
    gmail.refresh();
  }

  return <div className="page-stack workflow communications-page">
    <PageHeading title="Communications" description="Review customer conversations, sourcing progress, and reply drafts."
      actions={owner ? <button type="button" className="button primary" aria-expanded={showMock} onClick={() => setShowMock((value) => !value)}>
        <Plus size={16} aria-hidden="true" /> {showMock ? "Close simulation" : "Simulate customer message"}
      </button> : undefined} />
    <ul className="inbox-channels" aria-label="Channel availability">
      {providers.map(({ key, label, icon: Icon, idle, active }) => key === "gmail" ? <GmailChannelCard
        key={key} owner={owner} status={gmail.data} error={gmail.error} onSynced={(conversation) => {
          if (conversation) setParams({ conversation });
          refresh();
        }} /> : <li className="inbox-channel" key={key}>
        <span className="inbox-channel-icon"><Icon size={18} strokeWidth={1.65} aria-hidden="true" /></span>
        <div><strong>{label}</strong><small>{channels.error ? "Status unavailable" : !channels.data ? "Checking…" : channels.data.some((item) => item.provider === key && item.status === "active") ? active : idle}</small></div>
      </li>)}
    </ul>
    {showMock && owner ? <MockRequestForm autoSourcing onSaved={(receipt) => {
      setShowMock(false);
      setParams({ conversation: receipt.conversation_id, message: receipt.message_id });
      refresh();
    }} /> : null}
    <ErrorNotice error={list.error || channels.error || customers.error || suppliers.error} />
    <div className="inbox-grid">
      <section className="panel wf-panel" aria-labelledby="inbox-conversations-heading">
        <div className="wf-section-heading wf-split">
          <h2 id="inbox-conversations-heading">Conversations</h2>
          <button type="button" className="button secondary wf-icon-button" aria-label="Refresh communications" onClick={refresh}>
            <RefreshCw size={16} aria-hidden="true" />
          </button>
        </div>
        {list.loading ? <Loading>Loading conversations…</Loading> : null}
        {list.data?.length ? <nav aria-label="Conversations"><ul className="inbox-threads">
          {list.data.map((item) => <li key={item.conversation_id}><Link className="inbox-thread"
            to={route("/communications", { conversation: item.conversation_id })}
            aria-current={selected?.conversation_id === item.conversation_id ? "page" : undefined}>
            <strong>{conversationLabel(item)}</strong>
            <small>{channelLabel(channelNames.get(item.connection_id))}{item.last_message_at ? ` · ${formatDate(item.last_message_at)}` : ""}</small>
          </Link></li>)}
        </ul></nav> : list.data ? <Empty>No conversations yet.</Empty> : null}
      </section>
      <section className="panel wf-panel" aria-labelledby="inbox-thread-heading">
        <div className="wf-section-heading">
          <div><h2 id="inbox-thread-heading">{selected ? conversationLabel(selected) : "Conversation"}</h2>
            {selected ? <p>{channelLabel(provider)}{provider === "mock" ? " · Replies are recorded locally" : provider === "gmail" ? " · Read-only" : ""}</p> : null}</div>
        </div>
        {conversationId ? <>
          <ErrorNotice error={messages.error} />
          {messages.loading ? <Loading>Loading messages…</Loading> : null}
          {messages.data && !thread.length ? <Empty>No messages yet.</Empty> : null}
          {thread.length ? <ol className="inbox-messages" aria-label="Conversation messages">
            {thread.map((message) => <li className="inbox-message" key={message.message_id} data-direction={message.direction} data-tracked={message.message_id === tracked?.message_id}>
              <div className="inbox-message-meta"><strong>{message.subject || (message.direction === "inbound" ? "Incoming" : provider === "mock" ? "Mock reply" : "Outgoing")}</strong>
                <time dateTime={message.created_at}>{formatDate(message.created_at)}</time></div>
              <p>{message.body_text}</p>
              {message.attachment_file_ids.length ? <MessageAttachments fileIds={message.attachment_file_ids} /> : null}
              {message.provider_attachments?.length ? <AttachmentDetails attachments={message.provider_attachments} gmailMessageId={provider === "gmail" ? message.message_id : undefined} /> : null}
              {(message.wish_id || message.task_id) && message.message_id !== tracked?.message_id ? <Link className="wf-text-link"
                to={route("/communications", { conversation: conversationId, message: message.message_id })}>Track this request</Link> : null}
            </li>)}
          </ol> : null}
          {olderGmailRequest ? <div className="inbox-sourcing" role="status">
            <Link className="wf-text-link" to={route("/communications", { conversation: conversationId })}>Open latest sourcing request</Link>
          </div> : null}
          {tracked && provider ? <SourcingProgress key={tracked.message_id} message={tracked} provider={provider} refreshThread={messages.refresh} /> : null}
        </> : list.data ? <Empty>{requested ? "This conversation is unavailable." : "Select a conversation to see messages."}</Empty> : null}
      </section>
    </div>
  </div>;
}
