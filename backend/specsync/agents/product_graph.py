"""LangGraph plans product requests and waits for the authoritative publishing outcome."""

import re
from dataclasses import replace
from typing import Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import ValidationError
from sqlalchemy import select

from ..catalog import find_products
from ..models import ProductVariant
from ..schemas import Input, ProductResults
from .contracts import AgentContext, AgentFault, StepResult, Tool
from .core_tools import (
    DOCUMENT_REVIEW,
    LOCATE_EDIT,
    PROPOSE_FIELD_EDIT,
    PROPOSE_RENAME,
    READ_CHANGE_STATUS,
    EditField,
    EditIntent,
    EditValue,
    PrepareFieldEdit,
    PrepareRename,
)
from .graph_nodes import trace_node, trace_route
from .graph_runtime import advance
from .provider import explicit_field_edit

WORKFLOW = "product_management_v1"
STEP = "langgraph_product"
TERMINAL_CHANGE_STATUS = frozenset({"published", "rejected", "conflicted"})
FIELD_EDITS: dict[str, EditField] = {"update_description": "description", "update_variant_color": "color_label"}
FIELD_LABELS = {
    "description": re.compile(r"\bdescription\b|描述"),
    "color_label": re.compile(r"\bcolou?r\b|颜色"),
}
FIELD_EDIT_COMMAND = re.compile(
    r"^(?:(?:please|can you|could you|would you)\s+)*(?:change|update|edit|set|revise|replace|modify)\b"
    r"|^(?:(?:请|麻烦)\s*)?(?:(?:把|将).*?(?:改为|修改|更新|设置|设为|调整)|修改|更新|设置|调整)"
)
RENAME_COMMAND = re.compile(
    r"^(?:(?:please|can you|could you|would you)[,\s]+)*"
    r"(?:rename\s+.+?|(?:change|update|set)\s+(?:(?:the\s+)?(?:(?:display|product|variant)\s+)?"
    r"name\s+(?:of|for)\s+.+?|.+?['’]s\s+(?:display\s+)?name))\s+to\s*[\"'“‘]?\s*$"
    r"|^(?:(?:请|麻烦)(?:你)?\s*[,，]?\s*)?"
    r"(?:(?:把|将|给|为)\s*.+?(?:改名为|重命名为)|(?:改名|重命名)\s*.+?(?:为|成)"
    r"|(?:把|将)\s*.+?(?:名称|名字|品名)\s*(?:改为|更新为|设为|设置为))\s*[:：]?\s*[\"'“‘]?\s*$"
)
NEGATED_RENAME = re.compile(
    r"\b(?:do\s+not|don['’]t|never)\s+(?:rename|change|update|set)\b"
    r"|(?:不要|不必|无需|别)\s*(?:改名|重命名|改为|更新为|设为|设置为)"
)
VARIANT_EDITS = frozenset({"rename_variant", "update_variant_color"})


class ProductIntent(EditIntent):
    operation: Literal[
        "lookup", "rename_product", "rename_variant", "update_description", "update_variant_color", "unsupported"
    ]
    new_value: EditValue | None = None


class TargetSelection(Input):
    product_id: UUID
    variant_id: UUID | None = None

    @classmethod
    def choose(cls, candidates: list[dict], selection: object) -> dict | None:
        try:
            normalized = cls.model_validate(selection).model_dump(mode="json")
        except ValidationError:
            return None
        return next(
            (row for row in candidates if all(row.get(key) == value for key, value in normalized.items())), None
        )


class LookupInput(ProductIntent):
    product_id: UUID | None = None
    variant_id: UUID | None = None
    supplier_id: UUID | None = None


class ProductState(TypedDict, total=False):
    intent: dict
    source: dict
    lookup: dict
    candidates: list[dict]
    truncated: bool
    chosen: dict | None
    proposal: dict
    change_status: str
    last_resume_seq: int
    error_code: str | None


def _lookup(ctx: AgentContext, request: LookupInput) -> dict:
    if not request.target:
        raise AgentFault("catalog_query_required")
    if request.variant_id is not None:
        variant = ctx.db.scalar(
            select(ProductVariant.variant_id).where(
                ProductVariant.company_id == ctx.actor.company_id,
                ProductVariant.product_id == request.product_id,
                ProductVariant.variant_id == request.variant_id,
                ProductVariant.deleted_at.is_(None),
            )
        )
        if variant is None:
            return {"items": [], "next_cursor": None}
    return find_products(
        ctx.db,
        ctx.actor.company_id,
        q=request.target,
        supplier_id=request.supplier_id,
        supplier_code=None,
        limit=10,
        cursor=None,
        category_id=None,
        product_id=request.product_id,
    )


PRODUCT_LOOKUP = Tool("search_catalog", frozenset({"catalog"}), LookupInput, ProductResults, _lookup)


def _words(value: str) -> str:
    return " ".join(value.casefold().split())


