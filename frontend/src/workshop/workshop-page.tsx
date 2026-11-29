import {
  Activity, ArrowRight, CircleAlert, ClipboardCheck, Clock3, Factory, History, Pause, Play, Radio, ZapOff,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { EmptyState, ErrorBanner, Loading, StatusPill } from '../components';
import { agentRoles, resultId, taskKinds } from '../workflow/agent-types';
import { formatDate, PageHeading, Pager, route, usePages, useRead } from '../workflow/shared';
import { WorkshopFloor, type WorkshopHandoff, type WorkshopRole } from './workshop-floor';
import { eventDetail, readableStep, workshopFrame, workshopRole } from './workshop-state';
import { useWorkshopEvents } from './use-workshop-events';
import { workshopTasksPath, type EventOrigin, type WorkshopEvent, type WorkshopTask, type WorkshopTaskPage } from './workshop-types';
import './workshop-page.css';

const originNames: Record<EventOrigin, string> = { langgraph: 'LangGraph', baseline: 'Agent runtime', worker: 'Worker' };
const timelinePageSize = 26;

function originLabel(event: WorkshopEvent) {
  return event.origin === 'worker' && event.event_type.startsWith('worker.') ? 'Import Worker' : originNames[event.origin];
}

function TaskTotals({ counts, pending_customer_reply_count }: WorkshopTaskPage) {
  const activity = [
    { label: 'Active', value: (counts.running ?? 0) + (counts.queued ?? 0), icon: Activity },
    { label: 'Awaiting review', value: (counts.waiting_for_review ?? 0) + (pending_customer_reply_count ?? 0), icon: ClipboardCheck },
    { label: 'Awaiting input', value: counts.waiting_for_input ?? 0, icon: Clock3 },
    { label: 'Failed', value: counts.failed ?? 0, icon: CircleAlert },
  ];
  return <dl className="workshop-totals" aria-label="My task status totals">
    {activity.map(({ label, value, icon: Icon }) => <div key={label}>
      <dt><Icon size={15} aria-hidden="true" /> {label}</dt><dd>{value.toLocaleString('en')}</dd>
    </div>)}
  </dl>;
}

function TaskLinks({ task }: { task: WorkshopTask }) {
  return <div className="workshop-links">
    {task.status === 'waiting_for_review' && task.change_set_id
      ? <Link to={`/changes/${task.change_set_id}`} className="button primary">Open change review <ArrowRight size={15} aria-hidden="true" /></Link>
      : task.status === 'waiting_for_review' && task.import_job_id
        ? <Link to={`/imports/${task.import_job_id}/review`} className="button primary">Open batch review <ArrowRight size={15} aria-hidden="true" /></Link>
        : null}
    <Link to={`/ai/${task.task_id}`} className={task.customer_reply_pending_review ? 'button primary' : 'button secondary'}>
      {task.customer_reply_pending_review ? 'Open customer reply review' : 'Task details'}
    </Link>
    {task.import_job_id ? <Link to={`/imports/${task.import_job_id}`} className="button secondary">Import job</Link> : null}
    {task.product_id ? <Link to={`/products/${task.product_id}`} className="button secondary">Product</Link> : null}
  </div>;
}

function describeEvent(event: WorkshopEvent) {
  const source = workshopRole(event.role);
  const target = workshopRole(event.target_role);
  const actor = source ? agentRoles[source].title : originLabel(event);
  const recipient = target ? agentRoles[target].title : null;
  if (event.event_type === 'agent.handoff' && recipient) return `${actor} handed off to ${recipient}`;
  switch (event.event_type) {
    case 'agent.waiting_human': return `${actor} requested human review`;
    case 'agent.waiting_external': return `${actor} is waiting for external input`;
    case 'model.started': return `${actor} requested a model response`;
    case 'model.completed': return `${actor} received a model response`;
    case 'model.failed': return `${actor}'s model request failed`;
    default: return `${actor} · ${readableStep(event.event_type)}`;
  }
}

function ExecutionTimeline({ events, selectedRole }: { events: WorkshopEvent[]; selectedRole: WorkshopRole | null }) {
  const [visibleLimit, setVisibleLimit] = useState(timelinePageSize);
  const relevant = selectedRole ? events.filter((item) => item.role === selectedRole || item.target_role === selectedRole) : events;
  const shown = relevant.slice(-visibleLimit).reverse();
  return <section className="panel workshop-timeline" aria-labelledby="workshop-timeline-heading">
    <header className="panel-heading">
      <div>
        <h2 id="workshop-timeline-heading">Execution timeline</h2>
        <p>{selectedRole ? agentRoles[selectedRole].title : 'All workstations'}</p>
      </div>
      <span className="muted">{relevant.length.toLocaleString('en')} {relevant.length === 1 ? 'event' : 'events'}</span>
    </header>
    {shown.length ? <ol className="workshop-events">
      {shown.map((event) => <li key={event.sequence} data-event-sequence={event.sequence} data-event-type={event.event_type}
        data-event-origin={event.origin}>
        <span className="workshop-event-number" aria-label={`Event ${event.sequence}`}>{String(event.sequence).padStart(2, '0')}</span>
        <div>
          <strong>{describeEvent(event)}</strong>
          {eventDetail(event) ? <p>{eventDetail(event)}</p> : null}
          {event.error_code ? <p className="workshop-event-error">{readableStep(event.error_code)}</p> : null}
        </div>
        <div className="workshop-event-meta"><span>{originLabel(event)}</span>
          <time dateTime={event.recorded_at}>{formatDate(event.recorded_at)}</time>
        </div>
      </li>)}
    </ol> : <p className="workshop-empty-msg">No execution events recorded here yet.</p>}
    {relevant.length > visibleLimit ? <footer className="workshop-timeline-more">
      <button type="button" className="button secondary" onClick={() => setVisibleLimit((limit) => limit + timelinePageSize)}>Show earlier events</button>
    </footer> : null}
  </section>;
}

function StationInspector({ role, events, clear }: { role: WorkshopRole | null; events: WorkshopEvent[]; clear: () => void }) {
  const operations = role ? events.filter((item) => item.role === role).slice(-1) : [];
  const last = operations[0];
  return <section className="panel workshop-inspector" aria-labelledby="workshop-inspector-heading">
    <header className="panel-heading">
      <h2 id="workshop-inspector-heading">{role ? agentRoles[role].title : 'Workstation detail'}</h2>
      {role ? <button type="button" className="button secondary" onClick={clear}>Clear focus</button> : null}
    </header>
    <div className="panel-body">
      <p>{role ? agentRoles[role].description : 'Select a workstation to inspect its operations and handoffs.'}</p>
      {role && last ? <dl className="workshop-inspector-facts">
        <div><dt>Latest event</dt><dd>{readableStep(last.event_type)}</dd></div>
        {eventDetail(last) ? <div><dt>Step or tool</dt><dd>{eventDetail(last)}</dd></div> : null}
        <div><dt>Execution source</dt><dd>{originLabel(last)}</dd></div>
        <div><dt>Recorded</dt><dd>{formatDate(last.recorded_at)}</dd></div>
      </dl> : role ? <p>No recorded activity for this task.</p> : null}
    </div>
  </section>;
}

function ReplayControls({ count, position, playing, setPosition, setPlaying }: {
  count: number; position: number | null; playing: boolean;
  setPosition: (position: number | null) => void; setPlaying: (playing: boolean) => void;
}) {
  if (position === null) return <button type="button" className="button secondary" disabled={!count}
    onClick={() => setPosition(0)}><History size={16} aria-hidden="true" /> Replay execution</button>;
  return <div className="workshop-replay" aria-label="Execution replay">
    <button type="button" className="button secondary" aria-label={playing ? 'Pause replay' : 'Play replay'} onClick={() => {
      if (!playing && position >= count) setPosition(0);
      setPlaying(!playing);
    }}>{playing ? <Pause size={16} aria-hidden="true" /> : <Play size={16} aria-hidden="true" />}</button>
    <label className="workshop-replay-range"><span>Replay · {position} of {count}</span>
      <input type="range" aria-label="Replay position" min={0} max={count} value={position}
        onChange={(event) => { setPlaying(false); setPosition(Number(event.target.value)); }} />
    </label>
    <button type="button" className="button secondary" onClick={() => { setPlaying(false); setPosition(null); }}>Return to live</button>
  </div>;
}

function TaskStage({ task, lowPower, onStateChange }: { task: WorkshopTask; lowPower: boolean; onStateChange: () => void }) {
  const stream = useWorkshopEvents(task.task_id);
  const [role, setRole] = useState<WorkshopRole | null>(null);
  const [position, setPosition] = useState<number | null>(null);
  const [playing, setPlaying] = useState(false);
  const [liveHandoff, setLiveHandoff] = useState<WorkshopHandoff | null>(null);
  const events = stream.events;
  const shown = useMemo(() => position === null ? events : events.slice(0, position), [events, position]);
  const frame = useMemo(() => workshopFrame(shown), [shown]);
  const isReplay = position !== null;
  const latest = events.at(-1);
  const recordedHandoff = frame.handoff;
  const streamStatus = stream.status;

  useEffect(() => {
    if ((streamStatus === 'live' || streamStatus === 'polling') && (latest?.event_type.startsWith('task.') || latest?.event_type.startsWith('agent.waiting_'))) {
      onStateChange();
    }
  }, [latest, onStateChange, streamStatus]);

  useEffect(() => {
    if (!playing || position === null) return;
    if (position >= events.length) {
      setPlaying(false);
      return;
    }
    const timer = setTimeout(() => setPosition(position + 1), 760);
    return () => clearTimeout(timer);
  }, [events.length, playing, position]);

  useEffect(() => {
    setLiveHandoff(null);
    if (!recordedHandoff || isReplay || streamStatus !== 'live') return;
    const remaining = 5_000 - (Date.now() - Date.parse(recordedHandoff.recordedAt));
    if (!Number.isFinite(remaining) || remaining <= 0 || remaining > 10_000) return;
    setLiveHandoff(recordedHandoff);
    const timer = setTimeout(() => setLiveHandoff(null), remaining);
    return () => clearTimeout(timer);
  }, [isReplay, recordedHandoff, streamStatus]);

  const currentReplayEvent = shown.at(-1);
  const handoff = isReplay
    ? (currentReplayEvent?.event_type === 'agent.handoff' ? recordedHandoff : null)
    : liveHandoff;
  const statusText = stream.status === 'live' ? 'Live events'
    : stream.status === 'reconnecting' ? 'Reconnecting'
      : stream.status === 'polling' ? 'Updating periodically'
        : stream.status === 'complete' ? 'History loaded'
        : stream.status === 'connecting' ? 'Connecting' : 'Unavailable';
  const safeToDisplay = stream.status !== 'unavailable';

  return <>
    {safeToDisplay ? <section className="panel workshop-task-strip" aria-label="Selected task">
      <div className="workshop-task-title">
        <Activity size={20} aria-hidden="true" />
        <div><h2>{taskKinds[task.kind]}</h2>
          <p>{task.execution_engine === 'langgraph' ? 'LangGraph workflow' : 'Agent workflow'} · {task.task_id.slice(0, 8)}</p>
        </div>
      </div>
      <div className="workshop-links">
        {isReplay ? null : <StatusPill status={task.status} />}
        {!isReplay && task.customer_reply_pending_review
          ? <span className="status-pill warning"><i aria-hidden="true" />Customer reply awaiting review</span> : null}
        <span className="workshop-stream-state" data-stream={stream.status} role="status"><Radio size={15} aria-hidden="true" />{isReplay ? 'Replay' : statusText}</span>
      </div>
      <TaskLinks task={task} />
      {isReplay
        ? (currentReplayEvent ? <p className="workshop-task-current">Recorded step · {eventDetail(currentReplayEvent) ?? readableStep(currentReplayEvent.event_type)}</p> : null)
        : (task.current_step ? <p className="workshop-task-current">Current step · {readableStep(task.current_step)}</p> : null)}
    </section> : null}
    {stream.error ? <ErrorBanner message={stream.error} retry={stream.retry} /> : null}
    <section aria-label="Live agent workstations" className="workshop-stage-section">
      <div className="workshop-stage-toolbar">
        <h2>Workshop floor</h2>
        {safeToDisplay ? <ReplayControls count={events.length} position={position} playing={playing}
          setPosition={setPosition} setPlaying={setPlaying} /> : null}
      </div>
      <WorkshopFloor stations={safeToDisplay ? frame.stations : {}} handoff={safeToDisplay ? handoff : null}
        selectedRole={role} onSelectRole={setRole} lowPower={lowPower || !safeToDisplay || (!isReplay && stream.status !== 'live')} />
      {safeToDisplay && frame.worker ? <p className="workshop-worker" data-worker-event={frame.worker.event_type}>
        <Factory size={16} aria-hidden="true" /> <strong>Import Worker</strong><span>
          {eventDetail(frame.worker) ?? 'File processing'} · {readableStep(frame.worker.status ?? frame.worker.event_type)}
        </span>
      </p> : null}
    </section>
    {safeToDisplay ? <div className="workshop-details">
      <ExecutionTimeline events={shown} selectedRole={role} />
      <StationInspector role={role} events={shown} clear={() => setRole(null)} />
    </div> : null}
  </>;
}

export default function WorkshopPage() {
  const [params, setParams] = useSearchParams();
  const requested = params.get('task');
  const [scope, setScope] = useState<'all' | 'active'>('all');
  const [idleRole, setIdleRole] = useState<WorkshopRole | null>(null);
  const [lowerMotion, setLowerMotion] = useState(() => localStorage.getItem('specsync.workshop.lowPower') === '1');
  const pager = usePages();
  const list = useRead<WorkshopTaskPage>(route(workshopTasksPath, { scope, cursor: pager.cursor, limit: '25' }));
  const items = list.error ? undefined : list.data?.items;
  const matching = requested ? items?.find((task) => task.task_id === requested) : null;
  const direct = useRead<WorkshopTask>(requested && !matching && resultId(requested) ? `${workshopTasksPath}/${requested}` : null);
  const selected = requested ? matching ?? (direct.error ? null : direct.data) : items?.find((task) => task.status === 'running')
    ?? items?.find((task) => task.status === 'queued') ?? items?.[0];
  const listingRefresh = list.refresh;
  const detailRefresh = direct.refresh;
  const refreshSelected = useCallback(() => {
    listingRefresh();
    detailRefresh();
  }, [listingRefresh, detailRefresh]);

  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) refreshSelected();
    }, 5_000);
    return () => clearInterval(timer);
  }, [refreshSelected]);

  function switchLowPower() {
    const next = !lowerMotion;
    setLowerMotion(next);
    localStorage.setItem('specsync.workshop.lowPower', next ? '1' : '0');
  }

  return <div className="page-stack workflow workshop-page">
    <PageHeading title="Agent Workshop" description="Follow your workflows, inspect agent activity and replay recorded executions."
      actions={<><button type="button" className="button secondary" aria-pressed={lowerMotion} onClick={switchLowPower}>
        <ZapOff size={16} aria-hidden="true" /> Low-power mode
      </button><Link to="/ai" className="button primary">Start a task <ArrowRight size={16} aria-hidden="true" /></Link></>} />
    {list.data && !list.error ? <TaskTotals {...list.data} /> : null}
    <section className="panel workshop-selector" aria-label="Task selection">
      <div className="field"><label htmlFor="workshop-task-scope">Task history</label>
        <select id="workshop-task-scope" value={scope} onChange={(event) => {
          setScope(event.target.value as typeof scope);
          pager.reset();
        }}>
          <option value="all">All my tasks</option><option value="active">Active and waiting</option>
        </select>
      </div>
      <div className="field workshop-task-picker"><label htmlFor="workshop-task-picker">Inspect a task</label>
        <select id="workshop-task-picker" value={selected?.task_id ?? ''} disabled={!items?.length && !selected}
          onChange={(event) => setParams(event.target.value ? { task: event.target.value } : {})}>
          <option value="">Select a task</option>
          {selected && !items?.some((task) => task.task_id === selected.task_id)
            ? <option value={selected.task_id}>{taskKinds[selected.kind]} · {selected.task_id.slice(0, 8)}</option> : null}
          {items?.map((task) => <option value={task.task_id} key={task.task_id}>
            {taskKinds[task.kind]} · {readableStep(task.status)} · {task.task_id.slice(0, 8)}
          </option>)}
        </select>
      </div>
      <Pager page={pager.page} onBack={pager.cursor ? pager.back : undefined}
        onNext={list.data?.next_cursor ? () => pager.next(list.data?.next_cursor ?? '') : undefined} />
    </section>
    {list.error ? <ErrorBanner message="Task history could not be loaded." retry={listingRefresh} /> : null}
    {direct.error || (requested && !resultId(requested))
      ? <ErrorBanner message="This task is unavailable or you do not have access." /> : null}
    {selected ? <TaskStage key={selected.task_id} task={selected} lowPower={lowerMotion} onStateChange={refreshSelected} /> : <>
      <section className="workshop-stage-section" aria-label="Live agent workstations">
        <div className="workshop-stage-toolbar"><h2>Workshop floor</h2></div>
        <WorkshopFloor stations={{}} selectedRole={idleRole} onSelectRole={setIdleRole} lowPower={lowerMotion} />
      </section>
      {idleRole ? <StationInspector role={idleRole} events={[]} clear={() => setIdleRole(null)} /> : null}
      {list.loading || direct.loading ? <Loading>Loading task history…</Loading> : <section className="panel">
        <EmptyState icon={Radio} title="No task in view" detail="Start a task in the AI workspace or select one from your history." />
      </section>}
    </>}
  </div>;
}
