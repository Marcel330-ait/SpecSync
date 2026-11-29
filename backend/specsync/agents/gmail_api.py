"""Private Gmail sync for the configured local pilot owner."""

from datetime import UTC, datetime, timedelta
from itertools import count
from os import environ
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Path, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import Actor, CurrentActor
from ..common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from ..models import CompanyMember
from .business import _conversation, _message, gmail_pilot_directory
from .business_models import ChannelConnection, ChannelMessage, Conversation, Customer, WishRequest
from .channel_intake import InboundChannelMessage
from .gmail_client import PILOT_LABEL, TRACKED_THREAD_LIMIT, GmailPilotClient, GmailPilotError, TrackedGmailThread

router = APIRouter(prefix="/connections/gmail", tags=["Gmail pilot"])
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_POLL_ROTATION = count()
_KNOWN_MESSAGE_LIMIT = 1000


class GmailStatus(BaseModel):
    status: Literal["disabled", "needs_authorization", "ready", "connected", "reauthorization_required"]
    label_name: str = PILOT_LABEL
    account: str | None = None
    auto_sync_enabled: bool = False


class GmailSync(BaseModel):
    connection_id: UUID
    latest_conversation_id: UUID | None = None
    imported: int
    duplicate: int
    skipped: int
    has_more: bool


def _channel(db: Session, actor: Actor, *, lock: bool = False) -> ChannelConnection | None:
    query = select(ChannelConnection).where(
        ChannelConnection.company_id == actor.company_id, ChannelConnection.provider == "gmail"
    )
    if lock:
        query = query.with_for_update(read=True).execution_options(populate_existing=True)
    return db.scalar(query)


def _auto_poll_enabled() -> bool:
    return environ.get("SPECSYNC_GMAIL_AUTO_POLL") == "1"


def _active_channel(channel: ChannelConnection | None, actor: Actor) -> None:
    if channel is None:
        return
    if channel.gmail_owner_id != actor.user_id:
        raise _owner_conflict()
    if channel.status != "active":
        raise ApiError(409, "gmail_pilot_channel_revoked", "The Gmail connection is revoked.")


def _account_conflict() -> ApiError:
    return ApiError(409, "gmail_pilot_account_mismatch", "Authorize the Gmail account previously used for this pilot.")


def _owner_conflict() -> ApiError:
    return ApiError(
        403, "gmail_pilot_owner_mismatch", "The existing Gmail connection belongs to a different pilot operator."
    )


def _gmail_error(error: GmailPilotError) -> ApiError:
    status = {
        "gmail_pilot_access_denied": 403,
        "gmail_pilot_account_mismatch": 409,
        "gmail_pilot_label_missing": 409,
        "gmail_pilot_not_configured": 409,
        "gmail_pilot_reauthorize": 409,
        "gmail_pilot_credentials_unreadable": 409,
        "gmail_reference_not_found": 404,
        "gmail_reference_invalid": 422,
    }.get(error.code, 503)
    return ApiError(status, error.code, str(error))


def _store_inbound(
    db: Session, actor: Actor, channel: ChannelConnection, incoming: InboundChannelMessage, *, follow_up: bool
) -> tuple[ChannelMessage, bool]:
    stored = _message(db, actor.company_id, channel.connection_id, incoming.provider_message_id)
    if stored is not None:
        return stored, False
    thread = db.scalar(
        select(Conversation).where(
            Conversation.company_id == actor.company_id,
            Conversation.connection_id == channel.connection_id,
            Conversation.external_thread_id == incoming.thread_id,
        )
    )
    if thread is None:
        contact = db.scalar(
            select(Customer).where(
                Customer.company_id == actor.company_id,
                Customer.gmail_connection_id == channel.connection_id,
                Customer.display_name == incoming.sender_id,
            )
        )
        if contact is None:
            contact = Customer(
                company_id=actor.company_id, gmail_connection_id=channel.connection_id, display_name=incoming.sender_id
            )
            db.add(contact)
            db.flush()
        thread = _conversation(db, actor, channel.connection_id, incoming.thread_id, customer_id=contact.customer_id)
    readable_text = incoming.body or "Plain text is unavailable for this email."
    message = ChannelMessage(
        company_id=actor.company_id,
        conversation_id=thread.conversation_id,
        connection_id=channel.connection_id,
        provider_message_id=incoming.provider_message_id,
        direction="inbound",
        body_text=readable_text,
        provider_details={
            "subject": incoming.subject,
            "sender": incoming.sender_id,
            "tracked_thread_follow_up": follow_up,
            "provider_attachments": [
                {"filename": item.filename, "mime_type": item.mime_type, "size_bytes": item.size_bytes}
                for item in incoming.attachments
            ],
        },
        received_at=_EPOCH + timedelta(milliseconds=incoming.received_at_ms)
        if incoming.received_at_ms is not None
        else None,
    )
    db.add(message)
    db.flush()
    db.add(
        WishRequest(
            company_id=actor.company_id,
            customer_id=thread.customer_id,
            origin_message_id=message.message_id,
            description=readable_text,
            request_details={"source": "gmail_pilot"},
        )
    )
    return message, True


