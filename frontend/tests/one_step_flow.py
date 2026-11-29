"""Verify the file and catalog quick-start paths in a disposable browser workspace."""

import argparse
import json
import os
import re
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from browser_flow import API, by_api_response, endpoint, login, screenshot
from playwright.sync_api import expect, sync_playwright

FROM_FILE = "/agent/tasks/from-file"
GOAL = "请检查这份供应商文件，提取商品名称、面料和尺码，准备待审核的产品资料。"


def read(page, base, path):
    response = endpoint(page, base, path)
    assert response.ok, f"Expected a readable {path} response, got HTTP {response.status}"
    return response.json()


def wait_for_task(page, base, task_id, status, ready=lambda _task: True):
    deadline = monotonic() + 65
    while monotonic() < deadline:
        task = read(page, base, f"/agent/tasks/{task_id}")
        if task["status"] == status and ready(task):
            return task
        assert task["status"] not in {"failed", "cancelled", "succeeded"}, (
            f"Expected {status}, got {task['status']} ({task['error_code']})"
        )
        page.wait_for_timeout(300)
    raise AssertionError(f"The task did not reach {status}")


def verify_catalog_composer(browser, employee, base, seed, file_task, job_id, output):
    # Publish only the known synthetic name to provide an official lookup target.
    [draft] = read(employee, base, f"/imports/{job_id}/review")["drafts"]
    selection = endpoint(
        employee,
        base,
        f"/agent/tasks/{file_task}/resume",
        method="POST",
        body={"input": {"draft_id": draft["draft_id"], "field_names": ["name"]}},
    )
    assert selection.ok, selection.text()
    proposed = wait_for_task(
        employee, base, file_task, "waiting_for_review", lambda task: bool(task["result"].get("change_set_id"))
    )
    fixture_change = f"/changesets/{proposed['result']['change_set_id']}"
    owner = browser.new_page()
    try:
        login(owner, base, seed, "owner", "/changes")
        approved = endpoint(owner, base, fixture_change + "/approve", method="POST", body={"review_decisions": []})
        assert approved.ok, approved.text()
        published = endpoint(owner, base, fixture_change + "/publish", method="POST")
        assert published.ok, published.text()
        product_id = published.json()["product_id"]
    finally:
        owner.close()

    prior_product = read(employee, base, f"/products/{product_id}")
    assert prior_product["name"] == seed["product_name"]
    employee.set_viewport_size({"width": 1400, "height": 960})
    employee.goto(base + "/")
    composer = employee.get_by_role("region", name="Start a task", exact=True)
    prompt = composer.get_by_label("What would you like to do?", exact=True)
    submit = composer.get_by_role("button", name="Start catalog task", exact=True)
    picker = composer.get_by_label("Supplier file", exact=True)
    query = f"请查询商品 {seed['product_name']}。"
    prompt.fill(query)
    picker.set_input_files({"name": "unsupported.html", "mimeType": "text/html", "buffer": b"<p>demo</p>"})
    expect(submit).to_be_disabled()
    prompt.press("Enter")
    assert len(read(employee, base, "/agent/tasks?limit=15")["items"]) == 1
    composer.get_by_role("button", name="Clear attachment error", exact=True).click()
    expect(submit).to_be_enabled()

    requests = []
    receipts = []

    def lose_first_reply(route):
        request = route.request
        if request.method != "POST":
            route.continue_()
            return
        assert request.post_data_json == {"kind": "catalog_edit", "goal": query}
        requests.append(request.header_value("idempotency-key"))
        if len(requests) == 1:
            confirmed = route.fetch()
            assert confirmed.status == 202, confirmed.text()
            receipts.append(confirmed.json()["task_id"])
            route.abort("failed")
        else:
            route.continue_()

    route_pattern = "**/api/v1/agent/tasks"
    employee.route(route_pattern, lose_first_reply)
    try:
        submit.click()
        expect(composer.get_by_text("Could not reach the workspace.", exact=False)).to_be_visible()
        with employee.expect_response(lambda response: by_api_response(response, "/agent/tasks", "POST", 202)) as retry:
            prompt.press("Enter")
        lookup_id = retry.value.json()["task_id"]
        assert lookup_id == receipts[0] and len(requests) == 2 and requests[0] == requests[1] and requests[0]
    finally:
        employee.unroute(route_pattern, lose_first_reply)
    expect(employee).to_have_url(f"{base}/ai/{lookup_id}")
    lookup = wait_for_task(employee, base, lookup_id, "succeeded")
    assert lookup["execution_engine"] == "langgraph"
    assert [row["product_id"] for row in lookup["result"]["lookup"]["items"]] == [product_id]
    assert len(read(employee, base, "/agent/tasks?limit=15")["items"]) == 2
    screenshot(employee, output, "catalog-lookup.png")

    employee.goto(base + "/ai")
    composer.get_by_label("What would you like to do?", exact=True).fill(
        f"把 {seed['product_name']} 的商品描述改为轻量夹克。"
    )
    with employee.expect_response(lambda response: by_api_response(response, "/agent/tasks", "POST", 202)) as accepted:
        submit.click()
    edit_id = accepted.value.json()["task_id"]
    edit = wait_for_task(employee, base, edit_id, "waiting_for_review")
    assert edit["execution_engine"] == "langgraph"
    change_path = f"/changesets/{edit['result']['change_set_id']}"
    change = read(employee, base, change_path)
    assert change["status"] == "proposed"
    assert [(operation["field_path"], operation["new_value"]) for operation in change["operations"]] == [
        ("description", "轻量夹克")
    ]
    assert read(employee, base, f"/products/{product_id}") == prior_product
    blocked = endpoint(employee, base, change_path + "/approve", method="POST", body={"review_decisions": []})
    assert blocked.status == 403, blocked.text()
    expect(employee.get_by_role("link", name="Open change review", exact=True)).to_be_visible(timeout=15000)
    screenshot(employee, output, "catalog-edit-waiting-for-review.png")

    employee.goto(base + "/")
    composer.get_by_label("What would you like to do?", exact=True).fill(f"Delete product {seed['product_name']}")
    with employee.expect_response(lambda response: by_api_response(response, "/agent/tasks", "POST", 202)) as accepted:
        submit.click()
    unsupported = wait_for_task(employee, base, accepted.value.json()["task_id"], "failed")
    assert unsupported["error_code"] == "edit_intent_unsupported"
    assert read(employee, base, f"/products/{product_id}") == prior_product
    assert {row["change_set_id"] for row in read(employee, base, "/changesets?limit=15")["items"]} == {
        proposed["result"]["change_set_id"],
        edit["result"]["change_set_id"],
    }
    assert [row["job_id"] for row in read(employee, base, "/imports?limit=15")["items"]] == [job_id]
    print("Chrome verified LangGraph lookup, same-key retry, edit approval boundary, and unsupported request.")


