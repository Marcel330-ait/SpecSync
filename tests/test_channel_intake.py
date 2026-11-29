import base64
import hmac
import json

import pytest
from specsync.agents.channel_intake import (
    ChannelIntakeError,
    InboundAttachmentMetadata,
    InvalidWebhookSignature,
    parse_gmail_message,
    parse_whatsapp_webhook,
)

MAILBOX = "sourcing@example.test"
META_APP_SECRET = "test-only-app-secret"
WHATSAPP_ACCOUNT = "770000000000001"
WHATSAPP_NUMBER = "770000000000002"


def gmail_message(payload):
    return {
        "id": "example-message-1",
        "threadId": "example-thread-1",
        "internalDate": "1749416383000",
        "labelIds": ["INBOX"],
        "payload": {
            "headers": [
                {"name": "From", "value": "Demo Buyer <buyer@example.test>"},
                {"name": "To", "value": "published-alias@example.test"},
                {"name": "Subject", "value": "Request for shirt A6326"},
                {"name": "In-Reply-To", "value": "<reply-source@example.test>"},
            ],
            **payload,
        },
    }


def encoded(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def test_gmail_normalizes_multipart_text_and_separate_or_inline_attachment_metadata():
    text = "请找 A6326".encode("gb18030")
    payload = gmail_message(
        {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "multipart/alternative",
                    "parts": [
                        {
                            "mimeType": "text/plain",
                            "headers": [{"name": "Content-Type", "value": "text/plain; charset=gb18030"}],
                            "body": {"data": encoded(text), "size": len(text)},
                        },
                        {"mimeType": "text/html", "body": {"data": encoded(b"<b>HTML body</b>")}},
                    ],
                },
                {
                    "partId": "1",
                    "mimeType": "application/pdf",
                    "filename": "style-card.pdf",
                    "body": {"attachmentId": "example-attachment-1", "size": 5021},
                },
                {
                    "partId": "2",
                    "mimeType": "image/jpeg",
                    "filename": "style.jpg",
                    "body": {"data": encoded(b"inline bytes"), "size": 12},
                },
            ],
        }
    )
    result = parse_gmail_message(payload, mailbox=MAILBOX)
    assert result is not None
    assert (result.provider, result.account_id, result.recipient_id) == ("gmail", MAILBOX, MAILBOX)
    assert (result.provider_message_id, result.thread_id) == ("example-message-1", "example-thread-1")
    assert (result.subject, result.sender_id) == ("Request for shirt A6326", "buyer@example.test")
    assert result.body == "请找 A6326"
    assert result.received_at_ms == 1749416383000
    assert result.in_reply_to_id == "<reply-source@example.test>"
    assert result.attachments == (
        InboundAttachmentMetadata("example-attachment-1", "1", "application/pdf", "style-card.pdf", 5021),
        InboundAttachmentMetadata(None, "2", "image/jpeg", "style.jpg", 12),
    )
    assert MAILBOX not in repr(result)


def test_gmail_html_and_forwarded_email_do_not_become_inquiry_text():
    payload = gmail_message(
        {
            "mimeType": "multipart/mixed",
            "parts": [
                {"mimeType": "text/html", "body": {"data": encoded(b"<img src='https://example.test/pixel'>")}},
                {
                    "partId": "1",
                    "mimeType": "text/plain",
                    "headers": [{"name": "Content-Disposition", "value": "attachment"}],
                    "body": {"data": encoded(b"Not the inquiry")},
                },
                {
                    "partId": "2",
                    "mimeType": "message/rfc822",
                    "parts": [{"mimeType": "text/plain", "body": {"data": encoded(b"Forwarded text")}}],
                },
            ],
        }
    )
    result = parse_gmail_message(payload, mailbox=MAILBOX)
    assert result is not None
    assert result.body is None
    assert [(item.part_id, item.mime_type) for item in result.attachments] == [
        ("1", "text/plain"),
        ("2", "message/rfc822"),
    ]


def test_gmail_related_mime_selects_the_document_root_and_preserves_resources():
    payload = gmail_message(
        {
            "mimeType": "multipart/mixed",
            "parts": [
                {
                    "mimeType": "multipart/related",
                    "headers": [{"name": "Content-Type", "value": 'multipart/related; start="<main>"'}],
                    "parts": [
                        {
                            "partId": "1",
                            "mimeType": "text/plain",
                            "headers": [{"name": "Content-ID", "value": "<resource>"}],
                            "body": {"data": encoded(b"Resource text")},
                        },
                        {
                            "partId": "2",
                            "mimeType": "text/plain",
                            "headers": [{"name": "Content-ID", "value": "<main>"}],
                            "body": {"data": encoded(b"Main body")},
                        },
                    ],
                }
            ],
        }
    )
    result = parse_gmail_message(payload, mailbox=MAILBOX)
    assert result is not None
    assert result.body == "Main body"
    assert [item.part_id for item in result.attachments] == ["1"]


@pytest.mark.parametrize("label", ["SENT", "DRAFT", "SPAM", "TRASH", "SCHEDULED", "CHAT"])
def test_gmail_non_inbound_labels_do_not_create_inquiries(label):
    assert parse_gmail_message({"labelIds": ["INBOX", label]}, mailbox=MAILBOX) is None


@pytest.mark.parametrize("data", ["%%%=", "YQ=", "YQ===", encoded(b"x" * (64 * 1024 + 1)), encoded(b"\x00"), "a"])
def test_gmail_rejects_bad_or_oversize_body(data):
    message = gmail_message({"mimeType": "text/plain", "body": {"data": data}})
    with pytest.raises(ChannelIntakeError, match="Gmail body"):
        parse_gmail_message(message, mailbox=MAILBOX)


