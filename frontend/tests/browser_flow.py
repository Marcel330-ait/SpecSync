"""Exercise the installed frontend against a disposable live SpecSync workspace."""

import argparse
import json
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont
from playwright.sync_api import expect, sync_playwright

API = "/api/v1"


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:5173")
    parser.add_argument("--screenshots-dir", type=Path)
    parser.add_argument("--chrome-path", type=Path)
    parser.add_argument("--worker-log", type=Path)
    parser.add_argument("--api-log", type=Path)
    parser.add_argument("--exercise-worker-retry", action="store_true")
    parser.add_argument(
        "--retry-gate", type=Path, help="Wait for this file after the original fails, before requesting retry"
    )
    args = parser.parse_args()
    address = urlsplit(args.base_url)
    if address.scheme not in {"http", "https"} or address.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--base-url must address the disposable loopback workspace")
    return args


def readable_png(path):
    latin_font = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/arial.ttf"
    font = ImageFont.truetype(str(latin_font), 51) if latin_font.is_file() else ImageFont.load_default(size=51)
    with Image.new("L", (1150, 430), color=255) as image:
        draw = ImageDraw.Draw(image)
        for index, line in enumerate(("Product: Browser OCR Retry Sample", "Supplier Code: QA-204", "Color: Navy")):
            draw.text((60, 30 + index * 107), line, fill=0, font=font)
        image.save(path, format="PNG")


def login(page, base, seed, role, destination, screenshots=None):
    page.goto(f"{base}{destination}")
    expect(page).to_have_title("SpecSync")
    expect(page.get_by_role("heading", name="SpecSync", exact=True)).to_be_visible()
    expect(page.get_by_role("img", name="SpecSync", exact=True)).to_have_js_property("naturalWidth", 982)
    screenshot(page, screenshots, "00-sign-in.png")
    credentials = seed[role]
    page.get_by_label("Company ID").fill(seed["company_id"])
    page.get_by_label("Username").fill(credentials["username"])
    page.get_by_label("Password").fill(credentials["password"])
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.get_by_role("navigation", name="Main navigation")).to_be_visible(timeout=20000)
    expect(page.locator(".sidebar-profile")).to_contain_text(role.capitalize())


def auth_headers(page):
    token = page.evaluate("() => sessionStorage.getItem('specsync.session')")
    assert isinstance(token, str) and token, "Expected an active authenticated browser session"
    return {"Authorization": f"Bearer {token}"}


def endpoint(page, base, path, *, method="GET", body=None):
    headers = auth_headers(page)
    if method != "GET":
        headers["Idempotency-Key"] = str(uuid4())
    return page.request.fetch(
        f"{base}{API}{path}",
        method=method,
        headers=headers,
        data=body if method != "GET" else None,
    )


def api_failure(page, base, path, status, code, body=None):
    response = endpoint(page, base, path, method="POST", body=body)
    assert response.status == status and response.json().get("code") == code, (
        f"Unexpected authorization result for {path}: HTTP {response.status}"
    )


def screenshot(page, output, name, *, full_page=True):
    if output:
        output.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=output / name, full_page=full_page, animations="disabled")


def by_api_response(response, path, method, status):
    return (
        urlsplit(response.url).path == f"{API}{path}"
        and response.request.method == method
        and response.status == status
    )


def watch_page(page, expected_errors, issues):
    page.on("pageerror", lambda error: issues.append(f"Script exception: {type(error).__name__}"))

    def console(message):
        if message.type != "error":
            return
        origin = urlsplit(message.location.get("url", "")).path
        # The intentionally lost upload reply is the only allowed request error.
        if origin == f"{API}/imports" and "ERR_FAILED" in message.text and not expected_errors:
            expected_errors.append(origin)
        else:
            issues.append(f"Unexpected browser console error at {origin or '(inline)'}")

    page.on("console", console)


