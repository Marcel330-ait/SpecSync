"""Wish Pool and durable local mock channel operations for sourcing tasks."""

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..auth import Actor, CurrentActor
from ..catalog import supplier_match
from ..common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from ..models import AgentTask, Product, ProductVariant, SourceFile, Supplier
from ..schemas import Input, Name
from .business_models import (
    ChannelConnection,
    ChannelMessage,
    Conversation,
    Customer,
    MessageAttachment,
    SupplierChannelConsent,
    SupplierInquiry,
    SupplierQuote,
    WishCandidate,
    WishRequest,
)
from .contracts import AgentContext, AgentFault, StepResult, Tool
from .image_match import ImageMatch, find_reference_matches, reference_images_for_message

router = APIRouter(tags=["Sourcing"])
ChannelIdentifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
MessageBody = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
ListLimit = Annotated[int, Query(ge=1, le=200)]
AttachmentIds = Annotated[list[UUID], Field(max_length=12)]
SupplierIds = Annotated[list[UUID], Field(min_length=1, max_length=6)]
_EXPLICIT_QUANTITY = re.compile(
    r"\b(?:quantity|qty)\s*[:：]\s*([1-9][0-9]{0,5})(?:[ \t]*(?:pcs|pieces))?\b"
    r"|(?<![\w.,+\-–—])([1-9][0-9]{0,5})[ \t]*(?:pcs|pieces)\b",
    re.IGNORECASE,
)
_QUANTITY_BEFORE = re.compile(
    r"(?:[0-9]\s*(?:[-–—/~～]|\bto\b|\bor\b)|\b(?:about|around|at least|up to|minimum|maximum|approximately))\s*$",
    re.IGNORECASE,
)
_QUANTITY_AFTER = re.compile(
    r"(?:[.,][0-9]|\s*(?:[-–—/~～]|\bto\b|\bor\b)\s*[0-9]|\s+(?:minimum|maximum)\b)",
    re.IGNORECASE,
)


class View(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CustomerInput(Input):
    display_name: Name


class CustomerView(View):
    customer_id: UUID
    display_name: str
    created_at: datetime


class ChannelInput(Input):
    external_account_id: ChannelIdentifier


class ChannelView(View):
    connection_id: UUID
    provider: str
    external_account_id: str
    status: str
    created_at: datetime


class ConsentInput(Input):
    opted_in: bool


class ConsentView(View):
    connection_id: UUID
    supplier_id: UUID
    opted_in: bool


class QuoteInput(Input):
    price_amount: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=4)]
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class InboundInput(Input):
    provider_message_id: ChannelIdentifier
    body_text: MessageBody
    attachment_file_ids: AttachmentIds = Field(default_factory=list)
    external_thread_id: ChannelIdentifier | None = None
    customer_id: UUID | None = None
    catalog_query: Name | None = None
    supplier_id: UUID | None = None
    supplier_ids: SupplierIds | None = None
    supplier_reply_timeout_seconds: Annotated[int, Field(ge=1, le=3600)] | None = None
    inquiry_id: UUID | None = None
    quote: QuoteInput | None = None
    auto_sourcing: bool = False

    @model_validator(mode="after")
    def validate_sender(self):
        if self.customer_id is not None:
            if not self.external_thread_id or self.inquiry_id or self.quote:
                raise ValueError("Customer messages require a thread and accept no supplier reply fields.")
            if self.supplier_id is not None and self.supplier_ids is not None:
                raise ValueError("Choose either one supplier ID or a list of supplier IDs.")
            if self.supplier_ids and len(set(self.supplier_ids)) != len(self.supplier_ids):
                raise ValueError("Supplier IDs may not repeat.")
            if self.supplier_reply_timeout_seconds is not None and not (self.supplier_ids or self.supplier_id):
                raise ValueError("A supplier reply window requires at least one selected supplier.")
        elif not self.inquiry_id or not self.supplier_id or self.external_thread_id or self.catalog_query:
            raise ValueError("Supplier replies require an existing inquiry and its supplier.")
        elif self.supplier_ids is not None or self.supplier_reply_timeout_seconds is not None:
            raise ValueError("Supplier replies cannot change the sourcing scope.")
        if self.auto_sourcing and (self.customer_id is None or not (self.catalog_query or self.attachment_file_ids)):
            raise ValueError("Automatic sourcing requires a customer request with a catalog term or a reference image.")
        if len(set(self.attachment_file_ids)) != len(self.attachment_file_ids):
            raise ValueError("Attachment IDs may not repeat.")
        if any(
            "\x00" in value
            for value in (
                self.body_text,
                self.provider_message_id,
                self.external_thread_id or "",
                self.catalog_query or "",
            )
        ):
            raise ValueError("Message text and IDs may not contain a null character.")
        return self


class InboundReceipt(View):
    message_id: UUID
    conversation_id: UUID
    wish_id: UUID | None = None
    inquiry_id: UUID | None = None
    quote_id: UUID | None = None
    task_id: UUID | None = None


class ConversationView(View):
    conversation_id: UUID
    connection_id: UUID
    external_thread_id: str
    customer_id: UUID | None
    supplier_id: UUID | None
    contact_name: str | None = None
    created_at: datetime
    last_message_at: datetime | None = None


class ProviderAttachmentView(View):
    filename: str | None = None
    mime_type: str
    size_bytes: int | None = None


class MessageView(View):
    message_id: UUID
    conversation_id: UUID
    direction: Literal["inbound", "outbound"]
    body_text: str
    subject: str | None = None
    sender: str | None = None
    provider_attachments: list[ProviderAttachmentView] = Field(default_factory=list)
    attachment_file_ids: list[UUID] = Field(default_factory=list)
    created_at: datetime
    wish_id: UUID | None = None
    task_id: UUID | None = None


class WishInput(Input):
    customer_id: UUID
    description: MessageBody
    catalog_query: Name | None = None


class StartSourcingInput(Input):
    catalog_query: Name


class CandidateInput(Input):
    product_id: UUID | None = None
    variant_id: UUID | None = None
    notes: MessageBody | None = None

    @model_validator(mode="after")
    def validate_target(self):
        if (self.variant_id and not self.product_id) or not (self.product_id or self.notes):
            raise ValueError("Supply an existing catalog product or notes about an external candidate.")
        return self


class CandidateView(View):
    candidate_id: UUID
    product_id: UUID | None
    variant_id: UUID | None
    suggested_by_user: UUID | None
    suggested_by_agent: str | None
    notes: str | None
    status: str
    created_at: datetime


class InquiryView(View):
    inquiry_id: UUID
    supplier_id: UUID
    conversation_id: UUID
    status: str
    sent_at: datetime | None


class QuoteView(View):
    quote_id: UUID
    supplier_id: UUID
    inquiry_id: UUID
    message_id: UUID
    price_amount: Decimal
    currency: str
    verification_status: str


class QuoteReviewInput(Input):
    decision: Literal["verified", "rejected"]


class ReplyApprovalInput(Input):
    task_id: UUID


class ReplyApprovalView(View):
    task_id: UUID
    message_id: UUID
    conversation_id: UUID
    customer_reply_status: Literal["sent"] = "sent"


