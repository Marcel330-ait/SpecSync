from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Response
from pydantic import BaseModel
from sqlalchemy import BigInteger, and_, case, cast, column, func, select, true
from sqlalchemy.dialects.postgresql import JSONB

from ..auth import CurrentActor
from ..common import DbSession
from ..models import AgentExecution, AgentTask
from .api import _task_query

router = APIRouter(prefix="/agent", tags=["Agents"])
WINDOW_DAYS = 30
REPORTED_USAGE_PROVIDERS = ("chat", "responses")
BLOCKED_CALL_ERRORS = (
    "agent_model_budget_exceeded",
    "agent_permission_revoked",
    "model_input_limit",
    "model_operation_unsupported",
)


class UsageSummary(BaseModel):
    window_days: int
    window_start: datetime
    window_end: datetime
    known_input_tokens: int
    known_output_tokens: int
    known_total_tokens: int
    model_calls: int
    calls_without_usage: int


def _recorded_tokens(event, field: str):
    value = event[field]
    # Historical traces are JSON. Only count integral token values as provider usage.
    return case(
        (
            and_(func.jsonb_typeof(value) == "number", value.astext.regexp_match(r"^[0-9]{1,10}$")),
            cast(value.astext, BigInteger),
        )
    )


@router.get("/usage", response_model=UsageSummary, operation_id="getMyAgentUsage")
def my_usage(db: DbSession, actor: CurrentActor, response: Response) -> UsageSummary:
    """Sum recorded Agent HTTP model attempts for the signed-in member over the last 30 days.

    The window uses the start time of each completed execution. Deterministic providers, local OCR,
    and the separate import Worker's vision adapter are outside this report.
    """
    response.headers["Cache-Control"] = "private, no-store"
    window_end = datetime.now(UTC)
    window_start = window_end - timedelta(days=WINDOW_DAYS)
    tasks = _task_query(actor).with_only_columns(AgentTask.company_id, AgentTask.task_id).subquery()
    entries = (
        func.jsonb_array_elements(AgentExecution.trace_payload)
        .table_valued(column("event", JSONB))
        .render_derived()
        .lateral()
    )
    event = entries.c.event
    input_tokens = _recorded_tokens(event, "input_tokens")
    output_tokens = _recorded_tokens(event, "output_tokens")
    usage_known = and_(input_tokens.is_not(None), output_tokens.is_not(None))
    result = db.execute(
        select(
            func.coalesce(func.sum(input_tokens).filter(usage_known), 0).label("known_input_tokens"),
            func.coalesce(func.sum(output_tokens).filter(usage_known), 0).label("known_output_tokens"),
            func.count().label("model_calls"),
            func.count().filter(~usage_known).label("calls_without_usage"),
        )
        .select_from(tasks)
        .join(
            AgentExecution,
            and_(AgentExecution.company_id == tasks.c.company_id, AgentExecution.task_id == tasks.c.task_id),
        )
        .join(entries, true())
        .where(
            AgentExecution.started_at >= window_start,
            AgentExecution.started_at < window_end,
            AgentExecution.finished_at.is_not(None),
            event["kind"].astext == "model",
            event["provider"].astext.in_(REPORTED_USAGE_PROVIDERS),
            event["provider_attempted"].astext.is_distinct_from("false"),
            func.coalesce(event["error_code"].astext, "").not_in(BLOCKED_CALL_ERRORS),
        )
    ).one()
    return UsageSummary(
        window_days=WINDOW_DAYS,
        window_start=window_start,
        window_end=window_end,
        known_input_tokens=result.known_input_tokens,
        known_output_tokens=result.known_output_tokens,
        known_total_tokens=result.known_input_tokens + result.known_output_tokens,
        model_calls=result.model_calls,
        calls_without_usage=result.calls_without_usage,
    )
