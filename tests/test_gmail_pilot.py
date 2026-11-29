"""Exercise private Gmail sync and local drafting against PostgreSQL using a fake Gmail transport."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import count
from threading import Barrier
from typing import ClassVar
from uuid import uuid4

import pytest
from specsync.agents import gmail_api
from specsync.agents.business_models import ChannelMessage, SupplierInquiry, WishRequest
from specsync.agents.channel_intake import InboundAttachmentMetadata, InboundChannelMessage
from specsync.agents.gmail_client import GmailPilotError, GmailPollResult, TrackedGmailThread
from specsync.models import AgentTask, CompanyMember, Product
from sqlalchemy import select
from test_agent_sourcing import read, run_to_state, start_task, write

SYNC = "/connections/gmail/sync"
STATUS = "/connections/gmail/status"
ACCOUNT = "pilot@example.test"
GMAIL_MESSAGE = InboundChannelMessage(
    provider="gmail",
    account_id=ACCOUNT,
    recipient_id=ACCOUNT,
    provider_message_id="provider-test-message-1",
    sender_id="buyer@example.test",
    body="Can you look for the jacket? Please check price and lead time.",
    received_at_ms=1701388800000,
    thread_id="provider-test-thread",
    subject="Synthetic jacket inquiry",
    attachments=(InboundAttachmentMetadata("provider-metadata-only", "1", "application/pdf", "style.pdf", 500),),
)


@pytest.fixture
def gmail_transport(monkeypatch, tmp_path, seed):
    monkeypatch.setenv("SPECSYNC_LOCAL_PILOT", "0")
    monkeypatch.setenv("SPECSYNC_GMAIL_PILOT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("SPECSYNC_GMAIL_PILOT_COMPANY_ID", str(seed.company_id))
    monkeypatch.setenv("SPECSYNC_GMAIL_PILOT_OWNER_ID", str(seed.owner_id))

    class FakeGmail:
        mailbox = ACCOUNT
        available = True
        poll_count = 0
        references: ClassVar[list[tuple[str, int]]] = []
        tracked: ClassVar[list[tuple[TrackedGmailThread, ...]]] = []
        reference_threads: ClassVar[list[TrackedGmailThread | None]] = []
        barrier = None
        error = None
        messages = (GMAIL_MESSAGE,)
        follow_up_ids: frozenset[str] = frozenset()

        @classmethod
        def configured(cls, _directory):
            return cls.available

        @classmethod
        def from_directory(cls, directory):
            assert directory == tmp_path
            return cls()

        def fetch_labeled_messages(self, *, tracked_threads=()):
            type(self).poll_count += 1
            self.tracked.append(tracked_threads)
            if self.barrier is not None:
                self.barrier.wait(timeout=8)
            if self.error is not None:
                raise self.error
            return GmailPollResult(
                mailbox=self.mailbox,
                messages=self.messages,
                skipped=0,
                has_more=False,
                follow_up_ids=self.follow_up_ids,
            )

        def reference_image(self, message_id, index, *, tracked_thread=None):
            self.references.append((message_id, index))
            self.reference_threads.append(tracked_thread)
            return b"fixture jpeg preview"

    monkeypatch.setattr(gmail_api, "GmailPilotClient", FakeGmail)
    return FakeGmail


def test_gmail_image_preview_excludes_other_users_and_has_private_cache(client, seed, gmail_transport):
    gmail_transport.messages = (
        replace(
            GMAIL_MESSAGE, attachments=(InboundAttachmentMetadata("image-id", "1", "image/jpeg", "photo.jpg", 500),)
        ),
    )
    sync = write(client, seed.owner, SYNC, {}, 200)
    (message,) = read(client, seed.owner, f"/conversations/{sync['latest_conversation_id']}/messages")
    path = f"/api/v1/connections/gmail/messages/{message['message_id']}/reference-images/0"
    assert client.get(path, headers=seed.other).status_code == 404
    assert client.get(path, headers=seed.employee).status_code == 404
    assert gmail_transport.references == []
    response = client.get(path, headers=seed.owner)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.content == b"fixture jpeg preview"
    assert gmail_transport.references == [(GMAIL_MESSAGE.provider_message_id, 0)]


def test_signed_in_pilot_gmail_sync_shared_thread_and_no_send(client, db_factory, seed, storage, gmail_transport):
    assert read(client, seed.owner, STATUS) == {
        "status": "ready",
        "label_name": "SpecSync-Pilot",
        "account": ACCOUNT,
        "auto_sync_enabled": False,
    }
    gmail_transport.messages = (
        replace(GMAIL_MESSAGE, provider_message_id="provider-test-message-2", sender_id="alternate@example.test"),
        GMAIL_MESSAGE,
    )
    key = str(uuid4())
    sync = write(client, seed.owner, SYNC, {}, 200, key=key)
    assert sync["imported"] == 2 and sync["duplicate"] == 0
    assert read(client, seed.owner, STATUS)["status"] == "connected"
    assert write(client, seed.owner, SYNC, {}, 200, key=key) == sync
    assert gmail_transport.poll_count == 1
    assert write(client, seed.owner, SYNC, {}, 200)["duplicate"] == 2
    thread_path = f"/conversations/{sync['latest_conversation_id']}/messages"
    assert len(read(client, seed.owner, "/conversations")) == 1
    messages = read(client, seed.owner, thread_path)
    assert {message["sender"] for message in messages} == {"alternate@example.test", "buyer@example.test"}
    message = next(item for item in messages if item["sender"] == "buyer@example.test")
    assert message["subject"] == GMAIL_MESSAGE.subject
    assert message["provider_attachments"] == [
        {"filename": "style.pdf", "mime_type": "application/pdf", "size_bytes": 500}
    ]
    assert message["attachment_file_ids"] == []
    wish_path = f"/wishes/{message['wish_id']}"
    assert (
        start_task(client, seed.owner, message["message_id"], expected=409)["code"]
        == "gmail_sourcing_needs_confirmation"
    )
    with db_factory.begin() as db:
        assert db.scalar(select(AgentTask.task_id)) is None
        db.add(Product(company_id=seed.company_id, name="North Jacket"))
    accepted = write(client, seed.owner, wish_path + "/start-sourcing", {"catalog_query": "North Jacket"}, 202)
    assert write(client, seed.owner, wish_path + "/start-sourcing", {"catalog_query": "North Jacket"}, 202) == accepted
    response = run_to_state(client, db_factory, storage, seed.owner, accepted["task_id"], "succeeded")
    assert response["result"]["customer_reply_channel"] == "gmail"
    assert response["result"]["customer_reply_status"] == "pending_review"
    assert "found a possible match" in response["result"]["customer_reply_draft"]
    assert response["result"]["supplier_results"] == []
    assert "ack_message_id" not in response["result"]
    assert (
        write(client, seed.owner, wish_path + "/customer-reply/approve", {"task_id": accepted["task_id"]}, 409)["code"]
        == "gmail_pilot_read_only"
    )
    with db_factory() as db:
        assert list(db.scalars(select(ChannelMessage.direction))) == ["inbound", "inbound"]
        assert db.scalar(select(SupplierInquiry.inquiry_id)) is None


def test_gmail_is_private_to_fixed_owner_even_after_operator_rotation(
    client, db_factory, seed, gmail_transport, monkeypatch
):
    sync = write(client, seed.owner, SYNC, {}, 200)
    thread_path = f"/conversations/{sync['latest_conversation_id']}/messages"
    [message] = read(client, seed.owner, thread_path)
    wish_path = f"/wishes/{message['wish_id']}"
    for headers in (seed.employee, seed.other):
        assert read(client, headers, STATUS)["status"] == "disabled"
        write(client, headers, SYNC, {}, 404)
        assert read(client, headers, "/connections") == []
        assert read(client, headers, "/conversations") == []
        assert read(client, headers, "/wishes") == []
        read(client, headers, thread_path, 404)
        read(client, headers, wish_path, 404)
        start_task(client, headers, message["message_id"], expected=404)
    assert read(client, seed.owner, "/customers") == []
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.manager_id)).role = "owner"
    monkeypatch.setenv("SPECSYNC_GMAIL_PILOT_OWNER_ID", str(seed.manager_id))
    assert read(client, seed.manager, STATUS)["status"] == "disabled"
    write(client, seed.manager, SYNC, {}, 403)
    read(client, seed.manager, thread_path, 404)
    read(client, seed.manager, wish_path, 404)
    assert read(client, seed.manager, "/wishes") == []
    start_task(client, seed.manager, message["message_id"], expected=404)
    assert gmail_transport.poll_count == 1


def test_concurrent_gmail_sync_deduplicates_and_incomplete_oauth_creates_no_data(
    client, db_factory, seed, gmail_transport
):
    gmail_transport.available = False
    assert read(client, seed.owner, STATUS)["status"] == "needs_authorization"
    gmail_transport.error = GmailPilotError("gmail_pilot_label_missing", "Create the SpecSync-Pilot label in Gmail.")
    assert write(client, seed.owner, SYNC, {}, 409)["code"] == "gmail_pilot_label_missing"
    assert read(client, seed.owner, "/connections") == []
    gmail_transport.available = True
    gmail_transport.error = None
    gmail_transport.barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(write, client, seed.owner, SYNC, {}, 200) for _ in range(2)]
        results = [job.result(timeout=15) for job in jobs]
    assert {item["connection_id"] for item in results} == {results[0]["connection_id"]}
    assert {item["imported"] for item in results} == {0, 1}
    assert {item["duplicate"] for item in results} == {0, 1}
    with db_factory() as db:
        assert len(db.scalars(select(WishRequest.wish_id)).all()) == 1
    gmail_transport.mailbox = "another@example.test"
    assert read(client, seed.owner, STATUS)["status"] == "reauthorization_required"
    assert write(client, seed.owner, SYNC, {}, 409)["code"] == "gmail_pilot_account_mismatch"
    assert gmail_transport.poll_count == 3


def test_later_gmail_reply_reopens_saved_thread_and_reuses_private_preview(
    client, db_factory, seed, gmail_transport, monkeypatch
):
    sync = write(client, seed.owner, SYNC, {}, 200)
    thread_id = sync["latest_conversation_id"]
    newer = replace(
        GMAIL_MESSAGE,
        provider_message_id="newer-separate-message",
        thread_id="separate-thread",
        received_at_ms=GMAIL_MESSAGE.received_at_ms + 1000,
    )
    gmail_transport.messages = (newer,)
    write(client, seed.owner, SYNC, {}, 200)
    assert read(client, seed.owner, "/conversations")[0]["conversation_id"] != thread_id
    monkeypatch.setenv("SPECSYNC_GMAIL_AUTO_POLL", "1")
    assert read(client, seed.owner, STATUS)["auto_sync_enabled"]
    assert not read(client, seed.other, STATUS)["auto_sync_enabled"]

    reply = replace(
        GMAIL_MESSAGE,
        body="Our budget is 30 CNY per piece.",
        provider_message_id="same-thread-later-reply",
        received_at_ms=GMAIL_MESSAGE.received_at_ms + 2000,
        attachments=(InboundAttachmentMetadata("image-id", "1", "image/png", "photo.png", 80),),
    )
    gmail_transport.messages = (reply,)
    gmail_transport.follow_up_ids = frozenset((reply.provider_message_id,))
    with db_factory.begin() as db:
        actor = gmail_api.Actor(company_id=seed.company_id, user_id=seed.owner_id, role="owner")
        result = gmail_api.synchronize_gmail(db, actor, background=True)
        assert result["imported"] == 1 and result["latest_conversation_id"] == thread_id

    tracked = next(item for item in gmail_transport.tracked[-1] if item.thread_id == GMAIL_MESSAGE.thread_id)
    assert tracked.sender == GMAIL_MESSAGE.sender_id
    assert tracked.after_ms == GMAIL_MESSAGE.received_at_ms
    assert tracked.known_ids == {GMAIL_MESSAGE.provider_message_id}
    conversations = read(client, seed.owner, "/conversations")
    assert conversations[0]["conversation_id"] == thread_id and conversations[0]["last_message_at"]
    assert read(client, seed.employee, f"/conversations/{thread_id}/messages", 404)
    messages = read(client, seed.owner, f"/conversations/{thread_id}/messages")
    assert len(messages) == 2 and messages[0]["body_text"] == reply.body
    path = f"/api/v1/connections/gmail/messages/{messages[0]['message_id']}/reference-images/0"
    assert client.get(path, headers=seed.owner).status_code == 200
    assert gmail_transport.reference_threads[-1] == TrackedGmailThread(
        GMAIL_MESSAGE.thread_id, reply.sender_id, reply.received_at_ms - 1
    )
    assert write(client, seed.owner, SYNC, {}, 200)["duplicate"] == 1
    with db_factory() as db:
        assert len(db.scalars(select(WishRequest.wish_id)).all()) == 3


def test_background_sync_rotates_older_tracked_threads_into_scope(
    client, db_factory, seed, gmail_transport, monkeypatch
):
    count_threads = gmail_api.TRACKED_THREAD_LIMIT + 1
    imported = tuple(
        replace(
            GMAIL_MESSAGE,
            provider_message_id=f"message-{index}",
            thread_id=f"thread-{index}",
            received_at_ms=GMAIL_MESSAGE.received_at_ms + index,
        )
        for index in range(count_threads)
    )
    gmail_transport.messages = imported
    write(client, seed.owner, SYNC, {}, 200)
    gmail_transport.messages = ()
    monkeypatch.setattr(gmail_api, "_POLL_ROTATION", count())
    actor = gmail_api.Actor(company_id=seed.company_id, user_id=seed.owner_id, role="owner")
    for _ in range(2):
        with db_factory.begin() as db:
            gmail_api.synchronize_gmail(db, actor, background=True)
    recent, older = gmail_transport.tracked[-2:]
    assert len(recent) == gmail_api.TRACKED_THREAD_LIMIT
    assert [item.thread_id for item in older] == [imported[0].thread_id]
    assert {thread.thread_id for thread in recent + older} == {item.thread_id for item in imported}
