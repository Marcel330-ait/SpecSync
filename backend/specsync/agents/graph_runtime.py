"""Run a LangGraph planning workflow on tenant- and task-scoped checkpoints.

Graph nodes may compute and read through allowlisted tools. The caller keeps
business writes in the worker's separately fenced SQLAlchemy checkpoint.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import blake2b
from typing import Any

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.errors import GraphRecursionError
from langgraph.graph import StateGraph
from langgraph.types import Command, StateSnapshot
from langsmith import tracing_context
from psycopg.rows import dict_row
from sqlalchemy.orm import Session

from .contracts import AgentContext, AgentFault

GRAPH_RECURSION_LIMIT = 32


@dataclass(frozen=True)
class GraphProgress:
    values: dict[str, Any]
    interrupts: list[dict[str, Any]]
    next_nodes: tuple[str, ...]
    checkpoint_id: str | None


def _lock_key(name: str) -> int:
    return int.from_bytes(blake2b(f"specsync-langgraph:{name}".encode(), digest_size=8).digest(), "big", signed=True)


@contextmanager
def _graph_lock(connection: psycopg.Connection, name: str, *, wait: bool = False) -> Iterator[None]:
    key = _lock_key(name)
    if wait:
        connection.execute("SELECT pg_advisory_lock(%s)", (key,))
    elif not connection.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (key,)).fetchone()["acquired"]:
        raise AgentFault("agent_graph_busy", retryable=True)
    try:
        yield
    finally:
        # Closing the connection also releases the session lock if storage failed.
        with suppress(psycopg.Error):
            connection.execute("SELECT pg_advisory_unlock(%s)", (key,))


def _set_up(connection: psycopg.Connection, saver: PostgresSaver) -> None:
    # The vendor migrations include concurrent indexes and require autocommit.
    # Serialize version lookup and setup across worker processes using its own session lock.
    with _graph_lock(connection, "schema-setup", wait=True):
        exists = connection.execute("SELECT to_regclass('specsync_graph.checkpoint_migrations') AS name").fetchone()
        version = (
            connection.execute("SELECT v FROM checkpoint_migrations ORDER BY v DESC LIMIT 1").fetchone()
            if exists["name"] is not None
            else None
        )
        if version is None or version["v"] < len(saver.MIGRATIONS) - 1:
            saver.setup()


def _connection(db: Session) -> psycopg.Connection:
    url = db.get_bind().url.set(drivername="postgresql").render_as_string(hide_password=False)
    return psycopg.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=5)


def initialize_checkpoints(db: Session) -> None:
    """Apply vendor migrations before opening the caller's domain transaction."""
    try:
        with _connection(db) as connection:
            connection.execute("SET search_path TO specsync_graph, pg_catalog")
            connection.execute("SET lock_timeout TO '5s'")
            _set_up(connection, PostgresSaver(connection))
    except psycopg.Error:
        raise AgentFault("agent_graph_storage_unavailable", retryable=True) from None


def _check_current_lease(connection: psycopg.Connection, ctx: AgentContext) -> None:
    current = connection.execute(
        """
        SELECT 1 FROM public.agent_tasks AS task
        JOIN public.company_members AS member
          ON member.company_id = task.company_id AND member.user_id = task.requested_by
        WHERE task.company_id = %s AND task.task_id = %s AND task.requested_by = %s
          AND task.lease_token = %s AND task.status = 'running'
          AND task.lease_expires_at > clock_timestamp() AND task.deadline_at > clock_timestamp()
          AND member.status = 'active' AND member.role = %s
        """,
        (ctx.actor.company_id, ctx.task.task_id, ctx.actor.user_id, ctx.task.lease_token, ctx.actor.role),
    ).fetchone()
    if current is None:
        raise AgentFault("agent_graph_lease_lost", retryable=True)


def _checkpoint_id(snapshot: StateSnapshot) -> str | None:
    return snapshot.config.get("configurable", {}).get("checkpoint_id")


def advance(
    ctx: AgentContext,
    workflow: str,
    build: Callable[[AgentContext], StateGraph],
    initial: dict[str, Any],
    resume: dict[str, Any] | None = None,
) -> GraphProgress:
    """Run until the graph pauses or terminates and consume at most one fresh resume."""
    thread = f"{ctx.actor.company_id}:{ctx.task.task_id}:{workflow}"
    try:
        with _connection(ctx.db) as connection, tracing_context(enabled=False):
            connection.execute("SET search_path TO specsync_graph, pg_catalog")
            saver = PostgresSaver(connection, serde=JsonPlusSerializer(allowed_msgpack_modules=None))
            with _graph_lock(connection, thread):
                _check_current_lease(connection, ctx)
                graph = build(ctx).compile(checkpointer=saver)
                config = {"configurable": {"thread_id": thread}, "recursion_limit": GRAPH_RECURSION_LIMIT}
                snapshot = graph.get_state(config)
                if _checkpoint_id(snapshot) is None:
                    graph.invoke(initial, config, durability="sync")
                    snapshot = graph.get_state(config)
                elif snapshot.next and not snapshot.interrupts:
                    graph.invoke(None, config, durability="sync")
                    snapshot = graph.get_state(config)

                if (
                    snapshot.interrupts
                    and resume is not None
                    and resume["sequence"] > snapshot.values.get("last_resume_seq", 0)
                ):
                    if len(snapshot.interrupts) != 1:
                        raise AgentFault("agent_graph_resume_ambiguous")
                    _check_current_lease(connection, ctx)
                    graph.invoke(Command(resume=resume), config, durability="sync")
                    snapshot = graph.get_state(config)

                interrupts = [item.value for item in snapshot.interrupts]
                if any(not isinstance(item, dict) for item in interrupts) or not isinstance(snapshot.values, dict):
                    raise AgentFault("agent_graph_state_invalid")
                return GraphProgress(dict(snapshot.values), interrupts, snapshot.next, _checkpoint_id(snapshot))
    except psycopg.Error:
        raise AgentFault("agent_graph_storage_unavailable", retryable=True) from None
    except GraphRecursionError:
        raise AgentFault("agent_graph_step_limit") from None
