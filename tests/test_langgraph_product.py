from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event
from uuid import UUID, uuid4

import pytest
from specsync.agents import runtime
from specsync.agents.product_graph import WORKFLOW
from specsync.agents.provider import FakeProvider
from specsync.models import AgentTask, ChangeSet, CompanyMember
from sqlalchemy import func, select, text
from test_agent_workflows import catalog_fixture, task_path
from test_multimodal import drain, get, post, upload_file


def start(client, seed, goal, **inputs):
    return post(
        client,
        seed.employee,
        "/agent/tasks",
        202,
        json={"kind": "catalog_edit", "goal": goal, "input": inputs},
    )


def change_count(factory):
    with factory() as db:
        return db.scalar(select(func.count()).select_from(ChangeSet))


def remove_graph_checkpoint(factory, seed, task):
    with factory.begin() as db:
        thread = f"{seed.company_id}:{task['task_id']}:{WORKFLOW}"
        db.execute(text("DELETE FROM specsync_graph.checkpoint_writes WHERE thread_id=:thread"), {"thread": thread})
        db.execute(text("DELETE FROM specsync_graph.checkpoint_blobs WHERE thread_id=:thread"), {"thread": thread})
        return db.execute(
            text("DELETE FROM specsync_graph.checkpoints WHERE thread_id=:thread"), {"thread": thread}
        ).rowcount


def test_graph_catalog_query_routes_through_document_and_creates_no_change(client, seed, db_factory, storage):
    product_id, _ = catalog_fixture(db_factory, seed)
    uploaded = upload_file(client, seed, "graph.csv", "text/csv", b"name,description\nGraph Sample Jacket,Evidence\n")
    drain(db_factory, storage)
    task = post(
        client,
        seed.employee,
        "/agent/tasks",
        202,
        json={
            "kind": "catalog_edit",
            "goal": "Find product A6326",
            "input": {"import_job_id": uploaded["job_id"]},
            "source_file_ids": [uploaded["file_id"]],
        },
    )
    drain(db_factory, storage)
    result = get(client, seed.employee, task_path(task))
    assert result["execution_engine"] == "langgraph" and result["status"] == "succeeded"
    assert [row["product_id"] for row in result["result"]["lookup"]["items"]] == [product_id]
    assert result["result"]["source"]["evidence_ids"]
    assert result["source_file_ids"] == [uploaded["file_id"]]
    assert result["result"]["graph_checkpoint_id"] and change_count(db_factory) == 0
    traces = [t for execution in result["executions"] for t in execution["trace"]]
    assert {t["role"] for t in traces if t["kind"] == "node"} == {"orchestrator", "document", "catalog"}
    assert any(t["name"] == "search_catalog" and t["kind"] == "tool" for t in traces)


def test_graph_resumes_ambiguous_rename_once_and_observes_formal_publish(client, seed, db_factory, storage):
    product_id, variant_id = catalog_fixture(db_factory, seed, duplicate=True)
    task = start(client, seed, "Rename the black cotton variant of A6326 to Graph Review Jacket.")
    path = task_path(task)
    drain(db_factory, storage)
    choosing = get(client, seed.employee, path)
    assert choosing["status"] == "waiting_for_review" and choosing["result"]["selection_required"]
    assert choosing["result"]["graph_interrupts"][0]["action"] == "select_target"
    assert change_count(db_factory) == 0
    headers = {**seed.employee, "Idempotency-Key": f"graph-resume-{uuid4()}"}
    selected = {"input": {"product_id": product_id, "variant_id": variant_id}}
    first = client.post("/api/v1" + path + "/resume", headers=headers, json=selected)
    assert first.status_code == 200, first.text
    drain(db_factory, storage)
    review = get(client, seed.employee, path)
    assert review["status"] == "waiting_for_review" and change_count(db_factory) == 1
    assert review["result"]["graph_interrupts"][0]["action"] == "check_publication"
    repeat = client.post("/api/v1" + path + "/resume", headers=headers, json=selected)
    assert repeat.status_code == 200 and repeat.json() == first.json()
    post(client, seed.employee, path + "/resume", 200, json={"input": {"approved": True}})
    drain(db_factory, storage)
    assert get(client, seed.employee, path)["status"] == "waiting_for_review"
    change_path = f"/changesets/{review['result']['change_set_id']}"
    post(client, seed.employee, change_path + "/approve", 403)
    post(client, seed.owner, change_path + "/approve", 200)
    post(client, seed.owner, change_path + "/publish", 200)
    # Simulate recovery from a business backup newer than its graph checkpoint backup.
    assert remove_graph_checkpoint(db_factory, seed, task) > 0
    post(client, seed.employee, path + "/resume", 200, json={})
    drain(db_factory, storage)
    done = get(client, seed.employee, path)
    assert done["status"] == "succeeded" and done["result"]["change_status"] == "published"
    assert done["result"]["change_set_id"] == review["result"]["change_set_id"] and change_count(db_factory) == 1
    product = get(client, seed.employee, f"/products/{product_id}")
    variants = {row["variant_id"]: row for row in product["variants"]}
    assert variants[variant_id]["specifications"] == {"gsm": 180, "display_name": "Graph Review Jacket"}
    assert variants[variant_id]["revision"] == 2


