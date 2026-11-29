"""Verify workstations and historical replay from the actual Worker, LangGraph and PostgreSQL."""

import json
import re
from pathlib import Path
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from browser_flow import arguments, by_api_response, endpoint, login
from playwright.sync_api import expect, sync_playwright

WORKSHOP = "/agent/workshop/tasks"
GOAL = "Extract the product name, fabric composition and sizes for review."


def saved_events(page, base, task_id):
    response = endpoint(page, base, f"{WORKSHOP}/{task_id}/events", method="GET")
    assert response.ok, response.status
    result = response.json()
    assert not result["has_more"], "The bounded demo should fit in one backend page"
    rows = result["items"]
    assert [row["sequence"] for row in rows] == list(range(1, len(rows) + 1))
    return rows


def wait_task(page, base, task_id, status):
    deadline = monotonic() + 35
    while monotonic() < deadline:
        task = endpoint(page, base, f"{WORKSHOP}/{task_id}").json()
        if task["status"] == status:
            return task
        assert task["status"] not in ("failed", "cancelled"), task
        page.wait_for_timeout(250)
    raise AssertionError(f"Task did not reach {status}: {task}")


def verify_sse(page, task, rows):
    timeline = page.get_by_role("region", name="Execution timeline")
    newest = timeline.locator(f'[data-event-sequence="{rows[-1]["sequence"]}"]')
    expect(newest).to_be_visible(timeout=18000)
    expect(page.get_by_role("region", name="Selected task")).to_contain_text(task[:8])
    rendered = timeline.locator("[data-event-sequence]").evaluate_all(
        "nodes => nodes.map(node => Number(node.dataset.eventSequence))"
    )
    assert rendered == sorted(set(rendered), reverse=True)


def take(page, args, name, *, full=False):
    if args.screenshots_dir:
        args.screenshots_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=args.screenshots_dir / name, animations="disabled", full_page=full)


def verify_http_fallback(page, args, task_id):
    base = args.base_url
    stream_url = re.compile(re.escape(f"/api/v1{WORKSHOP}/{task_id}/stream") + r"(?:\?|$)")
    event_url = re.compile(re.escape(f"/api/v1{WORKSHOP}/{task_id}/events") + r"(?:\?|$)")
    denied = False
    afters = []

    def block_stream(route):
        route.fulfill(status=503, json={"code": "test_stream_unavailable"})

    def small_pages(route):
        after = parse_qs(urlsplit(route.request.url).query)["after"][0]
        afters.append(int(after))
        if denied:
            route.fulfill(status=403, json={"code": "test_access_revoked"})
            return
        response = route.fetch(url=f"{base}/api/v1{WORKSHOP}/{task_id}/events?after={after}&limit=4")
        route.fulfill(response=response)

    def select_blocked():
        page.route(stream_url, block_stream)
        page.goto(f"{base}/workshop?task={task_id}", wait_until="domcontentloaded")
        expect(page.get_by_text("Updating periodically", exact=True)).to_be_visible(timeout=12_000)

    page.route(event_url, small_pages)
    select_blocked()
    previous = saved_events(page, base, task_id)
    verify_sse(page, task_id, previous)
    assert afters[:3] == [0, 4, 8], afters

    # An actual authorized action appends events while the stream remains offline.
    response = endpoint(page, base, f"/agent/tasks/{task_id}/cancel", method="POST")
    assert response.status == 200 and response.json()["status"] == "cancelled", response.text()
    cancelled = saved_events(page, base, task_id)
    assert cancelled[-1]["sequence"] > previous[-1]["sequence"]
    verify_sse(page, task_id, cancelled)
    expect(page.get_by_role("region", name="Selected task")).to_contain_text("Cancelled", timeout=10_000)
    take(page, args, "workshop-periodic-updates.png")

    page.unroute(stream_url, block_stream)
    with page.expect_request(
        lambda request: stream_url.search(request.url) and "last-event-id" in request.headers, timeout=24_000
    ) as recovered:
        expect(page.get_by_text("Live events", exact=True)).to_be_visible(timeout=22_000)
    assert int(recovered.value.headers["last-event-id"]) == cancelled[-1]["sequence"]
    verify_sse(page, task_id, cancelled)

    # Authorization loss stops degraded-mode reads and clears displayed history.
    select_blocked()
    verify_sse(page, task_id, cancelled)
    denied = True
    timeline = page.get_by_role("region", name="Execution timeline")
    expect(page.get_by_text("Access to this execution has changed.", exact=True)).to_be_visible(timeout=12_000)
    expect(timeline).to_have_count(0)
    after_deny = len(afters)
    page.wait_for_timeout(5_500)
    assert len(afters) == after_deny, afters
    page.unroute(stream_url, block_stream)
    page.unroute(event_url, small_pages)


