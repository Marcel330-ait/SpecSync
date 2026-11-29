"""PostgreSQL leases and atomic checkpoints for shared agent tasks."""

import json
import logging
import re
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import Uuid, and_, case, cast, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from ..auth import Actor, active_member
from ..common import ApiError
from ..models import AgentExecution, AgentTask, CompanyMember, ImportJob
from ..storage import LocalObjectStore
from .contracts import AgentContext, AgentFault, ModelNetworkHealth, StepResult
from .graph_runtime import initialize_checkpoints
from .provider import HttpProvider, automatic_failover_mode, configured_automatic_fallback, configured_provider
from .workflows import role_for_step, run_step
from .workshop_events import WorkshopObservation, record_workshop_event

logger = logging.getLogger(__name__)
ACTIVE_TASK_STATES = ("queued", "running", "waiting_for_review", "waiting_for_input", "paused")
WAITING_TASK_STATES = ("waiting_for_review", "waiting_for_input", "paused")
FINAL_TASK_STATES = ("succeeded", "failed", "cancelled")
LEASE_TIME = timedelta(seconds=120)
MAX_ATTEMPTS = 4
MAX_CHECKPOINT_DELAY = 3600
MAX_TRACE_EVENTS = 60
MAX_RESULT_BYTES = 256 * 1024
_UUID_TEXT = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
_TRACE_LABEL = re.compile(r"[a-zA-Z0-9_.:/@-]{1,100}\Z")
_TRACE_STRINGS = frozenset({"kind", "role", "name", "status", "provider", "model", "error_code"})
_TRACE_NUMBERS = frozenset({"input_tokens", "output_tokens", "cost_micros", "latency_ms"})
_model_health = ModelNetworkHealth()


class LeaseLost(Exception):
    """The task changed or expired before a reservation or checkpoint."""


def clock(db: Session) -> datetime:
    return db.scalar(select(func.clock_timestamp()))


def _safe_code(value: Any, fallback: str) -> str:
    return value if isinstance(value, str) and _TRACE_LABEL.fullmatch(value) else fallback


