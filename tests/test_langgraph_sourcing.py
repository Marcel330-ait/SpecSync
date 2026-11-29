"""Exercise LangGraph fan-out and fenced mock deliveries on PostgreSQL."""

from datetime import timedelta
from threading import Barrier, current_thread, main_thread
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from specsync import worker
from specsync.agents import runtime, sourcing_graph, sourcing_tools
from specsync.agents.business_models import ChannelMessage, SupplierInquiry
from specsync.models import AgentTask
from sqlalchemy import func, select, text, update
from test_agent_sourcing import create_customer_message, read, run_to_state, setup_channel, write


def _authorize(client, headers, connection, supplier, opted_in=True):
    return write(
        client,
        headers,
        f"/connections/{connection}/suppliers/{supplier}/consent",
        {"opted_in": opted_in},
        200,
        method="PUT",
    )


def _request(client, seed, *, extra_suppliers=(), timeout_seconds=None):
    connection, customer, first = setup_channel(client, seed)
    second = write(client, seed.employee, "/suppliers", {"display_name": "Second Fabric Mill"}, 201)["supplier_id"]
    selected = [first, second, *extra_suppliers]
    for supplier in selected:
        _authorize(client, seed.owner, connection, supplier)
    receipt = create_customer_message(
        client,
        seed,
        connection,
        customer,
        None,
        "Unlisted Garment",
        supplier_ids=selected,
        supplier_reply_timeout_seconds=timeout_seconds,
    )
    task = write(
        client,
        seed.employee,
        "/agent/tasks",
        {"kind": "sourcing", "goal": "Find garment options", "input": {"message_id": receipt["message_id"]}},
        202,
    )
    assert task["execution_engine"] == "langgraph"
    return connection, first, second, receipt, task["task_id"]


def _observations(task):
    return {entry["supplier_id"]: entry for entry in task["result"]["supplier_results"]}


def _reply(client, headers, connection, supplier, inquiry):
    return write(
        client,
        headers,
        f"/connections/{connection}/mock/inbound",
        {
            "provider_message_id": str(uuid4()),
            "supplier_id": supplier,
            "inquiry_id": inquiry,
            "body_text": "Mock option available, pending verification.",
            "quote": {"price_amount": "18.50", "currency": "USD"},
        },
        201,
    )


def _make_due(db_factory, task_id):
    with db_factory.begin() as db:
        db.execute(
            update(AgentTask).where(AgentTask.task_id == UUID(task_id)).values(next_available_at=func.clock_timestamp())
        )


def _supplier_messages(db_factory, wish_id):
    with db_factory() as db:
        return db.scalars(
            select(ChannelMessage.provider_message_id).where(
                ChannelMessage.provider_message_id.startswith(f"outbound:wish-inquiry:{wish_id}:")
            )
        ).all()


