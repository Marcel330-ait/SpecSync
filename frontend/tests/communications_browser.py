"""Verify local inbox → LangGraph → reply review in Chrome using a dedicated PostgreSQL database."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from secrets import token_urlsafe

import httpx
import sqlalchemy as sa
from browser_flow import endpoint, login
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "benchmarks"))
from run import local_process, verify_benchmark_database, wait_for_http
from workshop_sourcing_browser import api, event_log, poll

STYLE = "Inbox Demo Utility Jacket"
INQUIRY = "Could you find a utility jacket for 200 pcs? Please confirm price and lead time."
AMBIGUOUS_INQUIRY = "Can you find something like the jacket we talked about?"


def verify_manual_review(owner, base, receipt, inbox_path, output):
    owner.get_by_role("link", name="Communications", exact=True).click()
    owner.get_by_role("button", name="Simulate customer message", exact=True).click()
    form = owner.get_by_role("region", name="Record mock customer request", exact=True)
    form.get_by_text("Mock channel", exact=True).locator("../select").select_option(inbox_path.split("/")[2])
    form.get_by_text("Customer", exact=True).locator("../select").select_option(label="Sample Apparel Buyer")
    owner.get_by_label("Customer message", exact=True).fill(AMBIGUOUS_INQUIRY)
    owner.get_by_label("Hold for manual review", exact=True).check()
    with owner.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/mock/inbound")
    ) as saved:
        owner.get_by_role("button", name="Save for manual review", exact=True).click()
    assert saved.value.status == 201, saved.value.text()
    held = saved.value.json()
    assert held["conversation_id"] == receipt["conversation_id"]
    assert held.get("task_id") is None
    expect(owner.get_by_text("This request is awaiting review before sourcing.", exact=True)).to_be_visible(
        timeout=15000
    )
    messages_path = f"/conversations/{held['conversation_id']}/messages"
    assert sum(message["direction"] == "outbound" for message in api(owner, base, messages_path)) == 1
    owner.screenshot(path=output / "communications-manual-review.png", full_page=True)

    owner.get_by_label("Confirmed catalog search term", exact=True).fill(STYLE)
    with owner.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/start-sourcing")
    ) as started:
        owner.get_by_role("button", name="Start sourcing", exact=True).click()
    assert started.value.ok, started.value.text()
    result = started.value.json()
    assert result["task_id"] != receipt["task_id"]
    task_path = f"/agent/tasks/{result['task_id']}"
    poll(
        owner,
        "reviewed request sourcing",
        lambda: api(owner, base, task_path),
        lambda task: task["status"] == "succeeded",
    )
    expect(owner.get_by_role("region", name="Customer reply draft")).to_contain_text("Awaiting review", timeout=15000)
    return {"was_held_without_task_or_ack": True, "owner_can_start_after_review": True, "task_id": result["task_id"]}


def verify_flow(browser, base, seed, output):
    owner = browser.new_page(viewport={"width": 1440, "height": 1000})
    page_errors = []
    owner.on("pageerror", lambda error: page_errors.append(str(error)))
    login(owner, base, seed, "owner", "/")
    owner.get_by_role("navigation", name="Main navigation").get_by_role("link", name="Communications").click()
    expect(owner.get_by_role("heading", name="Communications", exact=True)).to_be_visible()
    owner.get_by_role("button", name="Simulate customer message", exact=True).click()
    owner.get_by_role("button", name="Create mock channel", exact=True).click()
    owner.get_by_text("Add a customer record", exact=True).click()
    owner.get_by_label("Customer name", exact=True).fill("Sample Apparel Buyer")
    owner.get_by_role("button", name="Add customer", exact=True).click()
    owner.get_by_label("Customer message", exact=True).fill(INQUIRY)
    owner.get_by_label("Catalog search term", exact=True).fill(STYLE)
    with owner.expect_response(
        lambda response: response.request.method == "POST" and response.url.endswith("/mock/inbound")
    ) as saved:
        owner.get_by_role("button", name="Save and start sourcing", exact=True).click()
    response = saved.value
    assert response.status == 201, response.text()
    receipt = response.json()
    task_id = receipt["task_id"]
    assert response.request.post_data_json["auto_sourcing"] is True
    thread_path = f"/conversations/{receipt['conversation_id']}/messages"
    wish_path = f"/wishes/{receipt['wish_id']}"
    task_path = f"/agent/tasks/{task_id}"
    task = poll(
        owner,
        "auto-started sourcing",
        lambda: api(owner, base, task_path),
        lambda item: item["status"] in ("succeeded", "failed", "cancelled"),
    )
    assert task["status"] == "succeeded", task.get("error_code")
    assert task["execution_engine"] == "langgraph"
    assert task["result"]["requested_quantity"] == 200
    assert task["result"]["customer_reply_status"] == "pending_review"
    assert "found a possible match" in task["result"]["customer_reply_draft"]
    assert "are not yet confirmed" in task["result"]["customer_reply_draft"]
    assert len(api(owner, base, wish_path)["candidates"]) == 1

    inbox_path = f"/connections/{api(owner, base, '/connections')[0]['connection_id']}/mock/inbound"
    duplicate = api(owner, base, inbox_path, method="POST", body=response.request.post_data_json, status=201)
    assert duplicate == receipt
    messages = api(owner, base, thread_path)
    assert len(messages) == 2
    assert [message["body_text"] for message in messages if message["direction"] == "inbound"] == [INQUIRY]
    assert next(message["body_text"] for message in messages if message["direction"] == "outbound").startswith(
        "We received your sourcing request."
    )

    draft = owner.get_by_role("region", name="Customer reply draft")
    expect(draft).to_contain_text("Awaiting review", timeout=15000)
    expect(draft).to_contain_text("found a possible match")
    owner.reload()
    expect(draft).to_contain_text("Awaiting review", timeout=15000)
    owner.screenshot(path=output / "communications-inbox.png", full_page=True)
    owner.get_by_role("link", name="Open in Agent workshop", exact=True).click()
    expect(owner.get_by_text("Customer reply awaiting review", exact=True)).to_be_visible(timeout=15000)
    owner.screenshot(path=output / "communications-workshop.png", full_page=True)
    events = event_log(owner, base, task_id)
    assert {event["role"] for event in events if event["origin"] == "langgraph"} >= {
        "communication",
        "sourcing",
    }

    staff = browser.new_page()
    login(staff, base, seed, "employee", f"/communications?conversation={receipt['conversation_id']}")
    expect(staff.get_by_text(INQUIRY, exact=True)).to_be_visible(timeout=15000)
    assert endpoint(staff, base, inbox_path, method="POST", body=response.request.post_data_json).status == 403
    denied = endpoint(staff, base, wish_path + "/customer-reply/approve", method="POST", body={"task_id": task_id})
    assert denied.status == 403
    manual_review = verify_manual_review(owner, base, receipt, inbox_path, output)
    assert not page_errors, page_errors
    return {
        "engine": task["execution_engine"],
        "task_id": task_id,
        "events": len(events),
        "catalog_candidates": 1,
        "mock_messages": {"inbound": 1, "automatic_acknowledgement": 1},
        "duplicate_delivery_reused_receipt_with_new_http_key": True,
        "employee_approve_http": denied.status,
        "employee_mock_intake_http": 403,
        "customer_reply_status": task["result"]["customer_reply_status"],
        "manual_review": manual_review,
        "external_messages_sent": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--chrome-path", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18196)
    parser.add_argument("--web-port", type=int, default=5215)
    args = parser.parse_args()
    args.source_root = ROOT
    output = args.output.resolve()
    seed_path = args.seed_file.resolve()
    assert output.is_relative_to(ROOT / ".local") and seed_path.is_relative_to(ROOT / ".local")
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    assert seed["company_name"].endswith("(Demo)")
    url = sa.engine.make_url(os.environ["DATABASE_URL"])
    assert url.host == "127.0.0.1" and url.database.startswith("specsync_benchmark_web_demo_comms_")
    output.mkdir(parents=True, exist_ok=False)
    engine = sa.create_engine(url, hide_parameters=True)
    postgres = verify_benchmark_database(engine)
    with engine.begin() as db:
        assert not db.execute(sa.text("SELECT EXISTS (SELECT 1 FROM agent_tasks)")).scalar_one()
        db.execute(
            sa.text("INSERT INTO products (company_id, name) VALUES (:company, :style)"),
            {"company": seed["company_id"], "style": STYLE},
        )
    engine.dispose()
    base = f"http://127.0.0.1:{args.web_port}"
    api_base = f"http://127.0.0.1:{args.api_port}"
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("SPECSYNC_AGENT_", "OPENAI_", "DASHSCOPE_"))
    }
    env.update(
        SPECSYNC_AGENT_PROVIDER="disabled",
        SPECSYNC_AGENT_AUTO_FAILOVER="disabled",
        SPECSYNC_VISION_PROVIDER="disabled",
        SPECSYNC_LOCAL_PILOT="0",
        SPECSYNC_STORAGE_DIR=str(output / "objects"),
        SPECSYNC_JWT_SECRET=token_urlsafe(32),
        SPECSYNC_API_ORIGIN=api_base,
    )
    with ExitStack() as stack:
        server = stack.enter_context(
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
        with httpx.Client(base_url=api_base, trust_env=False) as client:
            wait_for_http(client, server)
        stack.enter_context(local_process(args, env, output, "worker.log", "-m", "specsync.worker"))
        vite_log = stack.enter_context((output / "web.log").open("wb"))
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
        )
        stack.callback(vite.terminate)
        with httpx.Client(base_url=base, trust_env=False) as client:
            wait_for_http(client, vite)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=args.chrome_path)
            try:
                result = verify_flow(browser, base, seed, output)
            finally:
                browser.close()
    result.update(postgres=postgres, passed=True)
    (output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
