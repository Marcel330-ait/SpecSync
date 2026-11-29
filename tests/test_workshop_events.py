from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from itertools import pairwise
from uuid import UUID, uuid4

from openpyxl import Workbook
from specsync.agents import runtime
from specsync.agents.workshop_events import WorkshopObservation
from specsync.auth import Actor
from specsync.models import AgentWorkshopEvent, ChangeSet
from sqlalchemy import func, select
from test_agent_workflows import catalog_fixture, task_path
from test_multimodal import drain, get, post, upload_file


def recorded(factory, task_id):
    with factory() as db:
        rows = db.scalars(
            select(AgentWorkshopEvent)
            .where(AgentWorkshopEvent.task_id == UUID(task_id))
            .order_by(AgentWorkshopEvent.sequence)
        ).all()
        assert [event.sequence for event in rows] == list(range(1, len(rows) + 1))
        assert all(left.recorded_at <= right.recorded_at for left, right in pairwise(rows))
        return rows


def test_excel_worker_facts_and_agent_handoffs_have_distinct_provenance(client, seed, db_factory, storage):
    workbook = Workbook()
    workbook.active.append(["name", "color_label"])
    workbook.active.append(["Workshop Demo Jacket", "Sage"])
    file = BytesIO()
    workbook.save(file)
    workbook.close()
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response = client.post(
        "/api/v1/agent/tasks/from-file",
        files={"file": ("workshop.xlsx", file.getvalue(), mime)},
        data={"goal": "Check the jacket color for review"},
        headers={**seed.employee, "Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 202, response.text
    task = response.json()
    drain(db_factory, storage)
    assert get(client, seed.employee, task_path(task))["status"] == "waiting_for_review"
    events = recorded(db_factory, task["task_id"])
    assert events[0].event_type == "task.created"
    workers = [row for row in events if row.event_type.startswith("worker.")]
    assert [(row.event_type, row.step) for row in workers] == [
        ("worker.started", "import_discovery"),
        ("worker.completed", "import_discovery"),
        ("worker.started", "import_extraction"),
        ("worker.completed", "import_extraction"),
    ]
    assert all(row.origin == "worker" and row.role is None for row in workers)
    assert [(row.role, row.target_role) for row in events if row.event_type == "agent.handoff"] == [
        ("orchestrator", "document"),
        ("document", "catalog"),
        ("catalog", "change"),
    ]
    assert events[-1].status == "waiting_for_review" and events[-1].role == "change"
    assert not any(row.origin == "langgraph" for row in events)


def test_graph_trace_records_actual_edges_and_paired_operations(client, seed, db_factory, storage):
    product_id, _ = catalog_fixture(db_factory, seed)
    uploaded = upload_file(client, seed, "workshop.csv", "text/csv", b"name,color_label\nWorkshop Jacket,Sage\n")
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
    detail = get(client, seed.employee, task_path(task))
    assert detail["status"] == "succeeded" and detail["result"]["graph_checkpoint_id"]
    assert detail["result"]["lookup"]["items"][0]["product_id"] == product_id
    events = recorded(db_factory, task["task_id"])
    graph = [row for row in events if row.origin == "langgraph"]
    assert [row.role for row in graph if row.event_type == "agent.started"] == ["orchestrator", "document", "catalog"]
    assert [(row.role, row.target_role) for row in graph if row.event_type == "agent.handoff"] == [
        ("orchestrator", "document"),
        ("document", "catalog"),
    ]
    for kind in ("agent", "tool", "model"):
        operations = [row.operation_id for row in graph if row.event_type == f"{kind}.started"]
        assert operations
        assert operations == [row.operation_id for row in graph if row.event_type == f"{kind}.completed"]
        assert None not in operations
    assert events[-1].event_type == "task.completed"


def test_concurrent_reports_are_ordered_and_cancelled_leases_cannot_append(client, seed, db_factory):
    task = post(
        client,
        seed.employee,
        "/agent/tasks",
        202,
        json={"kind": "catalog_edit", "goal": "Find product A6326"},
    )
    worked, lease = runtime._claim(db_factory)
    assert worked and lease.task_id == UUID(task["task_id"])
    actor = Actor(lease.company_id, lease.requested_by, "employee")

    def report(operation_id):
        runtime._observe_live(
            db_factory,
            lease,
            actor,
            WorkshopObservation(
                "agent.started", "running", origin="langgraph", role="catalog", operation_id=operation_id
            ),
        )

    operations = [uuid4() for _ in range(10)]
    with ThreadPoolExecutor(max_workers=5) as executor:
        list(executor.map(report, operations))
    events = recorded(db_factory, task["task_id"])
    assert {row.operation_id for row in events if row.origin == "langgraph"} == set(operations)
    post(client, seed.employee, task_path(task) + "/cancel", 200)
    cancelled = recorded(db_factory, task["task_id"])
    assert cancelled[-1].event_type == "task.cancelled"
    report(uuid4())
    assert len(recorded(db_factory, task["task_id"])) == len(cancelled)


def test_live_tool_completion_does_not_claim_a_rolled_back_proposal(client, seed, db_factory, storage, monkeypatch):
    catalog_fixture(db_factory, seed)
    task = post(
        client,
        seed.employee,
        "/agent/tasks",
        202,
        json={"kind": "catalog_edit", "goal": "Rename A6326 to Workshop Rollback Jacket."},
    )
    original = runtime._checkpoint

    def fail_before_commit(db, lease, actor, result, traces):
        if result.data.get("change_set_id"):
            raise RuntimeError("Injected failure before proposal transaction commit")
        return original(db, lease, actor, result, traces)

    monkeypatch.setattr(runtime, "_checkpoint", fail_before_commit)
    assert runtime.run_agent_once(db_factory, storage)
    with db_factory() as db:
        assert db.scalar(select(func.count()).select_from(ChangeSet)) == 0
    events = recorded(db_factory, task["task_id"])
    pending_proposal = next(row for row in events if row.event_type == "tool.started" and row.origin == "baseline")
    [ending] = [
        row for row in events if row.operation_id == pending_proposal.operation_id and row.event_type != "tool.started"
    ]
    assert ending.event_type == "tool.failed" and ending.error_code == "agent_business_not_committed"
    assert events[-1].event_type == "agent.retrying"
