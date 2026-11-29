from datetime import UTC, datetime, timedelta
from uuid import uuid4

from specsync.models import AgentExecution, AgentTask, CompanyMember

URL = "/api/v1/agent/usage"


def model_trace(provider, *, tokens=None, error=None):
    event = {"kind": "model", "provider": provider, "name": "test", "status": "failed" if error else "succeeded"}
    if tokens is not None:
        event.update(input_tokens=tokens[0], output_tokens=tokens[1])
    if error:
        event["error_code"] = error
    return event


def add_task(db, company_id, user_id, *, now):
    task = AgentTask(
        company_id=company_id,
        requested_by=user_id,
        task_kind="catalog_edit",
        task_goal="Query product",
        status="succeeded",
        created_at=now - timedelta(days=45),
        tokens_used=12000,
    )
    db.add(task)
    db.flush()
    return task


def add_execution(db, task, start, *trace, status="succeeded"):
    db.add(
        AgentExecution(
            execution_id=uuid4(),
            company_id=task.company_id,
            task_id=task.task_id,
            role="orchestrator",
            step="langgraph_product",
            status=status,
            attempt=1,
            started_at=start,
            finished_at=None if status == "running" else start + timedelta(seconds=1),
            trace_payload=list(trace),
        )
    )


def summary(client, headers):
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    return response.json()


def counts(payload):
    return (
        payload["known_input_tokens"],
        payload["known_output_tokens"],
        payload["known_total_tokens"],
        payload["model_calls"],
        payload["calls_without_usage"],
    )


def test_usage_aggregates_only_current_members_recorded_model_calls(client, seed, db_factory):
    now = datetime.now(UTC)
    yesterday = now - timedelta(days=1)
    with db_factory.begin() as db:
        db.add(CompanyMember(company_id=seed.other_company_id, user_id=seed.employee_id, role="employee"))
        db.flush()
        employee = add_task(db, seed.company_id, seed.employee_id, now=now)
        owner = add_task(db, seed.company_id, seed.owner_id, now=now)
        other_company_employee = add_task(db, seed.other_company_id, seed.employee_id, now=now)
        add_execution(
            db,
            employee,
            yesterday,
            model_trace("chat", tokens=(100, 20)),
            model_trace("chat", tokens=(0, 0)),
            model_trace("fake", tokens=(9000, 9000)),
            model_trace("responses", error="agent_model_budget_exceeded"),
            model_trace("chat", error="model_input_limit"),
            {**model_trace("chat", error="model_execution_failed"), "provider_attempted": False},
            {"kind": "tool", "provider": "chat", "input_tokens": 500, "output_tokens": 500},
        )
        add_execution(
            db,
            employee,
            yesterday,
            model_trace("responses", tokens=(30, 4), error="model_output_invalid"),
            model_trace("chat", error="model_timeout"),
            model_trace("chat", tokens=("50", -1)),
            status="failed",
        )
        add_execution(db, employee, now - timedelta(days=31), model_trace("chat", tokens=(1000, 1100)))
        add_execution(db, employee, yesterday, model_trace("responses", tokens=(1000, 1100)), status="running")
        add_execution(db, owner, yesterday, model_trace("responses", tokens=(80, 12)))
        add_execution(db, other_company_employee, yesterday, model_trace("chat", tokens=(2000, 400)))

    assert client.get(URL).status_code == 401
    observed = summary(client, seed.employee)
    assert observed["window_days"] == 30
    assert datetime.fromisoformat(observed["window_end"]) - datetime.fromisoformat(
        observed["window_start"]
    ) == timedelta(days=30)
    assert counts(observed) == (130, 24, 154, 5, 2)
    assert counts(summary(client, seed.owner)) == (80, 12, 92, 1, 0)
    assert counts(summary(client, seed.manager)) == (0, 0, 0, 0, 0)
    assert counts(summary(client, seed.other)) == (0, 0, 0, 0, 0)