def test_parallel_fanout_durable_wait_and_partial_fan_in(client, db_factory, seed, storage, monkeypatch):
    connection, first, second, receipt, task_id = _request(client, seed)
    both_branches = Barrier(2, timeout=3)
    seen = set()
    original = sourcing_tools._observe

    def require_parallel(ctx, wish, channel, supplier, inquiry, now):
        if current_thread() is not main_thread() and supplier not in seen:
            seen.add(supplier)
            both_branches.wait()
        return original(ctx, wish, channel, supplier, inquiry, now)

    monkeypatch.setattr(sourcing_tools, "_observe", require_parallel)
    waiting = run_to_state(client, db_factory, storage, seed.employee, task_id, "waiting_for_input")
    initial = _observations(waiting)
    assert seen == {UUID(first), UUID(second)}
    assert {item["status"] for item in initial.values()} == {"waiting_for_reply"}
    assert waiting["result"]["graph_interrupts"][0]["action"] == "check_supplier_replies"
    assert not worker.run_once(db_factory, storage)
    with db_factory() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM specsync_graph.checkpoints WHERE thread_id = :thread"),
                {"thread": f"{seed.company_id}:{task_id}:collaborative_sourcing_v1"},
            )
            > 1
        )

    reply = _reply(client, seed.owner, connection, first, initial[first]["inquiry_id"])
    assert worker.run_once(db_factory, storage)  # recording an inbound reply wakes the durable interrupt
    partial = read(client, seed.employee, f"/agent/tasks/{task_id}")
    assert partial["status"] == "waiting_for_input"
    assert _observations(partial)[first]["supplier_reply_message_id"] == reply["message_id"]
    assert _observations(partial)[second]["status"] == "waiting_for_reply"

    with db_factory.begin() as db:
        inquiry = db.get(SupplierInquiry, UUID(initial[second]["inquiry_id"]))
        inquiry.sent_at -= timedelta(minutes=10)
    resume_path = f"/agent/tasks/{task_id}/resume"
    key = str(uuid4())
    resumed = write(client, seed.employee, resume_path, {}, 200, key=key)
    assert write(client, seed.employee, resume_path, {}, 200, key=key) == resumed
    final = run_to_state(client, db_factory, storage, seed.employee, task_id, "succeeded")
    assert write(client, seed.employee, resume_path, {}, 200, key=key) == resumed
    assert final["current_step"] == "customer_reply"
    assert _observations(final)[second]["status"] == "timed_out"
    assert final["result"]["customer_reply_status"] == "pending_review"
    assert final["result"]["communication_review"]["supplier_replies"] == 1
    assert final["result"]["communication_review"]["supplier_timeouts"] == 1
    assert "18.50" not in str(final)
    assert len(_supplier_messages(db_factory, receipt["wish_id"])) == 2
    workshop_path = "/agent/workshop/tasks"
    summary = read(client, seed.employee, f"{workshop_path}/{task_id}")
    assert summary["status"] == "succeeded" and summary["customer_reply_pending_review"] is True
    assert "customer_reply_draft" not in summary and "result_payload" not in summary
    assert final["result"]["customer_reply_draft"] not in str(summary)
    waiting_review = read(client, seed.employee, f"{workshop_path}?scope=active")
    assert [row["task_id"] for row in waiting_review["items"]] == [task_id]
    assert waiting_review["counts"] == {"succeeded": 1} and waiting_review["pending_customer_reply_count"] == 1
    for unrelated_user in (seed.owner, seed.other):
        read(client, unrelated_user, f"{workshop_path}/{task_id}", 404)
        scoped = read(client, unrelated_user, f"{workshop_path}?scope=active")
        assert scoped["pending_customer_reply_count"] == 0 and scoped["items"] == []

    approval = f"/wishes/{receipt['wish_id']}/customer-reply/approve"
    write(client, seed.employee, approval, {"task_id": task_id}, 403)
    write(client, seed.other, approval, {"task_id": task_id}, 404)
    approved = write(client, seed.owner, approval, {"task_id": task_id}, 200)
    assert write(client, seed.owner, approval, {"task_id": task_id}, 200) == approved
    sent = read(client, seed.employee, f"{workshop_path}/{task_id}")
    assert sent["status"] == "succeeded" and sent["customer_reply_pending_review"] is False
    settled = read(client, seed.employee, f"{workshop_path}?scope=active")
    assert settled["pending_customer_reply_count"] == 0 and settled["items"] == []


def test_revoked_consent_after_graph_checkpoint_blocks_only_that_supplier(
    client, db_factory, seed, storage, monkeypatch
):
    connection, first, second, receipt, task_id = _request(client, seed)
    original = sourcing_graph.advance

    def revoke_after_snapshot(*args, **kwargs):
        checkpoint = original(*args, **kwargs)
        if any(item["status"] == "ready_to_send" for item in checkpoint.values["supplier_results"]):
            _authorize(client, seed.owner, connection, second, False)
        return checkpoint

    monkeypatch.setattr(sourcing_graph, "advance", revoke_after_snapshot)
    waiting = run_to_state(client, db_factory, storage, seed.employee, task_id, "waiting_for_input")
    states = _observations(waiting)
    assert states[second]["status"] == "not_authorized"
    assert states[second]["inquiry_id"] is None
    _reply(client, seed.owner, connection, first, states[first]["inquiry_id"])
    assert worker.run_once(db_factory, storage)
    final = read(client, seed.employee, f"/agent/tasks/{task_id}")
    assert final["status"] == "succeeded"
    assert _observations(final)[first]["status"] == "replied"
    assert _observations(final)[second]["status"] == "not_authorized"
    assert len(_supplier_messages(db_factory, receipt["wish_id"])) == 1


