"""Role-scoped node execution and payload-free trace metadata."""

from collections.abc import Callable
from dataclasses import replace
from functools import wraps
from time import monotonic
from uuid import uuid4

from langgraph.errors import GraphInterrupt

from .contracts import AgentContext, AgentFault


def trace_node[S: dict](
    ctx: AgentContext,
    role: str,
    name: str,
    execute: Callable[[AgentContext, S], dict],
    *,
    handoff_to: str | None = None,
) -> Callable[[S], dict]:
    def run(state: S) -> dict:
        initial = monotonic()
        event = {"kind": "node", "role": role, "name": name, "status": "succeeded"}
        scoped = replace(ctx, role=role, event_origin="langgraph", event_step=name)
        operation_id = uuid4()
        scoped.report("agent.started", "running", operation_id=operation_id)
        try:
            return execute(scoped, state)
        except GraphInterrupt:
            event["status"] = "interrupted"
            raise
        except AgentFault as exc:
            event.update(status="failed", error_code=exc.code)
            raise
        except Exception:
            event.update(status="failed", error_code="graph_node_failed")
            raise
        finally:
            event["latency_ms"] = round((monotonic() - initial) * 1000)
            ctx.traces.append(event)
            scoped.report(
                {
                    "succeeded": "agent.completed",
                    "failed": "agent.failed",
                    "interrupted": "agent.interrupted",
                }[event["status"]],
                event["status"],
                operation_id=operation_id,
                error_code=event.get("error_code"),
            )
            if handoff_to and event["status"] == "succeeded":
                scoped.report("agent.handoff", "assigned", target_role=handoff_to)

    return run


def trace_route[S: dict, Route](
    ctx: AgentContext, role: str, name: str, choose: Callable[[S], Route], node_roles: dict[str, str]
) -> Callable[[S], Route]:
    """Record the selected cross-role edge without modifying the graph topology."""
    scoped = replace(ctx, role=role, event_origin="langgraph", event_step=name)

    @wraps(choose)
    def route(state: S) -> Route:
        selected = choose(state)
        target = node_roles.get(selected) if isinstance(selected, str) else None
        if target and target != role:
            scoped.report("agent.handoff", "assigned", target_role=target)
        return selected

    return route
