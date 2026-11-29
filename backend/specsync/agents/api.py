"""Authenticated task submission and operator controls for the Agent Workspace."""

import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from ..auth import Actor, CurrentActor
from ..common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from ..ingestion import persist_import_upload
from ..models import AgentExecution, AgentTask, ImportJob, SourceFile
from ..upload import MAX_GOAL_LENGTH, TASK_UPLOAD_OPENAPI, ImportUpload, read_task_upload
from .runtime import ACTIVE_TASK_STATES, WAITING_TASK_STATES, clock, interrupt_task, record_graph_resume
from .workflows import validate_task
from .workshop_events import WorkshopObservation, record_workshop_event

router = APIRouter(prefix="/agent/tasks", tags=["Agents"])
MAX_INPUT_BYTES = 64 * 1024
DETAIL_EXECUTIONS = 60
TaskKind = Literal["product_ingestion", "catalog_edit", "sourcing", "diagnose"]
TaskStatus = Literal[
    "queued", "running", "waiting_for_review", "waiting_for_input", "paused", "succeeded", "failed", "cancelled"
]
TaskAction = Literal["pause", "resume", "cancel"]
TaskEngine = Literal["baseline", "langgraph"]
GRAPH_DEFAULT_KINDS = frozenset({"catalog_edit", "sourcing"})
REQUESTED_FIELDS = {
    "name": re.compile(r"\b(?:product|style) names?\b|品名|商品名称|款式名称", re.IGNORECASE),
    "supplier_code": re.compile(r"\b(?:supplier codes?|article numbers?)\b|货号|款号", re.IGNORECASE),
    "color_label": re.compile(r"\bcolo[u]?r(?:way)?s?\b|颜色|色号|配色", re.IGNORECASE),
    "material_details": re.compile(r"\b(?:fabrics?|materials?|composition)\b|面料|材质|成分", re.IGNORECASE),
    "skus": re.compile(r"\b(?:skus?|sizes?)\b|尺码|尺寸", re.IGNORECASE),
}


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: TaskKind
    goal: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_GOAL_LENGTH)]
    source_file_ids: list[UUID] = Field(default_factory=list, max_length=20)
    input: dict[str, Any] = Field(default_factory=dict)
    execution_engine: TaskEngine | None = None


class TaskResume(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: dict[str, Any] | None = None


class TaskSummary(BaseModel):
    task_id: UUID
    kind: TaskKind
    goal: str
    status: TaskStatus
    execution_engine: TaskEngine = "baseline"
    current_step: str | None
    source_file_ids: list[UUID]
    result: dict[str, Any]
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None
    deadline_at: datetime


class TaskList(BaseModel):
    items: list[TaskSummary]
    next_cursor: UUID | None


class TaskBudget(BaseModel):
    steps_used: int
    model_calls_used: int
    tool_calls_used: int
    tokens_used: int
    cost_micros_used: int


class ExecutionView(BaseModel):
    execution_id: UUID
    step: str
    role: str
    status: Literal["running", "succeeded", "failed", "interrupted"]
    attempt: int
    started_at: datetime
    finished_at: datetime | None
    error_code: str | None
    trace: list[dict[str, Any]]


class TaskView(TaskSummary):
    budget: TaskBudget
    executions: list[ExecutionView]


class FileTaskCreated(BaseModel):
    task_id: UUID
    job_id: UUID
    file_id: UUID
    status: Literal["queued"]


def _task_query(actor: Actor):
    from .business import gmail_pilot_directory
    from .public_sourcing import PUBLIC_AGENT_INPUT

    query = select(AgentTask).where(
        AgentTask.company_id == actor.company_id,
        AgentTask.requested_by == actor.user_id,
        AgentTask.task_kind != "legacy",
    )
    if actor.role != "owner":
        query = query.where(AgentTask.task_kind != "diagnose")
    if gmail_pilot_directory(actor) is None:
        query = query.where(~AgentTask.input_payload.has_key(PUBLIC_AGENT_INPUT))  # noqa: W601 - PostgreSQL JSONB ?
    return query


def _own_task(db: Session, actor: Actor, task_id: UUID, *, lock: bool = False) -> AgentTask:
    query = _task_query(actor).where(AgentTask.task_id == task_id)
    if lock:
        query = query.with_for_update()
    task = db.scalar(query)
    if task is None:
        raise ApiError(404, "agent_task_not_found", "Agent task was not found")
    return task


def _summary(task: AgentTask) -> dict[str, Any]:
    return {
        "task_id": task.task_id,
        "kind": task.task_kind,
        "goal": task.task_goal,
        "status": task.status,
        "execution_engine": task.input_payload.get("_execution_engine", "baseline"),
        "current_step": task.current_step,
        "source_file_ids": task.source_file_ids,
        "result": {key: value for key, value in (task.result_payload or {}).items() if not key.startswith("_")},
        "error_code": task.error_code,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "finished_at": task.finished_at,
        "deadline_at": task.deadline_at,
    }


def _detail(db: Session, task: AgentTask) -> dict[str, Any]:
    executions = db.scalars(
        select(AgentExecution)
        .where(AgentExecution.company_id == task.company_id, AgentExecution.task_id == task.task_id)
        .order_by(AgentExecution.started_at.desc(), AgentExecution.execution_id.desc())
        .limit(DETAIL_EXECUTIONS)
    )
    return {
        **_summary(task),
        "budget": {
            "steps_used": task.steps_used,
            "model_calls_used": task.model_calls_used,
            "tool_calls_used": task.tool_calls_used,
            "tokens_used": task.tokens_used,
            "cost_micros_used": task.cost_micros_used,
        },
        "executions": [
            {
                "execution_id": row.execution_id,
                "step": row.step,
                "role": row.role,
                "status": row.status,
                "attempt": row.attempt,
                "started_at": row.started_at,
                "finished_at": row.finished_at,
                "error_code": row.error_code,
                "trace": row.trace_payload,
            }
            for row in executions
        ],
    }


def _check_payload(payload: dict[str, Any]) -> None:
    try:
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError) as error:
        raise ApiError(422, "invalid_agent_input", "Agent input must be valid JSON") from error
    if len(data) > MAX_INPUT_BYTES or b"\\u0000" in data:
        raise ApiError(422, "invalid_agent_input", "Agent input exceeds its text or size limit")


