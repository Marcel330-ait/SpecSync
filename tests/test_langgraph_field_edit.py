from uuid import uuid4

import pytest
from specsync.agents import runtime
from specsync.agents.provider import FakeProvider
from test_agent_workflows import catalog_fixture, task_path
from test_langgraph_product import change_count, start
from test_multimodal import drain, get, post
from test_workflow import action, op, propose


@pytest.fixture(autouse=True)
def use_local_model(monkeypatch):
    monkeypatch.setenv("SPECSYNC_AGENT_PROVIDER", "fake")


@pytest.mark.parametrize(
    ("goal", "operation", "field", "new_value", "choose_variant"),
    [
        (
            "Update the description of A6326 to Water-resistant field jacket.",
            "update_description",
            "description",
            "Water-resistant field jacket",
            False,
        ),
        ("把 A6326 的商品描述改为轻量夹克。", "update_description", "description", "轻量夹克", False),
        (
            "Change the color of the black cotton variant of A6326 to Navy.",
            "update_variant_color",
            "color_label",
            "Navy",
            False,
        ),
        ("把 A6326 的变体颜色改为藏青。", "update_variant_color", "color_label", "藏青", True),
    ],
    ids=["english-description", "chinese-description", "english-color", "chinese-color"],
)
def test_graph_field_edit_publishes_only_the_reviewed_field(
    client, seed, db_factory, storage, goal, operation, field, new_value, choose_variant
):
    product_id, variant_id = catalog_fixture(db_factory, seed)
    product_path = f"/products/{product_id}"
    before = get(client, seed.employee, product_path)
    task = start(client, seed, goal)
    path = task_path(task)
    drain(db_factory, storage)
    detail = get(client, seed.employee, path)
    assert detail["status"] == "waiting_for_review"
    assert detail["result"]["intent"]["operation"] == operation

    if choose_variant:
        assert detail["result"]["graph_interrupts"][0]["action"] == "select_target"
        assert len(detail["result"]["candidates"]) == 2 and change_count(db_factory) == 0
        post(client, seed.employee, path + "/resume", 200, json={"input": {"product_id": product_id}})
        drain(db_factory, storage)
        assert get(client, seed.employee, path)["result"]["selection_required"]
        assert change_count(db_factory) == 0
        selected = {"input": {"product_id": product_id, "variant_id": variant_id}}
        headers = {**seed.employee, "Idempotency-Key": f"field-edit-selection-{uuid4()}"}
        response = client.post("/api/v1" + path + "/resume", headers=headers, json=selected)
        assert response.status_code == 200, response.text
        drain(db_factory, storage)
        detail = get(client, seed.employee, path)
        repeated = client.post("/api/v1" + path + "/resume", headers=headers, json=selected)
        assert repeated.status_code == 200 and repeated.json() == response.json()

    assert detail["result"]["graph_interrupts"][0]["action"] == "check_publication"
    assert change_count(db_factory) == 1
    change_id = detail["result"]["change_set_id"]
    change_path = f"/changesets/{change_id}"
    change = get(client, seed.employee, change_path)
    assert change["status"] == "proposed" and change["product_id"] == product_id
    assert change["expected_product_revision"] == before["revision"]
    assert change["operations"] == [op(field, new_value)]
    before_variants = {row["variant_id"]: row for row in before["variants"]}
    if field == "color_label":
        assert change["change_kind"] == "update_variant" and change["variant_id"] == variant_id
        assert change["expected_variant_revision"] == before_variants[variant_id]["revision"]
    else:
        assert change["change_kind"] == "update_product" and change["variant_id"] is None
    assert get(client, seed.employee, product_path) == before
    get(client, seed.other, change_path, 404)
    action(client, seed.employee, change_id, "approve", status=403)
    action(client, seed.owner, change_id, "approve")
    action(client, seed.employee, change_id, "publish", status=403)
    action(client, seed.owner, change_id, "publish")
    post(client, seed.employee, path + "/resume", 200, json={})
    drain(db_factory, storage)
    finished = get(client, seed.employee, path)
    assert finished["status"] == "succeeded" and finished["result"]["change_status"] == "published"
    traces = [trace for execution in finished["executions"] for trace in execution["trace"]]
    assert any(trace["name"] == "propose_field_edit" and trace["role"] == "change" for trace in traces)
    assert change_count(db_factory) == 1
    after = get(client, seed.employee, product_path)
    assert after["name"] == before["name"] and after["revision"] == before["revision"] + 1
    if field == "color_label":
        assert after["description"] == before["description"]
        for row in after["variants"]:
            original = before_variants[row["variant_id"]]
            expected = {**original, "color_label": new_value, "revision": original["revision"] + 1}
            assert row == (expected if row["variant_id"] == variant_id else original)
    else:
        assert after["description"] == new_value and after["variants"] == before["variants"]