class WishView(View):
    wish_id: UUID
    customer_id: UUID
    origin_message_id: UUID | None
    description: str
    status: str
    created_at: datetime
    updated_at: datetime


class WishDetail(WishView):
    candidates: list[CandidateView]
    inquiries: list[InquiryView]
    quotes: list[QuoteView]
    inventory_status: Literal["unknown"] = "unknown"
    price_status: Literal["unknown"] = "unknown"


def _owner(actor: Actor) -> None:
    if actor.role != "owner":
        raise ApiError(403, "channel_administration_forbidden", "Company owner permission is required.")


def gmail_pilot_directory(actor: Actor) -> Path | None:
    if actor.role != "owner" or os.getenv("SPECSYNC_LOCAL_PILOT") == "1":
        return None
    try:
        identity = (
            UUID(os.environ["SPECSYNC_GMAIL_PILOT_COMPANY_ID"]),
            UUID(os.environ["SPECSYNC_GMAIL_PILOT_OWNER_ID"]),
        )
        directory = Path(os.environ["SPECSYNC_GMAIL_PILOT_DIRECTORY"])
    except (KeyError, ValueError):
        return None
    if identity != (actor.company_id, actor.user_id) or not directory.is_absolute():
        return None
    return directory


def _visible_channels(actor: Actor):
    shared = ChannelConnection.provider != "gmail"
    return shared | (ChannelConnection.gmail_owner_id == actor.user_id) if gmail_pilot_directory(actor) else shared


def _visible_wishes(actor: Actor):
    private_customer = select(Customer.customer_id).where(
        Customer.company_id == WishRequest.company_id,
        Customer.customer_id == WishRequest.customer_id,
        Customer.gmail_connection_id.is_not(None),
    )
    if gmail_pilot_directory(actor):
        private_customer = private_customer.join(
            ChannelConnection,
            (ChannelConnection.company_id == Customer.company_id)
            & (ChannelConnection.connection_id == Customer.gmail_connection_id),
        ).where(ChannelConnection.gmail_owner_id.is_distinct_from(actor.user_id))
    return ~private_customer.exists()


def _customer(db: Session, actor: Actor, customer_id: UUID) -> Customer:
    customer = db.scalar(
        select(Customer).where(
            Customer.company_id == actor.company_id,
            Customer.customer_id == customer_id,
            Customer.gmail_connection_id.is_(None),
        )
    )
    if customer is None:
        raise ApiError(404, "customer_not_found", "Customer was not found.")
    return customer


def _supplier(db: Session, actor: Actor, supplier_id: UUID) -> Supplier:
    supplier = db.scalar(
        select(Supplier).where(Supplier.company_id == actor.company_id, Supplier.supplier_id == supplier_id)
    )
    if supplier is None:
        raise ApiError(404, "supplier_not_found", "Supplier was not found.")
    return supplier


