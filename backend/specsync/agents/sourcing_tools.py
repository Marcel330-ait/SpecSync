"""Tenant-scoped tools for the collaborative sourcing workflow."""

from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select

from ..schemas import Input
from .business import (
    BusinessTaskInput,
    _has_unverified_quotes,
    _is_gmail_wish,
    _scope,
    _send_supplier_inquiry,
    _wish_status,
)
from .business_models import ChannelMessage, SupplierChannelConsent, SupplierInquiry, WishCandidate, WishRequest
from .contracts import AgentContext, AgentFault, Tool

DEFAULT_REPLY_WINDOW_SECONDS = 300
SupplierStatus = Literal["ready_to_send", "waiting_for_reply", "replied", "timed_out", "not_authorized", "failed"]


class SourcingPlan(Input):
    supplier_ids: list[UUID]
    candidate_ids: list[UUID]
    reason: Literal["supplier_selection_required", "supplier_query_required"] | None = None


class SupplierRequest(BusinessTaskInput):
    supplier_id: UUID


class SupplierObservation(Input):
    supplier_id: UUID
    status: SupplierStatus
    inquiry_id: UUID | None = None
    supplier_reply_message_id: UUID | None = None
    deadline_at: datetime | None = None


class ReconcileRequest(BusinessTaskInput):
    send_to: Annotated[list[UUID], Field(max_length=6)] = Field(default_factory=list)
    review_suppliers: Annotated[list[UUID], Field(max_length=6)] = Field(default_factory=list)
    phase: Literal["wait", "review"]


class ReconciledSuppliers(Input):
    wish_status: str
    observations: list[SupplierObservation] = Field(default_factory=list)
    delay_seconds: int = 0


def _selected(wish: WishRequest) -> list[UUID]:
    if _is_gmail_wish(wish):
        return []
    details = wish.request_details
    if "supplier_ids" in details:
        return [UUID(value) for value in details["supplier_ids"]]
    return [UUID(details["supplier_id"])] if details.get("supplier_id") else []


def _inquiries(ctx: AgentContext, wish: WishRequest) -> dict[UUID, SupplierInquiry]:
    records = ctx.db.scalars(
        select(SupplierInquiry).where(
            SupplierInquiry.company_id == ctx.actor.company_id,
            SupplierInquiry.wish_id == wish.wish_id,
            SupplierInquiry.supplier_id.in_(_selected(wish)),
        )
    )
    return {item.supplier_id: item for item in records}


def _candidate_ids(ctx: AgentContext, wish: WishRequest) -> list[UUID]:
    return list(
        ctx.db.scalars(
            select(WishCandidate.candidate_id)
            .where(
                WishCandidate.company_id == ctx.actor.company_id,
                WishCandidate.wish_id == wish.wish_id,
                WishCandidate.status != "rejected",
            )
            .order_by(WishCandidate.created_at, WishCandidate.candidate_id)
            .limit(20)
        )
    )


def _plan(ctx: AgentContext, request: BusinessTaskInput) -> SourcingPlan:
    wish, _ = _scope(ctx, request, lock=False)
    candidate_ids = _candidate_ids(ctx, wish)
    if _is_gmail_wish(wish):
        return SourcingPlan(supplier_ids=[], candidate_ids=candidate_ids)
    selected = _selected(wish)
    if candidate_ids and not _inquiries(ctx, wish):
        return SourcingPlan(supplier_ids=[], candidate_ids=candidate_ids)
    if not selected:
        return SourcingPlan(supplier_ids=[], candidate_ids=candidate_ids, reason="supplier_selection_required")
    if not wish.request_details.get("catalog_query"):
        return SourcingPlan(supplier_ids=[], candidate_ids=candidate_ids, reason="supplier_query_required")
    return SourcingPlan(supplier_ids=selected, candidate_ids=candidate_ids)


