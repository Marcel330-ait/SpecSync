import type { Json } from "./types";

export const taskKinds = {
  product_ingestion: "Supplier file review",
  catalog_edit: "Product search or edit",
  sourcing: "Customer sourcing",
  diagnose: "Incident diagnosis",
} as const;

export type AgentTaskKind = keyof typeof taskKinds;
export type AgentTaskStatus = "queued" | "running" | "waiting_for_review" | "waiting_for_input" | "paused" | "succeeded" | "failed" | "cancelled";

export const agentRoles = {
  orchestrator: { title: "Orchestrator", description: "Coordinates the task and delegates each step." },
  document: { title: "Document Intelligence", description: "Reads saved originals and traces findings to sources." },
  catalog: { title: "Catalog Intelligence", description: "Finds products and variants for human confirmation." },
  change: { title: "Change Management", description: "Prepares proposals for the existing approval workflow." },
  sourcing: { title: "Sourcing", description: "Searches the catalog and manages unresolved product requests." },
  communication: { title: "Communication", description: "Handles messages through authorized channels." },
  doctor: { title: "Doctor", description: "Diagnoses incidents and evaluates permitted recovery actions." },
} as const;

export interface AgentTask {
  task_id: string;
  kind: AgentTaskKind;
  goal: string;
  status: AgentTaskStatus;
  execution_engine: "langgraph" | "baseline";
  current_step: string | null;
  source_file_ids: string[];
  result: Record<string, Json> | null;
  error_code: string | null;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
  deadline_at: string | null;
}

export interface AgentExecution {
  execution_id: string;
  step: string;
  role: string;
  status: string;
  attempt: number;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
  trace: Json;
}

export interface AgentTaskDetail extends AgentTask {
  budget: { steps_used: number; model_calls_used: number; tool_calls_used: number; tokens_used: number; cost_micros_used: number };
  executions: AgentExecution[];
}

export function taskIsActive(status: AgentTaskStatus) {
  return status === "queued" || status === "running";
}

export function taskShouldPoll({ kind, execution_engine, status }: AgentTask) {
  return taskIsActive(status) || (kind === "sourcing" && execution_engine === "langgraph" && status === "waiting_for_input");
}

export function taskIsTerminal(status: AgentTaskStatus) {
  return status === "succeeded" || status === "failed" || status === "cancelled";
}

export function resultObject(value: Json | undefined | null): Record<string, Json> | null {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value : null;
}

export function resultRows(value: Json | undefined): Record<string, Json>[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    const row = resultObject(item);
    return row ? [row] : [];
  });
}

export const uuidPattern = "[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}";
const uuid = new RegExp(`^${uuidPattern}$`);

export function resultId(value: Json | undefined) {
  return typeof value === "string" && uuid.test(value) ? value : null;
}
