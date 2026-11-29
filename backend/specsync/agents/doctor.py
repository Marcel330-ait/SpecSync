"""Diagnosis and a bounded recovery policy over existing agent task leases."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from ..common import ApiError, audit
from ..models import AgentExecution, AgentTask
from ..schemas import Input
from .contracts import AgentContext, AgentFault, StepResult, Tool
from .provider import configured_provider
from .workshop_events import WorkshopObservation, record_workshop_event

MODEL_PROBLEMS = {"model_timeout", "model_rate_limited", "model_transport", "model_provider_rejected"}
RECOVERABLE = MODEL_PROBLEMS | {
    "agent_step_unavailable",
    "agent_lease_expired",
    "agent_retry_limit",
    "model_unavailable",
}


class DiagnosisInput(Input):
    target_task_id: UUID
    retry: bool = False


class Diagnosis(Input):
    target_task_id: UUID
    status: str
    error_code: str | None
    last_step: str | None
    failed_attempts_observed: int
    recovery: str
    admin_required: bool


def inspect_and_recover(ctx: AgentContext, request: DiagnosisInput) -> Diagnosis:
    task = ctx.db.scalar(
        select(AgentTask)
        .where(
            AgentTask.company_id == ctx.actor.company_id,
            AgentTask.task_id == request.target_task_id,
            AgentTask.task_kind.not_in(("legacy", "diagnose")),
        )
        .with_for_update()
    )
    if task is None:
        raise AgentFault("diagnostic_target_not_found")
    events = ctx.db.scalars(
        select(AgentExecution)
        .where(
            AgentExecution.company_id == ctx.actor.company_id,
            AgentExecution.task_id == task.task_id,
        )
        .order_by(AgentExecution.started_at.desc())
        .limit(20)
    ).all()
    errors = [event.error_code for event in events if event.error_code]
    code = task.error_code or next(iter(errors), None)
    now = datetime.now(UTC)
    eligible = (
        task.status == "failed"
        and code in RECOVERABLE
        and task.current_step is not None
        and task.deadline_at > now
        and task.steps_used < task.max_steps
        and task.model_calls_used < task.max_model_calls
        and not (task.result_payload or {}).get("_doctor_recovery")
    )
    recovery = "eligible_for_retry" if eligible else "monitor" if task.status != "failed" else "escalate"
    if eligible and request.retry:
        if code in MODEL_PROBLEMS and configured_provider("fallback") is not None:
            task.provider_override = "fallback"
            recovery = "requeued_on_verified_fallback"
        else:
            recovery = "requeued"
        task.result_payload = {**(task.result_payload or {}), "_doctor_recovery": str(ctx.task.task_id)}
        task.status = "queued"
        task.step_attempts = 0
        task.next_available_at = now
        task.updated_at = now
        task.finished_at = None
        task.error_code = None
        record_workshop_event(
            ctx.db, task, WorkshopObservation("task.resumed", "queued", role="doctor", step=task.current_step)
        )
        audit(ctx.db, ctx.actor, "agent.task_recovery", "agent_task", task.task_id, after={"action": recovery})
    elif recovery == "escalate":
        audit(ctx.db, ctx.actor, "agent.incident_escalated", "agent_task", task.task_id, after={"error_code": code})
    return Diagnosis(
        target_task_id=task.task_id,
        status=task.status,
        error_code=code,
        last_step=task.current_step,
        failed_attempts_observed=len(errors),
        recovery=recovery,
        admin_required=recovery == "escalate",
    )


DIAGNOSE = Tool(
    "inspect_and_recover_task", frozenset({"doctor"}), DiagnosisInput, Diagnosis, inspect_and_recover, owner_only=True
)


def validate_doctor_task(db, actor, data: DiagnosisInput) -> None:
    if actor.role != "owner":
        raise ApiError(403, "diagnosis_forbidden", "Only an owner can run system diagnostics")
    if not db.scalar(
        select(AgentTask.task_id).where(
            AgentTask.task_id == data.target_task_id,
            AgentTask.company_id == actor.company_id,
            AgentTask.task_kind.not_in(("legacy", "diagnose")),
        )
    ):
        raise ApiError(404, "agent_task_not_found", "Agent task not found")


def run_doctor(ctx: AgentContext) -> StepResult:
    inputs = {field: value for field, value in ctx.task.input_payload.items() if field in DiagnosisInput.model_fields}
    report = ctx.tool(DIAGNOSE, inputs)
    return StepResult("succeeded", data={"diagnosis": report.model_dump(mode="json")})