def _observe(
    ctx: AgentContext,
    wish: WishRequest,
    connection_id: UUID,
    supplier_id: UUID,
    inquiry: SupplierInquiry | None,
    now: datetime,
) -> SupplierObservation:
    result = {"supplier_id": supplier_id, "inquiry_id": inquiry.inquiry_id if inquiry else None}
    consent = ctx.db.get(SupplierChannelConsent, (ctx.actor.company_id, connection_id, supplier_id))
    if consent is None or not consent.opted_in:
        return SupplierObservation(**result, status="not_authorized")
    if inquiry is None:
        return SupplierObservation(**result, status="ready_to_send")
    if inquiry.status != "sent" or inquiry.sent_at is None:
        return SupplierObservation(**result, status="failed")

    timeout = wish.request_details.get("supplier_reply_timeout_seconds", DEFAULT_REPLY_WINDOW_SECONDS)
    deadline_at = inquiry.sent_at + timedelta(seconds=timeout)
    received_at = func.coalesce(ChannelMessage.received_at, ChannelMessage.created_at)
    reply_id = ctx.db.scalar(
        select(ChannelMessage.message_id)
        .where(
            ChannelMessage.company_id == ctx.actor.company_id,
            ChannelMessage.connection_id == connection_id,
            ChannelMessage.conversation_id == inquiry.conversation_id,
            ChannelMessage.direction == "inbound",
            received_at <= deadline_at,
        )
        .order_by(received_at.desc(), ChannelMessage.message_id)
        .limit(1)
    )
    status = "replied" if reply_id else "timed_out" if now >= deadline_at else "waiting_for_reply"
    return SupplierObservation(**result, status=status, supplier_reply_message_id=reply_id, deadline_at=deadline_at)


def _read_supplier(ctx: AgentContext, request: SupplierRequest) -> SupplierObservation:
    wish, conversation = _scope(ctx, request, lock=False)
    if request.supplier_id not in _selected(wish):
        raise AgentFault("wish_supplier_out_of_scope")
    inquiry = ctx.db.scalar(
        select(SupplierInquiry).where(
            SupplierInquiry.company_id == ctx.actor.company_id,
            SupplierInquiry.wish_id == wish.wish_id,
            SupplierInquiry.supplier_id == request.supplier_id,
        )
    )
    now = ctx.db.scalar(select(func.clock_timestamp()))
    return _observe(ctx, wish, conversation.connection_id, request.supplier_id, inquiry, now)


def _reconcile(ctx: AgentContext, request: ReconcileRequest) -> ReconciledSuppliers:
    # The channel lock is shared with the owner consent endpoint and the inbound adapter.
    wish, conversation = _scope(ctx, request)
    selected = _selected(wish)
    if not set(request.send_to + request.review_suppliers).issubset(selected):
        raise AgentFault("wish_supplier_out_of_scope")
    if request.phase == "review":
        _wish_status(wish, "waiting_for_verification" if _has_unverified_quotes(ctx.db, wish) else "ready_for_review")
        ctx.db.flush()
        inquiries = _inquiries(ctx, wish) if request.review_suppliers else {}
        now = ctx.db.scalar(select(func.clock_timestamp()))
        observations = [
            _observe(ctx, wish, conversation.connection_id, supplier_id, inquiries.get(supplier_id), now)
            for supplier_id in request.review_suppliers
        ]
        return ReconciledSuppliers(wish_status=wish.status, observations=observations)

    inquiries = _inquiries(ctx, wish)
    now = ctx.db.scalar(select(func.clock_timestamp()))
    observations = []
    query = wish.request_details.get("catalog_query")
    allow_new = query and (inquiries or not _candidate_ids(ctx, wish))
    for supplier_id in selected:
        current = _observe(ctx, wish, conversation.connection_id, supplier_id, inquiries.get(supplier_id), now)
        if allow_new and supplier_id in request.send_to and current.status == "ready_to_send":
            inquiry = _send_supplier_inquiry(ctx, wish, conversation, supplier_id, query, record_delivery_failure=True)
            current = _observe(ctx, wish, conversation.connection_id, supplier_id, inquiry, now)
        observations.append(current)

    waiting_until = [item.deadline_at for item in observations if item.status == "waiting_for_reply"]
    if waiting_until:
        _wish_status(wish, "waiting_for_supplier")
    # A reply or consent can change after a branch read and before reconciliation.
    # Advance the existing graph interrupt again when no reply is still pending.
    delay = int((min(waiting_until) - now).total_seconds()) + 1 if waiting_until else 0
    return ReconciledSuppliers(wish_status=wish.status, observations=observations, delay_seconds=max(delay, 0))


SOURCING_PLAN = Tool("plan_supplier_sourcing", frozenset({"sourcing"}), BusinessTaskInput, SourcingPlan, _plan)
SUPPLIER_READ = Tool(
    "read_supplier_sourcing_state", frozenset({"sourcing"}), SupplierRequest, SupplierObservation, _read_supplier
)
SUPPLIER_RECONCILE = Tool(
    "reconcile_supplier_sourcing", frozenset({"sourcing"}), ReconcileRequest, ReconciledSuppliers, _reconcile
)
SOURCING_TOOLS = (SOURCING_PLAN, SUPPLIER_READ, SUPPLIER_RECONCILE)
