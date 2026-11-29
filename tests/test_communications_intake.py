"""Verify opt-in inbound sourcing and its reply boundary with PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

from specsync.agents.business_models import ChannelMessage, Conversation, WishRequest
from specsync.models import AgentTask, Product
from sqlalchemy import select
from test_agent_sourcing import read, run_to_state, setup_channel, upload_attachment, upload_photo, write
from test_matching import catalog_variant, create_supplier


def _customer_message(customer):
    return {
        "provider_message_id": str(uuid4()),
        "external_thread_id": str(uuid4()),
        "customer_id": customer,
        "body_text": "Please find a sample jacket and confirm its price and lead time.",
        "catalog_query": "Sample Jacket",
        "auto_sourcing": True,
    }


def test_duplicate_delivery_queues_one_sourcing_graph_and_keeps_reply_in_review(client, db_factory, seed, storage):
    connection, customer, _ = setup_channel(client, seed)
    with db_factory.begin() as db:
        local = Product(company_id=seed.company_id, name="Sample Jacket")
        db.add_all([local, Product(company_id=seed.other_company_id, name="Sample Jacket")])
        db.flush()
        product_id = str(local.product_id)
    endpoint = f"/connections/{connection}/mock/inbound"
    body = _customer_message(customer)
    write(client, seed.employee, endpoint, body, 403)
    write(client, seed.other, endpoint, body, 404)
    barrier = Barrier(2, timeout=5)

    def deliver():
        barrier.wait()
        return write(client, seed.owner, endpoint, body, 201)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(deliver)
        second = pool.submit(deliver)
        receipt = first.result(timeout=10)
        assert second.result(timeout=10) == receipt

    assert write(client, seed.owner, endpoint, body, 201) == receipt
    assert write(client, seed.owner, endpoint, {**body, "body_text": "Changed message"}, 409)["code"] == (
        "provider_message_conflict"
    )
    task_id = receipt["task_id"]
    task_path = f"/agent/tasks/{task_id}"
    messages_path = f"/conversations/{receipt['conversation_id']}/messages"
    with db_factory() as db:
        assert db.scalars(select(AgentTask.task_id)).all() == [UUID(task_id)]
        (wish,) = db.scalars(select(WishRequest)).all()
        assert wish.sourcing_task_id == UUID(task_id)
        assert wish.origin_message_id == UUID(receipt["message_id"])
    assert read(client, seed.owner, task_path)["execution_engine"] == "langgraph"
    read(client, seed.employee, task_path, 404)
    read(client, seed.other, messages_path, 404)
    (employee_message,) = read(client, seed.employee, messages_path)
    assert employee_message["wish_id"] == receipt["wish_id"]
    assert employee_message["task_id"] is None
    (owner_message,) = read(client, seed.owner, messages_path)
    assert owner_message["task_id"] == task_id

    final = run_to_state(client, db_factory, storage, seed.owner, task_id, "succeeded")
    assert final["result"]["customer_reply_status"] == "pending_review"
    reply = final["result"]["customer_reply_draft"]
    assert "found a possible match" in reply
    assert "Price, availability and lead time are not yet confirmed." in reply
    assert "Sample Jacket" not in reply
    wish_path = f"/wishes/{receipt['wish_id']}"
    wish = read(client, seed.owner, wish_path)
    assert [candidate["product_id"] for candidate in wish["candidates"]] == [product_id]
    assert wish["inventory_status"] == wish["price_status"] == "unknown"
    assert wish["inquiries"] == []
    assert write(client, seed.owner, endpoint, body, 201) == receipt
    messages = read(client, seed.owner, messages_path)
    assert [message["direction"] for message in messages].count("outbound") == 1
    assert all(message["body_text"] != reply for message in messages)
    write(client, seed.employee, wish_path + "/customer-reply/approve", {"task_id": task_id}, 403)


def test_unusable_attachment_rolls_back_and_legacy_intake_stays_passive(client, db_factory, seed):
    connection, customer, _ = setup_channel(client, seed)
    endpoint = f"/connections/{connection}/mock/inbound"
    body = _customer_message(customer)
    bad_attachment = upload_attachment(client, seed.employee, "reference.csv")
    rejected = write(
        client,
        seed.owner,
        endpoint,
        {**body, "catalog_query": None, "attachment_file_ids": [bad_attachment]},
        422,
    )
    assert rejected["code"] == "sourcing_reference_required"
    with db_factory() as db:
        for model in (AgentTask, ChannelMessage, Conversation, WishRequest):
            assert db.scalar(select(model).limit(1)) is None

    body.pop("auto_sourcing")
    key = str(uuid4())
    passive = write(client, seed.owner, endpoint, body, 201, key=key)
    assert passive["wish_id"] and passive["task_id"] is None
    assert write(client, seed.owner, endpoint, {**body, "auto_sourcing": False}, 201, key=key) == passive
    with db_factory() as db:
        assert db.scalar(select(AgentTask).limit(1)) is None


def test_photo_only_intake_scopes_graph_to_saved_reference_attachment(client, seed):
    connection, customer, _ = setup_channel(client, seed)
    image = upload_photo(client, seed.employee, "sample.png")
    receipt = write(
        client,
        seed.owner,
        f"/connections/{connection}/mock/inbound",
        {**_customer_message(customer), "catalog_query": None, "attachment_file_ids": [image["file_id"]]},
        201,
    )
    task = read(client, seed.owner, f"/agent/tasks/{receipt['task_id']}")
    assert task["execution_engine"] == "langgraph"
    assert task["source_file_ids"] == [image["file_id"]]


def test_automatic_sourcing_matches_verified_style_code_within_company(client, db_factory, seed, storage):
    connection, customer, supplier = setup_channel(client, seed)
    foreign_supplier = create_supplier(db_factory, seed.other_company_id)
    style_code = "JKT-SAMPLE-001"
    with db_factory.begin() as db:
        verified, _ = catalog_variant(db, seed.company_id, UUID(supplier), style_code)
        catalog_variant(db, seed.company_id, UUID(supplier), style_code, status="unverified")
        catalog_variant(db, seed.other_company_id, foreign_supplier, style_code)
        product_id = str(verified.product_id)

    receipt = write(
        client,
        seed.owner,
        f"/connections/{connection}/mock/inbound",
        {**_customer_message(customer), "catalog_query": style_code.lower()},
        201,
    )
    final = run_to_state(client, db_factory, storage, seed.owner, receipt["task_id"], "succeeded")
    assert final["result"]["customer_reply_status"] == "pending_review"
    wish = read(client, seed.owner, f"/wishes/{receipt['wish_id']}")
    (candidate,) = wish["candidates"]
    assert candidate["product_id"] == product_id
    assert "Verified supplier style code" in candidate["notes"]
    assert candidate["status"] == "candidate"


def test_owner_releases_held_message_with_reference_and_preserves_provider_replay(client, db_factory, seed):
    connection, customer, _ = setup_channel(client, seed)
    image = upload_photo(client, seed.employee, "held-photo.png")
    csv_file_id = upload_attachment(client, seed.employee, "held-metadata.csv")
    body = {
        **_customer_message(customer),
        "catalog_query": None,
        "auto_sourcing": False,
        "attachment_file_ids": [image["file_id"], csv_file_id],
    }
    inbound = f"/connections/{connection}/mock/inbound"
    held = write(client, seed.owner, inbound, body, 201)
    assert held["task_id"] is None
    release = f"/wishes/{held['wish_id']}/start-sourcing"
    typed_term = {"catalog_query": "JKT-SAMPLE-001"}
    write(client, seed.employee, release, typed_term, 403)
    write(client, seed.other, release, typed_term, 404)
    local_wish = write(client, seed.owner, "/wishes", {"customer_id": customer, "description": "Manual work item"}, 201)
    assert write(client, seed.owner, f"/wishes/{local_wish['wish_id']}/start-sourcing", typed_term, 409)["code"] == (
        "wish_not_inbound"
    )

    released = write(client, seed.owner, release, typed_term, 202)
    assert released["task_id"] and released["message_id"] == held["message_id"]
    assert write(client, seed.owner, release, typed_term, 202) == released
    assert write(client, seed.owner, release, {"catalog_query": "Different code"}, 409)["code"] == (
        "wish_sourcing_already_started"
    )
    assert write(client, seed.owner, inbound, body, 201) == released
    (message,) = read(client, seed.owner, f"/conversations/{held['conversation_id']}/messages")
    assert set(message["attachment_file_ids"]) == {image["file_id"], csv_file_id}
    assert message["task_id"] == released["task_id"]
    task = read(client, seed.owner, f"/agent/tasks/{released['task_id']}")
    assert task["execution_engine"] == "langgraph"
    assert task["source_file_ids"] == [image["file_id"]]
    with db_factory() as db:
        assert db.scalars(select(AgentTask.task_id)).all() == [UUID(released["task_id"])]
