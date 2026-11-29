"""Normalize verified provider input. This module never fetches or sends messages."""

import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from email.headerregistry import HeaderRegistry
from email.message import Message
from typing import Literal

type JsonObject = dict[str, object]

_MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
_MAX_TEXT_BYTES = 64 * 1024
_MAX_ID_LENGTH = 512
_MAX_HEADER_LENGTH = 8 * 1024
_MAX_GMAIL_PARTS = 256
_MAX_GMAIL_MIME_DEPTH = 16
_MAX_WEBHOOK_MESSAGES = 1000
_GMAIL_EXCLUDED_LABELS = {"SENT", "DRAFT", "SPAM", "TRASH", "CHAT", "SCHEDULED"}
_WHATSAPP_MEDIA_TYPES = {"audio", "document", "image", "sticker", "video"}


class ChannelIntakeError(ValueError):
    """Invalid or unsupported provider data."""


class InvalidWebhookSignature(ChannelIntakeError):
    """The notification could not be authenticated."""


@dataclass(frozen=True, slots=True, repr=False)
class InboundAttachmentMetadata:
    provider_attachment_id: str | None
    part_id: str | None
    mime_type: str
    filename: str | None = None
    size_bytes: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class InboundChannelMessage:
    provider: Literal["gmail", "whatsapp"]
    account_id: str
    recipient_id: str
    provider_message_id: str
    sender_id: str
    body: str | None
    received_at_ms: int | None
    thread_id: str | None = None
    sender_address: str | None = None
    subject: str | None = None
    in_reply_to_id: str | None = None
    attachments: tuple[InboundAttachmentMetadata, ...] = ()


def _object(value: object, label: str) -> JsonObject:
    if not isinstance(value, dict):
        raise ChannelIntakeError(f"Invalid {label}")
    return value


def _array(value: object, label: str, *, limit: int) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        raise ChannelIntakeError(f"Invalid {label}")
    return value


