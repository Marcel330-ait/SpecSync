"""Verify the private Gmail workflow in Chrome using synthetic provider responses."""

import argparse
import json
import os
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from secrets import token_urlsafe

import httpx
import sqlalchemy as sa
from browser_flow import endpoint, login
from communications_browser import ROOT, STYLE
from playwright.sync_api import expect, sync_playwright
from run import local_process, verify_benchmark_database, wait_for_http
from workshop_sourcing_browser import api

SUBJECT = "Gmail pilot jacket inquiry"
INQUIRY = "Can you find a utility jacket for 50 pcs?"
FOLLOW_UP = "Our budget is USD 15 per unit."
AGENT_SOURCE = "Fixture public utility jacket listing"
AGENT_URL = "https://example.org/wholesale/utility-jacket"


def gmail_fixture_source():
    return f"""
import base64
import os
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from specsync.agents import gmail_client

mailbox = 'pilot-owner@example.test'
message_id = 'gmail-test-msg-19'
follow_up_id = 'gmail-test-reply-20'
thread_id = 'gmail-fixture-thread'
label_id = 'Label_19'
fixture_image = BytesIO()
Image.new('RGB', (24, 16), (30, 65, 110)).save(fixture_image, format='PNG')
image_bytes = fixture_image.getvalue()
grant = gmail_client._Grant(
    gmail_client._DesktopClient('pilot-fixture.apps.googleusercontent.com', 'fixture-secret'),
    'fixture-refresh-token', mailbox,
)
grant.save(Path(os.environ['SPECSYNC_GMAIL_PILOT_DIRECTORY']))
follow_up_marker = Path(os.environ['SPECSYNC_GMAIL_PILOT_DIRECTORY']) / 'fixture-follow-up'

def message_metadata(in_follow_up):
    return {{
        'id': follow_up_id if in_follow_up else message_id,
        'threadId': thread_id,
        'labelIds': ['INBOX'] if in_follow_up else [label_id, 'INBOX'],
        'internalDate': '1764001000000' if in_follow_up else '1764000000000',
        'payload': {{'headers': [
            {{'name': 'From', 'value': 'Test Buyer <buyer@example.test>'}},
            {{'name': 'Subject', 'value': 'Re: ' + {SUBJECT!r} if in_follow_up else {SUBJECT!r}}},
        ]}},
    }}

def fixture_request(_client, url, *, form=None, access_token=None, **_options):
    if url == gmail_client._TOKEN:
        assert form['refresh_token'] == 'fixture-refresh-token'
        return {{'access_token': 'fixture-access-token', 'token_type': 'Bearer', 'scope': gmail_client.READONLY_SCOPE}}
    address = urlsplit(url)
    assert address.hostname == 'gmail.googleapis.com' and access_token == 'fixture-access-token'
    root = '/gmail/v1/users/me'
    if address.path == root + '/profile':
        return {{'emailAddress': mailbox}}
    if address.path == root + '/labels':
        return {{'labels': [{{'id': label_id, 'name': gmail_client.PILOT_LABEL, 'type': 'user'}}]}}
    if address.path == root + '/messages':
        assert parse_qs(address.query)['labelIds'] == [label_id]
        return {{'messages': [{{'id': message_id, 'threadId': thread_id}}]}}
    if address.path == root + '/threads/' + thread_id:
        entries = [message_metadata(False)]
        if follow_up_marker.exists():
            entries.append(message_metadata(True))
        return {{'id': thread_id, 'messages': entries}}
    if address.path == root + '/messages/' + message_id:
        text = {INQUIRY!r}.encode()
        message = message_metadata(False)
        message['payload'].update(mimeType='multipart/mixed', parts=[
            {{'partId': '0', 'mimeType': 'text/plain',
              'body': {{'data': base64.urlsafe_b64encode(text).decode(), 'size': len(text)}}}},
            {{'partId': '1', 'mimeType': 'image/png', 'filename': 'reference.png',
              'body': {{'attachmentId': 'image-1', 'size': len(image_bytes)}}}},
        ])
        return message
    if address.path == root + '/messages/' + follow_up_id and follow_up_marker.exists():
        message = message_metadata(True)
        text = {FOLLOW_UP!r}.encode()
        message['payload'].update(mimeType='text/plain',
            body={{'data': base64.urlsafe_b64encode(text).decode(), 'size': len(text)}})
        return message
    if address.path == root + '/messages/' + message_id + '/attachments/image-1':
        return {{'data': base64.urlsafe_b64encode(image_bytes).decode(), 'size': len(image_bytes)}}
    raise AssertionError('Unexpected request in isolated Gmail provider fixture')

gmail_client._Transport.request = fixture_request
"""


