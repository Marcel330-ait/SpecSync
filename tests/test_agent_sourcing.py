"""Exercise the durable mock sourcing workflow against actual PostgreSQL."""

from decimal import Decimal
from io import BytesIO
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw
from specsync import worker
from specsync.agents.business import _requested_quantity
from specsync.models import Product
from specsync.vision import VisionLine

API = "/api/v1"


def write(client, headers, path, body, expected, *, method="POST", key=None):
    response = client.request(
        method, API + path, json=body, headers={**headers, "Idempotency-Key": key or str(uuid4())}
    )
    assert response.status_code == expected, response.text
    return response.json()


def read(client, headers, path, expected=200):
    response = client.get(API + path, headers=headers)
    assert response.status_code == expected, response.text
    return response.json()


def setup_channel(client, seed):
    connection = write(client, seed.owner, "/connections/mock", {"external_account_id": "local-team"}, 201)
    customer = write(client, seed.employee, "/customers", {"display_name": "Retail Buyer"}, 201)
    supplier = write(client, seed.employee, "/suppliers", {"display_name": "Fabric Mill"}, 201)
    return connection["connection_id"], customer["customer_id"], supplier["supplier_id"]


def create_customer_message(client, seed, connection_id, customer_id, supplier_id, query, **extra):
    body = {
        "provider_message_id": str(uuid4()),
        "external_thread_id": str(uuid4()),
        "customer_id": customer_id,
        "supplier_id": supplier_id,
        "catalog_query": query,
        "body_text": "Please source this style and verify availability.",
        **extra,
    }
    path = f"/connections/{connection_id}/mock/inbound"
    receipt = write(client, seed.owner, path, body, 201)
    assert write(client, seed.owner, path, body, 201) == receipt
    conflict = write(client, seed.owner, path, {**body, "body_text": "Changed duplicate"}, 409)
    assert conflict["code"] == "provider_message_conflict"
    return receipt


def start_task(client, headers, message_id, source_file_ids=None, expected=202, *, execution_engine="baseline"):
    body = {
        "kind": "sourcing",
        "goal": "Source a style and prepare a reply.",
        "input": {"message_id": message_id},
        "source_file_ids": source_file_ids or [],
        "execution_engine": execution_engine,
    }
    return write(client, headers, "/agent/tasks", body, expected)


def run_to_state(client, db_factory, storage, headers, task_id, expected):
    path = f"/agent/tasks/{task_id}"
    for _ in range(12):
        task = read(client, headers, path)
        if task["status"] == expected:
            return task
        assert task["status"] == "queued", task
        assert worker.run_once(db_factory, storage)
    raise AssertionError(f"Task {task_id} failed to reach {expected}")


def upload_attachment(client, headers, name):
    response = client.post(
        API + "/imports",
        headers={**headers, "Idempotency-Key": str(uuid4())},
        files={"file": (name, b"name\nSupply sample\n", "text/csv")},
    )
    assert response.status_code == 202, response.text
    return read(client, headers, f"/imports/{response.json()['job_id']}")["file_id"]


