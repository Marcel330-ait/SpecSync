"""Authorized, replayable workshop views over recorded agent execution events."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..auth import Actor, CurrentActor, authenticated_actor, bearer
from ..common import ApiError, DbSession
from ..models import AgentTask, AgentWorkshopEvent
from .api import TaskEngine, TaskKind, TaskStatus, _own_task, _task_query
from .runtime import ACTIVE_TASK_STATES

router = APIRouter(prefix="/agent/workshop", tags=["Agent Workshop"])
MAX_SEQUENCE = 2**53 - 1
STREAM_BATCH_SIZE = 100
STREAM_POLL_SECONDS = 0.75
STREAM_HEARTBEAT_SECONDS = 10
STREAM_MAX_SECONDS = 45

StreamCredentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


class WorkshopTask(BaseModel):
    task_id: UUID
    kind: TaskKind
    status: TaskStatus
    execution_engine: TaskEngine
    current_step: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    import_job_id: UUID | None
    change_set_id: UUID | None
    product_id: UUID | None
    customer_reply_pending_review: bool


class WorkshopTaskPage(BaseModel):
    items: list[WorkshopTask]
    next_cursor: UUID | None
    counts: dict[TaskStatus, int]
    pending_customer_reply_count: int


class WorkshopEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    task_id: UUID
    sequence: int
    recorded_at: datetime
    event_type: str
    status: str
    origin: Literal["langgraph", "baseline", "worker"]
    role: str | None
    target_role: str | None
    step: str | None
    tool_name: str | None
    error_code: str | None
    operation_id: UUID | None
    execution_id: UUID | None


class WorkshopEventPage(BaseModel):
    items: list[WorkshopEvent]
    next_after: int
    has_more: bool


def _parse_id(value: object) -> UUID | None:
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _linked_id(task: AgentTask, key: str) -> UUID | None:
    return _parse_id((task.result_payload or {}).get(key) or task.input_payload.get(key))


def _linked_product(task: AgentTask) -> UUID | None:
    explicit = _linked_id(task, "product_id")
    if explicit is not None:
        return explicit
    lookup = (task.result_payload or {}).get("lookup")
    if not isinstance(lookup, dict) or lookup.get("next_cursor") or not isinstance(lookup.get("items"), list):
        return None
    ids = {_parse_id(row.get("product_id")) for row in lookup["items"] if isinstance(row, dict)}
    return next(iter(ids)) if len(ids) == 1 else None


def _task_view(task: AgentTask) -> WorkshopTask:
    return WorkshopTask(
        task_id=task.task_id,
        kind=task.task_kind,
        status=task.status,
        execution_engine=task.input_payload.get("_execution_engine", "baseline"),
        current_step=task.current_step,
        created_at=task.created_at,
        updated_at=task.updated_at,
        finished_at=task.finished_at,
        import_job_id=_linked_id(task, "import_job_id"),
        change_set_id=_linked_id(task, "change_set_id"),
        product_id=_linked_product(task),
        customer_reply_pending_review=(
            task.task_kind == "sourcing"
            and task.status == "succeeded"
            and (task.result_payload or {}).get("customer_reply_status") == "pending_review"
        ),
    )


@router.get("/tasks", response_model=WorkshopTaskPage, operation_id="listWorkshopTasks")
def list_workshop_tasks(
    response: Response,
    db: DbSession,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: UUID | None = None,
    scope: Literal["all", "active"] = "all",
) -> WorkshopTaskPage:
    response.headers["Cache-Control"] = "private, no-store"
    visible = _task_query(actor)
    pending_reply = and_(
        AgentTask.task_kind == "sourcing",
        AgentTask.status == "succeeded",
        AgentTask.result_payload["customer_reply_status"].astext == "pending_review",
    )
    totals = db.execute(
        visible.with_only_columns(AgentTask.status, func.count(), func.count().filter(pending_reply)).group_by(
            AgentTask.status
        )
    ).all()
    query = visible
    if scope == "active":
        query = query.where(or_(AgentTask.status.in_(ACTIVE_TASK_STATES), pending_reply))
    if cursor is not None:
        position = _own_task(db, actor, cursor)
        query = query.where(tuple_(AgentTask.created_at, AgentTask.task_id) < (position.created_at, position.task_id))
    tasks = db.scalars(query.order_by(AgentTask.created_at.desc(), AgentTask.task_id.desc()).limit(limit + 1)).all()
    return WorkshopTaskPage(
        items=[_task_view(task) for task in tasks[:limit]],
        next_cursor=tasks[limit - 1].task_id if len(tasks) > limit else None,
        counts={status: count for status, count, _ in totals},
        pending_customer_reply_count=sum(reply_count for _, _, reply_count in totals),
    )


@router.get("/tasks/{task_id}", response_model=WorkshopTask, operation_id="getWorkshopTask")
def get_workshop_task(task_id: UUID, response: Response, db: DbSession, actor: CurrentActor) -> WorkshopTask:
    response.headers["Cache-Control"] = "private, no-store"
    return _task_view(_own_task(db, actor, task_id))


def _require_task(db: Session, actor: Actor, task_id: UUID) -> None:
    query = _task_query(actor).with_only_columns(AgentTask.task_id).where(AgentTask.task_id == task_id)
    if db.scalar(query) is None:
        raise ApiError(404, "agent_task_not_found", "Agent task was not found")


def _event_rows(db: Session, actor: Actor, task_id: UUID, after: int, limit: int) -> list[WorkshopEvent]:
    rows = db.scalars(
        select(AgentWorkshopEvent)
        .where(
            AgentWorkshopEvent.company_id == actor.company_id,
            AgentWorkshopEvent.task_id == task_id,
            AgentWorkshopEvent.sequence > after,
        )
        .order_by(AgentWorkshopEvent.sequence)
        .limit(limit)
    )
    return [WorkshopEvent.model_validate(row) for row in rows]


@router.get("/tasks/{task_id}/events", response_model=WorkshopEventPage, operation_id="listWorkshopEvents")
def list_workshop_events(
    task_id: UUID,
    response: Response,
    db: DbSession,
    actor: CurrentActor,
    after: Annotated[int, Query(ge=0, le=MAX_SEQUENCE)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> WorkshopEventPage:
    response.headers["Cache-Control"] = "private, no-store"
    _require_task(db, actor, task_id)
    rows = _event_rows(db, actor, task_id, after, limit + 1)
    items = rows[:limit]
    return WorkshopEventPage(items=items, next_after=items[-1].sequence if items else after, has_more=len(rows) > limit)


def _live_batch(
    request: Request, credentials: HTTPAuthorizationCredentials | None, task_id: UUID, after: int
) -> list[WorkshopEvent]:
    # Authentication takes a shared membership lock. Release it before sending any bytes
    # so one open connection cannot hold up role changes or occupy a database pool slot.
    with request.app.state.session_factory() as db:
        actor = authenticated_actor(request, db, credentials)
        _require_task(db, actor, task_id)
        return _event_rows(db, actor, task_id, after, STREAM_BATCH_SIZE)


async def _watch(
    request: Request, credentials: HTTPAuthorizationCredentials | None, task_id: UUID, after: int
) -> AsyncIterator[str]:
    yield "retry: 1500\n\n"
    deadline = monotonic() + STREAM_MAX_SECONDS
    heartbeat = monotonic() + STREAM_HEARTBEAT_SECONDS
    while not await request.is_disconnected():
        try:
            events = await run_in_threadpool(_live_batch, request, credentials, task_id, after)
        except ApiError as error:
            if error.status < 500:
                payload = json.dumps({"status": error.status, "code": error.code})
                yield f"event: access-revoked\ndata: {payload}\n\n"
            return
        except OperationalError:
            # The reconnect request receives the standard database error while unavailable.
            return
        for event in events:
            after = event.sequence
            yield f"id: {after}\nevent: workshop\ndata: {event.model_dump_json()}\n\n"
        now = monotonic()
        if now >= deadline:
            return
        if events:
            heartbeat = now + STREAM_HEARTBEAT_SECONDS
        elif now >= heartbeat:
            yield ": heartbeat\n\n"
            heartbeat = now + STREAM_HEARTBEAT_SECONDS
        if len(events) < STREAM_BATCH_SIZE:
            await asyncio.sleep(min(STREAM_POLL_SECONDS, max(deadline - now, 0)))


@router.get(
    "/tasks/{task_id}/stream",
    response_class=StreamingResponse,
    operation_id="streamWorkshopEvents",
    responses={200: {"description": "Ordered execution events", "content": {"text/event-stream": {}}}},
)
def stream_workshop_events(
    task_id: UUID,
    request: Request,
    db: DbSession,
    actor: CurrentActor,
    credentials: StreamCredentials,
    after: Annotated[int, Query(ge=0, le=MAX_SEQUENCE)] = 0,
    last_event_id: Annotated[int | None, Header(alias="Last-Event-ID", ge=0, le=MAX_SEQUENCE)] = None,
) -> StreamingResponse:
    _require_task(db, actor, task_id)
    db.rollback()
    return StreamingResponse(
        _watch(request, credentials, task_id, last_event_id if last_event_id is not None else after),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no"},
    )
