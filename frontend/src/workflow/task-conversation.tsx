import { ArrowDown } from "lucide-react";
import { useMemo } from "react";

import { agentRoles, type AgentTaskDetail } from "./agent-types";
import { formatDate, Status } from "./shared";
import { words } from "./types";
import { useConversationScroll } from "./use-conversation-scroll";

function conversationItems(task: AgentTaskDetail) {
  const executions = [...task.executions].sort((first, second) =>
    (first.started_at ?? "").localeCompare(second.started_at ?? "") || first.attempt - second.attempt ||
    first.execution_id.localeCompare(second.execution_id),
  );
  const summary = typeof task.result?.summary === "string" ? task.result.summary : null;
  const error = task.error_code ? words(task.error_code) : null;
  const statusDetail = summary || error || (task.current_step ? words(task.current_step) : null);

  return [
    { id: task.task_id, revision: task.goal, title: "Your request", body: task.goal, at: task.created_at, status: null },
    ...executions.map((execution) => ({
      id: execution.execution_id,
      revision: [execution.status, execution.error_code].join("|"),
      title: agentRoles[execution.role as keyof typeof agentRoles]?.title ?? words(execution.role),
      body: execution.error_code ? `${words(execution.step)} · ${words(execution.error_code)}` : words(execution.step),
      at: execution.finished_at ?? execution.started_at,
      status: execution.status,
    })),
    { id: "task-status", revision: [task.status, statusDetail].join("|"), title: "Task status", body: statusDetail,
      at: task.updated_at, status: task.status },
  ];
}

export function TaskConversation({ task }: { task: AgentTaskDetail }) {
  const items = useMemo(() => conversationItems(task), [task]);
  const scroll = useConversationScroll(items);

  return <div className="ai-conversation">
    <div className="wf-section-heading"><h3 id="agent-conversation-heading">Conversation</h3></div>
    <div className="ai-conversation-scroll" ref={scroll.viewport} onScroll={scroll.handleScroll}
      role="region" aria-labelledby="agent-conversation-heading" tabIndex={0}>
      <ol className="ai-conversation-messages" ref={scroll.content}>
        {items.map((item) => <li className={item.status ? undefined : "ai-message-request"} key={item.id} data-conversation-id={item.id}>
          <div className="ai-message">
            <div className="ai-message-meta"><strong>{item.title}</strong>
              {item.at ? <time dateTime={item.at}>{formatDate(item.at)}</time> : null}
              {item.status ? <Status value={item.status} /> : null}
            </div>
            {item.body ? <p>{item.body}</p> : null}
          </div>
        </li>)}
      </ol>
    </div>
    <div className="ai-conversation-controls">
      <span aria-live="polite">{scroll.unreadCount ? `${scroll.unreadCount} unread ${scroll.unreadCount === 1 ? "update" : "updates"}` : ""}</span>
      {scroll.showJump ? <button type="button" className="button secondary" onClick={() => {
        scroll.jumpToLatest();
        scroll.viewport.current?.focus({ preventScroll: true });
      }}><ArrowDown size={15} aria-hidden="true" /> Jump to latest</button> : null}
    </div>
  </div>;
}