def _orchestrate(ctx: AgentContext, state: ProductState) -> dict:
    if state.get("proposal"):
        return {}
    intent = ctx.infer("interpret_product_request", {"goal": ctx.task.task_goal}, ProductIntent)
    if intent.operation == "unsupported" or not intent.target:
        return {"error_code": "edit_intent_unsupported"}
    field = FIELD_EDITS.get(intent.operation)
    if field:
        if not intent.new_value or intent.new_name:
            return {"error_code": "edit_intent_unsupported"}
    elif intent.operation != "lookup" and (not intent.new_name or intent.new_value):
        return {"error_code": "edit_intent_unsupported"}
    if (
        ctx.task.input_payload.get("variant_id")
        and intent.operation != "lookup"
        and intent.operation not in VARIANT_EDITS
    ):
        return {"error_code": "edit_variant_intent_required"}
    goal = _words(ctx.task.task_goal)
    if any(
        _words(value) not in goal
        for value in (intent.target, intent.new_name, intent.new_value, intent.color, intent.material)
        if value
    ):
        return {"error_code": "edit_values_not_in_request"}
    if field:
        instruction = goal.rpartition(_words(intent.new_value))[0]
        if not FIELD_LABELS[field].search(instruction):
            return {"error_code": "edit_field_not_in_request"}
        if not FIELD_EDIT_COMMAND.match(instruction):
            return {"error_code": "edit_action_not_in_request"}
        if any(_words(value) not in instruction for value in (intent.target, intent.color, intent.material) if value):
            return {"error_code": "edit_target_not_in_request"}
        if field == "description" and (intent.color or intent.material):
            return {"error_code": "edit_product_target_required"}
        if stated := explicit_field_edit(ctx.task.task_goal):
            if stated["operation"] != intent.operation:
                return {"error_code": "edit_field_not_in_request"}
            if _words(stated["target"]) != _words(intent.target):
                return {"error_code": "edit_target_not_in_request"}
            # Keep the literal field value from the request, including punctuation inside quotes.
            intent.new_value = stated["new_value"]
    elif intent.new_name and intent.operation != "lookup":
        instruction = goal.rpartition(_words(intent.new_name))[0]
        if not RENAME_COMMAND.match(instruction) or NEGATED_RENAME.search(instruction):
            return {"error_code": "edit_action_not_in_request"}
        if any(_words(value) not in instruction for value in (intent.target, intent.color, intent.material) if value):
            return {"error_code": "edit_target_not_in_request"}
    return {"intent": intent.model_dump(mode="json")}


def _document(ctx: AgentContext, _state: ProductState) -> dict:
    document = ctx.tool(
        DOCUMENT_REVIEW, {key: ctx.task.input_payload.get(key) for key in ("import_job_id", "draft_id")}
    )
    if document.summary is None:
        return {"error_code": "source_review_not_ready"}
    evidence_ids = [claim["evidence_id"] for row in document.drafts for claim in row["claims"]]
    return {
        "source": {
            "import_job_id": str(document.import_job_id),
            "evidence_ids": evidence_ids,
            "draft_count": document.summary["draft_count"],
        }
    }


def _catalog(ctx: AgentContext, state: ProductState) -> dict:
    intent = state["intent"]
    scope = {key: ctx.task.input_payload.get(key) for key in ("product_id", "supplier_id")}
    if intent["operation"] == "lookup":
        results = ctx.tool(PRODUCT_LOOKUP, {**intent, **scope, "variant_id": ctx.task.input_payload.get("variant_id")})
        return {"lookup": results.model_dump(mode="json")}
    target = {key: intent.get(key) for key in ("target", "color", "material")}
    target["scope"] = "variant" if intent["operation"] in VARIANT_EDITS else "product"
    outcome = ctx.tool(LOCATE_EDIT, {**target, "variant_id": ctx.task.input_payload.get("variant_id"), **scope})
    if not outcome.candidates:
        return {"error_code": "edit_target_not_found"}
    return outcome.model_dump(mode="json")


def _select(_ctx: AgentContext, state: ProductState) -> dict:
    response = interrupt({"action": "select_target", "candidate_count": len(state["candidates"])})
    choice = TargetSelection.choose(state["candidates"], response["input"])
    return {"chosen": choice, "last_resume_seq": response["sequence"]}


def _prepare(_ctx: AgentContext, state: ProductState) -> dict:
    selection = state.get("chosen") or state["candidates"][0]
    intent = state["intent"]
    field = FIELD_EDITS.get(intent["operation"])
    try:
        if field:
            proposal = PrepareFieldEdit(candidate=selection, field=field, new_value=intent["new_value"])
        else:
            proposal = PrepareRename(candidate=selection, new_name=intent["new_name"])
    except ValidationError:
        raise AgentFault("graph_proposal_invalid") from None
    return {"proposal": proposal.model_dump(mode="json")}


