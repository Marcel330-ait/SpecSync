"""Check the private catalog before public web research and draft a reply for review."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from sqlalchemy import func, or_, select

from ..catalog import normalize_supplier_code
from ..common import ApiError
from ..models import Product, ProductVariant, SupplierIdentifier
from ..schemas import Input
from . import public_agent_search
from .business import _requested_quantity
from .contracts import AgentContext, AgentFault, ModelReply, StepResult, Tool
from .graph_nodes import trace_node, trace_route
from .graph_runtime import advance
from .public_sourcing import (
    _AGENT_TASK_KEY,
    _MAX_SOURCES,
    _RESULT_KEY,
    PUBLIC_AGENT_INPUT,
    AgentSearchMetadata,
    CatalogSource,
    ResearchRequest,
    ResearchRound,
    ReviewedSource,
    _price_status,
    _private_wish,
    _record_round,
    _reply_draft,
    _require_open,
)

WORKFLOW = "public_web_sourcing_v1"
_SEARCH_OPERATION = "public_sourcing_web_search"
_TRANSIENT_PROVIDER_ERRORS = {
    "public_agent_search_rate_limited",
    "public_agent_search_timeout",
    "public_agent_search_unavailable",
}


class WebEvidence(Input):
    sources: list[ReviewedSource]
    search: AgentSearchMetadata


class CatalogEvidence(Input):
    sources: list[CatalogSource]


class PublicSourcingState(TypedDict, total=False):
    inquiry: dict
    catalog: dict
    evidence: dict
    web_unavailable: bool
    research: dict


def _inquiry(ctx: AgentContext, *, lock: bool = False):
    try:
        wish_id = UUID(ctx.task.result_payload["wish_id"])
    except (ValueError, TypeError, KeyError):
        raise AgentFault("public_agent_inquiry_invalid") from None
    wish = _private_wish(ctx.db, ctx.actor, wish_id, lock=lock)
    _require_open(wish)
    if wish.request_details.get(_AGENT_TASK_KEY) != str(ctx.task.task_id) or str(
        wish.origin_message_id
    ) != ctx.task.input_payload.get("message_id"):
        raise AgentFault("public_agent_inquiry_out_of_scope")
    return wish


class _WebSearchProvider:
    """Use the existing reservation and model trace for this dedicated hosted tool."""

    name = "responses"

    @property
    def model(self):
        return public_agent_search._configured_model()

    def estimate(self, _payload, _schema, _image):
        # Reserve a bounded allowance for tool-augmented context and provider calls.
        return 32_000, 250_000

    def generate(self, operation, payload, _schema, image):
        if operation != _SEARCH_OPERATION or image is not None or set(payload) != {"query"}:
            raise AgentFault("model_operation_unsupported")
        try:
            reply = public_agent_search.search_with_agent(payload["query"])
        except public_agent_search.PublicAgentSearchError as error:
            raise AgentFault(error.code, retryable=error.code in _TRANSIENT_PROVIDER_ERRORS) from None
        evidence = WebEvidence(
            sources=[
                ReviewedSource(title=hit.title, url=hit.url, description=hit.description, price_status="unconfirmed")
                for hit in reply.sources
            ],
            search=AgentSearchMetadata(
                model=reply.model,
                response_id=reply.response_id,
                web_search_calls=reply.web_search_calls,
                input_tokens=reply.input_tokens,
                output_tokens=reply.output_tokens,
            ),
        )
        return ModelReply(
            evidence.model_dump(mode="json"),
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            cost_micros=None,
        )


def _search_web(ctx: AgentContext, request: ResearchRequest) -> WebEvidence:
    _inquiry(ctx)
    provider = replace(ctx, provider=_WebSearchProvider(), fallback_provider=None, model_health=None)
    # The approved budget is compared locally. Do not forward mail, names, IDs, or photos to the hosted tool.
    return provider.infer(_SEARCH_OPERATION, {"query": request.query}, WebEvidence)


PUBLIC_WEB_SEARCH = Tool(
    "search_public_product_pages", frozenset({"sourcing"}), ResearchRequest, WebEvidence, _search_web, owner_only=True
)


def _search_catalog(ctx: AgentContext, request: ResearchRequest) -> CatalogEvidence:
    _inquiry(ctx)
    matching_variant = (
        select(ProductVariant.variant_id)
        .where(
            ProductVariant.company_id == SupplierIdentifier.company_id,
            ProductVariant.product_id == SupplierIdentifier.product_id,
            ProductVariant.variant_id == SupplierIdentifier.variant_id,
            ProductVariant.status == "active",
            ProductVariant.deleted_at.is_(None),
        )
        .exists()
    )
    verified_code = (
        select(SupplierIdentifier.identifier_id)
        .where(
            SupplierIdentifier.company_id == ctx.actor.company_id,
            SupplierIdentifier.product_id == Product.product_id,
            SupplierIdentifier.verification_status == "verified",
            SupplierIdentifier.normalized_code == normalize_supplier_code(request.query),
            or_(SupplierIdentifier.variant_id.is_(None), matching_variant),
        )
        .exists()
    )
    exact_name = func.lower(func.btrim(Product.name)) == func.lower(request.query)
    rows = ctx.db.execute(
        select(Product.product_id, Product.name, verified_code.label("matched_code"))
        .where(
            Product.company_id == ctx.actor.company_id,
            Product.deleted_at.is_(None),
            Product.lifecycle_status == "active",
            exact_name | verified_code,
        )
        .order_by(verified_code.desc(), Product.product_id)
        .limit(_MAX_SOURCES)
    )
    return CatalogEvidence(
        sources=[
            CatalogSource(product_id=product_id, title=title, match="style_code" if by_code else "name")
            for product_id, title, by_code in rows
        ]
    )


PRIVATE_CATALOG_SEARCH = Tool(
    "search_private_sourcing_catalog",
    frozenset({"catalog"}),
    ResearchRequest,
    CatalogEvidence,
    _search_catalog,
    owner_only=True,
)


def _orchestrate(ctx: AgentContext, _state: PublicSourcingState) -> dict:
    _inquiry(ctx)
    request = ResearchRequest.model_validate(ctx.task.input_payload[PUBLIC_AGENT_INPUT])
    return {"inquiry": request.model_dump(mode="json")}


def _catalog(ctx: AgentContext, state: PublicSourcingState) -> dict:
    return {"catalog": ctx.tool(PRIVATE_CATALOG_SEARCH, state["inquiry"]).model_dump(mode="json")}


def _after_catalog(state: PublicSourcingState) -> Literal["sourcing", "communication"]:
    return "communication" if state["catalog"]["sources"] else "sourcing"


def _source(ctx: AgentContext, state: PublicSourcingState) -> dict:
    if not public_agent_search.web_agent_configured():
        return {"web_unavailable": True}
    return {"evidence": ctx.tool(PUBLIC_WEB_SEARCH, state["inquiry"]).model_dump(mode="json")}


def _candidate_reply(
    request: ResearchRequest,
    reviewed: list[ReviewedSource],
    catalog: list[CatalogSource],
    public: list[ReviewedSource],
    *,
    quantity_known: bool,
) -> str:
    def single_line(text: str) -> str:
        return " ".join(text.split())

    if catalog:
        candidates = [f"- {single_line(source.title)}" for source in catalog[:3]]
    elif not any(source.price_status == "within_budget" for source in reviewed):
        candidates = [f"- {single_line(source.title)} ({source.url})" for source in public[:3]]
    else:
        candidates = []
    reply = _reply_draft(
        request.budget, reviewed, quantity_known=quantity_known, approximate_dollars=request.approximate_dollars
    )
    if not candidates:
        return reply
    listings = "\n".join(candidates)
    return (
        f"Here are possible product matches for your request:\n{listings}\n\n"
        "Price, availability, minimum order quantity and lead time are subject to confirmation.\n\n"
        f"{reply}"
    )


def _communicate(ctx: AgentContext, state: PublicSourcingState) -> dict:
    wish = _inquiry(ctx)
    request = ResearchRequest.model_validate(state["inquiry"])
    evidence = WebEvidence.model_validate(state["evidence"]) if "evidence" in state else None
    catalog = CatalogEvidence.model_validate(state["catalog"]).sources if "catalog" in state else []
    previous = wish.request_details.get(_RESULT_KEY, [])
    reviewed = []
    if previous and previous[-1]["query"] == request.query:
        reviewed = [
            source.model_copy(update={"price_status": _price_status(source, request.budget)})
            for source in ResearchRound.model_validate(previous[-1]).sources
        ]
    web_state = "not_needed" if catalog else "completed" if evidence else "unavailable"
    public = evidence.sources if evidence else []
    current = ResearchRound(
        query=request.query,
        budget=request.budget,
        stage="reply_pending_review" if request.budget else "awaiting_budget",
        sources=reviewed,
        draft=_candidate_reply(
            request, reviewed, catalog, public, quantity_known=_requested_quantity(wish.description) is not None
        ),
        updated_at=datetime.now(UTC),
        mode="agent",
        task_id=ctx.task.task_id,
        agent_sources=public,
        agent_search=evidence.search if evidence else None,
        catalog_checked="catalog" in state,
        catalog_sources=catalog,
        web_search_state=web_state,
        approximate_dollars=request.approximate_dollars,
    )
    return {"research": current.model_dump(mode="json")}


def _build_graph(ctx: AgentContext) -> StateGraph:
    graph = StateGraph(PublicSourcingState)
    graph.add_node("orchestrator", trace_node(ctx, "orchestrator", "orchestrator", _orchestrate, handoff_to="catalog"))
    graph.add_node("catalog", trace_node(ctx, "catalog", "catalog", _catalog))
    graph.add_node("sourcing", trace_node(ctx, "sourcing", "sourcing", _source, handoff_to="communication"))
    graph.add_node("communication", trace_node(ctx, "communication", "communication", _communicate))
    graph.add_edge(START, "orchestrator")
    graph.add_edge("orchestrator", "catalog")
    graph.add_conditional_edges(
        "catalog",
        trace_route(
            ctx, "catalog", "catalog", _after_catalog, {"sourcing": "sourcing", "communication": "communication"}
        ),
    )
    graph.add_edge("sourcing", "communication")
    graph.add_edge("communication", END)
    return graph


def run_public_sourcing_graph(ctx: AgentContext) -> StepResult:
    try:
        progress = advance(ctx, WORKFLOW, _build_graph, {})
        if progress.interrupts or progress.next_nodes or "research" not in progress.values:
            raise AgentFault("agent_graph_state_invalid")
        wish = _inquiry(ctx, lock=True)
    except ApiError as error:
        raise AgentFault(error.code) from None
    round_result = ResearchRound.model_validate(progress.values["research"])
    # Domain write and task completion land in the same fenced worker transaction.
    _record_round(ctx.db, ctx.actor, wish, round_result)
    return StepResult(
        "succeeded",
        "customer_reply",
        {
            "graph_workflow": WORKFLOW,
            "graph_checkpoint_id": progress.checkpoint_id,
            "public_sourcing": round_result.model_dump(mode="json"),
            "customer_reply_draft": round_result.draft,
            "customer_reply_channel": "gmail",
            "customer_reply_status": "pending_review",
        },
    )
