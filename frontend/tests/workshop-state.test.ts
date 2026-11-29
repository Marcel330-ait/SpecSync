import assert from 'node:assert/strict';
import test from 'node:test';
import { workshopFrame } from '../src/workshop/workshop-state.ts';
import type { WorkshopEvent } from '../src/workshop/workshop-types.ts';

const event = (sequence: number, event_type: string, role: string | null, fields: Partial<WorkshopEvent> = {}): WorkshopEvent => ({
  task_id: 'task', sequence, recorded_at: '2026-11-18T20:00:00Z', event_type, status: null, role, origin: 'langgraph',
  target_role: null, step: null, tool_name: null, error_code: null, operation_id: null, execution_id: null, ...fields,
});

test('keeps a parallel agent active until its final operation closes and supports replay', () => {
  const events = [
    event(1, 'agent.started', 'sourcing', { operation_id: 'a' }),
    event(2, 'agent.started', 'sourcing', { operation_id: 'b' }),
    event(3, 'agent.completed', 'sourcing', { operation_id: 'a' }),
    event(4, 'agent.completed', 'sourcing', { operation_id: 'b' }),
    event(5, 'agent.handoff', 'sourcing', { target_role: 'communication' }),
  ];
  assert.equal(workshopFrame(events, 3).stations.sourcing?.status, 'working');
  assert.equal(workshopFrame(events).stations.sourcing?.status, 'completed');
  assert.equal(workshopFrame(events).stations.communication?.status, 'assigned');
  assert.equal(workshopFrame(events).handoff?.to, 'communication');
  assert.equal(workshopFrame(events, 3).handoff, null);
});

test('shows model and human waits, identifies Worker processing, and stops abandoned activity', () => {
  const events = [
    event(1, 'agent.started', 'change', { operation_id: 'a' }),
    event(2, 'model.started', 'change', { operation_id: 'model' }),
    event(3, 'worker.started', null, { origin: 'worker', step: 'import_extraction' }),
    event(4, 'model.completed', 'change', { operation_id: 'model' }),
    event(5, 'agent.waiting_human', 'change'),
    event(6, 'agent.started', 'catalog', { operation_id: 'b' }),
    event(7, 'task.cancelled', null),
  ];
  assert.equal(workshopFrame(events, 3).stations.change?.status, 'waiting_model');
  assert.equal(workshopFrame(events, 3).stations.document, undefined);
  assert.equal(workshopFrame(events, 3).worker?.step, 'import_extraction');
  assert.equal(workshopFrame(events, 5).stations.change?.status, 'waiting_human');
  assert.equal(workshopFrame(events).stations.catalog?.status, 'cancelled');
  assert.equal(workshopFrame(events).stations.change?.status, 'cancelled');
});


test('closes child operations of an interrupted Worker execution and preserves other operations', () => {
  const events = [
    event(1, 'agent.started', 'sourcing', { execution_id: 'old', operation_id: 'supplier-a', step: 'supplier' }),
    event(2, 'agent.started', 'sourcing', { execution_id: 'old', operation_id: 'supplier-b', step: 'supplier' }),
    event(3, 'model.started', 'document', { execution_id: 'old', operation_id: 'ocr-model' }),
    event(4, 'tool.started', 'communication', { execution_id: 'old', operation_id: 'old-tool' }),
    event(5, 'tool.started', 'communication', { execution_id: 'new', operation_id: 'new-tool', tool_name: 'new_tool' }),
    event(6, 'agent.interrupted', 'sourcing', { execution_id: 'old', operation_id: 'supplier-a' }),
    event(7, 'agent.interrupted', 'orchestrator', {
      origin: 'worker', execution_id: 'old', operation_id: 'old', error_code: 'agent_lease_expired',
    }),
    event(8, 'agent.started', 'sourcing', { execution_id: 'new', operation_id: 'supplier-c', step: 'supplier' }),
  ];

  assert.equal(workshopFrame(events, 6).stations.sourcing?.status, 'working');
  assert.equal(workshopFrame(events, 6).stations.document?.status, 'waiting_model');

  const interrupted = workshopFrame(events, 7).stations;
  assert.equal(interrupted.orchestrator?.status, 'paused');
  assert.equal(interrupted.sourcing?.status, 'paused');
  assert.equal(interrupted.document?.status, 'paused');
  assert.deepEqual(interrupted.communication, { status: 'working', detail: 'New tool' });
  assert.equal(workshopFrame(events).stations.sourcing?.status, 'working');
});
