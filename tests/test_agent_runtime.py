"""Exercise task state and fencing using the real API and PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from specsync.agents import api, runtime
from specsync.agents.contracts import AgentFault, StepResult
from specsync.models import AgentExecution, AgentTask, CompanyMember, Supplier
from sqlalchemy import select, update

TASKS = "/api/v1/agent/tasks"


@pytest.fixture(autouse=True)
def isolate_workflow(monkeypatch):
    monkeypatch.setattr(api, "validate_task", lambda *_args, allow_gmail=False: None)
    monkeypatch.setattr(runtime, "configured_provider", lambda *_args: None)
    monkeypatch.setattr(runtime, "role_for_step", lambda _step: "orchestrator")


def _mutate(client, headers, path, key, body=None):
    return client.post(path, headers={**headers, "Idempotency-Key": key}, json=body)


def _create(client, headers, *, key="test-agent-task", body=None):
    body = body or {"kind": "catalog_edit", "goal": "Prepare a catalog update", "input": {"request": "edit"}}
    response = _mutate(client, headers, TASKS, key, body)
    assert response.status_code == 202, response.text
    return response.json()


def _detail(client, headers, task_id):
    response = client.get(f"{TASKS}/{task_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _due(db_factory, task_id):
    with db_factory.begin() as db:
        db.execute(
            update(AgentTask)
            .where(AgentTask.task_id == task_id)
            .values(next_available_at=datetime.now(UTC) - timedelta(seconds=1))
        )


def test_task_controls_preserve_ownership_idempotency_and_resume_input(client, seed, db_factory, storage, monkeypatch):
    started = _create(client, seed.employee)
    task_id = started["task_id"]
    assert started["status"] == "queued" and started["current_step"] == "plan"
    assert _create(client, seed.employee)["task_id"] == task_id
    conflicted = _mutate(client, seed.employee, TASKS, "test-agent-task", {"kind": "catalog_edit", "goal": "Other"})
    assert conflicted.status_code == 409
    for headers in (seed.owner, seed.other):
        assert client.get(f"{TASKS}/{task_id}", headers=headers).status_code == 404
        assert _mutate(client, headers, f"{TASKS}/{task_id}/cancel", "not-my-task").status_code == 404
    assert (
        _mutate(client, seed.employee, TASKS, "diagnose-denied", {"kind": "diagnose", "goal": "Check"}).status_code
        == 403
    )
    owner_task = _create(client, seed.owner, key="diagnose-allowed", body={"kind": "diagnose", "goal": "Check"})
    assert _mutate(client, seed.owner, f"{TASKS}/{owner_task['task_id']}/cancel", "end-diagnostic").status_code == 200
    other_task = _create(client, seed.other, key="foreign-agent-task")
    assert other_task["task_id"] != task_id

    second = _create(client, seed.employee, key="second-agent-task")
    page = client.get(TASKS, headers=seed.employee, params={"limit": 1}).json()
    assert [item["task_id"] for item in page["items"]] == [second["task_id"]]
    page = client.get(TASKS, headers=seed.employee, params={"cursor": page["next_cursor"]}).json()
    assert [item["task_id"] for item in page["items"]] == [task_id]
    assert page["next_cursor"] is None

    monkeypatch.setattr(
        runtime,
        "run_step",
        lambda _ctx: StepResult("waiting_for_input", "reply", {"requires_input": True}, error_code="answer_needed"),
    )
    assert runtime.run_agent_once(db_factory, storage)
    waiting = _detail(client, seed.employee, task_id)
    assert (waiting["status"], waiting["current_step"]) == ("waiting_for_input", "reply")
    assert waiting["error_code"] == "answer_needed"
    assert waiting["executions"][0]["status"] == "succeeded"
    assert _mutate(client, seed.employee, f"{TASKS}/{task_id}/pause", "pause-waiting").status_code == 409
    resume = f"{TASKS}/{task_id}/resume"
    resumed = _mutate(client, seed.employee, resume, "resume-agent-task", {"input": {"approved": True}})
    assert resumed.status_code == 200 and resumed.json()["status"] == "queued"
    assert (
        _mutate(client, seed.employee, resume, "resume-agent-task", {"input": {"approved": True}}).json()
        == resumed.json()
    )
    with db_factory() as db:
        task = db.get(AgentTask, UUID(task_id))
        assert task.input_payload == {"request": "edit", "_execution_engine": "langgraph", "_graph_resume_seq": 1}
        assert task.resume_payload == {"approved": True}


@pytest.mark.parametrize("operation", ["pause", "cancel", "expire", "revoke"])
def test_stale_agent_cannot_commit_side_effects(client, seed, db_factory, storage, monkeypatch, operation):
    task_id = UUID(_create(client, seed.employee)["task_id"])
    entered, release = Event(), Event()

    def step(ctx):
        ctx.reserve("model", 37, 11)
        attempt = ctx.task.steps_used
        ctx.db.add(Supplier(company_id=ctx.actor.company_id, display_name=f"Step writes {attempt}"))
        ctx.db.flush()
        ctx.traces.append({"kind": "model", "name": "infer", "status": "succeeded", "secret": "do not keep"})
        if attempt == 1:
            entered.set()
            if not release.wait(15):
                raise RuntimeError("test did not release the fenced attempt")
        return StepResult("succeeded", data={"attempt": attempt})

    monkeypatch.setattr(runtime, "run_step", step)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(runtime.run_agent_once, db_factory, storage)
        try:
            assert entered.wait(10)
            assert _detail(client, seed.employee, task_id)["budget"]["model_calls_used"] == 1
            assert not runtime.run_agent_once(db_factory, storage)
            if operation in {"pause", "cancel"}:
                response = _mutate(client, seed.employee, f"{TASKS}/{task_id}/{operation}", "interrupt-agent")
                assert response.status_code == 200, response.text
            elif operation == "expire":
                with db_factory.begin() as db:
                    db.execute(
                        update(AgentTask)
                        .where(AgentTask.task_id == task_id)
                        .values(lease_expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
                assert runtime.run_agent_once(db_factory, storage)
            else:
                with db_factory.begin() as db:
                    member = db.get(CompanyMember, (seed.company_id, seed.employee_id))
                    member.status = "suspended"
        finally:
            release.set()
        assert running.result(timeout=10)

    with db_factory() as db:
        task = db.get(AgentTask, task_id)
        assert task.lease_token is None and task.lease_expires_at is None
        side_effects = list(db.scalars(select(Supplier.display_name).where(Supplier.company_id == seed.company_id)))
        executions = db.scalars(select(AgentExecution).order_by(AgentExecution.started_at)).all()
        if operation == "expire":
            assert task.status == "succeeded" and task.result_payload == {"attempt": 2}
            assert task.model_calls_used == 2 and task.tokens_used == 74 and task.cost_micros_used == 22
            assert side_effects == ["Step writes 2"]
            assert [run.status for run in executions] == ["interrupted", "succeeded"]
            assert executions[-1].trace_payload == [{"kind": "model", "name": "infer", "status": "succeeded"}]
        else:
            assert side_effects == [] and task.result_payload is None and task.model_calls_used == 1
            assert task.status == {"pause": "paused", "cancel": "cancelled", "revoke": "failed"}[operation]
            if operation == "revoke":
                assert task.error_code == "agent_permission_revoked"


def test_agent_retries_and_usage_are_bounded_and_failure_rolls_back(client, seed, db_factory, storage, monkeypatch):
    task_id = UUID(_create(client, seed.employee)["task_id"])

    def step(ctx):
        ctx.reserve("tool", 0, 0)
        ctx.db.add(Supplier(company_id=ctx.actor.company_id, display_name="Never retained"))
        raise AgentFault("model_timeout", retryable=True)

    monkeypatch.setattr(runtime, "run_step", step)
    for attempt in range(runtime.MAX_ATTEMPTS):
        assert runtime.run_agent_once(db_factory, storage)
        task = _detail(client, seed.employee, task_id)
        assert task["status"] == ("queued" if attempt < runtime.MAX_ATTEMPTS - 1 else "failed")
        assert task["budget"]["tool_calls_used"] == attempt + 1
        assert task["error_code"] == "model_timeout"
        _due(db_factory, task_id)
    assert not runtime.run_agent_once(db_factory, storage)
    with db_factory() as db:
        assert db.scalar(select(Supplier.display_name)) is None

    limit_task = UUID(_create(client, seed.employee, key="limited-agent")["task_id"])
    with db_factory.begin() as db:
        db.get(AgentTask, limit_task).max_model_calls = 0
    monkeypatch.setattr(runtime, "run_step", lambda ctx: ctx.reserve("model", 1, 1))
    assert runtime.run_agent_once(db_factory, storage)
    limit_result = _detail(client, seed.employee, limit_task)
    assert limit_result["status"] == "failed" and limit_result["error_code"] == "agent_model_budget_exceeded"
    assert limit_result["budget"]["model_calls_used"] == 0


def test_agent_checks_source_tenant_and_reaps_timed_out_waiting_tasks(client, seed, storage, db_factory, monkeypatch):
    foreign = client.post(
        "/api/v1/imports",
        headers={**seed.other, "Idempotency-Key": "foreign-original"},
        files={"file": ("original.csv", b"name\nSynthetic Coat\n", "text/csv")},
    )
    assert foreign.status_code == 202, foreign.text
    for source_id in (foreign.json()["file_id"], str(uuid4())):
        response = _mutate(
            client,
            seed.employee,
            TASKS,
            str(uuid4()),
            {
                "kind": "product_ingestion",
                "goal": "Import catalog",
                "source_file_ids": [source_id],
            },
        )
        assert response.status_code == 404

    accepted = _create(
        client,
        seed.other,
        key="own-original-task",
        body={
            "kind": "product_ingestion",
            "goal": "Import catalog",
            "source_file_ids": [foreign.json()["file_id"]],
        },
    )
    monkeypatch.setattr(runtime, "run_step", lambda _ctx: StepResult("waiting_for_review", "verify"))
    assert runtime.run_agent_once(db_factory, storage)
    task_id = UUID(accepted["task_id"])
    assert _detail(client, seed.other, task_id)["status"] == "waiting_for_review"
    assert not runtime.run_agent_once(db_factory, storage)
    with db_factory.begin() as db:
        db.get(AgentTask, task_id).deadline_at = datetime.now(UTC) - timedelta(seconds=1)
    assert runtime.run_agent_once(db_factory, storage)
    result = _detail(client, seed.other, task_id)
    assert result["status"] == "failed" and result["error_code"] == "agent_deadline_exceeded"


def test_explicit_failed_step_keeps_safe_metadata_without_domain_changes(
    client, seed, storage, db_factory, monkeypatch
):
    task_id = UUID(_create(client, seed.employee)["task_id"])

    def step(ctx):
        ctx.db.add(Supplier(company_id=ctx.actor.company_id, display_name="Rolled back supplier"))
        ctx.db.flush()
        return StepResult("failed", data={"candidate_count": 0, "_internal": True}, error_code="no_target_found")

    monkeypatch.setattr(runtime, "run_step", step)
    assert runtime.run_agent_once(db_factory, storage)
    result = _detail(client, seed.employee, task_id)
    assert (result["status"], result["error_code"], result["result"]) == (
        "failed",
        "no_target_found",
        {"candidate_count": 0},
    )
    with db_factory() as db:
        assert db.scalar(select(Supplier.display_name)) is None