def test_graph_replays_a_checkpoint_ahead_of_rolled_back_business_write(client, seed, db_factory, storage, monkeypatch):
    catalog_fixture(db_factory, seed)
    task = start(client, seed, "Rename A6326 to Recovered Graph Jacket.")
    checkpoint = runtime._checkpoint
    interrupted = Event()

    def lose_before_commit(db, lease, actor, result, traces):
        if "change_set_id" in result.data and not interrupted.is_set():
            interrupted.set()
            raise RuntimeError("injected worker crash before database commit")
        return checkpoint(db, lease, actor, result, traces)

    monkeypatch.setattr(runtime, "_checkpoint", lose_before_commit)
    assert runtime.run_agent_once(db_factory, storage) and interrupted.is_set()
    assert change_count(db_factory) == 0
    with db_factory.begin() as db:
        thread = f"{seed.company_id}:{task['task_id']}:{WORKFLOW}"
        assert db.scalar(
            text("SELECT count(*) FROM specsync_graph.checkpoints WHERE thread_id=:thread"), {"thread": thread}
        )
        db.get(AgentTask, UUID(task["task_id"])).next_available_at = datetime.now(UTC)
    drain(db_factory, storage)
    recovered = get(client, seed.employee, task_path(task))
    assert recovered["status"] == "waiting_for_review" and recovered["budget"]["model_calls_used"] == 1
    assert recovered["result"]["change_set_id"] and change_count(db_factory) == 1


def test_running_graph_cannot_commit_after_task_cancellation(client, seed, db_factory, storage, monkeypatch):
    catalog_fixture(db_factory, seed)
    task = start(client, seed, "Rename A6326 to Cancelled Graph Jacket.")
    checkpoint = runtime._checkpoint
    before_commit, finish = Event(), Event()

    def pause_after_write(db, lease, actor, result, traces):
        if "change_set_id" in result.data:
            before_commit.set()
            assert finish.wait(10)
        return checkpoint(db, lease, actor, result, traces)

    monkeypatch.setattr(runtime, "_checkpoint", pause_after_write)
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(runtime.run_agent_once, db_factory, storage)
        try:
            assert before_commit.wait(10)
            post(client, seed.employee, task_path(task) + "/cancel", 200)
        finally:
            finish.set()
        assert worker.result(timeout=10)
    assert get(client, seed.employee, task_path(task))["status"] == "cancelled"
    assert change_count(db_factory) == 0


def test_revocation_after_graph_resume_stops_sensitive_execution(client, seed, db_factory, storage):
    product_id, variant_id = catalog_fixture(db_factory, seed, duplicate=True)
    task = start(client, seed, "Rename the black cotton variant of A6326 to Revoked Graph Jacket.")
    drain(db_factory, storage)
    post(
        client,
        seed.employee,
        task_path(task) + "/resume",
        200,
        json={"input": {"product_id": product_id, "variant_id": variant_id}},
    )
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.employee_id)).status = "suspended"
    drain(db_factory, storage)
    with db_factory() as db:
        result = db.get(AgentTask, UUID(task["task_id"]))
        assert result.status == "failed" and result.error_code == "agent_permission_revoked"
    assert change_count(db_factory) == 0


@pytest.mark.parametrize(
    ("goal", "new_name", "expected_error"),
    [
        ("Look up A6326 by its name Review Jacket.", "Review Jacket", "edit_action_not_in_request"),
        ("请查询商品 A6326 的名称 Review Jacket。", "Review Jacket", "edit_action_not_in_request"),
        ("Please don't rename A6326 to Review Jacket.", "Review Jacket", "edit_action_not_in_request"),
        ("请把 A6326 不要改名为 Review Jacket。", "Review Jacket", "edit_action_not_in_request"),
        ("Rename B123 to A6326 Review Jacket.", "A6326 Review Jacket", "edit_target_not_in_request"),
    ],
    ids=["english-lookup", "chinese-lookup", "english-negation", "chinese-negation", "target-from-new-name"],
)
def test_graph_rejects_ungrounded_rename_intents(
    client, seed, db_factory, storage, monkeypatch, goal, new_name, expected_error
):
    product_id, _ = catalog_fixture(db_factory, seed)
    provider = FakeProvider(
        {
            "interpret_product_request": lambda _payload, _image: {
                "operation": "rename_product",
                "target": "A6326",
                "new_name": new_name,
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
    assert get(client, seed.employee, f"/products/{product_id}")["name"] == "Workshop Jacket"