def test_mock_sourcing_waits_for_supplier_and_requires_owner_review_for_final_message(
    client, db_factory, seed, storage
):
    connection_id, customer_id, supplier_id = setup_channel(client, seed)
    consent_path = f"/connections/{connection_id}/suppliers/{supplier_id}/consent"
    assert write(client, seed.owner, consent_path, {"opted_in": True}, 200, method="PUT")["opted_in"]
    file_id = upload_attachment(client, seed.employee, "customer-reference.csv")
    receipt = create_customer_message(
        client,
        seed,
        connection_id,
        customer_id,
        supplier_id,
        "Unlisted Cotton Jacket",
        attachment_file_ids=[file_id],
        body_text="Please source 200 pcs of this style and verify availability.",
    )
    task = start_task(client, seed.employee, receipt["message_id"], [file_id])
    task_id = task["task_id"]
    waiting = run_to_state(client, db_factory, storage, seed.employee, task_id, "waiting_for_input")
    assert waiting["current_step"] == "supplier_followup"
    assert waiting["result"]["wish_id"] == receipt["wish_id"]
    assert waiting["result"]["candidate_ids"] == []
    assert waiting["result"]["requested_quantity"] == 200
    assert waiting["result"]["inventory_status"] == waiting["result"]["price_status"] == "unknown"

    wish_path = f"/wishes/{receipt['wish_id']}"
    wish = read(client, seed.owner, wish_path)
    assert wish["status"] == "waiting_for_supplier"
    (inquiry,) = wish["inquiries"]
    assert inquiry["inquiry_id"] == waiting["result"]["inquiry_id"]
    assert inquiry["supplier_id"] == supplier_id and inquiry["status"] == "sent"
    supplier_messages = f"/conversations/{inquiry['conversation_id']}/messages"
    assert len(read(client, seed.owner, supplier_messages)) == 1
    read(client, seed.employee, supplier_messages, 404)
    assert not worker.run_once(db_factory, storage)

    reply_input = {
        "provider_message_id": "reply-one",
        "inquiry_id": inquiry["inquiry_id"],
        "supplier_id": supplier_id,
        "body_text": "We can quote USD 18.50, availability to be confirmed.",
        "quote": {"price_amount": "18.50", "currency": "USD"},
    }
    inbound_path = f"/connections/{connection_id}/mock/inbound"
    quote_receipt = write(client, seed.owner, inbound_path, reply_input, 201)
    assert write(client, seed.owner, inbound_path, reply_input, 201) == quote_receipt
    assert len(read(client, seed.owner, supplier_messages)) == 2
    write(client, seed.employee, f"/agent/tasks/{task_id}/resume", {}, 200)
    final = run_to_state(client, db_factory, storage, seed.employee, task_id, "succeeded")
    assert final["result"]["reason"] is None
    assert final["result"]["supplier_reply_message_id"] == quote_receipt["message_id"]
    assert final["result"]["customer_reply_status"] == "pending_review"
    assert "not yet confirmed" in final["result"]["customer_reply_draft"]
    assert "18.50" not in final["result"]["customer_reply_draft"]
    assert {execution["role"] for execution in final["executions"]} >= {"sourcing", "communication"}

    customer_messages = f"/conversations/{receipt['conversation_id']}/messages"
    saved = read(client, seed.employee, customer_messages)
    assert [message["direction"] for message in saved].count("outbound") == 1
    original = next(message for message in saved if message["direction"] == "inbound")
    assert original["attachment_file_ids"] == [file_id]
    (quote,) = read(client, seed.owner, wish_path)["quotes"]
    assert Decimal(quote["price_amount"]) == Decimal("18.50")
    assert quote["verification_status"] == "unverified"
    assert read(client, seed.employee, wish_path)["quotes"] == []

    approval_path = wish_path + "/customer-reply/approve"
    write(client, seed.employee, approval_path, {"task_id": task_id}, 403)
    write(client, seed.other, approval_path, {"task_id": task_id}, 404)
    approved = write(client, seed.owner, approval_path, {"task_id": task_id}, 200)
    assert write(client, seed.owner, approval_path, {"task_id": task_id}, 200) == approved
    assert approved["customer_reply_status"] == "sent"
    outbound = [
        message for message in read(client, seed.owner, customer_messages) if message["direction"] == "outbound"
    ]
    assert len(outbound) == 2
    assert any(message["message_id"] == approved["message_id"] for message in outbound)

    quote_path = wish_path + f"/quotes/{quote['quote_id']}/review"
    write(client, seed.employee, quote_path, {"decision": "verified"}, 403)
    assert write(client, seed.owner, quote_path, {"decision": "verified"}, 200)["verification_status"] == "verified"
    assert read(client, seed.owner, wish_path)["status"] == "ready_for_review"
    assert read(client, seed.owner, wish_path)["price_status"] == "unknown"