def run(browser, base, seed, workbook, output):
    page = browser.new_page(viewport={"width": 1400, "height": 960}, reduced_motion="reduce")
    issues = []
    page.on("pageerror", lambda error: issues.append(type(error).__name__))
    login(page, base, seed, "employee", "/")
    for path in ("/imports?limit=2", "/agent/tasks?limit=2", "/products?limit=2", "/changesets?limit=2"):
        assert read(page, base, path)["items"] == [], "Use a fresh synthetic company for this verification"

    file = page.get_by_label("Supplier file", exact=True)
    form = file.locator("xpath=ancestor::form[1]")
    prompt = form.get_by_label("What would you like to do?", exact=True)
    text_submit = form.get_by_role("button", name="Start catalog task", exact=True)
    submit = form.get_by_role("button", name="Start with file", exact=True)
    for control in (prompt, text_submit):
        expect(control).to_be_in_viewport()
    expect(page.get_by_role("combobox", name="Task type")).to_have_count(0)
    expect(text_submit).to_be_disabled()
    screenshot(page, output, "one-step-intake.png")

    posts = []

    def record(request):
        path = urlsplit(request.url).path
        if request.method == "POST" and path.startswith(f"{API}/"):
            posts.append(path.removeprefix(API))

    page.on("request", record)
    file.set_input_files(workbook)
    expect(submit).to_be_disabled()
    prompt.fill(GOAL)
    expect(submit).to_be_enabled()
    prompt.press("End")
    prompt.press("Shift+Enter")
    expect(prompt).to_have_value(GOAL + "\n")
    prompt.fill(GOAL)
    prompt.evaluate("""input => {
        input.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true, data: '供' }));
        input.dispatchEvent(new KeyboardEvent('keydown', {
            key: 'Enter', bubbles: true, cancelable: true, isComposing: true
        }));
        input.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: '供应商' }));
        input.dispatchEvent(new KeyboardEvent('keydown', {
            key: 'Enter', bubbles: true, cancelable: true, keyCode: 229
        }));
        input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
    }""")
    expect(page).to_have_url(f"{base}/")
    assert not posts, "Composition and the following keyboard Enter must keep the request in the composer"
    page.wait_for_timeout(520)
    with page.expect_response(lambda reply: by_api_response(reply, FROM_FILE, "POST", 202)) as started:
        prompt.press("Enter")

    receipt = started.value.json()
    task_id, job_id, file_id = (receipt[field] for field in ("task_id", "job_id", "file_id"))
    expect(page).to_have_url(f"{base}/ai/{task_id}")
    task = wait_for_task(page, base, task_id, "waiting_for_review")
    assert task["goal"] == GOAL and task["source_file_ids"] == [file_id]
    assert task["kind"] == "product_ingestion" and task["result"]["import_job_id"] == job_id
    assert task["result"]["summary"]["draft_count"] == 1
    assert set(task["result"]["requested_fields"]) == {"name", "material_details", "skus"}
    assert read(page, base, f"/imports/{job_id}")["file_id"] == file_id
    assert [item["job_id"] for item in read(page, base, "/imports?limit=2")["items"]] == [job_id]
    assert [item["task_id"] for item in read(page, base, "/agent/tasks?limit=2")["items"]] == [task_id]
    assert read(page, base, "/products?limit=2")["items"] == []
    assert read(page, base, "/changesets?limit=2")["items"] == []

    review = page.get_by_role("link", name="Open batch review", exact=True)
    expect(review).to_be_visible(timeout=15_000)
    history = page.get_by_role("region", name="Task history", exact=True)
    expect(history.get_by_text("Waiting for review", exact=True)).to_be_visible(timeout=15_000)
    screenshot(page, output, "one-step-ready-for-review.png")
    preview = page.get_by_role("complementary", name="Original preview", exact=True)
    expect(preview.get_by_role("table", name="Original cell excerpt")).to_be_visible(timeout=15_000)
    preview.get_by_role("button", name="Zoom in", exact=True).click()
    expect(preview.get_by_role("button", name="Zoom 125%. Reset to 100%")).to_be_visible()
    preview.get_by_role("button", name="Zoom 125%. Reset to 100%").click()
    expect(preview.get_by_role("button", name="Zoom 100%. Reset to 100%")).to_be_visible()
    page.get_by_role("button", name="Switch to dark theme").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    screenshot(page, output, "one-step-dark.png")
    page.get_by_role("button", name="Switch to light theme").click()
    page.reload()
    expect(page.get_by_role("link", name="Open batch review", exact=True)).to_be_visible(timeout=15_000)
    expect(page.get_by_role("region", name="Conversation", exact=True).get_by_text(GOAL, exact=True)).to_be_visible(
        timeout=15_000
    )
    review.click()
    expect(page.get_by_role("heading", name="Batch review", exact=True)).to_be_visible()
    page.get_by_role("button", name=re.compile(re.escape(seed["product_name"]))).click()
    expect(page.get_by_role("heading", name=seed["product_name"], exact=True)).to_be_visible()
    expect(page.get_by_text("Source evidence", exact=False).first).to_be_visible()
    assert posts == [FROM_FILE], f"Expected one upload and task submission, observed {posts}"
    assert not issues, f"Unexpected browser script errors: {issues}"

    page.goto(f"{base}/ai")
    expect(page.get_by_role("heading", name="AI workspace", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="Task history", exact=True).get_by_text(GOAL, exact=True)).to_be_visible()
    screenshot(page, output, "ai-workspace.png")
    page.set_viewport_size({"width": 900, "height": 940})
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(prompt).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    screenshot(page, output, "one-step-mobile.png")
    navigation = page.get_by_role("button", name="Open navigation")
    navigation.click()
    expect(page.get_by_role("navigation", name="Main navigation")).to_be_visible()
    page.keyboard.press("Escape")
    expect(navigation).to_be_focused()
    verify_catalog_composer(browser, page, base, seed, task_id, job_id, output)
    assert not issues, f"Unexpected browser script errors: {issues}"
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5180")
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--screenshots-dir", type=Path)
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    address = urlsplit(base)
    if address.scheme not in {"http", "https"} or address.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--base-url must address the disposable loopback workspace")
    seed_path = args.seed_file.resolve()
    local = Path(__file__).resolve().parents[2] / ".local"
    if not seed_path.is_relative_to(local) or seed_path.name != "seed.json":
        parser.error("use seed_web_demo.py to create the isolated workspace fixture under .local")
    seed = json.loads(seed_path.read_text(encoding="utf-8-sig"))
    workbook = Path(seed["workbook"]).resolve()
    if not seed["company_name"].endswith("(Demo)") or workbook.parent != seed_path.parent:
        parser.error("expected the synthetic demo company and its own generated workbook")

    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.is_file() else None)
        try:
            run(browser, base, seed, workbook, args.screenshots_dir)
        finally:
            browser.close()
    print("Chrome verified the isolated file import and text-only catalog paths.")


if __name__ == "__main__":
    main()