def upload_with_replay(page, seed, fixture, second):
    replies = []

    def record(packet):
        if urlsplit(packet.url).path == f"{API}/imports" and packet.request.method == "POST":
            replies.append(packet)

    page.on("response", record)
    # Let Chromium deliver the actual multipart body; lose the first acknowledgment at the fetch boundary.
    page.evaluate("""() => {
      const fetch = window.fetch.bind(window);
      let dropOne = true;
      window.fetch = async (...args) => {
        const response = await fetch(...args);
        if (dropOne && args[0] === '/api/v1/imports' && args[1]?.method === 'POST' && response.status === 202) {
          dropOne = false;
          throw new TypeError('Synthetic lost accepted reply');
        }
        return response;
      };
    }""")
    expect(page.get_by_role("heading", name="Import workspace", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Upload originals")).to_be_visible()
    supplier = page.get_by_label("Supplier for newly added files")
    expect(supplier.locator(f"option[value='{seed['supplier_id']}']")).to_have_count(1, timeout=10000)
    supplier.select_option(seed["supplier_id"])
    page.locator("input[type='file']").set_input_files([fixture, second])
    page.get_by_role("button", name="Upload 2 files", exact=True).click()
    retry = page.get_by_role("button", name="Retry upload")
    expect(retry).to_be_enabled()
    assert len(replies) == 2 and all(reply.status == 202 for reply in replies), (
        f"Expected two accepted original uploads, got statuses {[reply.status for reply in replies]}"
    )
    first, second_packet = replies
    first_job = first.json()
    second_job = second_packet.json()
    replay_key = first.request.header_value("Idempotency-Key")
    assert replay_key, "Initial upload had no replay key"
    with page.expect_response(lambda packet: by_api_response(packet, "/imports", "POST", 202)) as replayed:
        retry.click()
    page.remove_listener("response", record)
    assert replayed.value.request.header_value("Idempotency-Key") == replay_key, "The UI replaced the upload replay key"
    assert replayed.value.json() == first_job, "Upload replay produced a new job or original"
    assert second_job["job_id"] != first_job["job_id"], "Multi-file upload did not create separate jobs"
    expect(page.get_by_role("button", name="Retry upload")).to_have_count(0)
    return first_job, second_job, first.headers.get("x-trace-id")


def retry_saved_original(page, base, job, gate):
    job_id = job["job_id"]
    page.goto(f"{base}/imports/{job_id}")
    retry = page.get_by_role("button", name="Retry saved original")
    expect(retry).to_be_visible(timeout=45000)
    state = endpoint(page, base, f"/imports/{job_id}").json()
    assert state["status"] == "failed" and state["error_code"] == "vision_unavailable" and state["can_retry"]
    print("Worker-failure checkpoint reached. The saved original is eligible for retry.", flush=True)
    if gate:
        deadline = time.monotonic() + 180
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.25)
        assert gate.exists(), "Timed out waiting for the OCR-enabled worker"
    with page.expect_response(
        lambda packet: by_api_response(packet, f"/imports/{job_id}/retry", "POST", 202)
    ) as accepted:
        retry.click()
    assert accepted.value.json() == {**job, "status": "pending"}, "Retry did not reuse the original job and file"
    if gate:
        expect(page.get_by_role("link", name="Open batch review")).to_be_visible(timeout=45000)
        completed = endpoint(page, base, f"/imports/{job_id}").json()
        assert completed["file_id"] == job["file_id"] and completed["succeeded_items"] >= 1
        print("OCR worker recovered the same saved original through the browser retry action.", flush=True)
    else:
        print("Worker failure and authorized same-original retry verified.", flush=True)


def mobile_fit(page):
    original = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.get_by_role("heading", name="Batch review", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (
        "Batch review overflows mobile viewport"
    )
    menu = page.get_by_role("button", name="Open navigation")
    expect(menu).to_be_visible()
    menu.click()
    expect(page.get_by_role("navigation", name="Main navigation")).to_be_visible()
    page.locator(".sidebar").get_by_role("button", name="Close navigation").click()
    if original:
        page.set_viewport_size(original)


def exercise_review_split(page, preview, screenshots=None):
    separator = page.get_by_role("separator", name="Resize batch review")
    grid = page.locator(".specsync-review-split .specsync-split-grid")
    shield = grid.locator(".specsync-split-shield")
    reopen = page.get_by_role("button", name="Reopen original preview", exact=True)
    left = grid.locator(".specsync-split-primary").bounding_box()
    right = grid.locator(".specsync-split-secondary").bounding_box()
    assert left and right and abs(left["width"] - right["width"]) <= 1, "The default split is not 50/50"

    def drag_to(percent):
        separator.scroll_into_view_if_needed()
        bounds = grid.bounding_box()
        handle = separator.bounding_box()
        assert bounds and handle
        y = min(max(24, handle["y"] + handle["height"] / 2), page.viewport_size["height"] - 24)
        page.mouse.move(handle["x"] + handle["width"] / 2, y)
        page.mouse.down()
        expect(shield).to_be_visible()
        page.mouse.move(bounds["x"] + (bounds["width"] - handle["width"]) * percent / 100 + handle["width"] / 2, y)

    drag_to(65)
    expect(separator).to_have_attribute("aria-valuenow", "65")
    page.mouse.up()
    expect(shield).to_have_count(0)
    if screenshots:
        grid.evaluate("grid => window.scrollBy({ top: grid.getBoundingClientRect().top - 100, behavior: 'instant' })")
        screenshot(page, screenshots, "07b-resized-review.png", full_page=False)
    drag_to(74)
    page.keyboard.press("Escape")
    page.mouse.up()
    expect(separator).to_have_attribute("aria-valuenow", "65")
    expect(shield).to_have_count(0)

    drag_to(88)
    expect(preview).to_be_hidden()
    page.mouse.up()
    expect(reopen).to_be_focused()
    reopen.click()
    expect(preview).to_be_visible()
    expect(separator).to_have_attribute("aria-valuenow", "65")
    separator.press("ArrowLeft")
    expect(separator).to_have_attribute("aria-valuenow", "63")
    separator.press("End")
    expect(preview).to_be_hidden()
    page.get_by_role("button", name="Preview original", exact=True).click()
    expect(preview).to_be_visible()
    expect(separator).to_have_attribute("aria-valuenow", "63")

    page.reload()
    page.get_by_role("button", name="View Product name in original", exact=True).click(timeout=16000)
    expect(separator).to_have_attribute("aria-valuenow", "63")
    separator.dblclick()
    expect(separator).to_have_attribute("aria-valuenow", "50")

    desktop = page.viewport_size
    page.set_viewport_size({"width": 390, "height": 844})
    expect(separator).to_be_hidden()
    expect(preview).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), (
        "Batch review with workbook preview overflows mobile viewport"
    )
    page.set_viewport_size(desktop)
    print("Resizable preview, drag cancellation, collapse and restore, keyboard and persisted ratio verified.")


def compare_workbook_original(page, product_name, screenshots=None, *, exercise_layout=False):
    page.get_by_role("button", name="View Product name in original", exact=True).click()
    preview = page.get_by_role("complementary", name="Original preview", exact=True)
    excerpt = preview.get_by_role("table", name="Original cell excerpt")
    expect(excerpt.locator('[data-selected="true"]')).to_contain_text(product_name, timeout=15000)
    if exercise_layout:
        exercise_review_split(page, preview, screenshots)
    if screenshots:
        screenshot(page, screenshots, "07-workbook-original.png")
    preview.get_by_role("button", name="Close original preview").click()
    expect(preview).to_have_count(0)


def assert_logs(job_id, trace_id, args):
    if args.worker_log:
        events = args.worker_log.read_text(encoding="utf-8", errors="replace").splitlines()
        assert any(job_id in line and "import.discovery_completed" in line for line in events), (
            "Worker completion missing from logs"
        )
    if args.api_log:
        events = args.api_log.read_text(encoding="utf-8", errors="replace").splitlines()
        assert trace_id and any(trace_id in line and "http_request" in line for line in events), (
            "Upload trace missing from API logs"
        )


def run(browser, seed, args, temporary):
    base = args.base_url.rstrip("/")
    workbook = Path(seed["workbook"])
    secondary = temporary / ("OCR retry fixture.png" if args.exercise_worker_retry else "Secondary import.csv")
    if args.exercise_worker_retry:
        readable_png(secondary)
    else:
        secondary.write_text("name,color_label\nBrowser secondary item,Gray\n", encoding="utf-8")
    issues = []
    expected_errors = []
    employee_context = browser.new_context(viewport={"width": 1400, "height": 1000}, color_scheme="dark")
    owner_context = browser.new_context(viewport={"width": 1400, "height": 1000}, color_scheme="dark")
    employee = employee_context.new_page()
    owner = owner_context.new_page()
    for page in (employee, owner):
        watch_page(page, expected_errors, issues)
    login(employee, base, seed, "employee", "/imports", args.screenshots_dir)
    job, alternate, trace_id = upload_with_replay(employee, seed, workbook, secondary)
    screenshot(employee, args.screenshots_dir, "01-import-workspace.png")
    print("Authenticated multi-file upload and durable same-key replay verified.")
    if args.exercise_worker_retry:
        retry_saved_original(employee, base, alternate, args.retry_gate)

    job_id = job["job_id"]
    employee.goto(f"{base}/imports/{job_id}")
    review_link = employee.get_by_role("link", name="Open batch review")
    expect(review_link).to_be_visible(timeout=45000)
    with employee.expect_download() as original:
        employee.get_by_role("button", name="Download original").click()
    assert original.value.path().read_bytes() == workbook.read_bytes(), "Downloaded original differed from upload bytes"
    review_link.click()
    expect(employee.get_by_role("heading", name="Batch review", exact=True)).to_be_visible()
    draft = employee.get_by_role("button", name=re.compile(re.escape(seed["product_name"])))
    expect(draft).to_be_visible(timeout=16000)
    draft.click()
    expect(employee.get_by_role("heading", name=seed["product_name"], exact=True)).to_be_visible()
    expect(employee.get_by_text("Source evidence", exact=False).first).to_be_visible()
    expect(employee.get_by_text(seed["product_code"], exact=True).first).to_be_visible()
    screenshot(employee, args.screenshots_dir, "02-batch-review.png")
    compare_workbook_original(employee, seed["product_name"], args.screenshots_dir, exercise_layout=True)
    mobile_fit(employee)

    if seed.get("category_id"):
        employee.get_by_role("combobox", name="Category", exact=True).select_option(seed["category_id"])
    with employee.expect_response(lambda packet: by_api_response(packet, "/changesets", "POST", 201)) as proposal:
        employee.get_by_role("button", name="Submit for approval").click()
    created = proposal.value.json()
    change_id = created["change_set_id"]
    if seed.get("category_id"):
        assert any(
            operation["field_path"] == "category_id" and operation["new_value"] == seed["category_id"]
            for operation in created["operations"]
        ), "Selected category was omitted from the persisted proposal"
    expect(employee.get_by_role("heading", name=seed["product_name"], exact=True)).to_be_visible(timeout=15000)
    expect(employee.get_by_role("button", name="Approve change")).to_have_count(0)
    api_failure(employee, base, f"/changesets/{change_id}/approve", 403, "publish_forbidden", {"review_decisions": []})
    print("Draft, source evidence, original SHA-equivalent bytes, mobile layout and employee approval denial verified.")

    login(owner, base, seed, "owner", "/changes")
    owner.locator(f"a[href^='/changes/{change_id}']").first.click()
    expect(owner.get_by_role("heading", name="Field comparison")).to_be_visible()
    expect(owner.get_by_role("button", name="Approve change")).to_be_visible()
    name_row = owner.get_by_role("row").filter(has=owner.get_by_role("rowheader", name="Product name", exact=True))
    name_row.locator("summary").filter(has_text=re.compile(r"^\d+ cited claims?$")).click()
    compare_workbook_original(owner, seed["product_name"])
    screenshot(owner, args.screenshots_dir, "03-change-review.png")
    with owner.expect_response(lambda packet: by_api_response(packet, f"/changesets/{change_id}/approve", "POST", 200)):
        owner.get_by_role("button", name="Approve change").click()
    expect(owner.get_by_role("button", name="Publish to catalog")).to_be_visible()
    api_failure(employee, base, f"/changesets/{change_id}/publish", 403, "publish_forbidden")
    with owner.expect_response(
        lambda packet: by_api_response(packet, f"/changesets/{change_id}/publish", "POST", 200)
    ) as publish:
        owner.get_by_role("button", name="Publish to catalog").click()
    published = publish.value.json()
    expect(
        owner.get_by_text(f"Published catalog revision {published['new_product_revision']}", exact=False)
    ).to_be_visible()

    owner.reload()
    history = owner.get_by_role("link", name="Product version history")
    expect(history).to_be_visible(timeout=18000)
    history.click()
    expect(owner.get_by_role("heading", name="Version history", exact=True)).to_be_visible(timeout=18000)
    assert f"/products/{published['product_id']}" in owner.url, "History link did not open the published product"
    expect(owner.get_by_text(f"Revision {published['new_product_revision']}", exact=True).first).to_be_visible()
    screenshot(owner, args.screenshots_dir, "04-catalog-version.png")
    original_action = owner.get_by_role("button", name=f"Preview {workbook.name}", exact=True)
    original_action.click()
    original = owner.get_by_role("complementary", name="Original preview", exact=True)
    expect(original.get_by_role("table", name="Original cell excerpt")).to_contain_text(seed["product_name"])
    expect(original.get_by_role("region", name="Embedded images")).to_be_visible()
    screenshot(owner, args.screenshots_dir, "04b-product-original.png")
    original.get_by_role("button", name="Close original preview", exact=True).click()
    expect(original_action).to_be_focused()

    owner.goto(f"{base}/")
    expect(owner.get_by_role("heading", name="Recent changes", exact=True)).to_be_visible()
    expect(owner.get_by_text("Total products", exact=True)).to_be_visible()
    screenshot(owner, args.screenshots_dir, "05-overview.png")

    owner.get_by_role("link", name="Product catalog", exact=True).click()
    expect(owner.get_by_role("heading", name="Product catalog", exact=True)).to_be_visible()
    expect(owner.get_by_role("link", name=re.compile(re.escape(seed["product_name"])))).to_be_visible()
    screenshot(owner, args.screenshots_dir, "06-product-catalog.png")

    owner.get_by_role("link", name="Suppliers", exact=True).click()
    expect(owner.get_by_role("heading", name="Supplier directory", exact=True)).to_be_visible()
    owner.get_by_role("link", name=seed["supplier_name"], exact=True).click()
    expect(owner.get_by_role("heading", name=seed["supplier_name"], exact=True)).to_be_visible()
    imports = owner.get_by_role("region", name="Related imports", exact=True)
    products = owner.get_by_role("region", name="Related products", exact=True)
    expect(imports.get_by_text(workbook.name, exact=True)).to_be_visible()
    expect(products.get_by_role("link", name=re.compile(re.escape(seed["product_name"])))).to_be_visible()
    screenshot(owner, args.screenshots_dir, "08-suppliers.png")
    assert_logs(job_id, trace_id, args)
    assert not issues, "; ".join(issues)
    print("Approval, publication, history, overview metrics and supplier relationships verified.")


def main():
    args = arguments()
    seed = json.loads(args.seed_file.read_text(encoding="utf-8-sig"))
    default_chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    executable = args.chrome_path or (default_chrome if default_chrome.is_file() else None)
    with tempfile.TemporaryDirectory(prefix="specsync-browser-") as directory:
        temporary = Path(directory)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                executable_path=str(executable) if executable else None,
                downloads_path=temporary / "downloads",
                headless=True,
            )
            try:
                run(browser, seed, args, temporary)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
