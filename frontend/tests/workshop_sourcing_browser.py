"""Record and verify a LangGraph sourcing task against an isolated local SpecSync stack."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx
import sqlalchemy as sa
from browser_flow import endpoint
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "benchmarks"))
from run import local_process, verify_benchmark_database, wait_for_http

WORKSHOP = "/agent/workshop/tasks"
WORKER_WITH_PARALLEL_PROBE = """
from threading import Barrier, Lock
from specsync import worker
from specsync.agents import sourcing_graph

first_wave = Barrier(2, timeout=8)
admission = Lock()
remaining = 2
read_supplier = sourcing_graph._supplier

def verify_overlap(context, branch):
    global remaining
    with admission:
        first_dispatch = remaining > 0
        if first_dispatch:
            remaining -= 1
    if first_dispatch:
        first_wave.wait()
    return read_supplier(context, branch)

sourcing_graph._supplier = verify_overlap
raise SystemExit(worker.main())
"""

FAULT_SCRIPT = """
(() => {
  const realFetch = window.fetch.bind(window);
  let online = true;
  let stream;
  window.u2SetStreamOnline = (value) => {
    online = value;
    if (!value) stream?.abort();
  };
  window.fetch = (input, init) => {
    if (!String(input).includes('/agent/workshop/tasks/') || !String(input).includes('/stream')) {
      return realFetch(input, init);
    }
    if (!online) return Promise.reject(new TypeError('Injected SSE connection interruption'));
    stream = new AbortController();
    const signal = init?.signal ? AbortSignal.any([init.signal, stream.signal]) : stream.signal;
    return realFetch(input, { ...init, signal });
  };
})();
"""


def api(page, base, path, *, method="GET", body=None, status=200):
    response = endpoint(page, base, path, method=method, body=body)
    assert response.status == status, (path, response.status, response.text())
    return response.json()


def login(client, seed, role):
    response = client.post(
        "/api/v1/auth/login",
        json={"company_id": seed["company_id"], **seed[role]},
    )
    response.raise_for_status()
    return response.json()["access_token"]


def add_session(page, token):
    page.add_init_script(f"sessionStorage.setItem('specsync.session', {json.dumps(token)});")


def poll(page, label, read, matches, *, timeout=30):
    deadline = monotonic() + timeout
    while True:
        result = read()
        if matches(result):
            return result
        if monotonic() >= deadline:
            raise AssertionError(f"Timed out waiting for {label}")
        page.wait_for_timeout(200)


def event_log(page, base, task_id):
    events = []
    while True:
        after = events[-1]["sequence"] if events else 0
        batch = api(page, base, f"{WORKSHOP}/{task_id}/events?after={after}")
        events.extend(batch["items"])
        if not batch["has_more"]:
            break
    assert [event["sequence"] for event in events] == list(range(1, len(events) + 1))
    return events


def prepare(owner, employee, base):
    connection = api(
        owner, base, "/connections/mock", method="POST", body={"external_account_id": str(uuid4())}, status=201
    )["connection_id"]
    customer = api(
        employee, base, "/customers", method="POST", body={"display_name": "Mock Activewear Buyer"}, status=201
    )["customer_id"]
    suppliers = []
    for name in ("Mock Mill A", "Mock Mill B"):
        supplier = api(employee, base, "/suppliers", method="POST", body={"display_name": name}, status=201)[
            "supplier_id"
        ]
        api(
            owner,
            base,
            f"/connections/{connection}/suppliers/{supplier}/consent",
            method="PUT",
            body={"opted_in": True},
        )
        suppliers.append(supplier)
    inbox = f"/connections/{connection}/mock/inbound"
    receipt = api(
        owner,
        base,
        inbox,
        method="POST",
        status=201,
        body={
            "provider_message_id": str(uuid4()),
            "external_thread_id": str(uuid4()),
            "customer_id": customer,
            "supplier_ids": suppliers,
            "supplier_reply_timeout_seconds": 20,
            "catalog_query": "U2 unlisted yoga leggings",
            "body_text": "Please source 200 pcs for review.",
        },
    )
    return connection, inbox, receipt, suppliers


def seek(slider, sequence):
    current = int(slider.input_value())
    key = "ArrowRight" if current < sequence else "ArrowLeft"
    for _ in range(abs(current - sequence)):
        slider.press(key)
    expect(slider).to_have_value(str(sequence))


def verify_fan_out(events):
    aggregate = next(
        event for event in events if event["event_type"] == "agent.started" and event["step"] == "aggregate"
    )
    starts, stops = {}, {}
    for event in events[: aggregate["sequence"] - 1]:
        if event["origin"] == "langgraph" and event["step"] == "supplier":
            if event["event_type"] == "agent.started":
                starts[event["operation_id"]] = event["sequence"]
            elif event["event_type"] == "agent.completed":
                stops[event["operation_id"]] = event["sequence"]
    assert len(starts) == 2 and starts.keys() == stops.keys(), (starts, stops)
    assert max(starts.values()) < min(stops.values()), (starts, stops)
    return sorted(starts.values()), sorted(stops.values()), aggregate["sequence"]


def run_scenario(page, owner, base, engine, worker, restart, report, mark, output):
    connection, inbox, receipt, suppliers = prepare(owner, page, base)
    wish_path = f"/wishes/{receipt['wish_id']}"
    accepted = api(
        page,
        base,
        "/agent/tasks",
        method="POST",
        status=202,
        body={
            "kind": "sourcing",
            "goal": "Find yoga leggings from two mock suppliers",
            "execution_engine": "langgraph",
            "input": {"message_id": receipt["message_id"]},
        },
    )
    task_id = accepted["task_id"]
    report["task_id"] = task_id
    assert accepted["execution_engine"] == "langgraph"
    task_path = f"/agent/tasks/{task_id}"

    def task():
        return api(page, base, task_path)

    def events():
        return event_log(page, base, task_id)

    station = page.get_by_role("region", name="Agent workshop floor")
    sourcing = station.locator('[data-role="sourcing"] button')
    orchestrator = station.locator('[data-role="orchestrator"] button')
    stream = page.locator(".workshop-stream-state")
    task_strip = page.get_by_role("region", name="Selected task")
    timeline = page.get_by_role("region", name="Execution timeline")
    page.goto(f"{base}/workshop?task={task_id}", wait_until="domcontentloaded")
    expect(stream).to_have_attribute("data-stream", "live", timeout=20000)
    initial = poll(page, "initial supplier wait", task, lambda value: value["status"] == "waiting_for_input")
    assert [row["status"] for row in initial["result"]["supplier_results"]] == ["waiting_for_reply"] * 2
    expect(sourcing).to_have_attribute("data-state", "waiting_supplier")
    initial_events = events()
    assert initial_events[-1]["event_type"] == "agent.waiting_external"
    expect(timeline.locator(f'[data-event-sequence="{initial_events[-1]["sequence"]}"]')).to_be_visible()
    starts, finishes, aggregate = verify_fan_out(initial_events)
    task_strip.evaluate("element => element.scrollIntoView({ block: 'start', behavior: 'instant' })")
    mark("parallel_wait")
    page.screenshot(path=output / "01-parallel-wait.png")
    print(f"Parallel branches {starts}..{finishes}; first fan-in #{aggregate}", flush=True)

    wish = api(owner, base, wish_path)
    inquiries = {item["supplier_id"]: item for item in wish["inquiries"]}
    assert set(inquiries) == set(suppliers)
    first = inquiries[suppliers[0]]
    reply = {
        "provider_message_id": str(uuid4()),
        "supplier_id": suppliers[0],
        "inquiry_id": first["inquiry_id"],
        "body_text": "We can quote USD 18.50. Availability needs confirmation.",
        "quote": {"price_amount": "18.50", "currency": "USD"},
    }

    page.evaluate("window.u2SetStreamOnline(false)")
    expect(stream).to_have_attribute("data-stream", "reconnecting")
    mark("disconnected")
    page.screenshot(path=output / "02-sse-disconnected.png")
    received = api(owner, base, inbox, method="POST", status=201, body=reply)

    def outcomes(value):
        statuses = {row["supplier_id"]: row["status"] for row in value["result"].get("supplier_results", [])}
        return [statuses.get(supplier) for supplier in suppliers]

    partial = poll(
        page,
        "one reply with another supplier still pending",
        task,
        lambda value: value["status"] == "waiting_for_input" and outcomes(value) == ["replied", "waiting_for_reply"],
    )
    after_reply = events()
    cursor = initial_events[-1]["sequence"]
    missing = after_reply[-1]["sequence"]
    assert missing > cursor
    with page.expect_request(
        lambda request: f"{WORKSHOP}/{task_id}/stream" in request.url,
        timeout=15000,
    ) as resumed:
        page.evaluate("window.u2SetStreamOnline(true)")
    assert int(resumed.value.header_value("last-event-id")) == cursor
    expect(stream).to_have_attribute("data-stream", "live", timeout=15000)
    expect(timeline.locator(f'[data-event-sequence="{missing}"]')).to_be_visible(timeout=15000)
    expect(sourcing).to_have_attribute("data-state", "waiting_supplier")
    mark("reconnected")
    page.screenshot(path=output / "03-sse-reconnected.png")
    print(f"SSE resumed at #{cursor}; applied missing events through #{missing}", flush=True)

    with engine.connect() as lock, lock.begin():
        lock.execute(
            sa.text("SELECT connection_id FROM channel_connections WHERE connection_id=:id FOR UPDATE"),
            {"id": connection},
        ).scalar_one()
        blocked_events = poll(
            page,
            "timeout wake and in-flight supplier reconciliation",
            events,
            lambda rows: any(
                row["sequence"] > missing
                and row["event_type"] == "tool.started"
                and row["tool_name"] == "reconcile_supplier_sourcing"
                for row in rows
            ),
            timeout=38,
        )
        in_flight = blocked_events[-1]
        assert in_flight["tool_name"] == "reconcile_supplier_sourcing", in_flight
        expect(sourcing).to_have_attribute("data-state", "working", timeout=15000)
        assert task()["status"] == "running"
        mark("worker_in_flight")
        page.screenshot(path=output / "04-worker-in-flight.png")
        worker.kill()
        worker.wait(timeout=15)
        mark("worker_killed")

    replacement = restart()
    assert replacement.pid != worker.pid
    print(f"Worker killed during #{in_flight['sequence']}; waiting out its normal 120 s lease", flush=True)
    final = poll(
        page,
        "replacement worker completing the same task",
        task,
        lambda value: value["status"] in ("succeeded", "failed", "cancelled"),
        timeout=145,
    )
    assert final["status"] == "succeeded", final.get("error_code")
    assert outcomes(final) == ["replied", "timed_out"]
    assert final["result"]["customer_reply_status"] == "pending_review"
    assert "18.50" not in final["result"]["customer_reply_draft"]
    summary = final["result"]["communication_review"]
    assert summary["supplier_replies"] == 1 and summary["supplier_timeouts"] == 1

    final_events = events()
    interrupted = next(
        row
        for row in final_events
        if row["event_type"] == "agent.interrupted" and row["error_code"] == "agent_lease_expired"
    )
    retry = next(
        row
        for row in final_events
        if row["event_type"] == "agent.retrying" and row["error_code"] == "agent_lease_expired"
    )
    resumed_worker = next(
        row for row in final_events if row["sequence"] > retry["sequence"] and row["event_type"] == "task.started"
    )
    assert interrupted["execution_id"] == in_flight["execution_id"]
    assert resumed_worker["execution_id"] != interrupted["execution_id"]
    recovered_after = (
        datetime.fromisoformat(retry["recorded_at"]) - datetime.fromisoformat(in_flight["recorded_at"])
    ).total_seconds()
    assert recovered_after >= 119
    expect(timeline.locator(f'[data-event-sequence="{final_events[-1]["sequence"]}"]')).to_be_visible(timeout=15000)
    expect(page.get_by_role("region", name="Selected task")).to_contain_text("Succeeded", timeout=15000)
    expect(station.locator('[data-role="communication"] button')).to_have_attribute("data-state", "completed")
    mark("worker_recovered")
    page.screenshot(path=output / "05-worker-recovered.png")

    more = page.get_by_role("button", name="Show earlier events")
    while more.is_visible():
        more.click()
    rendered = timeline.locator("[data-event-sequence]").evaluate_all("els => els.map(el => +el.dataset.eventSequence)")
    assert rendered == list(range(len(final_events), 0, -1)), rendered
    page.get_by_role("button", name="Replay execution").click()
    slider = page.get_by_role("slider", name="Replay position")
    seek(slider, finishes[0])
    expect(sourcing).to_have_attribute("data-state", "working")
    mark("replay_parallel")
    page.screenshot(path=output / "06-parallel-replay.png")
    page.wait_for_timeout(1800)
    seek(slider, retry["sequence"])
    expect(orchestrator).to_have_attribute("data-state", "retrying")
    recovery_state = sourcing.get_attribute("data-state")
    mark("replay_recovery")
    page.screenshot(path=output / "07-recovery-replay.png")
    page.wait_for_timeout(2200)
    page.get_by_role("button", name="Return to live").click()
    expect(page.get_by_text("Customer reply awaiting review", exact=True)).to_be_visible(timeout=15000)
    page.get_by_role("link", name="Open customer reply review", exact=True).click()
    draft = page.get_by_role("region", name="Customer reply draft")
    expect(draft).to_contain_text("Awaiting review", timeout=15000)
    draft.scroll_into_view_if_needed()
    mark("pending_review")
    page.screenshot(path=output / "08-pending-review.png", full_page=True)

    duplicate = api(owner, base, inbox, method="POST", status=201, body=reply)
    assert duplicate == received
    approved_by_employee = endpoint(
        page, base, wish_path + "/customer-reply/approve", method="POST", body={"task_id": task_id}
    )
    assert approved_by_employee.status == 403
    final_wish = api(owner, base, wish_path)
    assert len(final_wish["inquiries"]) == 2 and len(final_wish["quotes"]) == 1
    assert final_wish["quotes"][0]["verification_status"] == "unverified"

    def outbound_count(conversation):
        return sum(
            item["direction"] == "outbound" for item in api(owner, base, f"/conversations/{conversation}/messages")
        )

    by_supplier = [outbound_count(inquiries[supplier]["conversation_id"]) for supplier in suppliers]
    assert by_supplier == [1, 1]
    assert outbound_count(receipt["conversation_id"]) == 1  # Initial acknowledgement only.
    assert task()["result"]["customer_reply_status"] == "pending_review"
    assert partial["task_id"] == final["task_id"] == task_id

    (output / "workshop-events.json").write_text(json.dumps(final_events, indent=2), encoding="utf-8")
    report.update(
        task_id=task_id,
        engine=final["execution_engine"],
        supplier_outcomes=outcomes(final),
        supplier_dispatches=by_supplier,
        duplicate_reply_created=False,
        customer_draft="pending_review",
        final_customer_reply_sent=False,
        employee_approval_http=approved_by_employee.status,
        fan_out={"starts": starts, "finishes": finishes, "fan_in": aggregate},
        sse={"last_event_id": cursor, "caught_up_through": missing, "verified_rendered_events": len(rendered)},
        worker={
            "active_sequence": in_flight["sequence"],
            "interrupt_sequence": interrupted["sequence"],
            "retry_sequence": retry["sequence"],
            "replacement_sequence": resumed_worker["sequence"],
            "seconds_to_reclaim": round(recovered_after, 2),
            "sourcing_state_at_retry": recovery_state,
        },
    )
    page.wait_for_timeout(3500)
    assert recovery_state == "paused", f"Sourcing still shows {recovery_state} after the owning worker was interrupted"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--chrome-path", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18179)
    parser.add_argument("--web-port", type=int, default=5197)
    args = parser.parse_args()
    output = args.output.resolve()
    seed_path = args.seed_file.resolve()
    assert output.is_relative_to(ROOT / ".local") and seed_path.is_relative_to(ROOT / ".local")
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    assert seed["company_name"].endswith("(Demo)")
    url = os.environ["DATABASE_URL"]
    address = sa.engine.make_url(url)
    assert address.host == "127.0.0.1" and address.database.startswith("specsync_benchmark_web_demo_u2_")
    output.mkdir(parents=True, exist_ok=False)
    env = os.environ.copy()
    env.update(
        SPECSYNC_AGENT_PROVIDER="fake",
        SPECSYNC_AGENT_AUTO_FAILOVER="disabled",
        SPECSYNC_VISION_PROVIDER="disabled",
        SPECSYNC_LOCAL_PILOT="0",
        SPECSYNC_STORAGE_DIR=str(output / "objects"),
        PYTHONPATH=str(ROOT / "backend"),
        SPECSYNC_API_ORIGIN=f"http://127.0.0.1:{args.api_port}",
    )
    from secrets import token_urlsafe

    env["SPECSYNC_JWT_SECRET"] = token_urlsafe(32)
    args.source_root = ROOT
    base = f"http://127.0.0.1:{args.web_port}"
    engine = sa.create_engine(url, hide_parameters=True)
    report = {"passed": False, "milestones_video_seconds": {}}
    try:
        report["postgres"] = verify_benchmark_database(engine)
        with engine.connect() as db:
            report["alembic_revision"] = db.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            assert not db.execute(sa.text("SELECT EXISTS (SELECT 1 FROM agent_tasks)")).scalar_one(), (
                "Use a newly prepared demo database for this test"
            )
        with ExitStack() as stack:
            live = stack.enter_context(httpx.Client(base_url=env["SPECSYNC_API_ORIGIN"], trust_env=False))
            api_proc = stack.enter_context(
                local_process(
                    args,
                    env,
                    output,
                    "api.log",
                    "-m",
                    "uvicorn",
                    "specsync.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(args.api_port),
                    "--no-access-log",
                )
            )
            wait_for_http(live, api_proc)
            vite_log = stack.enter_context((output / "vite.log").open("wb"))
            vite = subprocess.Popen(
                [
                    shutil.which("node"),
                    "node_modules/vite/bin/vite.js",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(args.web_port),
                    "--strictPort",
                ],
                cwd=ROOT / "frontend",
                env=env,
                stdout=vite_log,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            stack.callback(vite.terminate)
            with httpx.Client(base_url=base, trust_env=False) as frontend:
                wait_for_http(frontend, vite)
            worker = stack.enter_context(
                local_process(args, env, output, "worker-before.log", "-c", WORKER_WITH_PARALLEL_PROBE)
            )

            def restart():
                return stack.enter_context(
                    local_process(args, env, output, "worker-after.log", "-m", "specsync.worker")
                )

            driver = stack.enter_context(sync_playwright())
            browser = driver.chromium.launch(executable_path=str(args.chrome_path))
            stack.callback(browser.close)
            owner = browser.new_page()
            add_session(owner, login(live, seed, "owner"))
            owner.goto(base, wait_until="domcontentloaded")
            employee_token = login(live, seed, "employee")
            video_context = browser.new_context(
                viewport={"width": 1512, "height": 1130},
                record_video_dir=output / "video",
                record_video_size={"width": 1512, "height": 1130},
            )
            page = video_context.new_page()
            recording_start = monotonic()
            add_session(page, employee_token)
            page.add_init_script(FAULT_SCRIPT)
            page.goto(base, wait_until="domcontentloaded")
            expect(page.get_by_role("navigation", name="Main navigation")).to_be_visible(timeout=20000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def mark(label):
                report["milestones_video_seconds"][label] = round(monotonic() - recording_start, 2)

            try:
                run_scenario(page, owner, base, engine, worker, restart, report, mark, output)
                assert not errors, errors
                report["passed"] = True
            finally:
                video = page.video
                video_context.close()
                video.save_as(output / "workshop-full.webm")
    finally:
        engine.dispose()
        (output / "result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Verified parallel sourcing, partial timeout, SSE catch-up, lease recovery and pending customer review.")


if __name__ == "__main__":
    main()
