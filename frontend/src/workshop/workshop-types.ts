import type { AgentTaskKind, AgentTaskStatus } from '../workflow/agent-types';

export const workshopTasksPath = '/agent/workshop/tasks';

export interface WorkshopTask {
  task_id: string;
  kind: AgentTaskKind;
  status: AgentTaskStatus;
  execution_engine: 'langgraph' | 'baseline';
  current_step: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
  import_job_id: string | null;
  change_set_id: string | null;
  product_id: string | null;
  customer_reply_pending_review: boolean;
}

export interface WorkshopTaskPage {
  items: WorkshopTask[];
  next_cursor: string | null;
  counts: Partial<Record<AgentTaskStatus, number>>;
  pending_customer_reply_count: number;
}

export type EventOrigin = 'langgraph' | 'baseline' | 'worker';

export interface WorkshopEvent {
  task_id: string;
  sequence: number;
  recorded_at: string;
  event_type: string;
  status: string | null;
  origin: EventOrigin;
  role: string | null;
  target_role: string | null;
  step: string | null;
  tool_name: string | null;
  error_code: string | null;
  operation_id: string | null;
  execution_id: string | null;
}