def test_revoked_supplier_is_held_and_employees_can_add_a_candidate(client, db_factory, seed, storage):
    connection_id, customer_id, supplier_id = setup_channel(client, seed)
    consent_path = f"/connections/{connection_id}/suppliers/{supplier_id}/consent"
    write(client, seed.employee, consent_path, {"opted_in": True}, 403, method="PUT")
    write(client, seed.owner, consent_path, {"opted_in": True}, 200, method="PUT")
    receipt = create_customer_message(client, seed, connection_id, customer_id, supplier_id, "Unlisted Parka")
    task = start_task(client, seed.employee, receipt["message_id"])
    write(client, seed.owner, consent_path, {"opted_in": False}, 200, method="PUT")
    waiting = run_to_state(client, db_factory, storage, seed.employee, task["task_id"], "waiting_for_review")
    assert waiting["result"]["reason"] == "supplier_consent_required"
    wish_path = f"/wishes/{receipt['wish_id']}"
    assert read(client, seed.employee, wish_path)["inquiries"] == []

    candidate = write(
        client, seed.employee, wish_path + "/candidates", {"notes": "Employee found a manual option."}, 201
    )
    assert candidate["suggested_by_user"] == str(seed.employee_id)
    write(client, seed.employee, f"/agent/tasks/{task['task_id']}/resume", {}, 200)
    result = run_to_state(client, db_factory, storage, seed.employee, task["task_id"], "succeeded")
    assert result["result"]["wish_status"] == "ready_for_review"
    assert read(client, seed.employee, wish_path)["inquiries"] == []
    read(client, seed.other, wish_path, 404)


def test_catalog_candidate_suppresses_supplier_contact_and_sources_remain_scoped(client, db_factory, seed, storage):
    connection_id, customer_id, supplier_id = setup_channel(client, seed)
    write(
        client,
        seed.owner,
        f"/connections/{connection_id}/suppliers/{supplier_id}/consent",
        {"opted_in": True},
        200,
        method="PUT",
    )
    with db_factory.begin() as db:
        local_product = Product(company_id=seed.company_id, name="Existing Fleece")
        db.add_all([local_product, Product(company_id=seed.other_company_id, name="Existing Fleece")])
        db.flush()
        product_id = str(local_product.product_id)
    receipt = create_customer_message(client, seed, connection_id, customer_id, supplier_id, "Existing Fleece")
    foreign_file = upload_attachment(client, seed.other, "foreign.csv")
    own_unattached = upload_attachment(client, seed.employee, "not-attached.csv")
    invalid_inbound = {
        "provider_message_id": "other-tenant-source",
        "external_thread_id": "attachment-probe",
        "customer_id": customer_id,
        "body_text": "Invalid attachment attempt",
        "attachment_file_ids": [foreign_file],
    }
    path = f"/connections/{connection_id}/mock/inbound"
    write(client, seed.employee, path, invalid_inbound, 403)
    assert write(client, seed.owner, path, invalid_inbound, 404)["code"] == "attachment_not_found"
    assert start_task(client, seed.other, receipt["message_id"], expected=404)["code"] == "wish_message_not_found"
    assert start_task(client, seed.employee, receipt["message_id"], [own_unattached], expected=404)["code"] == (
        "wish_attachment_not_found"
    )
    task = start_task(client, seed.employee, receipt["message_id"])
    finished = run_to_state(client, db_factory, storage, seed.employee, task["task_id"], "succeeded")
    assert finished["result"]["wish_status"] == "ready_for_review"
    wish = read(client, seed.owner, f"/wishes/{receipt['wish_id']}")
    assert wish["inquiries"] == []
    (candidate,) = wish["candidates"]
    assert candidate["product_id"] == product_id
    assert candidate["suggested_by_agent"] == "sourcing"
    assert candidate["status"] == "candidate"


def upload_photo(client, headers, picture, *, jpeg=False, different=False):
    with Image.new("RGB", (192, 144), "white") as canvas, BytesIO() as content:
        drawing = ImageDraw.Draw(canvas)
        if different:
            drawing.ellipse((101, 11, 182, 129), fill="black")
            drawing.rectangle((15, 34, 65, 121), fill="orange")
        else:
            drawing.polygon(
                [
                    (25, 48),
                    (59, 24),
                    (128, 24),
                    (167, 48),
                    (142, 81),
                    (130, 72),
                    (130, 127),
                    (61, 127),
                    (61, 72),
                    (49, 82),
                ],
                fill="#27455d",
            )
            drawing.rectangle((91, 27, 96, 125), fill="#97b0bb")
            drawing.rectangle((104, 60, 122, 72), fill="#ad714c")
        if jpeg:
            with canvas.resize((128, 96), Image.Resampling.LANCZOS) as smaller:
                smaller.save(content, format="JPEG", quality=82)
        else:
            canvas.save(content, format="PNG")
        response = client.post(
            API + "/imports",
            headers={**headers, "Idempotency-Key": str(uuid4())},
            files={"file": (picture, content.getvalue(), "image/jpeg" if jpeg else "image/png")},
        )
    assert response.status_code == 202, response.text
    return response.json()