def _safe_trace(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    traces = []
    for event in events[:MAX_TRACE_EVENTS]:
        strings = {
            name: value
            for name, value in event.items()
            if name in _TRACE_STRINGS and isinstance(value, str) and _TRACE_LABEL.fullmatch(value)
        }
        numbers = {
            name: value
            for name, value in event.items()
            if name in _TRACE_NUMBERS and type(value) is int and 0 <= value <= 10**9
        }
        if strings.get("kind") in {"model", "tool", "node"}:
            safe = {**strings, **numbers}
            if strings["kind"] == "model" and type(attempted := event.get("provider_attempted")) is bool:
                safe["provider_attempted"] = attempted
            traces.append(safe)
    return traces


def _end_execution(
    db: Session,
    task: AgentTask,
    now: datetime,
    status: str,
    code: str | None = None,
    traces: list[dict[str, Any]] | None = None,
) -> None:
    if task.lease_token is not None:
        for trace in traces or []:
            operation_id = trace.get("_workshop_tool_id")
            if isinstance(operation_id, UUID):
                committed = status == "succeeded"
                record_workshop_event(
                    db,
                    task,
                    WorkshopObservation(
                        "tool.completed" if committed else "tool.failed",
                        "succeeded" if committed else "failed",
                        role=trace["role"],
                        step=task.current_step,
                        tool_name=trace["name"],
                        error_code=None if committed else "agent_business_not_committed",
                        execution_id=task.lease_token,
                        operation_id=operation_id,
                    ),
                )
        record_workshop_event(
            db,
            task,
            WorkshopObservation(
                {
                    "succeeded": "agent.completed",
                    "failed": "agent.failed",
                    "interrupted": "agent.interrupted",
                }[status],
                status,
                origin="worker" if task.input_payload.get("_execution_engine") == "langgraph" else "baseline",
                role=role_for_step(task.current_step),
                step=task.current_step,
                error_code=code,
                execution_id=task.lease_token,
                operation_id=task.lease_token,
            ),
        )
        db.execute(
            update(AgentExecution)
            .where(
                AgentExecution.execution_id == task.lease_token,
                AgentExecution.company_id == task.company_id,
                AgentExecution.task_id == task.task_id,
                AgentExecution.status == "running",
            )
            .values(status=status, error_code=code, finished_at=now, trace_payload=_safe_trace(traces or []))
        )
    task.lease_token = None
    task.lease_expires_at = None


def _finish(db: Session, task: AgentTask, status: str, now: datetime, code: str | None) -> None:
    task.status = status
    task.error_code = code
    task.updated_at = now
    if status in FINAL_TASK_STATES:
        task.finished_at = now
        record_workshop_event(
            db,
            task,
            WorkshopObservation(
                {"succeeded": "task.completed", "failed": "task.failed", "cancelled": "task.cancelled"}[status],
                status,
                origin="worker",
                error_code=code,
                step=task.current_step,
            ),
        )
    elif status == "queued" and code is None:
        record_workshop_event(
            db, task, WorkshopObservation("task.queued", "queued", origin="worker", step=task.current_step)
        )


def interrupt_task(db: Session, task: AgentTask, status: str, code: str, now: datetime) -> None:
    """Caller owns the task row lock. The former attempt loses its fence immediately."""
    _end_execution(db, task, now, "interrupted", code)
    _finish(db, task, status, now, code if status == "failed" else None)
    if status == "paused":
        record_workshop_event(
            db, task, WorkshopObservation("task.paused", "paused", step=task.current_step, error_code=code)
        )


def record_graph_resume(task: AgentTask, *, automatic: bool = False) -> None:
    """Allocate one resume generation while the caller holds the task row lock."""
    if task.input_payload.get("_execution_engine") != "langgraph":
        return
    inputs = {**task.input_payload, "_graph_resume_seq": task.input_payload.get("_graph_resume_seq", 0) + 1}
    if automatic:
        inputs["_graph_resume_automatic"] = True
    else:
        inputs.pop("_graph_resume_automatic", None)
    task.input_payload = inputs


def _claim(factory: sessionmaker[Session]) -> tuple[bool, AgentTask | None]:
    with factory.begin() as db:
        current = func.clock_timestamp()
        import_id = func.coalesce(
            AgentTask.result_payload["model_review_job_id"].as_string(),
            AgentTask.input_payload["import_job_id"].as_string(),
        )
        # Waiting on the import should not spend workflow steps or populate the execution log.
        import_processing = (
            select(ImportJob.job_id)
            .where(
                ImportJob.company_id == AgentTask.company_id,
                ImportJob.job_id == case((import_id.op("~")(_UUID_TEXT), cast(import_id, Uuid))),
                ImportJob.status.in_(("pending", "running")),
            )
            .correlate(AgentTask)
            .exists()
        )
        task = db.scalar(
            select(AgentTask)
            .where(
                AgentTask.task_kind != "legacy",
                or_(
                    and_(
                        AgentTask.status == "queued",
                        AgentTask.next_available_at <= current,
                        or_(
                            AgentTask.task_kind != "product_ingestion",
                            AgentTask.current_step.is_distinct_from("document"),
                            ~import_processing,
                        ),
                    ),
                    and_(AgentTask.status == "running", AgentTask.lease_expires_at <= current),
                    and_(
                        AgentTask.status == "waiting_for_input",
                        AgentTask.task_kind == "sourcing",
                        AgentTask.input_payload.contains({"_execution_engine": "langgraph"}),
                        AgentTask.result_payload.contains({"_graph_auto_wake": True}),
                        AgentTask.next_available_at <= current,
                    ),
                    and_(AgentTask.status.in_(ACTIVE_TASK_STATES), AgentTask.deadline_at <= current),
                ),
            )
            .order_by(AgentTask.next_available_at, AgentTask.created_at, AgentTask.task_id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if task is None:
            return False, None
        now = clock(db)
        if task.deadline_at <= now:
            interrupt_task(db, task, "failed", "agent_deadline_exceeded", now)
            return True, None
        expired_lease = task.lease_token is not None
        if expired_lease:
            _end_execution(db, task, now, "interrupted", "agent_lease_expired")
        if task.steps_used >= task.max_steps or task.step_attempts >= MAX_ATTEMPTS:
            code = "agent_step_budget_exceeded" if task.steps_used >= task.max_steps else "agent_attempts_exhausted"
            _finish(db, task, "failed", now, code)
            return True, None
        if expired_lease:
            record_workshop_event(
                db,
                task,
                WorkshopObservation(
                    "agent.retrying",
                    "retrying",
                    origin="worker",
                    role=role_for_step(task.current_step),
                    step=task.current_step,
                    error_code="agent_lease_expired",
                ),
            )
        try:
            role = role_for_step(task.current_step)
        except (AgentFault, KeyError, ValueError):
            _finish(db, task, "failed", now, "agent_invalid_checkpoint")
            return True, None

        if task.status == "waiting_for_input":
            record_graph_resume(task, automatic=True)
            record_workshop_event(
                db, task, WorkshopObservation("task.resumed", "queued", origin="worker", step=task.current_step)
            )
        task.step_attempts += 1
        task.steps_used += 1
        task.lease_token = uuid4()
        task.lease_expires_at = now + LEASE_TIME
        _finish(db, task, "running", now, None)
        db.add(
            AgentExecution(
                execution_id=task.lease_token,
                company_id=task.company_id,
                task_id=task.task_id,
                role=role,
                step=task.current_step,
                attempt=task.step_attempts,
                started_at=now,
            )
        )
        assigned = WorkshopObservation(
            "agent.assigned",
            "assigned",
            origin="worker",
            role=role,
            step=task.current_step,
            execution_id=task.lease_token,
            operation_id=task.lease_token,
        )
        record_workshop_event(db, task, replace(assigned, event_type="task.started", status="running", role=None))
        record_workshop_event(db, task, assigned)
        return True, task


def _fenced_task(db: Session, lease: AgentTask) -> tuple[AgentTask, datetime]:
    task = db.scalar(
        select(AgentTask)
        .where(AgentTask.company_id == lease.company_id, AgentTask.task_id == lease.task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = clock(db)
    if (
        task is None
        or task.status != "running"
        or task.lease_token != lease.lease_token
        or task.lease_expires_at <= now
        or task.deadline_at <= now
    ):
        raise LeaseLost
    return task, now


def _allowed_role(lease: AgentTask, role: str | None) -> bool:
    return role is not None and (lease.task_kind != "diagnose" or role == "owner")


def _check_member(db: Session, lease: AgentTask, actor: Actor) -> None:
    member = active_member(db, lease.company_id, lease.requested_by)
    if not member or not _allowed_role(lease, member.role) or member.role != actor.role:
        raise AgentFault("agent_permission_revoked")


def _reserve(
    factory: sessionmaker[Session],
    lease: AgentTask,
    actor: Actor,
    kind: Literal["model", "tool"],
    estimated_tokens: int,
    cost_micros: int,
) -> None:
    with factory.begin() as db:
        _check_member(db, lease, actor)
        task, now = _fenced_task(db, lease)
        task.lease_expires_at = min(task.deadline_at, now + LEASE_TIME)
        if kind == "tool":
            if task.tool_calls_used >= task.max_tool_calls:
                raise AgentFault("agent_tool_budget_exceeded")
            task.tool_calls_used += 1
            return
        if (
            task.model_calls_used >= task.max_model_calls
            or estimated_tokens < 0
            or cost_micros < 0
            or estimated_tokens + task.tokens_used > task.max_tokens
            or cost_micros + task.cost_micros_used > task.max_cost_micros
        ):
            raise AgentFault("agent_model_budget_exceeded")
        task.model_calls_used += 1
        task.tokens_used += estimated_tokens
        task.cost_micros_used += cost_micros


def _observe_live(
    factory: sessionmaker[Session], lease: AgentTask, actor: Actor, observation: WorkshopObservation
) -> None:
    try:
        with factory.begin() as db:
            _check_member(db, lease, actor)
            task, _ = _fenced_task(db, lease)
            record_workshop_event(db, task, replace(observation, execution_id=task.lease_token))
    except (AgentFault, LeaseLost):
        # An interrupted or revoked worker cannot report more observations.
        return
    except SQLAlchemyError as error:
        # A failed live observation must not determine the outcome of domain execution.
        logger.warning(
            "agent.workshop_observation_unavailable task_id=%s exception=%s", lease.task_id, type(error).__name__
        )


def _record_checkpoint_event(
    db: Session,
    task: AgentTask,
    lease: AgentTask,
    result: StepResult,
) -> None:
    graph = task.input_payload.get("_execution_engine") == "langgraph"
    if result.status in ("waiting_for_review", "waiting_for_input"):
        role = role_for_step(task.current_step)
        step = task.current_step
        origin: Literal["langgraph", "baseline", "worker"] = "baseline"
        interrupts = result.data.get("graph_interrupts", [])
        if graph and interrupts:
            action = interrupts[0].get("action")
            node = {
                "select_target": ("catalog", "select_target"),
                "check_publication": ("change", "approval"),
                "check_supplier_replies": ("sourcing", "wait"),
                "review_sourcing_scope": ("sourcing", "wait"),
            }.get(action)
            if node:
                role, step = node
                origin = "langgraph"
        record_workshop_event(
            db,
            task,
            WorkshopObservation(
                "agent.waiting_human" if result.status == "waiting_for_review" else "agent.waiting_external",
                result.status,
                origin=origin,
                role=role,
                step=step,
                error_code=result.error_code,
                execution_id=lease.lease_token,
            ),
        )
    elif not graph and result.status == "queued" and lease.current_step != task.current_step:
        source = role_for_step(lease.current_step)
        target = role_for_step(task.current_step)
        if source != target:
            record_workshop_event(
                db,
                task,
                WorkshopObservation(
                    "agent.handoff",
                    "assigned",
                    role=source,
                    target_role=target,
                    step=task.current_step,
                    execution_id=lease.lease_token,
                ),
            )


def _checkpoint(db: Session, lease: AgentTask, actor: Actor, result: StepResult, traces: list[dict[str, Any]]) -> None:
    _check_member(db, lease, actor)
    if result.status == "failed":
        raise AgentFault(_safe_code(result.error_code, "agent_step_failed"))
    if result.status not in ("queued", "waiting_for_input", "waiting_for_review", "succeeded"):
        raise AgentFault("agent_invalid_checkpoint")
    if result.status != "succeeded" and not result.next_step:
        raise AgentFault("agent_invalid_checkpoint")
    task, now = _fenced_task(db, lease)
    automatic_wake = (
        task.task_kind == "sourcing"
        and task.input_payload.get("_execution_engine") == "langgraph"
        and result.status == "waiting_for_input"
        and result.data.get("_graph_auto_wake") is True
    )
    data = result.data
    if "_graph_auto_wake" in data or "_graph_auto_wake" in (task.result_payload or {}):
        data = {**data, "_graph_auto_wake": automatic_wake}
    _merge_result(task, data)
    code = _safe_code(result.error_code, "agent_step_failed") if result.error_code else None
    _end_execution(db, task, now, "succeeded", code, traces)
    task.current_step = result.next_step or task.current_step
    task.step_attempts = 0
    delay_limit = (task.deadline_at - now).total_seconds() if automatic_wake else MAX_CHECKPOINT_DELAY
    task.next_available_at = now + timedelta(seconds=min(max(result.delay_seconds, 0), delay_limit))
    _finish(db, task, result.status, now, code)
    _record_checkpoint_event(db, task, lease, result)


def _merge_result(task: AgentTask, data: dict[str, Any]) -> None:
    combined = {**(task.result_payload or {}), **data}
    try:
        encoded = json.dumps(combined, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise AgentFault("agent_invalid_checkpoint") from None
    if len(encoded) > MAX_RESULT_BYTES:
        raise AgentFault("agent_result_limit_exceeded")
    task.result_payload = combined


def _record_failure(
    factory: sessionmaker[Session],
    lease: AgentTask,
    code: str,
    retryable: bool,
    traces: list[dict[str, Any]],
    data: dict[str, Any] | None = None,
) -> None:
    try:
        with factory.begin() as db:
            task, now = _fenced_task(db, lease)
            if data:
                try:
                    _merge_result(task, data)
                except AgentFault as error:
                    code = error.code
            _end_execution(db, task, now, "failed", code, traces)
            retry = retryable and task.step_attempts < MAX_ATTEMPTS and task.steps_used < task.max_steps
            if retry:
                task.next_available_at = now + timedelta(seconds=2**task.step_attempts)
                record_workshop_event(
                    db,
                    task,
                    WorkshopObservation(
                        "agent.retrying",
                        "retrying",
                        origin="worker",
                        role=role_for_step(task.current_step),
                        step=task.current_step,
                        error_code=code,
                        execution_id=lease.lease_token,
                    ),
                )
            _finish(db, task, "queued" if retry else "failed", now, code)
    except LeaseLost:
        return


def run_agent_once(factory: sessionmaker[Session], storage: LocalObjectStore) -> bool:
    worked, lease = _claim(factory)
    if lease is None:
        return worked
    traces: list[dict[str, Any]] = []
    result = None
    try:
        if lease.input_payload.get("_execution_engine") == "langgraph":
            with factory() as db:
                initialize_checkpoints(db)
        # Domain side effects use this transaction. It cannot commit unless the
        # lease and current membership are checked again after workflow I/O.
        with factory.begin() as db:
            role = db.scalar(
                select(CompanyMember.role).where(
                    CompanyMember.company_id == lease.company_id,
                    CompanyMember.user_id == lease.requested_by,
                    CompanyMember.status == "active",
                )
            )
            if not _allowed_role(lease, role):
                raise AgentFault("agent_permission_revoked")
            actor = Actor(lease.company_id, lease.requested_by, role)

            def reserve(kind: Literal["model", "tool"], estimated_tokens: int, cost_micros: int) -> None:
                _reserve(factory, lease, actor, kind, estimated_tokens, cost_micros)

            provider = None
            if lease.task_kind == "catalog_edit" or automatic_failover_mode() != "catalog_cross_region":
                provider = (
                    configured_provider(lease.provider_override) if lease.provider_override else configured_provider()
                )
            fallback = None
            if lease.provider_override is None and isinstance(provider, HttpProvider):
                alternative = configured_automatic_fallback(lease.task_kind)
                if isinstance(alternative, HttpProvider) and alternative.endpoint != provider.endpoint:
                    fallback = alternative
            context = AgentContext(
                db,
                storage,
                actor,
                lease,
                role_for_step(lease.current_step),
                provider,
                reserve,
                traces,
                fallback_provider=fallback,
                model_health=_model_health,
                observe=lambda observation: _observe_live(factory, lease, actor, observation),
            )
            if lease.input_payload.get("_execution_engine") != "langgraph":
                context.report("agent.started", "running", operation_id=lease.lease_token)
            result = run_step(context)
            _checkpoint(db, lease, actor, result, traces)
    except LeaseLost:
        return worked
    except AgentFault as error:
        failed_data = (
            result.data
            if result is not None and result.status == "failed" and error.code != "agent_permission_revoked"
            else None
        )
        _record_failure(
            factory, lease, _safe_code(error.code, "agent_step_failed"), error.retryable, traces, failed_data
        )
    except ApiError as error:
        _record_failure(factory, lease, _safe_code(error.code, "agent_tool_failed"), error.status >= 500, traces)
    except Exception as error:  # noqa: BLE001
        logger.warning("agent.step_failed task_id=%s exception=%s", lease.task_id, type(error).__name__)
        _record_failure(factory, lease, "agent_step_unavailable", True, traces)
    return worked