def test_graph_field_edit_cannot_overwrite_a_newer_publication(client, seed, db_factory, storage):
    product_id, variant_id = catalog_fixture(db_factory, seed)
    task = start(client, seed, "Change the color of the black cotton variant of A6326 to Navy.")
    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path(task))
    change_id = detail["result"]["change_set_id"]
    pending = get(client, seed.employee, f"/changesets/{change_id}")
    action(client, seed.owner, change_id, "approve")

    newer = propose(
        client,
        seed.employee,
        [op("color_label", "Forest")],
        change_kind="update_variant",
        product_id=product_id,
        variant_id=variant_id,
        expected_product_revision=pending["expected_product_revision"],
        expected_variant_revision=pending["expected_variant_revision"],
    )
    action(client, seed.owner, newer, "approve")
    published = action(client, seed.owner, newer, "publish")

    rejected = action(client, seed.owner, change_id, "publish", status=409)
    assert rejected["code"] == "revision_conflict"
    product = get(client, seed.employee, f"/products/{product_id}")
    variant = next(row for row in product["variants"] if row["variant_id"] == variant_id)
    assert variant["color_label"] == "Forest" and variant["revision"] == published["new_variant_revision"]
    assert product["revision"] == published["new_product_revision"]


@pytest.mark.parametrize(
    ("goal", "model_value", "expected_error"),
    [
        (
            "Update the description of A6326 to Lightweight jacket.",
            "Invented waterproofing claim",
            "edit_values_not_in_request",
        ),
        ("Rename A6326 to Sample Description.", "Sample Description", "edit_field_not_in_request"),
        ("Find A6326 with the description Lightweight jacket.", "Lightweight jacket", "edit_action_not_in_request"),
        ("把 A6326 的描述为轻量夹克这一项找出来。", "轻量夹克", "edit_action_not_in_request"),
        ("Update the description of B123 to Part from A6326.", "Part from A6326", "edit_target_not_in_request"),
    ],
    ids=["invented-value", "unrequested-field", "english-lookup", "chinese-lookup", "target-from-new-description"],
)
def test_graph_field_edit_rejects_ungrounded_model_intents(
    client, seed, db_factory, storage, monkeypatch, goal, model_value, expected_error
):
    product_id, _ = catalog_fixture(db_factory, seed)
    provider = FakeProvider(
        {
            "interpret_product_request": lambda _payload, _image: {
                "operation": "update_description",
                "target": "A6326",
                "new_value": model_value,
            }
        }
    )
    monkeypatch.setattr(runtime, "configured_provider", lambda _alias=None: provider)
    task = start(client, seed, goal)
    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path(task))
    assert detail["status"] == "failed" and detail["budget"]["model_calls_used"] == 1
    assert detail["error_code"] == expected_error
    assert change_count(db_factory) == 0
    assert get(client, seed.employee, f"/products/{product_id}")["description"] is None


@pytest.mark.parametrize(
    ("goal", "model_value", "literal_value"),
    [
        (
            "Update the description of A6326 to Lightweight field jacket.",
            "Lightweight field jacket.",
            "Lightweight field jacket",
        ),
        (
            'Update the description of A6326 to "Lightweight field jacket."',
            "Lightweight field jacket",
            "Lightweight field jacket.",
        ),
    ],
)
def test_graph_field_edit_preserves_literal_description(
    client, seed, db_factory, storage, monkeypatch, goal, model_value, literal_value
):
    catalog_fixture(db_factory, seed)
    provider = FakeProvider(
        {
            "interpret_product_request": lambda _payload, _image: {
                "operation": "update_description",
                "target": "A6326",
                "new_value": model_value,
            }
        }
    )
    monkeypatch.setattr(runtime, "configured_provider", lambda _alias=None: provider)
    task = start(client, seed, goal)
    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path(task))
    assert detail["status"] == "waiting_for_review"
    change = get(client, seed.employee, f"/changesets/{detail['result']['change_set_id']}")
    assert change["operations"] == [op("description", literal_value)]
