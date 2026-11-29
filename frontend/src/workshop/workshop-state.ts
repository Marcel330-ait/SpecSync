import type { StationStatus, WorkshopHandoff, WorkshopRole, WorkshopStation } from './workshop-floor';
import type { WorkshopEvent } from './workshop-types';

const roles: readonly WorkshopRole[] = [
  'orchestrator', 'document', 'catalog', 'change', 'sourcing', 'communication', 'doctor',
];

export function workshopRole(value: string | null): WorkshopRole | null {
  return roles.find((role) => role === value) ?? null;
}

const stationStates: Record<string, StationStatus> = {
  'agent.assigned': 'assigned',
  'agent.started': 'working',
  'agent.completed': 'completed',
  'agent.interrupted': 'paused',
  'agent.failed': 'failed',
  'agent.waiting_human': 'waiting_human',
  'agent.waiting_external': 'waiting_external',
  'agent.retrying': 'retrying',
  'task.paused': 'paused',
  'task.cancelled': 'cancelled',
};

const taskBarriers = new Set(['task.paused', 'task.cancelled', 'task.failed', 'task.completed']);

export function readableStep(value: string) {
  const label = value.replace(/[_.-]+/g, ' ');
  return label.charAt(0).toUpperCase() + label.slice(1);
}

export function eventDetail(event: WorkshopEvent) {
  return event.tool_name ? readableStep(event.tool_name)
    : event.step ? readableStep(event.step) : null;
}

type HandoffRecord = WorkshopHandoff & { recordedAt: string };
type ActiveOperation = { event: WorkshopEvent; type: 'agent' | 'tool' | 'model'; state: StationStatus };

export function workshopFrame(events: readonly WorkshopEvent[], through = events.length) {
  const stations: Partial<Record<WorkshopRole, WorkshopStation>> = {};
  const active = new Map<string, ActiveOperation>();
  let handoff: HandoffRecord | null = null;
  let worker: WorkshopEvent | null = null;

  for (const event of events.slice(0, through)) {
    const role = workshopRole(event.role);
    const target = workshopRole(event.target_role);
    const detail = eventDetail(event);
    if (event.event_type.startsWith('worker.')) worker = event;
    if (event.event_type === 'agent.handoff' && role && target && role !== target) {
      handoff = { id: String(event.sequence), from: role, to: target, recordedAt: event.recorded_at };
      stations[target] = { status: 'assigned', detail };
    }
    if (role) {
      const stationStatus = stationStates[event.event_type];
      const waitingOnSupplier = stationStatus === 'waiting_external'
        && (role === 'sourcing' || role === 'communication');
      if (stationStatus) stations[role] = { status: waitingOnSupplier ? 'waiting_supplier' : stationStatus, detail };

      const [type, action] = event.event_type.split('.', 2);
      if (type === 'agent' || type === 'tool' || type === 'model') {
        const key = `${type}:${event.operation_id ?? event.execution_id ?? `${role}:${event.tool_name ?? event.step ?? ''}`}`;
        if (action === 'started') {
          active.set(key, { event, type, state: type === 'model' ? 'waiting_model' : 'working' });
        } else if (action === 'completed' || action === 'failed' || action === 'interrupted') {
          active.delete(key);
        }
      }
      if (stationStatus?.startsWith('waiting_') || stationStatus === 'retrying') {
        for (const [key, operation] of active) {
          if (operation.event.role === role) active.delete(key);
        }
      }
    }

    const executionId = event.execution_id;
    // A lease interruption closes every operation in that execution, including graph nodes.
    if (event.event_type === 'agent.interrupted' && executionId !== null && event.operation_id === executionId) {
      for (const [key, operation] of active) {
        if (operation.event.execution_id !== executionId) continue;
        active.delete(key);
        const activeRole = workshopRole(operation.event.role);
        if (activeRole) stations[activeRole] = { status: 'paused', detail: eventDetail(operation.event) };
      }
    }

    if (taskBarriers.has(event.event_type)) {
      const barrierStatus = stationStates[event.event_type] ?? (event.event_type === 'task.failed' ? 'failed' : 'completed');
      for (const role of roles) {
        const station = stations[role];
        if (station && !['idle', 'completed', 'failed', 'cancelled'].includes(station.status)) {
          stations[role] = { ...station, status: barrierStatus };
        }
      }
      for (const operation of active.values()) {
        const activeRole = workshopRole(operation.event.role);
        if (activeRole) stations[activeRole] = { status: barrierStatus, detail: eventDetail(operation.event) };
      }
      active.clear();
    }
  }

  const priority = { agent: 1, model: 2, tool: 3 } as const;
  const activeByRole: Partial<Record<WorkshopRole, ActiveOperation>> = {};
  for (const operation of active.values()) {
    const role = workshopRole(operation.event.role);
    if (!role) continue;
    const current = activeByRole[role];
    if (!current || priority[operation.type] >= priority[current.type]) activeByRole[role] = operation;
  }
  for (const role of roles) {
    const operation = activeByRole[role];
    if (operation) stations[role] = { status: operation.state, detail: eventDetail(operation.event) };
  }

  return { stations, handoff, worker };
}