def _check_sources(db: Session, actor: Actor, ids: list[UUID]) -> None:
    if len(ids) != len(set(ids)):
        raise ApiError(422, "invalid_source_files", "Source file IDs must be unique")
    if ids:
        available = set(
            db.scalars(
                select(SourceFile.file_id).where(
                    SourceFile.company_id == actor.company_id,
                    SourceFile.state == "available",
                    SourceFile.file_id.in_(ids),
                )
            )
        )
        if available != set(ids):
            raise ApiError(404, "source_not_found", "One or more source files were not found")


def _insert_task(
    db: Session,
    actor: Actor,
    body: TaskCreate,
    engine: TaskEngine,
    *,
    result: dict[str, Any] | None = None,
    allow_gmail: bool = False,
) -> AgentTask:
    _check_sources(db, actor, body.source_file_ids)
    normalized = validate_task(db, actor, body.kind, body.input, body.source_file_ids, allow_gmail=allow_gmail)
    inputs = {**(body.input if normalized is None else normalized), "_execution_engine": engine}
    if engine == "langgraph":
        inputs["_graph_resume_seq"] = 0
    task = AgentTask(
        task_id=uuid4(),
        company_id=actor.company_id,
        requested_by=actor.user_id,
        task_kind=body.kind,
        task_goal=body.goal,
        source_file_ids=body.source_file_ids,
        input_payload=inputs,
        result_payload=result,
        current_step="plan",
    )
    db.add(task)
    db.flush()
    record_workshop_event(db, task, WorkshopObservation("task.created", "queued", step=task.current_step))
    audit(
        db,
        actor,
        "agent.task_created",
        "agent_task",
        task.task_id,
        after={"kind": body.kind, "status": task.status, "execution_engine": engine},
    )
    return task