def test_gmail_rejects_unbounded_mime_trees_and_requires_full_payload():
    part = {"mimeType": "text/plain"}
    for _ in range(20):
        part = {"mimeType": "multipart/mixed", "parts": [part]}
    with pytest.raises(ChannelIntakeError, match="Gmail MIME structure"):
        parse_gmail_message(gmail_message(part), mailbox=MAILBOX)
    with pytest.raises(ChannelIntakeError, match="Gmail FULL message payload"):
        parse_gmail_message({"id": "gmail-1", "threadId": "thread-1"}, mailbox=MAILBOX)


def whatsapp_entry(*messages, account_id=WHATSAPP_ACCOUNT, phone_id=WHATSAPP_NUMBER, **event):
    value = {
        "messaging_product": "whatsapp",
        "metadata": {"phone_number_id": phone_id, "display_phone_number": "15550100000"},
        **event,
    }
    if messages:
        value["messages"] = list(messages)
    return {"id": account_id, "changes": [{"field": "messages", "value": value}]}


def whatsapp_text(message_id="wamid.text-1"):
    return {
        "id": message_id,
        "from": "15550100001",
        "from_user_id": "US.15550100000000000000",
        "timestamp": "1749416383",
        "type": "text",
        "text": {"body": "Can you find style A6326?"},
    }


def whatsapp_body(*entries):
    return json.dumps({"object": "whatsapp_business_account", "entry": entries}).encode("utf-8")


def whatsapp_signature(raw):
    return "sha256=" + hmac.digest(META_APP_SECRET.encode("utf-8"), raw, "sha256").hex()


def parse_whatsapp(raw, signature=None):
    return parse_whatsapp_webhook(
        raw,
        signature,
        app_secret=META_APP_SECRET,
        business_account_id=WHATSAPP_ACCOUNT,
        phone_number_id=WHATSAPP_NUMBER,
    )


def test_whatsapp_finds_scoped_text_and_media_ignoring_status_and_other_businesses():
    media = {
        "id": "wamid.image-1",
        "from_user_id": "US.15550100000000000000",
        "context": {"id": "wamid.original"},
        "timestamp": "1749416410",
        "type": "document",
        "document": {
            "id": "770000000000003",
            "mime_type": "application/pdf",
            "caption": "Reference style",
            "filename": "reference.pdf",
        },
    }
    raw = whatsapp_body(
        whatsapp_entry(whatsapp_text("wamid.other-1"), account_id="some-other-account"),
        whatsapp_entry(whatsapp_text("wamid.other-2"), phone_id="some-other-number"),
        whatsapp_entry(statuses=[{"id": "wamid.sent-1", "status": "delivered"}]),
        whatsapp_entry(whatsapp_text(), media, {"id": "wamid.ignore-1", "type": "reaction"}),
    )
    text, attachment = parse_whatsapp(raw, whatsapp_signature(raw))
    assert (text.provider, text.account_id, text.recipient_id) == ("whatsapp", WHATSAPP_ACCOUNT, WHATSAPP_NUMBER)
    assert text.sender_id == "US.15550100000000000000"
    assert text.sender_address == "15550100001"
    assert text.provider_message_id == "wamid.text-1"
    assert text.body == "Can you find style A6326?"
    assert text.received_at_ms == 1749416383000
    assert text.thread_id is None
    assert attachment.sender_id == text.sender_id
    assert attachment.sender_address is None
    assert attachment.in_reply_to_id == "wamid.original"
    assert attachment.body == "Reference style"
    assert attachment.attachments == (
        InboundAttachmentMetadata("770000000000003", None, "application/pdf", "reference.pdf"),
    )


def test_whatsapp_supports_phone_only_notifications():
    legacy_message = whatsapp_text()
    del legacy_message["from_user_id"]
    raw = whatsapp_body(whatsapp_entry(legacy_message))
    (result,) = parse_whatsapp(raw, whatsapp_signature(raw))
    assert result.sender_id == result.sender_address == "15550100001"


@pytest.mark.parametrize("signature", [None, "sha256=not-a-digest", "sha256=" + "0" * 64])
def test_whatsapp_rejects_unauthenticated_bytes_before_parsing(signature):
    with pytest.raises(InvalidWebhookSignature):
        parse_whatsapp(b"invalid JSON", signature)


def test_whatsapp_checks_signature_against_exact_body_and_limits_size():
    raw = whatsapp_body(whatsapp_entry(whatsapp_text()))
    with pytest.raises(InvalidWebhookSignature):
        parse_whatsapp(raw + b"\n", whatsapp_signature(raw))
    with pytest.raises(ChannelIntakeError, match="payload limit"):
        parse_whatsapp(b"x" * (2 * 1024 * 1024 + 1))
    signed_bad_json = b"{missing fields"
    with pytest.raises(ChannelIntakeError, match="JSON"):
        parse_whatsapp(signed_bad_json, whatsapp_signature(signed_bad_json))


def test_whatsapp_batches_have_a_message_limit():
    raw = whatsapp_body(whatsapp_entry(*[whatsapp_text()] * 1000), whatsapp_entry(whatsapp_text()))
    with pytest.raises(ChannelIntakeError, match="message limit"):
        parse_whatsapp(raw, whatsapp_signature(raw))


def test_whatsapp_rejects_invalid_unicode_text():
    message = whatsapp_text()
    message["text"]["body"] = "\ud800"
    raw = whatsapp_body(whatsapp_entry(message))
    with pytest.raises(ChannelIntakeError, match="WhatsApp text"):
        parse_whatsapp(raw, whatsapp_signature(raw))
