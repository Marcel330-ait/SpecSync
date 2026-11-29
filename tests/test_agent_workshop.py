"""Exercise workshop delivery, replay, and permissions against PostgreSQL."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.security import HTTPAuthorizationCredentials
from specsync.agents import workshop_api
from specsync.agents.workshop_events import WorkshopObservation, record_workshop_event
from specsync.models import AgentTask, CompanyMember
from sqlalchemy import select
from test_agent_workflows import catalog_fixture
from test_multimodal import drain

TASKS = "/api/v1/agent/tasks"
WORKSHOP = "/api/v1/agent/workshop/tasks"
PRIVATE_GOAL = "Find style A6326 and privately verify our manufacturer's unique sample"


def start_task(client, headers, goal=PRIVATE_GOAL, *, key=None):
    response = client.post(
        TASKS,
        headers={**headers, "Idempotency-Key": key or str(uuid4())},
        json={"kind": "catalog_edit", "goal": goal},
    )
    assert response.status_code == 202, response.text
    return response.json()["task_id"]


def _publish_events(db_factory, task_id, *events):
    with db_factory.begin() as db:
        task = db.scalar(select(AgentTask).where(AgentTask.task_id == UUID(task_id)).with_for_update())
        for event in events:
            record_workshop_event(db, task, event)


def _parse_events(response):
    records = []
    for frame in response.text.split("\n\n"):
        if not frame.startswith("id: "):
            continue
        sequence, event, data = frame.split("\n")
        payload = json.loads(data.removeprefix("data: "))
        assert event == "event: workshop"
        assert int(sequence.removeprefix("id: ")) == payload["sequence"]
        records.append(payload)
    return records


def test_workshop_task_paging_and_isolation_use_existing_requester_policy(client, seed, db_factory):
    first = start_task(client, seed.employee)
    second = start_task(client, seed.employee)
    peer = start_task(client, seed.owner)
    other_company = start_task(client, seed.other)
    with db_factory.begin() as db:
        db.get(AgentTask, UUID(first)).status = "cancelled"

    page = client.get(WORKSHOP, params={"limit": 1}, headers=seed.employee)
    assert page.status_code == 200, page.text
    assert page.headers["Cache-Control"] == "private, no-store"
    one = page.json()
    assert one["items"][0]["task_id"] == second and one["next_cursor"] == second
    assert one["counts"] == {"queued": 1, "cancelled": 1}
    assert PRIVATE_GOAL not in page.text and "goal" not in one["items"][0] and "company_id" not in one["items"][0]
    older = client.get(WORKSHOP, params={"limit": 1, "cursor": second}, headers=seed.employee).json()
    assert older["items"][0]["task_id"] == first and older["next_cursor"] is None
    active = client.get(WORKSHOP, params={"scope": "active"}, headers=seed.employee).json()
    assert [item["task_id"] for item in active["items"]] == [second]

    assert client.get(WORKSHOP).status_code == 401
    for foreign in (peer, other_company):
        assert client.get(WORKSHOP, params={"cursor": foreign}, headers=seed.employee).status_code == 404
        for path in ("", "/events", "/stream"):
            assert client.get(f"{WORKSHOP}/{foreign}{path}", headers=seed.employee).status_code == 404


def test_event_pages_and_sse_reconnect_share_the_task_cursor(client, seed, db_factory, monkeypatch):
    task_id = start_task(client, seed.employee)
    path = f"{WORKSHOP}/{task_id}"
    _publish_events(
        db_factory,
        task_id,
        WorkshopObservation("agent.started", "running", origin="langgraph", role="catalog", step="catalog_search"),
        WorkshopObservation("tool.started", "running", origin="langgraph", role="catalog", tool_name="search_catalog"),
        WorkshopObservation(
            "tool.completed", "succeeded", origin="langgraph", role="catalog", tool_name="search_catalog"
        ),
    )
    first_page = client.get(f"{path}/events", params={"limit": 2}, headers=seed.employee).json()
    assert [item["sequence"] for item in first_page["items"]] == [1, 2]
    assert first_page["items"][0]["event_type"] == "task.created"
    assert first_page["has_more"] and first_page["next_after"] == 2
    continuation = client.get(f"{path}/events", params={"after": 2}, headers=seed.employee).json()
    assert [item["sequence"] for item in continuation["items"]] == [3, 4]
    assert not continuation["has_more"] and continuation["next_after"] == 4
    assert continuation["items"][0]["tool_name"] == "search_catalog"

    monkeypatch.setattr(workshop_api, "STREAM_MAX_SECONDS", 0)
    stream = client.get(f"{path}/stream", params={"after": 2}, headers=seed.employee)
    assert stream.status_code == 200, stream.text
    assert stream.headers["content-type"].startswith("text/event-stream")
    assert stream.headers["X-Accel-Buffering"] == "no"
    assert stream.headers["Cache-Control"] == "private, no-store, no-transform"
    assert _parse_events(stream) == continuation["items"]
    assert PRIVATE_GOAL not in stream.text

    reconnect = client.get(f"{path}/stream", params={"after": 0}, headers={**seed.employee, "Last-Event-ID": "3"})
    assert _parse_events(reconnect) == continuation["items"][-1:]
    exhausted = client.get(f"{path}/events", params={"after": 4}, headers=seed.employee).json()
    assert exhausted == {"items": [], "next_after": 4, "has_more": False}
    assert client.get(f"{path}/events", params={"after": -1}, headers=seed.employee).status_code == 422
    assert client.get(f"{path}/stream", headers={**seed.employee, "Last-Event-ID": "invalid"}).status_code == 422


def test_membership_revocation_closes_an_open_stream(client, seed, db_factory, monkeypatch):
    task_id = start_task(client, seed.employee)
    credentials = HTTPAuthorizationCredentials(
        scheme="Bearer", credentials=seed.employee["Authorization"].removeprefix("Bearer ")
    )
    monkeypatch.setattr(workshop_api, "STREAM_POLL_SECONDS", 0)

    async def receive():
        return {"type": "http.request", "body": b""}

    request = Request({"type": "http", "app": client.app, "headers": []}, receive=receive)

    async def verify():
        async with asyncio.timeout(10):
            frames = workshop_api._watch(request, credentials, UUID(task_id), 0)
            assert await anext(frames) == "retry: 1500\n\n"
            assert (await anext(frames)).startswith("id: 1\nevent: workshop\n")
            with db_factory.begin() as db:
                member = db.get(CompanyMember, (seed.company_id, seed.employee_id))
                member.status = "suspended"
                task = db.get(AgentTask, UUID(task_id))
                record_workshop_event(db, task, WorkshopObservation("agent.started", "running"))
            remainder = [frame async for frame in frames]
            assert len(remainder) == 1 and remainder[0].startswith("event: access-revoked\n")
            assert json.loads(remainder[0].splitlines()[1].removeprefix("data: ")) == {
                "status": 403,
                "code": "membership_required",
            }

    asyncio.run(verify())
    reconnect = client.get(f"{WORKSHOP}/{task_id}/stream", headers=seed.employee)
    assert reconnect.status_code == 403


def test_concurrent_event_writers_keep_independent_gap_free_task_sequences(client, seed, db_factory):
    tasks = [start_task(client, seed.employee) for _ in range(2)]
    operations = {task: [uuid4() for _ in range(8)] for task in tasks}

    def write(task_id, operation_id):
        _publish_events(
            db_factory,
            task_id,
            WorkshopObservation(
                "tool.started", "running", origin="langgraph", role="catalog", operation_id=operation_id
            ),
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        writes = [pool.submit(write, task, operations[task][index]) for index in range(8) for task in tasks]
        for future in writes:
            future.result(timeout=10)

    for task in tasks:
        path = f"{WORKSHOP}/{task}/events"
        events = client.get(path, params={"after": 1}, headers=seed.employee).json()["items"]
        assert [event["sequence"] for event in events] == list(range(2, 10))
        assert {event["task_id"] for event in events} == {task}
        assert {UUID(event["operation_id"]) for event in events} == set(operations[task])


def test_demotion_hides_previously_owned_doctor_tasks(client, seed, db_factory):
    target = start_task(client, seed.owner)
    response = client.post(
        TASKS,
        headers={**seed.owner, "Idempotency-Key": str(uuid4())},
        json={"kind": "diagnose", "goal": "Inspect this task.", "input": {"target_task_id": target}},
    )
    assert response.status_code == 202, response.text
    diagnose_id = response.json()["task_id"]
    assert client.get(f"{WORKSHOP}/{diagnose_id}/events", headers=seed.owner).status_code == 200
    with db_factory.begin() as db:
        db.get(CompanyMember, (seed.company_id, seed.owner_id)).role = "employee"

    for path in ("", "/events", "/stream"):
        assert client.get(f"{WORKSHOP}/{diagnose_id}{path}", headers=seed.owner).status_code == 404
    listing = client.get(WORKSHOP, headers=seed.owner).json()
    assert [task["task_id"] for task in listing["items"]] == [target]


def test_pause_resume_and_cancel_are_replayed_once(client, seed):
    task_id = start_task(client, seed.employee)
    for action in ("pause", "resume", "cancel"):
        headers = {**seed.employee, "Idempotency-Key": str(uuid4())}
        first = client.post(f"{TASKS}/{task_id}/{action}", headers=headers)
        repeated = client.post(f"{TASKS}/{task_id}/{action}", headers=headers)
        assert first.status_code == repeated.status_code == 200, first.text
        assert first.json() == repeated.json()
    history = client.get(f"{WORKSHOP}/{task_id}/events", headers=seed.employee).json()
    assert [(event["sequence"], event["event_type"], event["status"]) for event in history["items"]] == [
        (1, "task.created", "queued"),
        (2, "task.paused", "paused"),
        (3, "task.resumed", "queued"),
        (4, "task.cancelled", "cancelled"),
    ]
    assert client.get(f"{WORKSHOP}/{task_id}", headers=seed.employee).json()["status"] == "cancelled"


def test_real_langgraph_execution_has_ordered_safe_events(client, seed, db_factory, storage, monkeypatch):
    monkeypatch.setenv("SPECSYNC_AGENT_PROVIDER", "fake")
    monkeypatch.setenv("SPECSYNC_AGENT_AUTO_FAILOVER", "disabled")
    product_id, _variant_id = catalog_fixture(db_factory, seed)
    key = str(uuid4())
    task_id = start_task(client, seed.employee, "Find product A6326", key=key)
    assert start_task(client, seed.employee, "Find product A6326", key=key) == task_id
    drain(db_factory, storage)
    task = client.get(f"{WORKSHOP}/{task_id}", headers=seed.employee).json()
    assert task["status"] == "succeeded" and task["execution_engine"] == "langgraph"
    assert task["product_id"] == product_id
    records = client.get(f"{WORKSHOP}/{task_id}/events", headers=seed.employee).json()["items"]
    assert [event["sequence"] for event in records] == list(range(1, len(records) + 1))
    assert [event["event_type"] for event in records].count("task.created") == 1
    assert any(event["origin"] == "langgraph" and event["role"] == "catalog" for event in records)
    assert any(event["origin"] == "langgraph" and event["tool_name"] == "search_catalog" for event in records)
    for event in records:
        assert "goal" not in event and "payload" not in event and "company_id" not in event