def _approval(ctx: AgentContext, _state: ProductState) -> dict:
    response = interrupt({"action": "check_publication", "approval_system": "specsync_review"})
    existing = (ctx.task.result_payload or {}).get("change_set_id")
    # An interrupted planning attempt can leave a graph checkpoint ahead of the task row.
    # Only a proposal already acknowledged by the business transaction can be reviewed here.
    status = ctx.tool(READ_CHANGE_STATUS, {"change_set_id": existing}).status if existing else "proposed"
    return {"change_status": status, "last_resume_seq": response["sequence"]}


def build_product_graph(ctx: AgentContext) -> StateGraph:
    graph = StateGraph(ProductState)
    node_roles = {}
    for name, role, handler in (
        ("orchestrator", "orchestrator", _orchestrate),
        ("document", "document", _document),
        ("catalog", "catalog", _catalog),
        ("select_target", "catalog", _select),
        ("prepare_change", "change", _prepare),
        ("approval", "change", _approval),
    ):
        graph.add_node(name, trace_node(ctx, role, name, handler))
        node_roles[name] = role
    graph.add_edge(START, "orchestrator")

    def after_plan(state: ProductState) -> Literal["approval", "document", "catalog", "__end__"]:
        if state.get("error_code"):
            return END
        if state.get("proposal"):
            return "approval"
        return "document" if ctx.task.input_payload.get("import_job_id") else "catalog"

    def after_document(state: ProductState) -> Literal["catalog", "__end__"]:
        return END if state.get("error_code") else "catalog"

    def after_catalog(state: ProductState) -> Literal["prepare_change", "select_target", "__end__"]:
        if state.get("error_code") or "lookup" in state:
            return END
        if len(state["candidates"]) == 1 and not state["truncated"]:
            return "prepare_change"
        return "select_target"

    def after_selection(state: ProductState) -> Literal["prepare_change", "select_target"]:
        return "prepare_change" if state.get("chosen") else "select_target"

    def after_review(state: ProductState) -> Literal["approval", "__end__"]:
        return END if state.get("change_status") in TERMINAL_CHANGE_STATUS else "approval"

    graph.add_conditional_edges(
        "orchestrator", trace_route(ctx, "orchestrator", "orchestrator", after_plan, node_roles)
    )
    graph.add_conditional_edges("document", trace_route(ctx, "document", "document", after_document, node_roles))
    graph.add_conditional_edges("catalog", trace_route(ctx, "catalog", "catalog", after_catalog, node_roles))
    graph.add_conditional_edges(
        "select_target", trace_route(ctx, "catalog", "select_target", after_selection, node_roles)
    )
    graph.add_edge("prepare_change", "approval")
    graph.add_conditional_edges("approval", after_review)
    return graph


def run_product_graph(ctx: AgentContext) -> StepResult:
    previous = ctx.task.result_payload or {}
    recovered = previous.get("_graph_product_plan")
    initial = {"proposal": recovered} if recovered else {}
    if recovered:
        # Keep already-consumed manual target choices out of a rebuilt approval interrupt.
        initial["last_resume_seq"] = previous.get("_graph_ack_sequence", 0)
    sequence = ctx.task.input_payload.get("_graph_resume_seq", 0)
    resume = {"sequence": sequence, "input": ctx.task.resume_payload or {}} if sequence else None
    progress = advance(ctx, WORKFLOW, build_product_graph, initial, resume)
    state = progress.values
    data = {
        "graph_workflow": WORKFLOW,
        "graph_checkpoint_id": progress.checkpoint_id,
        "graph_interrupts": progress.interrupts,
        "_graph_ack_sequence": state.get("last_resume_seq", 0),
    }
    if state.get("error_code"):
        return StepResult("failed", data=data, error_code=state["error_code"])
    for key in ("intent", "source", "lookup", "candidates", "truncated", "change_status"):
        if key in state:
            data[key] = state[key]
    proposed = state.get("proposal")
    if recovered and proposed != recovered:
        raise AgentFault("graph_proposal_conflict")
    if proposed:
        tool = PROPOSE_FIELD_EDIT if "field" in proposed else PROPOSE_RENAME
        try:
            proposal = tool.input_model.model_validate(proposed).model_dump(mode="json")
        except ValidationError:
            raise AgentFault("graph_proposal_invalid") from None
        data["_graph_product_plan"] = proposal
        data["selection_required"] = False
        if not previous.get("change_set_id"):
            change = replace(ctx, role="change").tool(tool, proposal)
            data["change_set_id"] = str(change.change_set_id)
            data["change_status"] = "proposed"
        if not progress.interrupts and state.get("change_status") in TERMINAL_CHANGE_STATUS:
            return StepResult("succeeded", data=data)
        return StepResult("waiting_for_review", STEP, data)
    if progress.interrupts:
        return StepResult("waiting_for_review", STEP, {**data, "selection_required": True})
    return StepResult("succeeded", data=data)