def _timestamp_ms(instant: datetime) -> int:
    return (instant - _EPOCH) // timedelta(milliseconds=1)


def _tracked_threads(db: Session, channel: ChannelConnection, *, background: bool) -> tuple[TrackedGmailThread, ...]:
    recent_threads = (
        select(Conversation.conversation_id, Conversation.external_thread_id, Customer.display_name)
        .join(
            Customer,
            (Customer.company_id == Conversation.company_id) & (Customer.customer_id == Conversation.customer_id),
        )
        .join(
            ChannelMessage,
            (ChannelMessage.company_id == Conversation.company_id)
            & (ChannelMessage.conversation_id == Conversation.conversation_id)
            & (ChannelMessage.connection_id == Conversation.connection_id),
        )
        .where(
            Conversation.company_id == channel.company_id,
            Conversation.connection_id == channel.connection_id,
            Customer.gmail_connection_id == channel.connection_id,
            ChannelMessage.direction == "inbound",
            ChannelMessage.received_at.is_not(None),
        )
        .group_by(Conversation.conversation_id, Conversation.external_thread_id, Customer.display_name)
        .order_by(func.max(ChannelMessage.received_at).desc(), Conversation.conversation_id)
    )
    offset = 0
    if background:
        # Rotate through all saved threads across worker cycles while bounding each Gmail poll.
        total = db.scalar(select(func.count()).select_from(recent_threads.order_by(None).subquery()))
        pages = max(1, (total + TRACKED_THREAD_LIMIT - 1) // TRACKED_THREAD_LIMIT)
        offset = (next(_POLL_ROTATION) % pages) * TRACKED_THREAD_LIMIT
    thread_rows = db.execute(recent_threads.limit(TRACKED_THREAD_LIMIT).offset(offset))
    tracked = []
    for row in thread_rows:
        messages = list(
            db.execute(
                select(ChannelMessage.provider_message_id, ChannelMessage.received_at)
                .where(
                    ChannelMessage.company_id == channel.company_id,
                    ChannelMessage.connection_id == channel.connection_id,
                    ChannelMessage.conversation_id == row.conversation_id,
                    ChannelMessage.direction == "inbound",
                    ChannelMessage.received_at.is_not(None),
                    func.lower(ChannelMessage.provider_details["sender"].as_string()) == row.display_name.lower(),
                )
                .order_by(ChannelMessage.received_at, ChannelMessage.provider_message_id)
                .limit(_KNOWN_MESSAGE_LIMIT + 1)
            )
        )
        if messages and len(messages) <= _KNOWN_MESSAGE_LIMIT:
            tracked.append(
                TrackedGmailThread(
                    row.external_thread_id,
                    row.display_name,
                    _timestamp_ms(messages[0].received_at),
                    frozenset(message.provider_message_id for message in messages),
                )
            )
    return tuple(tracked)


@router.get("/status", response_model=GmailStatus)
def gmail_status(db: DbSession, actor: CurrentActor) -> GmailStatus:
    directory = gmail_pilot_directory(actor)
    if directory is None:
        return GmailStatus(status="disabled")
    channel = _channel(db, actor)
    if channel is not None and (channel.gmail_owner_id != actor.user_id or channel.status != "active"):
        return GmailStatus(status="disabled")
    if not GmailPilotClient.configured(directory):
        status = "reauthorization_required" if channel else "needs_authorization"
        return GmailStatus(status=status)
    try:
        mailbox = GmailPilotClient.from_directory(directory).mailbox
    except GmailPilotError:
        return GmailStatus(status="reauthorization_required")
    if channel and channel.external_account_id != mailbox:
        return GmailStatus(status="reauthorization_required")
    return GmailStatus(
        status="connected" if channel else "ready", account=mailbox, auto_sync_enabled=_auto_poll_enabled()
    )


@router.get("/messages/{message_id}/reference-images/{index}", response_class=Response)
def gmail_reference_image(
    message_id: UUID, index: Annotated[int, Path(ge=0, lt=256)], db: DbSession, actor: CurrentActor
):
    directory = gmail_pilot_directory(actor)
    if directory is None:
        raise ApiError(404, "gmail_pilot_disabled", "Gmail reference images are private to the configured pilot owner.")
    record = db.execute(
        select(
            ChannelMessage.provider_message_id,
            ChannelMessage.provider_details,
            ChannelMessage.received_at,
            ChannelConnection.external_account_id,
            Conversation.external_thread_id,
        )
        .join(
            ChannelConnection,
            (ChannelConnection.company_id == ChannelMessage.company_id)
            & (ChannelConnection.connection_id == ChannelMessage.connection_id),
        )
        .join(
            Conversation,
            (Conversation.company_id == ChannelMessage.company_id)
            & (Conversation.conversation_id == ChannelMessage.conversation_id)
            & (Conversation.connection_id == ChannelMessage.connection_id),
        )
        .where(
            ChannelMessage.company_id == actor.company_id,
            ChannelMessage.message_id == message_id,
            ChannelMessage.direction == "inbound",
            ChannelConnection.provider == "gmail",
            ChannelConnection.gmail_owner_id == actor.user_id,
            ChannelConnection.status == "active",
        )
    ).one_or_none()
    if record is None:
        raise ApiError(404, "gmail_reference_not_found", "The Gmail reference could not be found.")
    try:
        client = GmailPilotClient.from_directory(directory)
        if client.mailbox != record.external_account_id:
            raise _account_conflict()
        details = record.provider_details or {}
        if details.get("tracked_thread_follow_up") and record.received_at is not None and details.get("sender"):
            tracked = TrackedGmailThread(
                record.external_thread_id, details["sender"], _timestamp_ms(record.received_at) - 1
            )
            image = client.reference_image(record.provider_message_id, index, tracked_thread=tracked)
        else:
            image = client.reference_image(record.provider_message_id, index)
    except GmailPilotError as error:
        raise _gmail_error(error) from None
    return Response(
        image,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


def synchronize_gmail(db: Session, actor: Actor, *, background: bool = False) -> dict:
    """Import a bounded Gmail batch in the caller's transaction. Never send mail."""
    directory = gmail_pilot_directory(actor)
    if directory is None:
        raise ApiError(404, "gmail_pilot_disabled", "Gmail sync is available only to the configured local pilot owner.")
    known_channel = _channel(db, actor)
    _active_channel(known_channel, actor)
    try:
        client = GmailPilotClient.from_directory(directory)
        if known_channel and client.mailbox != known_channel.external_account_id:
            raise _account_conflict()
        tracked = _tracked_threads(db, known_channel, background=background) if known_channel is not None else ()
        fetched = client.fetch_labeled_messages(tracked_threads=tracked)
    except GmailPilotError as error:
        raise _gmail_error(error) from None

    # Recheck membership after external I/O and serialize imports for the verified mailbox.
    member = db.scalar(
        select(CompanyMember)
        .where(CompanyMember.company_id == actor.company_id, CompanyMember.user_id == actor.user_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    if member is None or member.status != "active" or member.role != "owner":
        raise ApiError(403, "gmail_pilot_owner_required", "The configured Gmail operator is no longer active.")
    db.execute(select(func.pg_advisory_xact_lock(1545297587, 4)))
    channel = _channel(db, actor, lock=True)
    _active_channel(channel, actor)
    if fetched.mailbox != client.mailbox or (channel and fetched.mailbox != channel.external_account_id):
        raise _account_conflict()
    created = channel is None
    if channel is None:
        channel = ChannelConnection(
            company_id=actor.company_id,
            provider="gmail",
            external_account_id=fetched.mailbox,
            gmail_owner_id=actor.user_id,
        )
        db.add(channel)
        db.flush()
    imported = duplicate = 0
    latest = None
    skipped = fetched.skipped
    eligible = {}
    for incoming in sorted(fetched.messages, key=lambda item: item.received_at_ms or 0):
        if (
            incoming.provider != "gmail"
            or incoming.account_id != channel.external_account_id
            or incoming.recipient_id != channel.external_account_id
            or not incoming.thread_id
        ):
            skipped += 1
            continue
        message, new = _store_inbound(
            db, actor, channel, incoming, follow_up=incoming.provider_message_id in fetched.follow_up_ids
        )
        eligible[message.message_id] = message
        if new:
            imported += 1
            latest = message.conversation_id
        else:
            duplicate += 1
    if eligible:
        from .gmail_sourcing_intake import queue_eligible_gmail_sourcing

        db.flush()
        for message in eligible.values():
            queue_eligible_gmail_sourcing(db, actor, message)
    if created or imported or not background:
        audit(
            db,
            actor,
            "gmail_pilot.synced",
            "channel_connection",
            channel.connection_id,
            after={"imported": imported, "duplicate": duplicate, "skipped": skipped},
        )
    return GmailSync(
        connection_id=channel.connection_id,
        latest_conversation_id=latest,
        imported=imported,
        duplicate=duplicate,
        skipped=skipped,
        has_more=fetched.has_more,
    ).model_dump(mode="json")


@router.post("/sync", response_model=GmailSync)
def gmail_sync(db: DbSession, actor: CurrentActor, key: IdempotencyKey) -> dict:
    if gmail_pilot_directory(actor) is None:
        raise ApiError(404, "gmail_pilot_disabled", "Gmail sync is available only to the configured local pilot owner.")
    response = idempotent(db, actor, "gmail_pilot.sync", key, {}, lambda: synchronize_gmail(db, actor))
    db.commit()
    return response
