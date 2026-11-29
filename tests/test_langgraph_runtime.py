"""Verify durable graph interruptions and ownership beside business checkpoints."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import TypedDict
from uuid import UUID

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from specsync.agents import runtime
from specsync.agents.contracts import AgentFault, StepResult
from specsync.agents.graph_runtime import advance
from specsync.models import AgentTask
from sqlalchemy import text

TASKS = "/api/v1/agent/tasks"


class ProbeState(TypedDict, total=False):
    answers: int
    last_resume_seq: int
    approved: bool


def _create(client, seed, *, engine=None, kind="catalog_edit", key="graph-probe-task"):
    body = {"kind": kind, "goal": "Testing graph task"}
    if engine:
        body["execution_engine"] = engine
    return client.post(TASKS, headers={**seed.employee, "Idempotency-Key": key}, json=body)


def test_graph_engine_defaults_and_resume_only_consumes_a_generation_once(
    client, seed, db_factory, storage, monkeypatch
):
    task = _create(client, seed)
    assert task.status_code == 202
    assert task.json()["execution_engine"] == "langgraph"
    baseline = _create(client, seed, engine="baseline", key="baseline-probe")
    assert baseline.status_code == 202 and baseline.json()["execution_engine"] == "baseline"
    refused = _create(client, seed, engine="langgraph", kind="product_ingestion", key="unsupported-engine")
    assert refused.status_code == 422 and refused.json()["code"] == "agent_engine_unavailable"
    task_id = UUID(task.json()["task_id"])
    signals = []

    def build(_ctx):
        def ask(state):
            signals.append("ask")
            response = interrupt({"choice": "catalog-variant"})
            return {
                "answers": state.get("answers", 0) + 1,
                "last_resume_seq": response["sequence"],
                "approved": response["input"].get("approved", False),
            }

        graph = StateGraph(ProbeState)
        graph.add_node("ask", ask)
        graph.add_edge(START, "ask")
        graph.add_conditional_edges(
            "ask", lambda state: END if state.get("approved") else "ask", {END: END, "ask": "ask"}
        )
        return graph

    def step(ctx):
        if ctx.task.task_id != task_id:
            return StepResult("succeeded")
        seq = ctx.task.input_payload["_graph_resume_seq"]
        resume = {"sequence": seq, "input": ctx.task.resume_payload} if seq else None
        progress = advance(ctx, "probe.v1", build, {"answers": 0}, resume)
        # A repeated business attempt could see an already-advanced graph.
        replay = advance(ctx, "probe.v1", build, {"answers": 0}, resume)
        assert replay == progress
        ctx.traces.append({"kind": "node", "name": "ask", "status": "succeeded", "content": "omit this"})
        if progress.interrupts:
            assert progress.interrupts == [{"choice": "catalog-variant"}]
            assert progress.next_nodes == ("ask",)
            return StepResult("waiting_for_review", "ask", progress.values)
        assert not progress.next_nodes
        return StepResult("succeeded", data=progress.values)

    monkeypatch.setattr(runtime, "run_step", step)
    path = f"{TASKS}/{task_id}"
    assert runtime.run_agent_once(db_factory, storage)
    assert client.get(path, headers=seed.employee).json()["status"] == "waiting_for_review"
    assert signals == ["ask"]

    def resume(approved, key):
        return client.post(
            path + "/resume", headers={**seed.employee, "Idempotency-Key": key}, json={"input": {"approved": approved}}
        )

    response = resume(False, "reconsider-variant")
    assert response.status_code == 200
    assert resume(False, "reconsider-variant").json() == response.json()
    assert runtime.run_agent_once(db_factory, storage)  # Another queued task was created before the resume.
    assert runtime.run_agent_once(db_factory, storage)
    waiting = client.get(path, headers=seed.employee).json()
    assert waiting["status"] == "waiting_for_review" and waiting["result"]["answers"] == 1
    assert signals == ["ask"] * 3

    assert resume(True, "approve-variant").status_code == 200
    assert runtime.run_agent_once(db_factory, storage)
    finished = client.get(path, headers=seed.employee).json()
    assert finished["status"] == "succeeded"
    assert finished["result"] == {"answers": 2, "last_resume_seq": 2, "approved": True}
    assert finished["executions"][0]["trace"] == [{"kind": "node", "name": "ask", "status": "succeeded"}]
    assert signals == ["ask"] * 4
    with db_factory() as db:
        assert db.get(AgentTask, task_id).input_payload["_graph_resume_seq"] == 2
        threads = db.scalars(text("SELECT DISTINCT thread_id FROM specsync_graph.checkpoints")).all()
        assert f"{seed.company_id}:{task_id}:probe.v1" in threads


def test_graph_connection_blocks_duplicate_advancers_and_checks_current_fence(
    client, seed, db_factory, storage, monkeypatch
):
    accepted = _create(client, seed)
    assert accepted.status_code == 202
    task_id = UUID(accepted.json()["task_id"])
    entered, release = Event(), Event()

    def build(_ctx):
        def process(_state):
            entered.set()
            if not release.wait(10):
                raise RuntimeError("graph test did not release node")
            return {"approved": True}

        graph = StateGraph(ProbeState)
        graph.add_node("process", process)
        graph.add_edge(START, "process")
        graph.add_edge("process", END)
        return graph

    def step(ctx):
        with ThreadPoolExecutor(max_workers=1) as runner:
            pending = runner.submit(advance, ctx, "concurrent.v1", build, {"approved": False})
            try:
                assert entered.wait(10)
                with pytest.raises(AgentFault, match="agent_graph_busy"):
                    advance(ctx, "concurrent.v1", build, {"approved": False})
            finally:
                release.set()
            assert pending.result(timeout=10).values == {"approved": True}
        with db_factory.begin() as db:
            db.get(AgentTask, task_id).lease_token = None
            db.get(AgentTask, task_id).lease_expires_at = None
            db.get(AgentTask, task_id).status = "cancelled"
        with pytest.raises(AgentFault, match="agent_graph_lease_lost"):
            advance(ctx, "concurrent.v1", build, {"approved": False})
        return StepResult("succeeded")

    monkeypatch.setattr(runtime, "run_step", step)
    assert runtime.run_agent_once(db_factory, storage)
    cancelled = client.get(f"{TASKS}/{task_id}", headers=seed.employee).json()
    assert cancelled["status"] == "cancelled"


def test_sourcing_timer_allocates_one_resume_and_retains_it_across_retry(
    client, seed, db_factory, storage, monkeypatch
):
    accepted = _create(client, seed)
    assert accepted.status_code == 202
    task_id = UUID(accepted.json()["task_id"])
    # Exercise the shared scheduler independently of the sourcing business inputs.
    with db_factory.begin() as db:
        task = db.get(AgentTask, task_id)
        task.task_kind = "sourcing"
        task.resume_payload = {"previous_choice": "keep"}
    entered, release = Event(), Event()
    observed = []

    def step(ctx):
        seq = ctx.task.input_payload["_graph_resume_seq"]
        automatic = ctx.task.input_payload.get("_graph_resume_automatic", False)
        observed.append((seq, automatic, ctx.task.resume_payload))
        if seq == 1 and ctx.task.step_attempts == 1:
            entered.set()
            if not release.wait(10):
                raise RuntimeError("timer test did not release worker")
            raise AgentFault("transient_sourcing_probe", retryable=True)
        if seq == 2:
            return StepResult("waiting_for_input", "supplier_followup")
        return StepResult("waiting_for_input", "supplier_followup", {"_graph_auto_wake": True}, delay_seconds=7200)

    def make_due():
        with db_factory.begin() as db:
            db.get(AgentTask, task_id).next_available_at = datetime.now(UTC) - timedelta(seconds=1)

    path = f"{TASKS}/{task_id}"
    monkeypatch.setattr(runtime, "run_step", step)
    assert runtime.run_agent_once(db_factory, storage)
    assert not runtime.run_agent_once(db_factory, storage)
    with db_factory() as db:
        timed = db.get(AgentTask, task_id)
        assert timed.next_available_at - timed.updated_at == timedelta(hours=2)
    make_due()

    with ThreadPoolExecutor(max_workers=1) as worker:
        automatic = worker.submit(runtime.run_agent_once, db_factory, storage)
        try:
            assert entered.wait(10)
            assert not runtime.run_agent_once(db_factory, storage)
            competing_resume = client.post(
                path + "/resume", headers={**seed.employee, "Idempotency-Key": "competing-human-resume"}
            )
            assert competing_resume.status_code == 409
        finally:
            release.set()
        assert automatic.result(timeout=10)

    make_due()
    assert runtime.run_agent_once(db_factory, storage)
    headers = {**seed.employee, "Idempotency-Key": "accepted-human-resume"}
    submitted = client.post(path + "/resume", headers=headers, json={"input": {"manual": True}})
    assert submitted.status_code == 200
    assert client.post(path + "/resume", headers=headers, json={"input": {"manual": True}}).json() == submitted.json()
    assert runtime.run_agent_once(db_factory, storage)
    assert not runtime.run_agent_once(db_factory, storage)  # No new checkpoint opted into a timer.
    assert observed == [
        (0, False, {"previous_choice": "keep"}),
        (1, True, {"previous_choice": "keep"}),
        (1, True, {"previous_choice": "keep"}),
        (2, False, {"manual": True}),
    ]
    with db_factory() as db:
        assert db.get(AgentTask, task_id).result_payload["_graph_auto_wake"] is False