@pytest.mark.parametrize("failure", ["failed_commit", "expired_lease"])
def test_graph_checkpoint_ahead_of_failed_commit_replays_delivery_without_duplicates(
    client, db_factory, seed, storage, monkeypatch, failure
):
    connection, first, second, receipt, task_id = _request(client, seed)
    assert worker.run_once(db_factory, storage)  # Prepare and commit the acknowledgement and catalog candidates.
    original = runtime._checkpoint

    def interrupt_before_checkpoint(db, lease, actor, result, traces):
        if result.status == "waiting_for_input":
            if failure == "failed_commit":
                raise RuntimeError("simulated process failure before business commit")
            with db_factory.begin() as committed:
                committed.execute(
                    update(AgentTask)
                    .where(AgentTask.task_id == lease.task_id)
                    .values(lease_expires_at=func.clock_timestamp() - timedelta(seconds=1))
                )
        return original(db, lease, actor, result, traces)

    with monkeypatch.context() as fault:
        fault.setattr(runtime, "_checkpoint", interrupt_before_checkpoint)
        assert worker.run_once(db_factory, storage)
    assert _supplier_messages(db_factory, receipt["wish_id"]) == []
    with db_factory() as db:
        assert (
            db.scalar(
                text("SELECT count(*) FROM specsync_graph.checkpoints WHERE thread_id = :thread"),
                {"thread": f"{seed.company_id}:{task_id}:collaborative_sourcing_v1"},
            )
            > 1
        )

    if failure == "expired_lease":
        assert read(client, seed.employee, f"/agent/tasks/{task_id}")["status"] == "running"
        assert worker.run_once(db_factory, storage)
    else:
        _make_due(db_factory, task_id)
    waiting = run_to_state(client, db_factory, storage, seed.employee, task_id, "waiting_for_input")
    for supplier, observation in _observations(waiting).items():
        _reply(client, seed.owner, connection, supplier, observation["inquiry_id"])
    assert worker.run_once(db_factory, storage)
    final = read(client, seed.employee, f"/agent/tasks/{task_id}")
    assert set(_observations(final)) == {first, second}
    assert final["status"] == "succeeded"
    assert len(_supplier_messages(db_factory, receipt["wish_id"])) == 2


def test_mock_reply_failure_and_scheduled_timeout_are_combined(client, db_factory, seed, storage):
    third = write(client, seed.employee, "/suppliers", {"display_name": "Silent Fabric Mill"}, 201)["supplier_id"]
    connection, first, second, receipt, task_id = _request(client, seed, extra_suppliers=[third], timeout_seconds=4)
    # A conflicting existing provider receipt is a permanent local adapter failure.
    with db_factory.begin() as db:
        db.add(
            ChannelMessage(
                company_id=seed.company_id,
                connection_id=UUID(connection),
                conversation_id=UUID(receipt["conversation_id"]),
                provider_message_id=f"outbound:wish-inquiry:{receipt['wish_id']}:{second}",
                direction="outbound",
                body_text="Conflicting previous message",
            )
        )

    waiting = run_to_state(client, db_factory, storage, seed.employee, task_id, "waiting_for_input")
    states = _observations(waiting)
    assert states[first]["status"] == "waiting_for_reply" and states[second]["status"] == "failed"
    assert states[third]["status"] == "waiting_for_reply"
    _reply(client, seed.owner, connection, first, states[first]["inquiry_id"])
    assert worker.run_once(db_factory, storage)
    path = f"/agent/tasks/{task_id}"
    final = read(client, seed.employee, path)
    stop = monotonic() + 8
    while final["status"] == "waiting_for_input" and monotonic() < stop:
        sleep(0.05)
        if worker.run_once(db_factory, storage):
            final = read(client, seed.employee, path)
    assert final["status"] == "succeeded", final
    assert _observations(final)[third]["status"] == "timed_out"
    assert final["result"]["communication_review"]["supplier_replies"] == 1
    assert final["result"]["communication_review"]["supplier_failures"] == 1
    assert final["result"]["communication_review"]["supplier_timeouts"] == 1