def test_browser(page, args, seed):
    base = args.base_url
    login(page, base, seed, "employee", "/workshop")
    floor = page.get_by_role("region", name="Agent workshop floor")
    expect(floor.locator("button[data-state=idle]")).to_have_count(7)
    expect(page.get_by_text("No task in view", exact=True)).to_be_visible()

    page.get_by_role("link", name="Start a task", exact=True).click()
    workbook = Path(seed["workbook"])
    page.get_by_label("Supplier file", exact=True).set_input_files(workbook)
    page.get_by_label("What would you like to do?", exact=True).fill(GOAL)
    with page.expect_response(
        lambda response: by_api_response(response, "/agent/tasks/from-file", "POST", 202)
    ) as started:
        page.get_by_role("button", name="Start with file", exact=True).click()
    file_task = started.value.json()["task_id"]
    page.get_by_role("link", name="Open agent workshop", exact=True).click()
    expect(page).to_have_url(f"{base}/workshop?task={file_task}")
    waiting = wait_task(page, base, file_task, "waiting_for_review")
    file_events = saved_events(page, base, file_task)
    assert {"worker.started", "worker.completed", "agent.handoff", "agent.waiting_human"} <= {
        event["event_type"] for event in file_events
    }
    assert any(event["origin"] == "worker" and event["step"] == "import_extraction" for event in file_events)
    verify_sse(page, file_task, file_events)
    expect(floor.locator('[data-role="change"] button')).to_have_attribute("data-state", "waiting_human")
    expect(page.get_by_role("link", name="Open batch review", exact=True)).to_have_attribute(
        "href", f"/imports/{waiting['import_job_id']}/review"
    )
    take(page, args, "workshop-file-review.png")

    created = endpoint(
        page,
        base,
        "/agent/tasks",
        method="POST",
        body={"kind": "catalog_edit", "goal": "Find style A6326"},
    )
    assert created.status == 202, created.text()
    graph_task = created.json()["task_id"]
    page.get_by_label("Inspect a task", exact=True).select_option(graph_task, timeout=18000)
    expect(page).to_have_url(f"{base}/workshop?task={graph_task}")
    found = wait_task(page, base, graph_task, "succeeded")
    graph_events = saved_events(page, base, graph_task)
    assert found["execution_engine"] == "langgraph"
    assert any(event["event_type"] == "tool.completed" and event["origin"] == "langgraph" for event in graph_events)
    graph_handoff = next(
        event for event in graph_events if event["event_type"] == "agent.handoff" and event["origin"] == "langgraph"
    )
    verify_sse(page, graph_task, graph_events)

    page.get_by_role("button", name="Replay execution", exact=True).click()
    slider = page.get_by_role("slider", name="Replay position", exact=True)
    expect(slider).to_have_value("0")
    expect(floor.locator("button[data-state=idle]")).to_have_count(7)
    for _ in range(graph_handoff["sequence"]):
        slider.press("ArrowRight")
    expect(floor.get_by_role("group", name="Recorded handoff")).to_be_visible()
    expect(floor.locator(f'[data-role="{graph_handoff["target_role"]}"] button')).to_have_attribute(
        "data-state", "assigned"
    )
    take(page, args, "workshop-langgraph-handoff.png")

    workstation = floor.locator(f'[data-role="{graph_handoff["target_role"]}"] button')
    workstation.focus()
    workstation.press("Enter")
    expect(workstation).to_have_attribute("aria-pressed", "true")
    expect(page.get_by_role("button", name="Clear focus")).to_be_visible()
    page.get_by_role("button", name="Clear focus").click()
    catalog_start = next(
        event for event in graph_events if event["event_type"] == "tool.started" and event["role"] == "catalog"
    )
    slider.press("Home")
    for _ in range(catalog_start["sequence"]):
        slider.press("ArrowRight")
    catalog = floor.locator('[data-role="catalog"] button')
    expect(catalog).to_have_attribute("data-state", "working")
    page.get_by_role("button", name="Low-power mode", exact=True).click()
    expect(floor).to_have_attribute("data-motion", "off")
    page.get_by_role("button", name="Low-power mode", exact=True).click()
    page.emulate_media(reduced_motion="reduce")
    assert (
        catalog.locator('[data-motion-part="primary"]').evaluate("element => getComputedStyle(element).animationName")
        == "none"
    )
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    take(page, args, "workshop-mobile.png", full=True)
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.get_by_role("button", name="Return to live", exact=True).click()
    verify_sse(page, graph_task, graph_events)

    # Listen through the backend's finite connection window to verify the browser resumes its cursor.
    def resumed(request):
        return f"{WORKSHOP}/{graph_task}/stream" in request.url and "last-event-id" in request.headers

    with page.expect_request(resumed, timeout=52000) as reconnect:
        expect(page.get_by_text("Live events", exact=True)).to_be_visible()
    assert int(reconnect.value.headers["last-event-id"]) == graph_events[-1]["sequence"]
    verify_sse(page, graph_task, graph_events)
    page.get_by_role("link", name="Overview", exact=True).click()
    page.goto(f"{base}/workshop?task={graph_task}")
    verify_sse(page, graph_task, graph_events)
    verify_http_fallback(page, args, file_task)


def main():
    args = arguments()
    seed = json.loads(args.seed_file.read_text(encoding="utf-8"))
    assert seed["company_name"].endswith("(Demo)") and "/.local/" in args.seed_file.resolve().as_posix(), (
        "Use the credentials of a disposable demo tenant"
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(args.chrome_path) if args.chrome_path else None)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(type(error).__name__))
            test_browser(page, args, seed)
            assert not errors, errors
        finally:
            browser.close()
    print(
        "Workshop verified: real import and LangGraph events, replay, mobile, reduced motion, SSE reconnect and HTTP fallback."
    )


if __name__ == "__main__":
    main()