def web_agent_worker_source():
    return f"""
import json
from uuid import uuid4

from specsync.agents import public_agent_search

def fixture_public_download(query, model, key):
    assert query.startswith('utility jacket') and '@' not in query and 'https://' not in query
    assert key == 'fixture-public-agent-key'
    return json.dumps({{
        'id': f'resp_browser_fixture_{{uuid4().hex}}', 'model': model, 'status': 'completed',
        'output': [
            {{'type': 'web_search_call', 'status': 'completed', 'action': {{'type': 'search'}}}},
            {{'type': 'message', 'role': 'assistant', 'status': 'completed', 'content': [
                {{'type': 'output_text', 'text': 'Fixture product search completed.', 'annotations': [
                    {{'type': 'url_citation', 'title': {AGENT_SOURCE!r}, 'url': {AGENT_URL!r}}}
                ]}}
            ]}},
        ],
        'usage': {{'input_tokens': 60, 'output_tokens': 30}},
    }}).encode()

public_agent_search._download = fixture_public_download
"""


def verify_browser(browser, base, seed, output, *, agent_web=False):
    owner = browser.new_page(viewport={"width": 1440, "height": 1000})
    reference_requests = []
    owner.on(
        "request",
        lambda request: reference_requests.append(request.url) if "/reference-images/" in request.url else None,
    )
    login(owner, base, seed, "owner", "/communications")
    sync = owner.get_by_role("button", name="Sync Gmail", exact=True)
    expect(sync).to_be_enabled()
    expect(owner.get_by_text("Automatic sync is enabled.", exact=True)).to_be_visible()
    expect(owner.get_by_text(SUBJECT, exact=True)).to_be_visible(timeout=30_000)
    expect(owner.get_by_text(INQUIRY, exact=True)).to_be_visible()
    sync.click()
    expect(owner.get_by_text("0 messages imported. 1 duplicate. 0 skipped.", exact=True)).to_be_visible()
    expect(owner.get_by_text("Connected · Read-only", exact=True)).to_be_visible()
    threads = api(owner, base, "/conversations")
    assert len(threads) == 1
    conversation_id = threads[0]["conversation_id"]
    path = f"/conversations/{conversation_id}/messages"
    (message,) = api(owner, base, path)
    assert message["direction"] == "inbound" and message["task_id"] is None

    expect(owner.get_by_text("1 attachment", exact=True)).to_be_visible()
    assert reference_requests == []
    owner.get_by_text("1 attachment", exact=True).click()
    expect(owner.get_by_role("button", name="View reference image", exact=True)).to_be_visible()
    assert reference_requests == []
    owner.get_by_role("button", name="View reference image", exact=True).click()
    expect(owner.get_by_role("img", name="Gmail reference image", exact=True)).to_have_js_property("naturalWidth", 24)
    assert len(reference_requests) == 1

    public = owner.get_by_role("region", name="Agent sourcing", exact=True)
    clarification = public.get_by_role("region", name="Budget clarification draft", exact=True)
    expect(clarification).to_contain_text("Awaiting review", timeout=30_000)
    expect(clarification).to_contain_text("maximum price per unit")
    catalog = public.get_by_role("region", name="Catalog matches", exact=True)
    expect(catalog).to_contain_text("No matching products in your catalog.")
    initial_view = api(owner, base, f"/wishes/{message['wish_id']}/public-sourcing")
    initial_task_id = initial_view["agent_task_id"]
    assert initial_view["latest"]["catalog_checked"] is True
    assert initial_view["latest"]["query"] == "utility jacket"
    if agent_web:
        web_sources = public.get_by_role("region", name="Agent web sources", exact=True)
        expect(web_sources.get_by_role("link", name=AGENT_SOURCE, exact=True)).to_have_attribute("href", AGENT_URL)
        expect(clarification).to_contain_text(AGENT_URL)
        assert initial_view["latest"]["agent_search"]["web_search_calls"] == 1
    else:
        expect(public).to_contain_text("Web search was unavailable for this request.")
        assert initial_view["latest"]["web_search_state"] == "unavailable"
    owner.screenshot(path=output / "agent-web-clarification.png", full_page=True)

    # The open page must notice an unlabelled Gmail reply without refreshing or clicking Sync.
    (output / "fixture" / "fixture-follow-up").touch()
    expect(owner.get_by_text(FOLLOW_UP, exact=True)).to_be_visible(timeout=30_000)
    reply = public.get_by_role("region", name="Customer reply draft", exact=True)
    expect(reply).to_contain_text("Awaiting review", timeout=30_000)
    incoming, original = api(owner, base, path)
    assert incoming["body_text"] == FOLLOW_UP and original["message_id"] == message["message_id"]
    assert incoming["direction"] == original["direction"] == "inbound"
    follow_up_path = f"/wishes/{incoming['wish_id']}/public-sourcing"
    follow_up = api(owner, base, follow_up_path)
    assert follow_up["agent_task_id"] != initial_task_id
    assert follow_up["latest"]["query"] == "utility jacket"
    assert follow_up["latest"]["budget"] == {"max_unit_price": "15", "currency": "USD"}
    if agent_web:
        expect(reply).to_contain_text(AGENT_URL)
    expect(reply).to_contain_text("Gmail is connected in read-only mode.")
    expect(public.get_by_role("button", name="Send", exact=True)).to_have_count(0)
    owner.screenshot(path=output / "gmail-follow-up-draft.png", full_page=True)

    public.get_by_label("Product description or style code", exact=True).fill(STYLE)
    public.get_by_role("button", name="Find products with Agent", exact=True).click()
    product = catalog.get_by_role("link", name=STYLE, exact=True)
    expect(product).to_be_visible(timeout=30_000)
    expect(product).to_have_attribute("href", f"/products/{seed['catalog_product_id']}")
    expect(reply).to_contain_text(STYLE)
    status = public.get_by_role("region", name="Agent sourcing progress", exact=True)
    expect(status.get_by_role("link", name="Open sourcing in Agent workshop", exact=True)).to_be_visible()
    local_match = api(owner, base, follow_up_path)
    task = api(owner, base, f"/agent/tasks/{local_match['agent_task_id']}")
    assert task["status"] == "succeeded" and task["execution_engine"] == "langgraph"
    assert local_match["latest"]["agent_search"] is None
    assert local_match["latest"]["web_search_state"] == "not_needed"
    assert task["result"]["customer_reply_status"] == "pending_review"
    expect(public.get_by_role("region", name="Agent web sources", exact=True)).to_have_count(0)
    expect(owner.get_by_role("button", name="Start sourcing", exact=True)).to_have_count(0)
    owner.reload()
    expect(product).to_be_visible(timeout=30_000)
    expect(reply).to_contain_text(STYLE)
    owner.screenshot(path=output / "gmail-catalog-draft.png", full_page=True)

    public.get_by_label("Product description or style code", exact=True).fill("utility jacket")
    public.get_by_text("Manual research tools", exact=True).click()
    public.get_by_text("Add a public source", exact=True).click()
    public.get_by_label("Source title", exact=True).fill("Utility jacket")
    public.get_by_label("Source link (HTTPS)", exact=True).fill("https://example.com/products/jacket")
    public.get_by_label("Source notes (optional)", exact=True).fill("White size S only, before tax")
    public.get_by_label("Observed unit price (optional)", exact=True).fill("12.50")
    public.get_by_label("Source currency", exact=True).fill("USD")
    public.get_by_role("button", name="Record public source", exact=True).click()
    recorded = public.get_by_role("region", name="Recorded public sources", exact=True)
    expect(recorded).to_contain_text("White size S only, before tax")

    expect(reply).to_contain_text("Awaiting review")
    expect(reply).to_contain_text("https://example.com/products/jacket")
    expect(recorded).to_contain_text("Within budget")
    expect(recorded).to_contain_text("White size S only, before tax")
    expect(public.get_by_role("button", name="Send", exact=True)).to_have_count(0)

    public.get_by_label("Source title", exact=True).fill("Jacket starting price")
    public.get_by_label("Source link (HTTPS)", exact=True).fill("https://example.com/products/starting-price")
    public.get_by_label("Observed unit price (optional)", exact=True).fill("9.00")
    public.get_by_label("Source currency", exact=True).fill("USD")
    public.get_by_label("Price type", exact=True).select_option("starting_at")
    public.get_by_role("button", name="Record public source", exact=True).click()
    expect(recorded).to_contain_text("From USD 9.00 per unit")
    expect(reply).not_to_contain_text("https://example.com/products/starting-price")

    staff = browser.new_page()
    login(staff, base, seed, "employee", "/communications")
    assert api(staff, base, "/conversations") == []
    assert endpoint(staff, base, path).status == 404
    expect(staff.get_by_role("button", name="Sync Gmail", exact=True)).to_have_count(0)
    return {
        "provider": "synthetic Gmail response",
        "imported_messages": 2,
        "automatic_unlabelled_follow_up": True,
        "catalog_match_before_web": True,
        "deduplicated": True,
        "task_engine": task["execution_engine"],
        "reply_status": task["result"]["customer_reply_status"],
        "image_preview_on_demand": True,
        "public_budget_clarification": True,
        "public_budget_follow_up": True,
        "agent_web_sourcing_with_fixture": agent_web,
        "employee_thread_http": 404,
        "external_messages_sent": 0,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed-file", type=Path, required=True)
    parser.add_argument("--chrome-path", type=Path, required=True)
    parser.add_argument("--api-port", type=int, default=18197)
    parser.add_argument("--web-port", type=int, default=5216)
    parser.add_argument("--agent-web", action="store_true")
    args = parser.parse_args()
    args.source_root = ROOT
    output, seed_path = args.output.resolve(), args.seed_file.resolve()
    assert output.is_relative_to(ROOT / ".local") and seed_path.is_relative_to(ROOT / ".local")
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    assert seed["company_name"].endswith("(Demo)")
    url = sa.engine.make_url(os.environ["DATABASE_URL"])
    assert url.host == "127.0.0.1" and url.database.startswith("specsync_benchmark_web_demo_gmail_")
    output.mkdir(exist_ok=False)
    engine = sa.create_engine(url, hide_parameters=True)
    postgres = verify_benchmark_database(engine)
    with engine.begin() as db:
        assert not db.execute(sa.text("SELECT EXISTS (SELECT 1 FROM channel_messages)")).scalar_one()
        owner_id = db.execute(
            sa.text("SELECT user_id FROM app_users WHERE auth_subject = :name"), {"name": seed["owner"]["username"]}
        ).scalar_one()
        product_id = db.execute(
            sa.text("INSERT INTO products (company_id, name) VALUES (:company, :style) RETURNING product_id"),
            {"company": seed["company_id"], "style": STYLE},
        ).scalar_one()
        seed["catalog_product_id"] = str(product_id)
    engine.dispose()
    api_base = f"http://127.0.0.1:{args.api_port}"
    base = f"http://127.0.0.1:{args.web_port}"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            ("SPECSYNC_AGENT_", "OPENAI_", "DASHSCOPE_", "SPECSYNC_BRAVE_SEARCH_", "SPECSYNC_PUBLIC_SOURCING_OPENAI_")
        )
    }
    env.update(
        SPECSYNC_AGENT_PROVIDER="disabled",
        SPECSYNC_AGENT_AUTO_FAILOVER="disabled",
        SPECSYNC_LOCAL_PILOT="0",
        SPECSYNC_VISION_PROVIDER="disabled",
        SPECSYNC_STORAGE_DIR=str(output / "objects"),
        SPECSYNC_JWT_SECRET=token_urlsafe(32),
        SPECSYNC_API_ORIGIN=api_base,
        SPECSYNC_GMAIL_PILOT_DIRECTORY=str(output / "fixture"),
        SPECSYNC_GMAIL_PILOT_COMPANY_ID=seed["company_id"],
        SPECSYNC_GMAIL_PILOT_OWNER_ID=str(owner_id),
        SPECSYNC_GMAIL_AUTO_POLL="1",
        SPECSYNC_GMAIL_AUTO_SOURCING="1",
    )
    if args.agent_web:
        env["SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY"] = "fixture-public-agent-key"
        env["SPECSYNC_PUBLIC_SOURCING_OPENAI_MODEL"] = "fixture-web-model"
    run_browser(args, output, env, base, api_base, seed, postgres)


def run_browser(args, output, env, base, api_base, seed, postgres):
    with ExitStack() as stack:
        fixture = gmail_fixture_source()
        api = fixture + (
            "\nimport uvicorn\n"
            f"uvicorn.run('specsync.main:app', host='127.0.0.1', port={args.api_port}, access_log=False)"
        )
        server = stack.enter_context(local_process(args, env, output, "api.log", "-c", api))
        with httpx.Client(base_url=api_base, trust_env=False) as client:
            wait_for_http(client, server)
        worker = (
            fixture
            + (web_agent_worker_source() if args.agent_web else "")
            + """
from specsync import worker
from specsync.agents import gmail_polling
gmail_polling._POLL_SECONDS = 1
raise SystemExit(worker.main())
"""
        )
        stack.enter_context(local_process(args, env, output, "worker.log", "-c", worker))
        log = stack.enter_context((output / "web.log").open("wb"))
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
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        stack.callback(vite.terminate)
        with httpx.Client(base_url=base, trust_env=False) as client:
            wait_for_http(client, vite)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=args.chrome_path)
            try:
                result = verify_browser(browser, base, seed, output, agent_web=args.agent_web)
            finally:
                browser.close()
    result.update(postgres=postgres, passed=True)
    (output / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
