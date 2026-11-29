"""Durable, payload-free observations over the existing workflow transactions."""

import re
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import AgentTask, AgentWorkshopEvent

EventOrigin = Literal["langgraph", "baseline", "worker"]
EVENT_LABEL = re.compile(r"[a-zA-Z0-9_.:-]{1,100}\Z")
OPEN_TASK_STATES = ("queued", "running", "paused", "waiting_for_review", "waiting_for_input")


@dataclass(frozen=True)
class WorkshopObservation:
    event_type: str
    status: str
    origin: EventOrigin = "baseline"
    role: str | None = None
    target_role: str | None = None
    step: str | None = None
    tool_name: str | None = None
    error_code: str | None = None
    operation_id: UUID | None = None
    execution_id: UUID | None = None


def _label(value: str | None) -> str | None:
    return value if isinstance(value, str) and EVENT_LABEL.fullmatch(value) else None


def record_workshop_event(db: Session, task: AgentTask, observation: WorkshopObservation) -> None:
    """Caller owns this task's row (or has created it in the current transaction).

    The task-local counter is committed with each event and locked by all writers,
    so a reader never misses a concurrent event due to sequence commit ordering.
    """
    task.workshop_sequence += 1
    db.add(
        AgentWorkshopEvent(
            company_id=task.company_id,
            task_id=task.task_id,
            sequence=task.workshop_sequence,
            event_type=observation.event_type,
            status=observation.status,
            origin=observation.origin,
            role=observation.role,
            target_role=observation.target_role,
            step=_label(observation.step),
            tool_name=_label(observation.tool_name),
            error_code=_label(observation.error_code),
            operation_id=observation.operation_id,
            execution_id=observation.execution_id,
        )
    )


def record_import_observation(
    db: Session, company_id: UUID, job_id: UUID, observation: WorkshopObservation, *, once: bool = False
) -> None:
    """Attach facts from import storage/processing to currently linked ingestion tasks."""
    linked = select(AgentTask).where(
        AgentTask.company_id == company_id,
        AgentTask.task_kind == "product_ingestion",
        AgentTask.status.in_(OPEN_TASK_STATES),
        or_(
            AgentTask.input_payload["import_job_id"].as_string() == str(job_id),
            AgentTask.result_payload["model_review_job_id"].as_string() == str(job_id),
        ),
    )
    recorded = select(AgentWorkshopEvent.sequence).where(
        AgentWorkshopEvent.company_id == company_id,
        AgentWorkshopEvent.event_type == observation.event_type,
        AgentWorkshopEvent.step == observation.step,
        AgentWorkshopEvent.operation_id == observation.operation_id,
    )
    if once:
        linked = linked.where(~recorded.where(AgentWorkshopEvent.task_id == AgentTask.task_id).exists())
    tasks = db.scalars(linked.order_by(AgentTask.task_id).with_for_update())
    for task in tasks:
        # A second claimant may have recorded this after the initial query snapshot.
        if once and db.scalar(recorded.where(AgentWorkshopEvent.task_id == task.task_id).limit(1)):
            continue
        record_workshop_event(db, task, observation)