def _connection(
    db: Session, actor: Actor, connection_id: UUID, *, lock: bool = True, allow_gmail: bool = False
) -> ChannelConnection:
    query = select(ChannelConnection).where(
        ChannelConnection.company_id == actor.company_id,
        ChannelConnection.connection_id == connection_id,
        _visible_channels(actor),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    connection = db.scalar(query)
    if connection is None:
        raise ApiError(404, "channel_not_found", "Channel connection was not found.")
    if allow_gmail and connection.provider == "gmail" and connection.status == "active":
        return connection
    if connection.provider != "mock" or connection.status != "active":
        raise ApiError(409, "mock_channel_inactive", "The mock channel is not active.")
    return connection


def _wish(db: Session, actor: Actor, wish_id: UUID, *, lock: bool = False) -> WishRequest:
    statement = select(WishRequest).where(
        WishRequest.company_id == actor.company_id, WishRequest.wish_id == wish_id, _visible_wishes(actor)
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    wish = db.scalar(statement)
    if wish is None:
        raise ApiError(404, "wish_not_found", "Wish was not found.")
    return wish


def _wish_status(wish: WishRequest, status: str) -> None:
    wish.status = status
    wish.updated_at = datetime.now(UTC)


def _has_unverified_quotes(db: Session, wish: WishRequest) -> bool:
    return (
        db.scalar(
            select(SupplierQuote.quote_id)
            .where(
                SupplierQuote.company_id == wish.company_id,
                SupplierQuote.wish_id == wish.wish_id,
                SupplierQuote.verification_status == "unverified",
            )
            .limit(1)
        )
        is not None
    )


def _attach(db: Session, company_id: UUID, message_id: UUID, source_ids: list[UUID]) -> None:
    if not source_ids:
        return
    available = db.scalars(
        select(SourceFile.file_id).where(
            SourceFile.company_id == company_id, SourceFile.file_id.in_(source_ids), SourceFile.state == "available"
        )
    ).all()
    if len(available) != len(source_ids):
        raise ApiError(404, "attachment_not_found", "An attachment was not available in this company.")
    db.add_all(
        MessageAttachment(company_id=company_id, message_id=message_id, file_id=file_id) for file_id in available
    )


def _conversation(
    db: Session,
    actor: Actor,
    connection_id: UUID,
    thread_id: str,
    *,
    customer_id: UUID | None = None,
    supplier_id: UUID | None = None,
) -> Conversation:
    conversation = db.scalar(
        select(Conversation).where(
            Conversation.company_id == actor.company_id,
            Conversation.connection_id == connection_id,
            Conversation.external_thread_id == thread_id,
        )
    )
    if conversation is not None:
        if (conversation.customer_id, conversation.supplier_id) != (customer_id, supplier_id):
            raise ApiError(409, "thread_sender_conflict", "The thread is already bound to a different sender.")
        return conversation
    conversation = Conversation(
        company_id=actor.company_id,
        connection_id=connection_id,
        external_thread_id=thread_id,
        customer_id=customer_id,
        supplier_id=supplier_id,
    )
    db.add(conversation)
    db.flush()
    return conversation


def _message(db: Session, company_id: UUID, connection_id: UUID, provider_id: str) -> ChannelMessage | None:
    return db.scalar(
        select(ChannelMessage).where(
            ChannelMessage.company_id == company_id,
            ChannelMessage.connection_id == connection_id,
            ChannelMessage.provider_message_id == provider_id,
        )
    )


def _inbound_fields(body: InboundInput, *, mode: Literal["python", "json"]) -> dict:
    fields = body.model_dump(mode=mode)
    for name in ("supplier_ids", "supplier_reply_timeout_seconds"):
        if fields[name] is None:
            # Older provider receipts and HTTP keys used the original field set.
            fields.pop(name)
    if body.supplier_ids is not None:
        fields["supplier_ids"].sort()
    if not body.auto_sourcing:
        fields.pop("auto_sourcing")
    return fields


def _digest(body: InboundInput) -> str:
    value = _inbound_fields(body, mode="json")
    value["attachment_file_ids"].sort()
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _message_wish_links(db: Session, actor: Actor, message_ids: list[UUID]) -> dict[UUID, tuple[UUID, UUID | None]]:
    return {
        message_id: (wish_id, task_id)
        for message_id, wish_id, task_id in db.execute(
            select(WishRequest.origin_message_id, WishRequest.wish_id, AgentTask.task_id)
            .outerjoin(
                AgentTask,
                and_(
                    AgentTask.company_id == WishRequest.company_id,
                    AgentTask.task_id == WishRequest.sourcing_task_id,
                    AgentTask.requested_by == actor.user_id,
                ),
            )
            .where(WishRequest.company_id == actor.company_id, WishRequest.origin_message_id.in_(message_ids))
        )
    }


def _inbound_receipt(db: Session, actor: Actor, message: ChannelMessage, *, inquiry_id: UUID | None = None) -> dict:
    wish_id, task_id = _message_wish_links(db, actor, [message.message_id]).get(message.message_id, (None, None))
    quote_id = db.scalar(
        select(SupplierQuote.quote_id).where(
            SupplierQuote.company_id == message.company_id, SupplierQuote.message_id == message.message_id
        )
    )
    if inquiry_id is not None:
        wish_id = db.scalar(
            select(SupplierInquiry.wish_id).where(
                SupplierInquiry.company_id == message.company_id, SupplierInquiry.inquiry_id == inquiry_id
            )
        )
    return InboundReceipt(
        message_id=message.message_id,
        conversation_id=message.conversation_id,
        wish_id=wish_id,
        inquiry_id=inquiry_id,
        quote_id=quote_id,
        task_id=task_id,
    ).model_dump(mode="json")


def _record_inbound(db: Session, actor: Actor, connection_id: UUID, body: InboundInput) -> dict:
    # The connection lock serializes provider redeliveries across different HTTP idempotency keys.
    _connection(db, actor, connection_id)
    provider_id = f"inbound:{body.provider_message_id}"
    fingerprint = _digest(body)
    prior = _message(db, actor.company_id, connection_id, provider_id)
    if prior is not None:
        if prior.payload_sha256 != fingerprint:
            raise ApiError(409, "provider_message_conflict", "The provider message ID belongs to different content.")
        return _inbound_receipt(db, actor, prior, inquiry_id=body.inquiry_id)

    inquiry = None
    if body.customer_id is not None:
        _customer(db, actor, body.customer_id)
        selected = body.supplier_ids or ([body.supplier_id] if body.supplier_id else [])
        for supplier_id in selected:
            _supplier(db, actor, supplier_id)
        conversation = _conversation(
            db, actor, connection_id, f"customer:{body.external_thread_id}", customer_id=body.customer_id
        )
    else:
        result = db.execute(
            select(SupplierInquiry, Conversation)
            .join(
                Conversation,
                (Conversation.company_id == SupplierInquiry.company_id)
                & (Conversation.conversation_id == SupplierInquiry.conversation_id),
            )
            .where(
                SupplierInquiry.company_id == actor.company_id,
                SupplierInquiry.inquiry_id == body.inquiry_id,
                SupplierInquiry.supplier_id == body.supplier_id,
                SupplierInquiry.status == "sent",
                Conversation.connection_id == connection_id,
                Conversation.supplier_id == body.supplier_id,
            )
        ).one_or_none()
        if result is None:
            raise ApiError(404, "inquiry_not_found", "This channel has no sent inquiry for that supplier.")
        inquiry, conversation = result

    message = ChannelMessage(
        company_id=actor.company_id,
        conversation_id=conversation.conversation_id,
        connection_id=connection_id,
        provider_message_id=provider_id,
        payload_sha256=fingerprint,
        direction="inbound",
        body_text=body.body_text,
        received_at=datetime.now(UTC),
    )
    db.add(message)
    db.flush()
    _attach(db, actor.company_id, message.message_id, body.attachment_file_ids)
    if inquiry is not None:
        wish = _wish(db, actor, inquiry.wish_id, lock=True)
        if body.quote is not None:
            db.add(
                SupplierQuote(
                    company_id=actor.company_id,
                    supplier_id=inquiry.supplier_id,
                    wish_id=wish.wish_id,
                    inquiry_id=inquiry.inquiry_id,
                    message_id=message.message_id,
                    **body.quote.model_dump(),
                )
            )
        if wish.status not in {"resolved", "closed"} and not (
            wish.status == "waiting_for_supplier" and "supplier_ids" in wish.request_details
        ):
            pending_quote = body.quote is not None or _has_unverified_quotes(db, wish)
            _wish_status(wish, "waiting_for_verification" if pending_quote else "ready_for_review")
        db.execute(
            update(AgentTask)
            .where(
                AgentTask.company_id == actor.company_id,
                AgentTask.task_kind == "sourcing",
                AgentTask.status == "waiting_for_input",
                AgentTask.result_payload["wish_id"].as_string() == str(wish.wish_id),
                AgentTask.result_payload["_graph_auto_wake"].as_boolean().is_(True),
            )
            .values(next_available_at=func.clock_timestamp())
        )
    else:
        details = {}
        if body.catalog_query is not None:
            details["catalog_query"] = body.catalog_query
        if body.supplier_id is not None:
            details["supplier_id"] = str(body.supplier_id)
        if body.supplier_ids is not None:
            details["supplier_ids"] = sorted(map(str, body.supplier_ids))
        if body.supplier_reply_timeout_seconds is not None:
            details["supplier_reply_timeout_seconds"] = body.supplier_reply_timeout_seconds
        wish = WishRequest(
            company_id=actor.company_id,
            customer_id=body.customer_id,
            origin_message_id=message.message_id,
            description=body.body_text,
            request_details=details,
        )
        db.add(wish)
        if body.auto_sourcing:
            db.flush()
            wish.sourcing_task_id = _queue_inbound_sourcing(
                db, actor, message.message_id, body.catalog_query, body.attachment_file_ids
            )
    db.flush()
    audit(db, actor, "mock_channel.inbound_recorded", "channel_message", message.message_id)
    return _inbound_receipt(db, actor, message, inquiry_id=body.inquiry_id)


def _queue_inbound_sourcing(
    db: Session,
    actor: Actor,
    message_id: UUID,
    catalog_query: str | None,
    source_file_ids: list[UUID],
    *,
    allow_gmail: bool = False,
) -> UUID:
    from .api import TaskCreate, _insert_task

    if not catalog_query and not reference_images_for_message(db, actor.company_id, message_id, source_file_ids):
        raise ApiError(
            422,
            "sourcing_reference_required",
            "Enter a catalog term or select a supported PNG or JPEG reference image under the photo matching limit.",
        )
    task = _insert_task(
        db,
        actor,
        TaskCreate(
            kind="sourcing",
            goal="Find catalog candidates for the incoming customer request and prepare a reply for review.",
            source_file_ids=source_file_ids,
            input={"message_id": str(message_id)},
        ),
        "langgraph",
        allow_gmail=allow_gmail,
    )
    return task.task_id


@router.get("/connections", response_model=list[ChannelView])
def list_connections(db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    return db.scalars(
        select(ChannelConnection)
        .where(ChannelConnection.company_id == actor.company_id, _visible_channels(actor))
        .order_by(ChannelConnection.created_at.desc(), ChannelConnection.connection_id)
        .limit(limit)
    ).all()


@router.post("/connections/mock", response_model=ChannelView, status_code=201)
def create_mock_connection(body: ChannelInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    _owner(actor)

    def create():
        if "\x00" in body.external_account_id:
            raise ApiError(422, "invalid_account_id", "The account identifier contains a null character.")
        connection = db.scalar(
            insert(ChannelConnection)
            .values(company_id=actor.company_id, provider="mock", **body.model_dump())
            .on_conflict_do_nothing(index_elements=["company_id", "provider", "external_account_id"])
            .returning(ChannelConnection)
        )
        if connection is None:
            raise ApiError(409, "channel_already_exists", "This mock account is already connected.")
        audit(db, actor, "mock_channel.connected", "channel_connection", connection.connection_id)
        return ChannelView.model_validate(connection).model_dump(mode="json")

    result = idempotent(db, actor, "mock_channel.connect", key, body.model_dump(), create)
    db.commit()
    return result


@router.post("/connections/{connection_id}/revoke", response_model=ChannelView)
def revoke_mock_connection(connection_id: UUID, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    _owner(actor)

    def revoke():
        connection = _connection(db, actor, connection_id)
        connection.status = "revoked"
        audit(db, actor, "mock_channel.revoked", "channel_connection", connection_id)
        return ChannelView.model_validate(connection).model_dump(mode="json")

    result = idempotent(db, actor, "mock_channel.revoke", key, {"connection_id": connection_id}, revoke)
    db.commit()
    return result


@router.put("/connections/{connection_id}/suppliers/{supplier_id}/consent", response_model=ConsentView)
def set_supplier_consent(
    connection_id: UUID, supplier_id: UUID, body: ConsentInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
):
    _owner(actor)

    def update():
        _connection(db, actor, connection_id)
        _supplier(db, actor, supplier_id)
        values = {"authorized_by": actor.user_id, "opted_in": body.opted_in, "updated_at": datetime.now(UTC)}
        db.execute(
            insert(SupplierChannelConsent)
            .values(company_id=actor.company_id, connection_id=connection_id, supplier_id=supplier_id, **values)
            .on_conflict_do_update(index_elements=["company_id", "connection_id", "supplier_id"], set_=values)
        )
        audit(
            db,
            actor,
            "mock_channel.supplier_consent",
            "channel_connection",
            connection_id,
            after={"supplier_id": str(supplier_id), "opted_in": body.opted_in},
        )
        return ConsentView(connection_id=connection_id, supplier_id=supplier_id, opted_in=body.opted_in).model_dump(
            mode="json"
        )

    payload = {"connection_id": connection_id, "supplier_id": supplier_id, **body.model_dump()}
    result = idempotent(db, actor, "mock_channel.supplier_consent", key, payload, update)
    db.commit()
    return result


@router.get("/connections/{connection_id}/supplier-consents", response_model=list[ConsentView])
def list_supplier_consent(connection_id: UUID, db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    _owner(actor)
    connection = db.scalar(
        select(ChannelConnection.connection_id).where(
            ChannelConnection.company_id == actor.company_id,
            ChannelConnection.connection_id == connection_id,
            ChannelConnection.provider == "mock",
        )
    )
    if connection is None:
        raise ApiError(404, "channel_not_found", "Channel connection was not found.")
    return db.scalars(
        select(SupplierChannelConsent)
        .where(
            SupplierChannelConsent.company_id == actor.company_id, SupplierChannelConsent.connection_id == connection_id
        )
        .order_by(SupplierChannelConsent.supplier_id)
        .limit(limit)
    ).all()


@router.post("/connections/{connection_id}/mock/inbound", response_model=InboundReceipt, status_code=201)
def mock_inbound(connection_id: UUID, body: InboundInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    _owner(actor)
    result = idempotent(
        db,
        actor,
        "mock_channel.inbound",
        key,
        {"connection_id": connection_id, **_inbound_fields(body, mode="python")},
        lambda: _record_inbound(db, actor, connection_id, body),
    )
    db.commit()
    return result


@router.get("/customers", response_model=list[CustomerView])
def list_customers(db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    return db.scalars(
        select(Customer)
        .where(Customer.company_id == actor.company_id, Customer.gmail_connection_id.is_(None))
        .order_by(Customer.created_at.desc(), Customer.customer_id)
        .limit(limit)
    ).all()


@router.post("/customers", response_model=CustomerView, status_code=201)
def create_customer(body: CustomerInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    def create():
        if "\x00" in body.display_name:
            raise ApiError(422, "invalid_customer_name", "The customer name contains a null character.")
        customer = Customer(company_id=actor.company_id, **body.model_dump())
        db.add(customer)
        db.flush()
        audit(db, actor, "customer.created", "customer", customer.customer_id)
        return CustomerView.model_validate(customer).model_dump(mode="json")

    result = idempotent(db, actor, "customer.create", key, body.model_dump(), create)
    db.commit()
    return result


@router.get("/conversations", response_model=list[ConversationView])
def list_conversations(db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    last_message_at = (
        select(func.max(func.coalesce(ChannelMessage.received_at, ChannelMessage.sent_at, ChannelMessage.created_at)))
        .where(
            ChannelMessage.company_id == Conversation.company_id,
            ChannelMessage.conversation_id == Conversation.conversation_id,
            ChannelMessage.connection_id == Conversation.connection_id,
        )
        .scalar_subquery()
    )
    statement = (
        select(Conversation, Customer.display_name, last_message_at)
        .join(
            ChannelConnection,
            (ChannelConnection.company_id == Conversation.company_id)
            & (ChannelConnection.connection_id == Conversation.connection_id),
        )
        .outerjoin(
            Customer,
            (Customer.company_id == Conversation.company_id)
            & (Customer.customer_id == Conversation.customer_id)
            & (Customer.gmail_connection_id == Conversation.connection_id),
        )
        .where(Conversation.company_id == actor.company_id, _visible_channels(actor))
    )
    if actor.role != "owner":
        statement = statement.where(Conversation.customer_id.is_not(None))
    return [
        ConversationView.model_validate(conversation).model_copy(
            update={"contact_name": name, "last_message_at": last_message}
        )
        for conversation, name, last_message in db.execute(
            statement.order_by(
                func.coalesce(last_message_at, Conversation.created_at).desc(), Conversation.conversation_id
            ).limit(limit)
        )
    ]


@router.get("/conversations/{conversation_id}/messages", response_model=list[MessageView])
def list_messages(conversation_id: UUID, db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    row = db.execute(
        select(Conversation, ChannelConnection.provider)
        .join(
            ChannelConnection,
            (ChannelConnection.company_id == Conversation.company_id)
            & (ChannelConnection.connection_id == Conversation.connection_id),
        )
        .where(
            Conversation.company_id == actor.company_id,
            Conversation.conversation_id == conversation_id,
            _visible_channels(actor),
        )
    ).one_or_none()
    if row is None or (row[0].supplier_id is not None and actor.role != "owner"):
        raise ApiError(404, "conversation_not_found", "Conversation was not found.")
    gmail = row.provider == "gmail"
    sort_date = (
        func.coalesce(ChannelMessage.received_at, ChannelMessage.created_at) if gmail else ChannelMessage.created_at
    )
    messages = db.scalars(
        select(ChannelMessage)
        .where(ChannelMessage.company_id == actor.company_id, ChannelMessage.conversation_id == conversation_id)
        .order_by(sort_date.desc(), ChannelMessage.message_id)
        .limit(limit)
    ).all()
    attachments = {message.message_id: [] for message in messages}
    if messages:
        for message_id, file_id in db.execute(
            select(MessageAttachment.message_id, MessageAttachment.file_id)
            .where(MessageAttachment.company_id == actor.company_id, MessageAttachment.message_id.in_(attachments))
            .order_by(MessageAttachment.file_id)
        ):
            attachments[message_id].append(file_id)
    wish_links = _message_wish_links(db, actor, list(attachments)) if messages else {}
    return [
        MessageView(
            message_id=message.message_id,
            conversation_id=message.conversation_id,
            direction=message.direction,
            body_text=message.body_text,
            created_at=(message.received_at or message.created_at) if gmail else message.created_at,
            attachment_file_ids=attachments[message.message_id],
            wish_id=wish_links.get(message.message_id, (None, None))[0],
            task_id=wish_links.get(message.message_id, (None, None))[1],
            subject=(message.provider_details or {}).get("subject"),
            sender=(message.provider_details or {}).get("sender"),
            provider_attachments=(message.provider_details or {}).get("provider_attachments", []),
        )
        for message in messages
    ]


@router.get("/wishes", response_model=list[WishView])
def list_wishes(db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    return db.scalars(
        select(WishRequest)
        .where(WishRequest.company_id == actor.company_id, _visible_wishes(actor))
        .order_by(WishRequest.created_at.desc(), WishRequest.wish_id)
        .limit(limit)
    ).all()


@router.post("/wishes", response_model=WishView, status_code=201)
def create_wish(body: WishInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    def create():
        _customer(db, actor, body.customer_id)
        if "\x00" in body.description or "\x00" in (body.catalog_query or ""):
            raise ApiError(422, "invalid_wish_text", "Wish text contains a null character.")
        wish = WishRequest(
            company_id=actor.company_id,
            customer_id=body.customer_id,
            description=body.description,
            request_details={"catalog_query": body.catalog_query} if body.catalog_query else {},
        )
        db.add(wish)
        db.flush()
        audit(db, actor, "wish.created", "wish", wish.wish_id)
        return WishView.model_validate(wish).model_dump(mode="json")

    result = idempotent(db, actor, "wish.create", key, body.model_dump(), create)
    db.commit()
    return result


@router.post("/wishes/{wish_id}/start-sourcing", response_model=InboundReceipt, status_code=202)
def start_inbound_sourcing(
    wish_id: UUID, body: StartSourcingInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
):
    _owner(actor)
    if "\x00" in body.catalog_query:
        raise ApiError(422, "invalid_wish_text", "Catalog search contains a null character.")

    def start() -> dict:
        message_id = _wish(db, actor, wish_id).origin_message_id
        if message_id is None:
            raise ApiError(409, "wish_not_inbound", "This request did not originate in the inbox.")
        _, conversation = _origin(db, actor, message_id)
        connection = _connection(db, actor, conversation.connection_id, allow_gmail=True)
        wish = _wish(db, actor, wish_id, lock=True)
        if wish.sourcing_task_id is not None:
            if wish.request_details.get("catalog_query") != body.catalog_query:
                raise ApiError(409, "wish_sourcing_already_started", "The request already has a sourcing task.")
        else:
            if wish.status != "new":
                raise ApiError(409, "wish_sourcing_already_started", "The request has already been processed.")
            image_ids = [image.file_id for image in reference_images_for_message(db, actor.company_id, message_id, [])]
            wish.request_details = {**wish.request_details, "catalog_query": body.catalog_query}
            wish.sourcing_task_id = _queue_inbound_sourcing(
                db, actor, message_id, body.catalog_query, image_ids, allow_gmail=connection.provider == "gmail"
            )
            wish.updated_at = datetime.now(UTC)
            db.flush()
        _, task_id = _message_wish_links(db, actor, [message_id])[message_id]
        return InboundReceipt(
            message_id=message_id, conversation_id=conversation.conversation_id, wish_id=wish_id, task_id=task_id
        ).model_dump(mode="json")

    result = idempotent(db, actor, "wish.sourcing.start", key, {"wish_id": wish_id, **body.model_dump()}, start)
    db.commit()
    return result


@router.post("/wishes/{wish_id}/quotes/{quote_id}/review", response_model=QuoteView)
def review_quote(
    wish_id: UUID, quote_id: UUID, body: QuoteReviewInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
):
    _owner(actor)

    def review():
        wish = _wish(db, actor, wish_id, lock=True)
        quote = db.scalar(
            select(SupplierQuote)
            .where(
                SupplierQuote.company_id == actor.company_id,
                SupplierQuote.wish_id == wish_id,
                SupplierQuote.quote_id == quote_id,
            )
            .with_for_update()
        )
        if quote is None:
            raise ApiError(404, "quote_not_found", "Supplier quote was not found.")
        if quote.verification_status != "unverified":
            raise ApiError(409, "quote_already_reviewed", "This supplier quote has already been reviewed.")
        quote.verification_status = body.decision
        db.flush()
        outstanding = db.scalar(
            select(SupplierQuote.quote_id)
            .where(
                SupplierQuote.company_id == actor.company_id,
                SupplierQuote.wish_id == wish_id,
                SupplierQuote.verification_status == "unverified",
            )
            .limit(1)
        )
        if outstanding is None and wish.status == "waiting_for_verification":
            _wish_status(wish, "ready_for_review")
        audit(
            db, actor, "wish.quote_reviewed", "supplier_quote", quote_id, after={"verification_status": body.decision}
        )
        return QuoteView.model_validate(quote).model_dump(mode="json")

    result = idempotent(
        db, actor, "wish.quote.review", key, {"wish_id": wish_id, "quote_id": quote_id, **body.model_dump()}, review
    )
    db.commit()
    return result


class BusinessTaskInput(Input):
    message_id: UUID


class BusinessToolOutput(Input):
    wish_id: UUID
    wish_status: str
    conversation_id: UUID | None = None
    ack_message_id: UUID | None = None
    candidate_ids: list[UUID] | None = None
    image_matches: list[ImageMatch] | None = None
    requested_quantity: int | None = None
    inquiry_id: UUID | None = None
    supplier_reply_message_id: UUID | None = None
    customer_reply_draft: str | None = None
    customer_reply_status: Literal["pending_review"] | None = None
    customer_reply_channel: Literal["gmail"] | None = None
    reason: str | None = None
    inventory_status: Literal["unknown"] = "unknown"
    price_status: Literal["unknown"] = "unknown"


def _origin(db: Session, actor: Actor, message_id: UUID) -> tuple[WishRequest, Conversation]:
    row = db.execute(
        select(WishRequest, Conversation)
        .join(
            ChannelMessage,
            (ChannelMessage.company_id == WishRequest.company_id)
            & (ChannelMessage.message_id == WishRequest.origin_message_id),
        )
        .join(
            Conversation,
            (Conversation.company_id == ChannelMessage.company_id)
            & (Conversation.conversation_id == ChannelMessage.conversation_id)
            & (Conversation.connection_id == ChannelMessage.connection_id),
        )
        .where(
            WishRequest.company_id == actor.company_id,
            ChannelMessage.message_id == message_id,
            ChannelMessage.direction == "inbound",
            Conversation.customer_id == WishRequest.customer_id,
            _visible_wishes(actor),
        )
    ).one_or_none()
    if row is None:
        raise ApiError(404, "wish_message_not_found", "This company has no wish with that inbound customer message.")
    return row[0], row[1]


def validate_business_task(
    db: Session, actor: Actor, input: dict, source_file_ids: list[UUID], *, allow_gmail: bool = False
) -> dict:
    payload = BusinessTaskInput.model_validate(input)
    wish, _ = _origin(db, actor, payload.message_id)
    if _is_gmail_wish(wish):
        if not allow_gmail:
            raise ApiError(409, "gmail_sourcing_needs_confirmation", "Confirm a catalog search term in Communications.")
        return {**payload.model_dump(mode="json"), "_source_channel": "gmail"}
    if source_file_ids:
        present = db.scalars(
            select(MessageAttachment.file_id).where(
                MessageAttachment.company_id == actor.company_id,
                MessageAttachment.message_id == payload.message_id,
                MessageAttachment.file_id.in_(source_file_ids),
            )
        ).all()
        if set(present) != set(source_file_ids):
            raise ApiError(404, "wish_attachment_not_found", "A source is not attached to this customer message.")
    return payload.model_dump(mode="json")


def _scope(ctx: AgentContext, request: BusinessTaskInput, *, lock: bool = True) -> tuple[WishRequest, Conversation]:
    # The task scope is server-owned. Changing tool inputs cannot redirect a task.
    if str(request.message_id) != ctx.task.input_payload.get("message_id"):
        raise AgentFault("wish_message_out_of_scope")
    wish, conversation = _origin(ctx.db, ctx.actor, request.message_id)
    _connection(ctx.db, ctx.actor, conversation.connection_id, lock=lock, allow_gmail=True)
    if lock:
        wish = _wish(ctx.db, ctx.actor, wish.wish_id, lock=True)
    if wish.status in {"resolved", "closed"}:
        raise AgentFault("wish_closed")
    return wish, conversation


def _mock_send(
    db: Session,
    actor: Actor,
    conversation: Conversation,
    business_key: str,
    body: str,
    *,
    task_id: UUID,
    agent_role: str | None = None,
) -> ChannelMessage:
    _connection(db, actor, conversation.connection_id, lock=False)
    provider_id = f"outbound:{business_key}"
    # This adapter's delivery record and agent checkpoint commit together.
    message = _message(db, actor.company_id, conversation.connection_id, provider_id)
    if message is not None:
        if message.conversation_id != conversation.conversation_id or message.body_text != body:
            raise ApiError(409, "outbound_message_conflict", "The mock delivery reference has different content.")
        return message
    message = ChannelMessage(
        company_id=actor.company_id,
        conversation_id=conversation.conversation_id,
        connection_id=conversation.connection_id,
        provider_message_id=provider_id,
        direction="outbound",
        body_text=body,
        sent_at=datetime.now(UTC),
    )
    db.add(message)
    db.flush()
    audit(
        db,
        actor,
        "mock_channel.outbound_recorded",
        "channel_message",
        message.message_id,
        after={"agent_role": agent_role, "task_id": str(task_id)},
    )
    return message


def _business_output(wish: WishRequest, **values) -> BusinessToolOutput:
    return BusinessToolOutput(wish_id=wish.wish_id, wish_status=wish.status, **values)


def _is_gmail_wish(wish: WishRequest) -> bool:
    return wish.request_details.get("source") == "gmail_pilot"


def _requested_quantity(text: str) -> int | None:
    matches = list(_EXPLICIT_QUANTITY.finditer(text))
    if len(matches) != 1:
        return None
    (match,) = matches
    if _QUANTITY_BEFORE.search(text[: match.start()]) or _QUANTITY_AFTER.match(text[match.end() :]):
        return None
    return int(match[1] or match[2])


def _acknowledge(ctx: AgentContext, request: BusinessTaskInput) -> BusinessToolOutput:
    wish, conversation = _scope(ctx, request)
    message = _mock_send(
        ctx.db,
        ctx.actor,
        conversation,
        f"wish-ack:{wish.wish_id}",
        "We received your sourcing request. Product details, price and availability are subject to confirmation.",
        task_id=ctx.task.task_id,
        agent_role=ctx.role,
    )
    if wish.status == "new":
        _wish_status(wish, "searching")
    return _business_output(
        wish,
        conversation_id=conversation.conversation_id,
        ack_message_id=message.message_id,
        requested_quantity=_requested_quantity(wish.description),
    )


def _prepare_gmail_wish(ctx: AgentContext, request: BusinessTaskInput) -> BusinessToolOutput:
    wish, conversation = _scope(ctx, request)
    if not _is_gmail_wish(wish) or not wish.request_details.get("catalog_query"):
        raise AgentFault("gmail_sourcing_needs_confirmation")
    if wish.status == "new":
        _wish_status(wish, "searching")
    return _business_output(wish, conversation_id=conversation.conversation_id)


def _catalog_query(wish: WishRequest) -> str | None:
    query = wish.request_details.get("catalog_query") or wish.description
    if isinstance(query, str) and 0 < len(query) <= 300 and "\x00" not in query:
        return query
    return None


def _source_from_catalog(ctx: AgentContext, request: BusinessTaskInput) -> BusinessToolOutput:
    wish, _ = _scope(ctx, request)
    query = _catalog_query(wish)
    suggested = {}
    if query is not None:
        exact_name = Product.name == query
        products = ctx.db.execute(
            select(Product.product_id, exact_name)
            .where(
                Product.company_id == ctx.actor.company_id,
                Product.deleted_at.is_(None),
                Product.lifecycle_status == "active",
                exact_name | supplier_match(ctx.actor.company_id, None, query),
            )
            .order_by(Product.product_id)
            .limit(10)
        ).all()
        for product_id, matched_name in products:
            reason = "Exact catalog name" if matched_name else "Verified supplier style code"
            suggested[product_id] = f"{reason} match. Verify suitability and availability."
    image_matches = find_reference_matches(
        ctx.db, ctx.storage.root, ctx.actor.company_id, request.message_id, ctx.task.source_file_ids
    )
    for match in image_matches:
        suggested.setdefault(
            match.product_id,
            "Near-duplicate of a published catalog source photo. Verify visual match and availability.",
        )
    if suggested:
        existing = set(
            ctx.db.scalars(
                select(WishCandidate.product_id).where(
                    WishCandidate.company_id == ctx.actor.company_id,
                    WishCandidate.wish_id == wish.wish_id,
                    WishCandidate.suggested_by_agent == "sourcing",
                    WishCandidate.product_id.in_(suggested),
                )
            )
        )
        for product_id, notes in suggested.items():
            if product_id not in existing:
                ctx.db.add(
                    WishCandidate(
                        company_id=ctx.actor.company_id,
                        wish_id=wish.wish_id,
                        product_id=product_id,
                        suggested_by_agent="sourcing",
                        notes=notes,
                    )
                )
    ctx.db.flush()
    candidates = [item for item in _candidates(ctx.db, wish, 20) if item.status != "rejected"]
    return _business_output(wish, candidate_ids=[item.candidate_id for item in candidates], image_matches=image_matches)


def _supplier_reply(ctx: AgentContext, inquiry: SupplierInquiry) -> ChannelMessage | None:
    return ctx.db.scalar(
        select(ChannelMessage)
        .where(
            ChannelMessage.company_id == ctx.actor.company_id,
            ChannelMessage.conversation_id == inquiry.conversation_id,
            ChannelMessage.direction == "inbound",
        )
        .order_by(ChannelMessage.created_at.desc(), ChannelMessage.message_id)
        .limit(1)
    )


def _supplier_followup(ctx: AgentContext, request: BusinessTaskInput) -> BusinessToolOutput:
    wish, conversation = _scope(ctx, request)
    inquiry = ctx.db.scalar(
        select(SupplierInquiry)
        .where(SupplierInquiry.company_id == ctx.actor.company_id, SupplierInquiry.wish_id == wish.wish_id)
        .order_by(SupplierInquiry.created_at, SupplierInquiry.inquiry_id)
        .limit(1)
    )
    if inquiry is not None:
        reply = _supplier_reply(ctx, inquiry)
        return _business_output(
            wish,
            inquiry_id=inquiry.inquiry_id,
            supplier_reply_message_id=reply.message_id if reply else None,
            reason=None if reply else "waiting_for_supplier_reply",
        )
    has_candidate = ctx.db.scalar(
        select(WishCandidate.candidate_id)
        .where(
            WishCandidate.company_id == ctx.actor.company_id,
            WishCandidate.wish_id == wish.wish_id,
            WishCandidate.status != "rejected",
        )
        .limit(1)
    )
    if has_candidate is not None:
        _wish_status(wish, "ready_for_review")
        return _business_output(wish)
    selected = wish.request_details.get("supplier_id")
    if selected is None:
        return _business_output(wish, reason="supplier_selection_required")
    supplier_id = UUID(selected)
    consent = ctx.db.get(SupplierChannelConsent, (ctx.actor.company_id, conversation.connection_id, supplier_id))
    if consent is None or not consent.opted_in:
        return _business_output(wish, reason="supplier_consent_required")
    catalog_query = wish.request_details.get("catalog_query")
    if not catalog_query:
        return _business_output(wish, reason="supplier_query_required")
    inquiry = _send_supplier_inquiry(ctx, wish, conversation, supplier_id, catalog_query)
    _wish_status(wish, "waiting_for_supplier")
    return _business_output(wish, inquiry_id=inquiry.inquiry_id, reason="waiting_for_supplier_reply")


def _send_supplier_inquiry(
    ctx: AgentContext,
    wish: WishRequest,
    conversation: Conversation,
    supplier_id: UUID,
    catalog_query: str,
    *,
    record_delivery_failure: bool = False,
) -> SupplierInquiry:
    _connection(ctx.db, ctx.actor, conversation.connection_id, lock=False)
    supplier_conversation = _conversation(
        ctx.db, ctx.actor, conversation.connection_id, f"supplier:{wish.wish_id}:{supplier_id}", supplier_id=supplier_id
    )
    business_key = f"wish-inquiry:{wish.wish_id}:{supplier_id}"
    body = (
        f"Please send written product options, price and currency, availability, and minimum order for: {catalog_query}"
    )

    def deliver() -> ChannelMessage:
        return _mock_send(
            ctx.db, ctx.actor, supplier_conversation, business_key, body, task_id=ctx.task.task_id, agent_role=ctx.role
        )

    message = None
    if not record_delivery_failure:
        message = deliver()
    else:
        try:
            with ctx.db.begin_nested():
                message = deliver()
        except ApiError as error:
            if error.code != "outbound_message_conflict":
                raise
            audit(
                ctx.db,
                ctx.actor,
                "wish.supplier_delivery_failed",
                "wish",
                wish.wish_id,
                after={"supplier_id": str(supplier_id), "error_code": error.code},
            )
    inquiry = SupplierInquiry(
        company_id=ctx.actor.company_id,
        wish_id=wish.wish_id,
        supplier_id=supplier_id,
        conversation_id=supplier_conversation.conversation_id,
        outbound_idempotency_key=business_key,
        status="sent" if message else "failed",
        message_body=body,
        sent_at=message.sent_at if message else None,
    )
    ctx.db.add(inquiry)
    ctx.db.flush()
    return inquiry


def _customer_reply(ctx: AgentContext, request: BusinessTaskInput) -> BusinessToolOutput:
    wish, conversation = _scope(ctx, request)
    if wish.status not in {"ready_for_review", "waiting_for_verification"}:
        raise AgentFault("wish_review_not_ready")
    possible_match = ctx.db.scalar(
        select(
            select(WishCandidate.candidate_id)
            .join(
                Product,
                (Product.company_id == WishCandidate.company_id) & (Product.product_id == WishCandidate.product_id),
            )
            .where(
                WishCandidate.company_id == wish.company_id,
                WishCandidate.wish_id == wish.wish_id,
                WishCandidate.status.in_(("candidate", "verified")),
                Product.deleted_at.is_(None),
                Product.lifecycle_status == "active",
            )
            .exists()
        )
    )
    opening = (
        "We found a possible match in our catalog and are checking whether it meets your requirements."
        if possible_match
        else "We are reviewing options for your sourcing request."
    )
    return _business_output(
        wish,
        conversation_id=conversation.conversation_id,
        customer_reply_draft=f"{opening} Price, availability and lead time are not yet confirmed.",
        customer_reply_status="pending_review",
        customer_reply_channel="gmail" if _is_gmail_wish(wish) else None,
    )


COMMUNICATION_ACK = Tool(
    "record_mock_customer_acknowledgement",
    frozenset({"communication"}),
    BusinessTaskInput,
    BusinessToolOutput,
    _acknowledge,
)
PREPARE_GMAIL_WISH = Tool(
    "prepare_private_gmail_sourcing",
    frozenset({"communication"}),
    BusinessTaskInput,
    BusinessToolOutput,
    _prepare_gmail_wish,
    owner_only=True,
)
CATALOG_LOOKUP = Tool(
    "find_wish_catalog_candidates", frozenset({"sourcing"}), BusinessTaskInput, BusinessToolOutput, _source_from_catalog
)
SUPPLIER_FOLLOWUP = Tool(
    "progress_authorized_mock_supplier_inquiry",
    frozenset({"sourcing"}),
    BusinessTaskInput,
    BusinessToolOutput,
    _supplier_followup,
)
CUSTOMER_REPLY = Tool(
    "prepare_customer_reply", frozenset({"communication"}), BusinessTaskInput, BusinessToolOutput, _customer_reply
)
BUSINESS_TOOLS = (COMMUNICATION_ACK, PREPARE_GMAIL_WISH, CATALOG_LOOKUP, SUPPLIER_FOLLOWUP, CUSTOMER_REPLY)


def run_business_step(ctx: AgentContext) -> StepResult:
    args = {"message_id": ctx.task.input_payload["message_id"]}
    match ctx.task.current_step:
        case "communication":
            result = ctx.tool(COMMUNICATION_ACK, args)
            return StepResult("queued", next_step="sourcing", data=result.model_dump(mode="json", exclude_none=True))
        case "sourcing":
            result = ctx.tool(CATALOG_LOOKUP, args)
            return StepResult(
                "queued", next_step="supplier_followup", data=result.model_dump(mode="json", exclude_none=True)
            )
        case "supplier_followup":
            result = ctx.tool(SUPPLIER_FOLLOWUP, args)
            data = result.model_dump(mode="json", exclude_none=True)
            if result.reason == "waiting_for_supplier_reply":
                return StepResult("waiting_for_input", next_step="supplier_followup", data=data)
            if result.reason:
                return StepResult("waiting_for_review", next_step="supplier_followup", data=data)
            return StepResult("queued", next_step="customer_reply", data={**data, "reason": None})
        case "customer_reply":
            result = ctx.tool(CUSTOMER_REPLY, args)
            return StepResult("succeeded", data=result.model_dump(mode="json", exclude_none=True))
        case _:
            raise AgentFault("unsupported_sourcing_step")


@router.post("/wishes/{wish_id}/customer-reply/approve", response_model=ReplyApprovalView)
def approve_customer_reply(
    wish_id: UUID, body: ReplyApprovalInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey
):
    _owner(actor)

    def approve():
        task = db.scalar(
            select(AgentTask)
            .where(
                AgentTask.company_id == actor.company_id,
                AgentTask.task_id == body.task_id,
                AgentTask.task_kind == "sourcing",
                AgentTask.current_step == "customer_reply",
                AgentTask.status == "succeeded",
                AgentTask.result_payload["wish_id"].as_string() == str(wish_id),
            )
            .with_for_update()
        )
        if task is None:
            raise ApiError(404, "reply_draft_not_found", "No matching customer reply draft was found.")
        result = task.result_payload or {}
        reply_body = result.get("customer_reply_draft")
        if not isinstance(reply_body, str) or result.get("customer_reply_status") not in ("pending_review", "sent"):
            raise ApiError(409, "reply_draft_unavailable", "The customer reply draft is not available for review.")
        wish, conversation = _origin(db, actor, UUID(task.input_payload["message_id"]))
        if wish.wish_id != wish_id or str(conversation.conversation_id) != result.get("conversation_id"):
            raise ApiError(
                409, "reply_draft_scope_changed", "The reply draft is no longer bound to this customer thread."
            )
        connection = _connection(db, actor, conversation.connection_id, allow_gmail=True)
        if connection.provider == "gmail":
            raise ApiError(409, "gmail_pilot_read_only", "This Gmail pilot cannot send replies.")
        wish = _wish(db, actor, wish_id, lock=True)
        if wish.status not in {"waiting_for_verification", "ready_for_review"}:
            raise ApiError(409, "wish_review_not_ready", "This wish is not open for a customer update.")
        message = _mock_send(db, actor, conversation, f"wish-update:{wish_id}", reply_body, task_id=body.task_id)
        if result.get("customer_reply_status") == "pending_review":
            task.result_payload = {
                **result,
                "customer_reply_status": "sent",
                "reply_message_id": str(message.message_id),
            }
            task.updated_at = datetime.now(UTC)
            audit(db, actor, "wish.reply_approved", "wish", wish_id, after={"task_id": str(body.task_id)})
        return ReplyApprovalView(
            task_id=body.task_id, message_id=message.message_id, conversation_id=conversation.conversation_id
        ).model_dump(mode="json")

    result = idempotent(
        db, actor, "wish.customer_reply.approve", key, {"wish_id": wish_id, **body.model_dump()}, approve
    )
    db.commit()
    return result


def _candidates(db: Session, wish: WishRequest, limit: int):
    return db.scalars(
        select(WishCandidate)
        .where(WishCandidate.company_id == wish.company_id, WishCandidate.wish_id == wish.wish_id)
        .order_by(WishCandidate.created_at, WishCandidate.candidate_id)
        .limit(limit)
    ).all()


@router.get("/wishes/{wish_id}", response_model=WishDetail)
def read_wish(wish_id: UUID, db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    wish = _wish(db, actor, wish_id)
    inquiries = db.scalars(
        select(SupplierInquiry)
        .where(SupplierInquiry.company_id == actor.company_id, SupplierInquiry.wish_id == wish_id)
        .order_by(SupplierInquiry.created_at.desc(), SupplierInquiry.inquiry_id)
        .limit(limit)
    ).all()
    quotes = []
    if actor.role == "owner":
        quotes = db.scalars(
            select(SupplierQuote)
            .where(SupplierQuote.company_id == actor.company_id, SupplierQuote.wish_id == wish_id)
            .order_by(SupplierQuote.created_at.desc(), SupplierQuote.quote_id)
            .limit(limit)
        ).all()
    return WishDetail(
        **WishView.model_validate(wish).model_dump(),
        candidates=[CandidateView.model_validate(candidate) for candidate in _candidates(db, wish, limit)],
        inquiries=[InquiryView.model_validate(inquiry) for inquiry in inquiries],
        quotes=[QuoteView.model_validate(quote) for quote in quotes],
    )


@router.get("/wishes/{wish_id}/candidates", response_model=list[CandidateView])
def list_wish_candidates(wish_id: UUID, db: DbSession, actor: CurrentActor, limit: ListLimit = 100):
    return _candidates(db, _wish(db, actor, wish_id), limit)


@router.post("/wishes/{wish_id}/candidates", response_model=CandidateView, status_code=201)
def propose_candidate(wish_id: UUID, body: CandidateInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    def propose():
        wish = _wish(db, actor, wish_id, lock=True)
        if wish.status in {"resolved", "closed"}:
            raise ApiError(409, "wish_closed", "The wish no longer accepts candidates.")
        if "\x00" in (body.notes or ""):
            raise ApiError(422, "invalid_candidate_notes", "Candidate notes contain a null character.")
        if body.product_id and not db.scalar(
            select(Product.product_id).where(
                Product.company_id == actor.company_id,
                Product.product_id == body.product_id,
                Product.deleted_at.is_(None),
            )
        ):
            raise ApiError(404, "product_not_found", "Candidate product was not found.")
        if body.variant_id and not db.scalar(
            select(ProductVariant.variant_id).where(
                ProductVariant.company_id == actor.company_id,
                ProductVariant.product_id == body.product_id,
                ProductVariant.variant_id == body.variant_id,
                ProductVariant.deleted_at.is_(None),
            )
        ):
            raise ApiError(404, "variant_not_found", "Candidate variant was not found.")
        candidate = WishCandidate(
            company_id=actor.company_id, wish_id=wish_id, suggested_by_user=actor.user_id, **body.model_dump()
        )
        db.add(candidate)
        db.flush()
        audit(db, actor, "wish.candidate_proposed", "wish_candidate", candidate.candidate_id)
        return CandidateView.model_validate(candidate).model_dump(mode="json")

    result = idempotent(db, actor, "wish.candidate.propose", key, {"wish_id": wish_id, **body.model_dump()}, propose)
    db.commit()
    return result