@router.post("", response_model=TaskView, status_code=202, operation_id="createAgentTask")
def create_task(body: TaskCreate, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict[str, Any]:
    if body.kind == "diagnose" and actor.role != "owner":
        raise ApiError(403, "agent_diagnose_forbidden", "Company owner permission is required")
    _check_payload(body.input)
    if "\x00" in body.goal:
        raise ApiError(422, "invalid_agent_input", "The task goal contains an invalid character")
    if body.execution_engine == "langgraph" and body.kind not in GRAPH_DEFAULT_KINDS:
        raise ApiError(422, "agent_engine_unavailable", "This workflow does not support the requested execution engine")
    engine = body.execution_engine or ("langgraph" if body.kind in GRAPH_DEFAULT_KINDS else "baseline")

    def create() -> dict[str, Any]:
        return _detail(db, _insert_task(db, actor, body, engine))

    # Preserve the request hash for clients replaying an old request without an engine.
    request = body.model_dump(mode="json", exclude={"execution_engine"} if body.execution_engine is None else None)
    response = idempotent(db, actor, "agent.tasks.create", key, request, create)
    db.commit()
    return response


@router.post(
    "/from-file",
    response_model=FileTaskCreated,
    status_code=202,
    operation_id="createAgentTaskFromFile",
    openapi_extra=TASK_UPLOAD_OPENAPI,
    responses={
        413: {"description": "The upload exceeds the source or request size limit"},
        507: {"description": "The import volume has insufficient storage for the upload"},
    },
)
def create_task_from_file(
    request: Request,
    db: DbSession,
    actor: CurrentActor,
    key: IdempotencyKey,
    upload: Annotated[ImportUpload, Depends(read_task_upload)],
) -> dict[str, Any]:
    goal = upload.goal
    if goal is None:
        raise ApiError(422, "invalid_agent_input", "Enter a request for the uploaded original")

    def attach(job: ImportJob) -> dict[str, Any]:
        body = TaskCreate(
            kind="product_ingestion", goal=goal, input={"import_job_id": str(job.job_id)}, source_file_ids=[job.file_id]
        )
        task = _insert_task(
            db,
            actor,
            body,
            "baseline",
            result={
                "import_job_id": str(job.job_id),
                "requested_fields": [field for field, pattern in REQUESTED_FIELDS.items() if pattern.search(goal)],
            },
        )
        return {"task_id": task.task_id, "job_id": job.job_id, "file_id": job.file_id, "status": task.status}

    return persist_import_upload(
        request, db, actor, key, upload, operation_scope="agent.tasks.from_file", attach=attach
    )


@router.get("", response_model=TaskList, operation_id="listAgentTasks")
def list_tasks(
    db: DbSession,
    actor: CurrentActor,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: UUID | None = None,
) -> dict[str, Any]:
    query = _task_query(actor)
    if cursor is not None:
        position = _own_task(db, actor, cursor)
        query = query.where(tuple_(AgentTask.created_at, AgentTask.task_id) < (position.created_at, position.task_id))
    rows = db.scalars(query.order_by(AgentTask.created_at.desc(), AgentTask.task_id.desc()).limit(limit + 1)).all()
    return {
        "items": [_summary(row) for row in rows[:limit]],
        "next_cursor": rows[limit - 1].task_id if len(rows) > limit else None,
    }


@router.get("/{task_id}", response_model=TaskView, operation_id="getAgentTask")
def get_task(task_id: UUID, db: DbSession, actor: CurrentActor) -> dict[str, Any]:
    return _detail(db, _own_task(db, actor, task_id))


def _transition(
    db: Session,
    actor: Actor,
    task_id: UUID,
    key: str,
    action: TaskAction,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    task = _own_task(db, actor, task_id, lock=True)
    if payload is not None:
        _check_payload(payload)

    def change() -> dict[str, Any]:
        before = task.status
        now = clock(db)
        if action == "pause" and before in ("queued", "running") and task.deadline_at > now:
            interrupt_task(db, task, "paused", "agent_manually_paused", now)
        elif action == "cancel" and before in ACTIVE_TASK_STATES:
            interrupt_task(db, task, "cancelled", "agent_manually_cancelled", now)
        elif action == "resume" and before in WAITING_TASK_STATES and task.deadline_at > now:
            task.status = "queued"
            task.step_attempts = 0
            task.next_available_at = now
            task.updated_at = now
            task.error_code = None
            record_graph_resume(task)
            record_workshop_event(db, task, WorkshopObservation("task.resumed", "queued", step=task.current_step))
            if payload is not None:
                task.resume_payload = payload
        else:
            raise ApiError(409, "agent_task_state_conflict", "This action is unavailable in the current task state")
        audit(
            db,
            actor,
            f"agent.task_{task.status}",
            "agent_task",
            task_id,
            before={"status": before},
            after={"status": task.status},
        )
        return _detail(db, task)

    response = idempotent(db, actor, f"agent.tasks.{action}", key, {"task_id": task_id, "input": payload}, change)
    db.commit()
    return response


@router.post("/{task_id}/pause", response_model=TaskView, operation_id="pauseAgentTask")
def pause_task(task_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict[str, Any]:
    return _transition(db, actor, task_id, key, "pause")


@router.post("/{task_id}/resume", response_model=TaskView, operation_id="resumeAgentTask")
def resume_task(
    task_id: UUID,
    db: DbSession,
    actor: CurrentActor,
    key: IdempotencyKey,
    body: TaskResume | None = None,
) -> dict[str, Any]:
    return _transition(db, actor, task_id, key, "resume", body.input if body else None)


@router.post("/{task_id}/cancel", response_model=TaskView, operation_id="cancelAgentTask")
def cancel_task(task_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict[str, Any]:
    return _transition(db, actor, task_id, key, "cancel")
