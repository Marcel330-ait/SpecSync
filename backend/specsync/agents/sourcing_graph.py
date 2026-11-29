"""LangGraph routing, parallel supplier observation, and durable sourcing waits."""

from dataclasses import replace
from typing import Annotated, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, Send, interrupt
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from .business import CATALOG_LOOKUP, COMMUNICATION_ACK, CUSTOMER_REPLY, PREPARE_GMAIL_WISH
from .contracts import AgentContext, AgentFault, StepResult
from .graph_nodes import trace_node, trace_route
from .graph_runtime import advance
from .sourcing_tools import SOURCING_PLAN, SUPPLIER_READ, SUPPLIER_RECONCILE, SupplierStatus

WORKFLOW = "collaborative_sourcing_v1"
STEP = "langgraph_sourcing"
WAIT_FOR_REPLIES = "waiting_for_supplier_reply"


class SupplierBranch(TypedDict):
    message_id: str
    supplier_id: str


class Observation(TypedDict):
    supplier_id: str
    status: SupplierStatus
    inquiry_id: str | None
    supplier_reply_message_id: str | None
    deadline_at: str | None


def _merge_observations(left: dict[str, Observation], right: dict[str, Observation]) -> dict[str, Observation]:
    return {**left, **right}


class SourcingState(TypedDict, total=False):
    message_id: str
    supplier_ids: list[str]
    candidate_ids: list[str]
    branch_results: Annotated[dict[str, Observation], _merge_observations]
    supplier_results: list[Observation]
    reason: str | None
    last_resume_seq: int
    communication_review: dict[str, int | bool]


def _orchestrate(ctx: AgentContext, _state: SourcingState) -> dict:
    # The inbound message was validated by the task API, and remains the scope on resume.
    return {"message_id": ctx.task.input_payload["message_id"]}


def _source(ctx: AgentContext, state: SourcingState) -> dict:
    plan = ctx.tool(SOURCING_PLAN, {"message_id": state["message_id"]})
    return {**plan.model_dump(mode="json"), "supplier_results": []}


def _dispatch(state: SourcingState) -> list[Send] | Literal["wait", "communication"]:
    if state["reason"]:
        return "wait"
    if not state["supplier_ids"]:
        return "communication"
    return [
        Send("supplier", {"message_id": state["message_id"], "supplier_id": supplier_id})
        for supplier_id in state["supplier_ids"]
    ]


def _supplier(ctx: AgentContext, branch: SupplierBranch) -> dict:
    # Each parallel node gets its own read transaction; SQLAlchemy sessions are not thread-safe.
    with Session(bind=ctx.db.get_bind()) as read_session:
        current = replace(ctx, db=read_session).tool(SUPPLIER_READ, branch)
    return {"branch_results": {branch["supplier_id"]: current.model_dump(mode="json")}}


def _aggregate(_ctx: AgentContext, state: SourcingState) -> dict:
    observations = [state["branch_results"][supplier_id] for supplier_id in state["supplier_ids"]]
    statuses = {observation["status"] for observation in observations}
    reason = None
    if statuses & {"ready_to_send", "waiting_for_reply"}:
        reason = WAIT_FOR_REPLIES
    elif statuses == {"not_authorized"}:
        reason = "supplier_consent_required"
    return {"supplier_results": observations, "reason": reason}


def _after_aggregate(state: SourcingState) -> Literal["wait", "communication"]:
    return "wait" if state["reason"] else "communication"


def _wait(_ctx: AgentContext, state: SourcingState) -> dict:
    action = "check_supplier_replies" if state["reason"] == WAIT_FOR_REPLIES else "review_sourcing_scope"
    response = interrupt({"action": action, "reason": state["reason"]})
    return {"last_resume_seq": response["sequence"]}


def _communication(_ctx: AgentContext, state: SourcingState) -> dict:
    return {"communication_review": _review_summary(state["supplier_results"])}


def _review_summary(observations: list[Observation]) -> dict[str, int | bool]:
    statuses = [item["status"] for item in observations]
    return {
        "requires_owner_approval": True,
        "supplier_replies": statuses.count("replied"),
        "supplier_timeouts": statuses.count("timed_out"),
        "supplier_failures": statuses.count("failed"),
        "suppliers_without_consent": statuses.count("not_authorized"),
    }


def _supplier_result_data(observations: list[Observation]) -> dict:
    result = {"supplier_results": observations}
    if len(observations) == 1:
        result.update({field: observations[0][field] for field in ("inquiry_id", "supplier_reply_message_id")})
    return result