def _text(value: object, label: str, *, limit: int, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > limit or re.search(r"[\x00\ud800-\udfff]", value):
        raise ChannelIntakeError(f"Invalid {label}")
    return value


def _identifier(value: object, label: str, *, limit: int = _MAX_ID_LENGTH) -> str:
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ChannelIntakeError(f"Invalid {label}")
    if any(character.isspace() or not character.isprintable() for character in value):
        raise ChannelIntakeError(f"Invalid {label}")
    return value


def _timestamp(value: object, *, multiplier: int = 1) -> int | None:
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch("[0-9]{1,15}", value) is None:
        raise ChannelIntakeError("Invalid provider timestamp")
    timestamp = int(value) * multiplier
    if timestamp > 253402300799999:
        raise ChannelIntakeError("Invalid provider timestamp")
    return timestamp


def _gmail_header(part: JsonObject, name: str) -> str | None:
    headers = _array(part.get("headers", []), "Gmail headers", limit=256)
    matches = []
    for item in headers:
        header = _object(item, "Gmail header")
        key = header.get("name")
        if isinstance(key, str) and key.lower() == name:
            matches.append(header.get("value"))
    if len(matches) > 1:
        raise ChannelIntakeError("Ambiguous Gmail header")
    if matches:
        return _text(matches[0], "Gmail header", limit=_MAX_HEADER_LENGTH)
    return None


def _gmail_sender(payload: JsonObject) -> str:
    value = _gmail_header(payload, "from")
    if value is None:
        raise ChannelIntakeError("Gmail message has no From header")
    try:
        header = HeaderRegistry()("From", value)
        if header.defects or len(header.addresses) != 1 or not header.addresses[0].domain:
            raise ValueError
        return _identifier(header.addresses[0].addr_spec, "Gmail sender")
    except (AttributeError, IndexError, ValueError):
        raise ChannelIntakeError("Invalid Gmail sender") from None


def _gmail_mime_headers(part: JsonObject) -> Message:
    headers = Message()
    for name in ("content-type", "content-disposition"):
        if (value := _gmail_header(part, name)) is not None:
            headers[name] = value
    return headers


def _gmail_plain_text(data: object, *, charset: str) -> str | None:
    if data is None:
        return None
    encoded_limit = 4 * ((_MAX_TEXT_BYTES + 2) // 3)
    if (
        not isinstance(data, str)
        or len(data) > encoded_limit
        or re.fullmatch(r"[A-Za-z0-9_-]*={0,2}", data) is None
        or ("=" in data and len(data) % 4)
    ):
        raise ChannelIntakeError("Invalid Gmail body")
    try:
        decoded = base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True)
        if len(decoded) > _MAX_TEXT_BYTES:
            raise ChannelIntakeError("Gmail body exceeds the text limit")
        return _text(decoded.decode(charset), "Gmail body", limit=_MAX_TEXT_BYTES)
    except (binascii.Error, LookupError, UnicodeError):
        raise ChannelIntakeError("Invalid Gmail body encoding") from None


def _gmail_parts(payload: JsonObject) -> Iterator[tuple[JsonObject, str, Message, str | None, bool]]:
    pending = [(payload, 0, True)]
    visited = 0
    while pending:
        part, depth, may_be_body = pending.pop()
        visited += 1
        if depth > _MAX_GMAIL_MIME_DEPTH:
            raise ChannelIntakeError("Gmail MIME structure exceeds the part limit")
        mime_type = _identifier(part.get("mimeType"), "Gmail MIME type").lower()
        headers = _gmail_mime_headers(part)
        filename = _text(part.get("filename"), "Gmail filename", limit=512, optional=True) or None
        if not mime_type.startswith("multipart/") or filename or headers.get_content_disposition() == "attachment":
            yield part, mime_type, headers, filename, may_be_body
            continue

        children = _array(part.get("parts", []), "Gmail MIME parts", limit=_MAX_GMAIL_PARTS)
        if len(children) + len(pending) + visited > _MAX_GMAIL_PARTS:
            raise ChannelIntakeError("Gmail MIME structure exceeds the part limit")
        # The related container's root is the body. Its other parts are inline resources.
        root_content_id = headers.get_param("start") if mime_type == "multipart/related" else None
        for index in reversed(range(len(children))):
            child = _object(children[index], "Gmail MIME part")
            is_related_root = mime_type != "multipart/related" or (
                _gmail_header(child, "content-id") == root_content_id if root_content_id else index == 0
            )
            pending.append((child, depth + 1, may_be_body and is_related_root))


def _gmail_content(payload: JsonObject) -> tuple[str | None, tuple[InboundAttachmentMetadata, ...]]:
    text = None
    attachments = []
    for part, mime_type, headers, filename, may_be_body in _gmail_parts(payload):
        body = _object(part.get("body", {}), "Gmail MIME body")
        attachment_id = body.get("attachmentId")
        explicit_attachment = (
            not may_be_body or filename is not None or headers.get_content_disposition() == "attachment"
        )
        if mime_type == "text/plain" and not explicit_attachment and attachment_id is None:
            if text is None:
                text = _gmail_plain_text(body.get("data"), charset=headers.get_content_charset() or "utf-8")
            continue
        if mime_type == "text/html" and not explicit_attachment and attachment_id is None:
            continue
        part_id = part.get("partId")
        size = body.get("size")
        if size is not None and (type(size) is not int or size < 0):
            raise ChannelIntakeError("Invalid Gmail attachment size")
        attachments.append(
            InboundAttachmentMetadata(
                provider_attachment_id=(
                    _identifier(attachment_id, "Gmail attachment ID", limit=4096) if attachment_id is not None else None
                ),
                part_id=_identifier(part_id, "Gmail part ID") if part_id not in (None, "") else None,
                mime_type=mime_type,
                filename=filename,
                size_bytes=size,
            )
        )
    return text, tuple(attachments)


def parse_gmail_message(message: JsonObject, *, mailbox: str) -> InboundChannelMessage | None:
    """Parse a FULL API response fetched under the authenticated mailbox's OAuth grant."""
    mailbox = _identifier(mailbox, "authenticated Gmail mailbox")
    labels = _array(message.get("labelIds", []), "Gmail labels", limit=1000)
    if any(isinstance(label, str) and label in _GMAIL_EXCLUDED_LABELS for label in labels):
        return None

    payload = _object(message.get("payload"), "Gmail FULL message payload")
    sender = _gmail_sender(payload)
    body, attachments = _gmail_content(payload)
    return InboundChannelMessage(
        provider="gmail",
        account_id=mailbox,
        recipient_id=mailbox,
        provider_message_id=_identifier(message.get("id"), "Gmail message ID"),
        thread_id=_identifier(message.get("threadId"), "Gmail thread ID"),
        sender_id=sender,
        sender_address=sender,
        subject=_gmail_header(payload, "subject"),
        in_reply_to_id=_gmail_header(payload, "in-reply-to"),
        body=body,
        received_at_ms=_timestamp(message.get("internalDate")),
        attachments=attachments,
    )


def _whatsapp_message(
    message: JsonObject, *, business_account_id: str, phone_number_id: str
) -> InboundChannelMessage | None:
    message_type = message.get("type")
    if not isinstance(message_type, str) or (message_type != "text" and message_type not in _WHATSAPP_MEDIA_TYPES):
        return None
    content = _object(message.get(message_type), "WhatsApp message content")
    attachments = ()
    if message_type == "text":
        body = _text(content.get("body"), "WhatsApp text", limit=_MAX_TEXT_BYTES)
    else:
        body = _text(content.get("caption"), "WhatsApp caption", limit=_MAX_TEXT_BYTES, optional=True)
        attachments = (
            InboundAttachmentMetadata(
                provider_attachment_id=_identifier(content.get("id"), "WhatsApp media ID"),
                part_id=None,
                mime_type=_identifier(content.get("mime_type"), "WhatsApp MIME type"),
                filename=_text(content.get("filename"), "WhatsApp filename", limit=512, optional=True),
            ),
        )

    phone = message.get("from")
    sender_address = _identifier(phone, "WhatsApp sender address") if phone is not None else None
    sender_id = _identifier(message.get("from_user_id") or sender_address, "WhatsApp sender ID")
    context = _object(message.get("context", {}), "WhatsApp reply context")
    reply_id = context.get("id")
    return InboundChannelMessage(
        provider="whatsapp",
        account_id=business_account_id,
        recipient_id=phone_number_id,
        provider_message_id=_identifier(message.get("id"), "WhatsApp message ID"),
        sender_id=sender_id,
        sender_address=sender_address,
        body=body,
        in_reply_to_id=_identifier(reply_id, "WhatsApp reply ID") if reply_id is not None else None,
        received_at_ms=_timestamp(message.get("timestamp"), multiplier=1000),
        attachments=attachments,
    )


def parse_whatsapp_webhook(
    raw_body: bytes,
    signature: str | None,
    *,
    app_secret: str,
    business_account_id: str,
    phone_number_id: str,
) -> tuple[InboundChannelMessage, ...]:
    """Authenticate the byte-for-byte webhook and select only the configured account and number."""
    business_account_id = _identifier(business_account_id, "configured WhatsApp business account ID")
    phone_number_id = _identifier(phone_number_id, "configured WhatsApp phone number ID")
    if len(raw_body) > _MAX_WEBHOOK_BYTES:
        raise ChannelIntakeError("WhatsApp webhook exceeds the payload limit")
    if not app_secret or not signature or re.fullmatch(r"sha256=[0-9a-f]{64}", signature) is None:
        raise InvalidWebhookSignature("Invalid WhatsApp webhook signature")
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature[7:], expected):
        raise InvalidWebhookSignature("Invalid WhatsApp webhook signature")
    try:
        payload = _object(json.loads(raw_body.decode("utf-8")), "WhatsApp webhook")
    except (ValueError, RecursionError):
        raise ChannelIntakeError("Invalid WhatsApp webhook JSON") from None
    if payload.get("object") != "whatsapp_business_account":
        return ()

    messages = []
    scanned_messages = 0
    for entry in _array(payload.get("entry"), "WhatsApp entries", limit=_MAX_WEBHOOK_MESSAGES):
        account = _object(entry, "WhatsApp entry")
        if account.get("id") != business_account_id:
            continue
        for item in _array(account.get("changes"), "WhatsApp changes", limit=_MAX_WEBHOOK_MESSAGES):
            change = _object(item, "WhatsApp change")
            if change.get("field") != "messages":
                continue
            value = _object(change.get("value"), "WhatsApp message event")
            if value.get("messaging_product") != "whatsapp" or "messages" not in value:
                continue
            metadata = _object(value.get("metadata"), "WhatsApp recipient metadata")
            if metadata.get("phone_number_id") != phone_number_id:
                continue
            items = _array(value["messages"], "WhatsApp messages", limit=_MAX_WEBHOOK_MESSAGES)
            scanned_messages += len(items)
            if scanned_messages > _MAX_WEBHOOK_MESSAGES:
                raise ChannelIntakeError("WhatsApp webhook exceeds the message limit")
            for item in items:
                normalized = _whatsapp_message(
                    _object(item, "WhatsApp message"),
                    business_account_id=business_account_id,
                    phone_number_id=phone_number_id,
                )
                if normalized is not None:
                    messages.append(normalized)
    return tuple(messages)
