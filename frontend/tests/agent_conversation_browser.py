"""Verify transcript scrolling in Chromium using synthetic API responses."""

import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

TASK_ID = "00000000-0000-4000-8000-000000000100"
STARTED = "2026-11-18T11:00:00Z"


def execution(index):
    timestamp = f"2026-11-18T11:00:{index:02d}Z"
    return {
        "execution_id": str(UUID(int=index + 1)),
        "role": "document",
        "step": "review_file",
        "attempt": index + 1,
        "status": "succeeded",
        "error_code": None,
        "started_at": timestamp,
        "finished_at": timestamp,
        "trace": [],
    }


def verify(page, base):
    executions = [execution(index) for index in range(25)]
    task = {
        "task_id": TASK_ID,
        "kind": "product_ingestion",
        "goal": "Review the supplier file",
        "status": "running",
        "execution_engine": "langgraph",
        "current_step": "document",
        "source_file_ids": [],
        "result": None,
        "error_code": None,
        "created_at": STARTED,
        "updated_at": STARTED,
        "finished_at": None,
        "deadline_at": None,
        "budget": {
            "steps_used": len(executions),
            "model_calls_used": 0,
            "tool_calls_used": 0,
            "tokens_used": 0,
            "cost_micros_used": 0,
        },
        "executions": executions,
    }

    def respond(route):
        path = urlsplit(route.request.url).path.removeprefix("/api/v1")
        if path == "/me":
            payload = {
                "user_id": str(UUID(int=1)),
                "company_id": str(UUID(int=2)),
                "role": "owner",
                "display_name": "Browser test",
                "company_name": "Review fixture",
            }
        elif path == "/auth/local-session":
            payload = {"access_token": "frontend-interaction-fixture"}
        elif path == f"/agent/tasks/{TASK_ID}":
            payload = task
        else:
            payload = {"items": [], "next_cursor": None}
        route.fulfill(json=payload)

    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/api/v1/**", respond)
    page.add_init_script("sessionStorage.setItem('specsync.session', 'frontend-interaction-fixture');")
    page.goto(f"{base}/ai/{TASK_ID}")
    transcript = page.get_by_role("region", name="Conversation", exact=True)
    latest = page.get_by_role("button", name="Jump to latest", exact=True)
    refresh = page.get_by_role("button", name="Refresh task", exact=True)
    unread = page.get_by_text("1 unread update", exact=True)
    expect(transcript).to_be_visible()

    def distance():
        return transcript.evaluate("el => el.scrollHeight - el.clientHeight - el.scrollTop")

    def reading_position():
        return transcript.evaluate("""el => {
          const row = [...el.querySelectorAll('li')].find(item => item.offsetTop + item.offsetHeight > el.scrollTop);
          return [row.dataset.conversationId, row.offsetTop - el.scrollTop];
        }""")

    assert distance() <= 1
    reading_top = transcript.evaluate("el => { el.scrollTop -= 20; return el.scrollTop; }")
    transcript.evaluate("el => el.dispatchEvent(new Event('scroll'))")
    executions.append(execution(25))
    refresh.click()
    expect(unread).to_be_visible()
    assert abs(transcript.evaluate("el => el.scrollTop") - reading_top) <= 1
    transcript.evaluate("el => { el.scrollTop -= 160; }")
    expect(latest).to_be_visible()
    anchor = reading_position()
    executions.pop(0)
    executions.append(execution(26))
    refresh.click()
    expect(page.get_by_text("2 unread updates", exact=True)).to_be_visible()
    assert reading_position() == anchor
    latest.click()
    expect(latest).not_to_be_visible()
    expect(unread).not_to_be_visible()
    assert distance() <= 1

    transcript.evaluate("el => { el.scrollTop -= 180; }")
    expect(latest).to_be_visible()
    transcript.evaluate("el => { el.scrollTop = el.scrollHeight - el.clientHeight - 40; }")
    expect(latest).not_to_be_visible()
    executions.append(execution(27))
    refresh.click()
    expect(transcript.locator("li")).to_have_count(len(executions) + 2)
    assert distance() <= 1
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:5182")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    address = urlsplit(base)
    if address.scheme not in {"http", "https"} or address.hostname not in {"127.0.0.1", "localhost", "::1"}:
        parser.error("--base-url must address a local frontend")
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=str(chrome) if chrome.is_file() else None)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 960}, reduced_motion="reduce")
            verify(page, base)
        finally:
            browser.close()
    print("Conversation scrolling, unread updates, and resuming history follow verified in Chromium.")


if __name__ == "__main__":
    main()