def publish_photo_products(client, headers, db_factory, storage, monkeypatch, imported, names):
    class LiteralVision:
        extraction_method = "ocr"

        def read_lines(self, image, content_type):
            return tuple(VisionLine(text=f"Name: {name}", confidence=1) for name in names)

    monkeypatch.setattr(worker, "configured_vision_provider", lambda: LiteralVision())
    for _ in range(10):
        if not worker.run_once(db_factory, storage):
            break
    batch = read(client, headers, f"/imports/{imported['job_id']}/review")
    assert len(batch["drafts"]) == len(names)
    products = []
    for draft in batch["drafts"]:
        field = next(claim for claim in draft["claims"] if claim["attribute_path"] == "name")
        proposal = write(
            client,
            headers,
            "/changesets",
            {
                "draft_id": draft["draft_id"],
                "change_kind": "create_product",
                "operations": [
                    {
                        "field_path": "name",
                        "new_value": field["proposed_value"],
                        "source_claim_ids": [field["claim_id"]],
                    }
                ],
            },
            201,
        )
        path = f"/changesets/{proposal['change_set_id']}"
        write(client, headers, path + "/approve", None, 200)
        products.append(write(client, headers, path + "/publish", None, 200)["product_id"])
    return products


def test_photo_sourcing_uses_only_near_duplicate_single_product_approved_sources(
    client, db_factory, seed, storage, monkeypatch
):
    approved = upload_photo(client, seed.owner, "approved.png")
    (matched_product,) = publish_photo_products(
        client, seed.owner, db_factory, storage, monkeypatch, approved, ("Approved Catalog Jacket",)
    )
    ambiguous = upload_photo(client, seed.owner, "two-linked.png")
    publish_photo_products(
        client, seed.owner, db_factory, storage, monkeypatch, ambiguous, ("Jacket on Left", "Jacket on Right")
    )
    unrelated = upload_photo(client, seed.owner, "different.png", different=True)
    publish_photo_products(client, seed.owner, db_factory, storage, monkeypatch, unrelated, ("Different Outfit",))
    foreign = upload_photo(client, seed.other, "other-company.png")
    publish_photo_products(client, seed.other, db_factory, storage, monkeypatch, foreign, ("Other Tenant Jacket",))
    reference = upload_photo(client, seed.employee, "reference.jpg", jpeg=True)
    connection_id, customer_id, supplier_id = setup_channel(client, seed)
    receipt = create_customer_message(
        client,
        seed,
        connection_id,
        customer_id,
        supplier_id,
        "Find the item in the attached photo",
        attachment_file_ids=[reference["file_id"]],
    )
    task = start_task(client, seed.employee, receipt["message_id"], [reference["file_id"]])
    finished = run_to_state(client, db_factory, storage, seed.employee, task["task_id"], "succeeded")
    (match,) = finished["result"]["image_matches"]
    assert match["product_id"] == matched_product
    assert match["reference_file_id"] == reference["file_id"]
    assert match["catalog_file_id"] == approved["file_id"]
    assert 0 < match["color_distance"] <= 8
    wish = read(client, seed.owner, f"/wishes/{receipt['wish_id']}")
    (candidate,) = wish["candidates"]
    assert candidate["product_id"] == matched_product and candidate["status"] == "candidate"
    assert "Near-duplicate" in candidate["notes"]
    assert wish["inquiries"] == []
    assert wish["price_status"] == wish["inventory_status"] == "unknown"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Quantity: 200", 200),
        ("Please check 550 pieces.", 550),
        ("Need 100 to 200 pcs.", None),
        ("Quantity: 100–200 pcs", None),
        ("Approximately 100 pcs", None),
        ("Please check 100 pcs in red and 100 pcs in blue.", None),
        ("Quantity: 1234567", None),
        ("Quantity: 100.5", None),
    ],
)
def test_requested_quantity_requires_one_bounded_literal(text, expected):
    assert _requested_quantity(text) == expected
