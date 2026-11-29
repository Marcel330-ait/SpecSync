from time import time
from uuid import UUID

import pytest
from specsync.agents.runtime import run_agent_once
from specsync.models import AgentTask, IdempotencyRecord, ImportJob, OutboxEvent, SourceFile
from specsync.storage import collect_orphans
from sqlalchemy.exc import SQLAlchemyError
from test_ingestion import table_counts
from test_multimodal import drain, get

URL = "/api/v1/agent/tasks/from-file"
ORIGINAL = ("catalog.csv", b"name,color_label\nQuiet Trail Jacket,Sage\n", "text/csv")
GOAL = "请核对颜色和尺码，注明缺失面料"
KEY = "from-file-quick-start-test"


def submit(client, actor, *, goal=GOAL, file=ORIGINAL):
    return client.post(URL, files={"file": file}, data={"goal": goal}, headers={**actor, "Idempotency-Key": KEY})


def counts(factory):
    return table_counts(factory, SourceFile, ImportJob, OutboxEvent, AgentTask, IdempotencyRecord)


def test_file_request_creates_one_job_and_waits_for_human_review(client, seed, db_factory, storage):
    first = submit(client, seed.employee, goal=f" {GOAL} ")
    assert first.status_code == 202, first.text
    assert submit(client, seed.employee).json() == first.json()
    assert submit(client, seed.employee, goal="Prepare the style names").status_code == 409
    receipt = first.json()
    assert receipt["status"] == "queued"
    assert counts(db_factory) == (1, 1, 1, 1, 1)
    [(_, original_path)] = storage.candidates()
    assert original_path.read_bytes() == ORIGINAL[1]
    task_path = f"/agent/tasks/{receipt['task_id']}"
    get(client, seed.other, task_path, 404)
    get(client, seed.other, f"/imports/{receipt['job_id']}", 404)

    assert run_agent_once(db_factory, storage)
    with db_factory.begin() as db:
        task = db.get(AgentTask, UUID(receipt["task_id"]))
        assert task.current_step == "document"
        task.max_steps = 4
    for _ in range(5):
        assert not run_agent_once(db_factory, storage)
    detail = get(client, seed.employee, task_path)
    assert detail["budget"]["steps_used"] == 1
    assert detail["source_file_ids"] == [receipt["file_id"]]
    assert detail["result"]["import_job_id"] == receipt["job_id"]
    assert detail["result"]["requested_fields"] == ["color_label", "material_details", "skus"]
    assert detail["goal"] == GOAL

    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path)
    assert detail["status"] == "waiting_for_review"
    assert detail["result"]["summary"]["draft_count"] == 1
    assert detail["result"]["review_required"] is True
    assert detail["budget"]["steps_used"] == 4
    assert detail["budget"]["model_calls_used"] == 0
    assert "change_set_id" not in detail["result"]
    assert get(client, seed.employee, "/products?q=Quiet+Trail+Jacket")["items"] == []


@pytest.mark.parametrize("goal", ["", "  ", "x" * 4001, "\0", "𠀀" * 4001])
def test_invalid_goal_leaves_no_upload_or_task(client, seed, db_factory, storage, goal):
    response = submit(client, seed.employee, goal=goal)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_agent_input"
    assert counts(db_factory) == (0, 0, 0, 0, 0)
    assert not list(storage.candidates())


def test_task_upload_rejects_missing_or_duplicate_goal(client, seed, db_factory, storage):
    headers = {**seed.employee, "Idempotency-Key": KEY}
    missing = client.post(URL, files={"file": ORIGINAL}, headers=headers)
    assert missing.status_code == 422
    assert missing.json()["code"] == "invalid_agent_input"
    duplicate = client.post(
        URL, files=[("goal", (None, "first")), ("goal", (None, "second")), ("file", ORIGINAL)], headers=headers
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["code"] == "invalid_multipart"
    assert counts(db_factory) == (0, 0, 0, 0, 0)
    assert not list(storage.candidates())


def test_failed_task_intake_commit_can_be_retried_as_one_operation(client, seed, db_factory, storage, monkeypatch):
    def fail_commit(_session):
        raise SQLAlchemyError("synthetic pre-commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(db_factory.class_, "commit", fail_commit)
        failed = submit(client, seed.employee)
    assert failed.status_code == 503, failed.text
    assert counts(db_factory) == (0, 0, 0, 0, 0)
    retry = submit(client, seed.employee)
    assert retry.status_code == 202, retry.text
    assert counts(db_factory) == (1, 1, 1, 1, 1)
    [orphan] = collect_orphans(db_factory, storage, cutoff_timestamp=time() + 1)
    assert orphan["bucket"] == "originals"
    assert orphan["object_key"] != f"{seed.company_id}/{retry.json()['file_id']}"