def build_sourcing_graph(ctx: AgentContext) -> StateGraph:
    graph = StateGraph(SourcingState)
    node_roles = {"supplier": "sourcing", "wait": "sourcing", "communication": "communication"}
    graph.add_node("orchestrator", trace_node(ctx, "orchestrator", "orchestrator", _orchestrate, handoff_to="sourcing"))
    graph.add_node("sourcing", trace_node(ctx, "sourcing", "sourcing", _source))
    graph.add_node(
        "supplier",
        trace_node(ctx, "sourcing", "supplier", _supplier),
        retry_policy=RetryPolicy(max_attempts=2, initial_interval=0.1, retry_on=OperationalError),
    )
    graph.add_node("aggregate", trace_node(ctx, "sourcing", "aggregate", _aggregate))
    graph.add_node("wait", trace_node(ctx, "sourcing", "wait", _wait))
    graph.add_node("communication", trace_node(ctx, "communication", "communication", _communication))
    graph.add_edge(START, "orchestrator")
    graph.add_edge("orchestrator", "sourcing")
    graph.add_conditional_edges(
        "sourcing",
        trace_route(ctx, "sourcing", "sourcing", _dispatch, node_roles),
        ["supplier", "wait", "communication"],
    )
    graph.add_edge("supplier", "aggregate")
    graph.add_conditional_edges("aggregate", trace_route(ctx, "sourcing", "aggregate", _after_aggregate, node_roles))
    graph.add_edge("wait", "sourcing")
    graph.add_edge("communication", END)
    return graph


def run_sourcing_graph(ctx: AgentContext) -> StepResult:
    args = {"message_id": ctx.task.input_payload["message_id"]}
    if ctx.task.current_step in (None, "plan"):
        intake_tool = (
            PREPARE_GMAIL_WISH if ctx.task.input_payload.get("_source_channel") == "gmail" else COMMUNICATION_ACK
        )
        intake = replace(ctx, role="communication").tool(intake_tool, args)
        catalog = replace(ctx, role="sourcing").tool(CATALOG_LOOKUP, args)
        return StepResult(
            "queued",
            STEP,
            {**intake.model_dump(mode="json", exclude_none=True), **catalog.model_dump(mode="json", exclude_none=True)},
        )

    previous = ctx.task.result_payload or {}
    sequence = ctx.task.input_payload.get("_graph_resume_seq", 0)
    initial = {"last_resume_seq": previous.get("_graph_sourcing_resume_seq", 0)}
    # Resume signals request a refresh. Their payload cannot change the approved suppliers.
    resume = {"sequence": sequence} if sequence else None
    progress = advance(ctx, WORKFLOW, build_sourcing_graph, initial, resume)
    state = progress.values
    data = {
        "graph_workflow": WORKFLOW,
        "graph_checkpoint_id": progress.checkpoint_id,
        "graph_interrupts": progress.interrupts,
        "_graph_sourcing_resume_seq": state["last_resume_seq"],
        "candidate_ids": state["candidate_ids"],
        "reason": state["reason"],
        **_supplier_result_data(state["supplier_results"]),
    }
    sourcing = replace(ctx, role="sourcing")
    if progress.interrupts:
        if state["reason"] != WAIT_FOR_REPLIES:
            return StepResult("waiting_for_review", STEP, data)
        send_to = [item["supplier_id"] for item in state["supplier_results"] if item["status"] == "ready_to_send"]
        reconciled = sourcing.tool(SUPPLIER_RECONCILE, {**args, "phase": "wait", "send_to": send_to})
        observations = [item.model_dump(mode="json") for item in reconciled.observations]
        data.update(_supplier_result_data(observations), wish_status=reconciled.wish_status, _graph_auto_wake=True)
        return StepResult("waiting_for_input", STEP, data, delay_seconds=reconciled.delay_seconds)

    if not state.get("communication_review"):
        raise AgentFault("agent_graph_state_invalid")
    previous_observations = {item["supplier_id"]: item for item in state["supplier_results"]}
    reviewed = sourcing.tool(
        SUPPLIER_RECONCILE, {**args, "phase": "review", "review_suppliers": list(previous_observations)}
    )
    observations = [
        # A new supplier opt-in after fan-in does not add a new inquiry to this review.
        previous_observations[str(item.supplier_id)] if item.status == "ready_to_send" else item.model_dump(mode="json")
        for item in reviewed.observations
    ]
    draft = replace(ctx, role="communication").tool(CUSTOMER_REPLY, args)
    return StepResult(
        "succeeded",
        "customer_reply",
        {
            **data,
            **_supplier_result_data(observations),
            **draft.model_dump(mode="json", exclude_none=True),
            "communication_review": _review_summary(observations),
        },
    )
