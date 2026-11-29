"""Verify the Gmail pilot's budget rounds and public evidence persistence."""

from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from specsync.agents import public_agent_search, public_sourcing
from specsync.agents.business_models import ChannelMessage, SupplierInquiry, WishRequest
from specsync.agents.public_search import SearchHit
from specsync.models import AgentTask, IdempotencyRecord, Product, ProductVariant, Supplier, SupplierIdentifier
from sqlalchemy import select
from test_agent_sourcing import read, run_to_state, write
from test_gmail_pilot import GMAIL_MESSAGE, SYNC, gmail_transport

pytestmark = pytest.mark.usefixtures(gmail_transport.__name__)


def _public_inquiry(client, seed):
    sync = write(client, seed.owner, SYNC, {}, 200)
    [message] = read(client, seed.owner, f"/conversations/{sync['latest_conversation_id']}/messages")
    return f"/wishes/{message['wish_id']}/public-sourcing"


def test_public_sources_budget_clarification_and_followup(client, db_factory, seed):
    path = _public_inquiry(client, seed)
    assert read(client, seed.owner, path)["latest"] is None
    sources = [
        {
            "title": "Jacket within target",
            "url": "https://public.example.com/a",
            "reference_unit_price": "14.5",
            "currency": "USD",
            "description": "Listed for navy only at this tier.",
        },
        {
            "title": "Jacket over target",
            "url": "https://public.example.com/b",
            "reference_unit_price": "18",
            "currency": "USD",
        },
        {
            "title": "Supplier in different currency",
            "url": "https://public.example.com/c",
            "reference_unit_price": "10",
            "currency": "EUR",
        },
        {"title": "Price on request", "url": "https://public.example.com/d"},
        {
            "title": "Starting price only",
            "url": "https://public.example.com/e",
            "reference_unit_price": "8",
            "currency": "USD",
            "price_basis": "starting_at",
        },
    ]
    data = {"query": "women's lined utility jacket", "mode": "manual", "sources": sources}
    initial = write(client, seed.owner, path, data, 200)
    assert initial["latest"]["stage"] == "awaiting_budget"
    assert "maximum price per unit" in initial["latest"]["draft"]
    assert "which currency" in initial["latest"]["draft"]
    assert "original brand or would consider a similar style" in initial["latest"]["draft"]
    assert {source["price_status"] for source in initial["latest"]["sources"]} == {"unconfirmed"}

    followup = write(
        client,
        seed.owner,
        path,
        {"query": data["query"], "mode": "manual", "budget": {"max_unit_price": "15", "currency": "USD"}},
        200,
    )
    assert followup == read(client, seed.owner, path)
    latest = followup["latest"]
    assert latest["stage"] == "reply_pending_review"
    assert [source["price_status"] for source in latest["sources"]] == [
        "within_budget",
        "above_budget",
        "unconfirmed",
        "unconfirmed",
        "unconfirmed",
    ]
    assert "USD 14.5 per unit (https://public.example.com/a)" in latest["draft"]
    assert "lead time need confirmation" in latest["draft"]
    assert sources[0]["description"] in latest["draft"]
    assert all(source["title"] not in latest["draft"] for source in sources[1:])
    with db_factory() as db:
        wish = db.scalar(select(WishRequest))
        assert len(wish.request_details["public_sourcing"]) == 2
        assert wish.request_details["source"] == "gmail_pilot"
        assert list(db.scalars(select(ChannelMessage.direction))) == ["inbound"]
        assert db.scalar(select(SupplierInquiry.inquiry_id)) is None
        assert db.scalar(select(AgentTask.task_id)) is None


def test_public_sourcing_private_scope_and_validation(client, seed, monkeypatch):
    path = _public_inquiry(client, seed)
    monkeypatch.setattr(public_sourcing, "public_search_configured", lambda: False)
    data = {"query": "utility jacket", "mode": "manual"}
    for actor in (seed.employee, seed.other):
        read(client, actor, path, 404)
        write(client, actor, path, data, 404)
    assert write(client, seed.owner, path, {**data, "mode": "search"}, 409)["code"] == "public_search_unconfigured"
    assert read(client, seed.owner, path)["latest"] is None
    write(client, seed.owner, path, {**data, "query": "buyer@example.test jacket"}, 422)
    write(client, seed.owner, path, {**data, "sources": [{"title": "Private", "url": "https://127.0.0.1/"}]}, 422)
    write(
        client,
        seed.owner,
        path,
        {
            **data,
            "sources": [
                {"title": "Missing currency", "url": "https://public.example.com/a", "reference_unit_price": "10"}
            ],
        },
        422,
    )
    assert write(client, seed.owner, path, data, 200)["latest"]["stage"] == "awaiting_budget"


def test_search_preview_is_transient_and_reviewed_sources_survive_followup(client, db_factory, seed, monkeypatch):
    path = _public_inquiry(client, seed)
    calls = []
    hit = SearchHit(title="Transient hit", url="https://public.example.com/preview", description="Unverified $10 offer")

    def search(query):
        calls.append(query)
        return (hit,)

    monkeypatch.setattr(public_sourcing, "public_search_configured", lambda: True)
    monkeypatch.setattr(public_sourcing, "search_public", search)
    data = {"query": "utility jacket", "mode": "search"}
    key = str(uuid4())
    first = write(client, seed.owner, path, data, 200, key=key)
    assert first["search_preview"][0]["url"] == hit.url
    assert first["search_preview"][0]["price_status"] == "unconfirmed"
    assert first["search_preview"][0]["reference_unit_price"] is None
    latest = read(client, seed.owner, path)
    assert latest["search_preview"] is None and latest["latest"]["sources"] == []
    assert write(client, seed.owner, path, data, 200, key=key) == latest
    assert calls == ["utility jacket"]

    reviewed = {
        "title": "Reviewed supplier A",
        "url": "https://public.example.com/product/a",
        "reference_unit_price": "14",
        "currency": "USD",
    }
    write(client, seed.owner, path, {**data, "mode": "manual", "sources": [reviewed]}, 200)
    next_round = write(client, seed.owner, path, {**data, "budget": {"max_unit_price": "15", "currency": "USD"}}, 200)
    assert next_round["latest"]["sources"][0]["price_status"] == "within_budget"
    assert next_round["latest"]["sources"][0]["url"] == reviewed["url"]
    assert calls == ["utility jacket", "utility jacket"]
    with db_factory() as db:
        requests = db.scalars(select(WishRequest.request_details)).all()
        receipts = db.scalars(select(IdempotencyRecord.response_payload)).all()
        assert hit.url not in str(requests) and hit.url not in str(receipts)


def test_public_agent_worker_searches_and_preserves_evidence_in_budget_round(
    client, db_factory, seed, storage, monkeypatch
):
    path = _public_inquiry(client, seed)
    task_path = path + "/agent"
    query = "women's lined utility jacket"
    manual = {
        "title": "Reviewed listing",
        "url": "https://supplier.example.com/verified",
        "reference_unit_price": "12",
        "currency": "USD",
    }
    write(client, seed.owner, path, {"query": query, "mode": "manual", "sources": [manual]}, 200)
    calls = []
    hit = SearchHit(
        title="Online product page", url="https://source.example.com/jacket", description="Catalog reference"
    )

    def search(confirmed_description):
        calls.append(confirmed_description)
        return public_agent_search.AgentSearchResult(
            model="gpt-5.4-mini",
            response_id=f"resp_round{len(calls)}",
            web_search_calls=2,
            sources=(hit,),
            input_tokens=120,
            output_tokens=56,
        )

    monkeypatch.setattr(public_agent_search, "web_agent_configured", lambda: True)
    monkeypatch.setattr(public_agent_search, "search_with_agent", search)
    for actor in (seed.employee, seed.other):
        write(client, actor, task_path, {"query": query}, 404)
    write(client, seed.owner, task_path, {"query": "buyer@example.com jacket"}, 422)
    write(client, seed.owner, task_path, {"query": query, "mode": "agent"}, 422)
    key = str(uuid4())
    first = write(client, seed.owner, task_path, {"query": query}, 202, key=key)
    assert write(client, seed.owner, task_path, {"query": query}, 202) == first
    assert write(client, seed.owner, task_path, {"query": query}, 202, key=key) == first
    assert (
        write(client, seed.owner, task_path, {"query": "different jacket"}, 409)["code"] == "public_agent_search_active"
    )
    assert read(client, seed.owner, path)["agent_task_id"] == first["task_id"]
    assert calls == []

    completed = run_to_state(client, db_factory, storage, seed.owner, first["task_id"], "succeeded")
    result = completed["result"]
    latest = read(client, seed.owner, path)["latest"]
    assert result["graph_workflow"] == "public_web_sourcing_v1" and result["graph_checkpoint_id"]
    assert completed["execution_engine"] == "langgraph"
    assert result["customer_reply_status"] == "pending_review" and result["customer_reply_channel"] == "gmail"
    assert latest == result["public_sourcing"]
    assert latest["mode"] == "agent" and latest["task_id"] == first["task_id"]
    assert latest["stage"] == "awaiting_budget" and "maximum price per unit" in latest["draft"]
    assert latest["agent_sources"][0]["url"] == hit.url
    assert hit.title in latest["draft"] and hit.url in latest["draft"]
    assert latest["catalog_checked"] and latest["catalog_sources"] == [] and latest["web_search_state"] == "completed"
    assert latest["agent_sources"][0]["price_status"] == "unconfirmed"
    assert latest["agent_search"] == {
        "model": "gpt-5.4-mini",
        "response_id": "resp_round1",
        "web_search_calls": 2,
        "input_tokens": 120,
        "output_tokens": 56,
    }
    assert [entry["role"] for entry in completed["executions"][0]["trace"] if entry["kind"] == "node"] == [
        "orchestrator",
        "catalog",
        "sourcing",
        "communication",
    ]
    usage = read(client, seed.owner, "/agent/usage")
    assert usage["model_calls"] == 1 and usage["known_total_tokens"] == 176

    second = write(
        client, seed.owner, task_path, {"query": query, "budget": {"max_unit_price": "15", "currency": "USD"}}, 202
    )
    assert second != first
    second_run = run_to_state(client, db_factory, storage, seed.owner, second["task_id"], "succeeded")
    latest = second_run["result"]["public_sourcing"]
    assert calls == [query, query]
    assert latest["stage"] == "reply_pending_review"
    assert (
        latest["sources"][0]["price_status"] == "within_budget"
        and latest["agent_sources"][0]["price_status"] == "unconfirmed"
    )
    assert manual["title"] in latest["draft"] and hit.title not in latest["draft"]
    assert read(client, seed.employee, f"/agent/tasks/{second['task_id']}", 404)
    with db_factory() as db:
        assert list(db.scalars(select(ChannelMessage.direction))) == ["inbound"]
        assert db.scalar(select(SupplierInquiry.inquiry_id)) is None


def test_catalog_first_checks_verified_active_styles_and_never_sends_catalog_hits_to_provider(
    client, db_factory, seed, storage, monkeypatch
):
    path = _public_inquiry(client, seed)
    monkeypatch.setattr(public_agent_search, "web_agent_configured", lambda: True)

    def unexpected_search(_query):
        pytest.fail("An active catalog match must not make a public search call")

    monkeypatch.setattr(public_agent_search, "search_with_agent", unexpected_search)
    with db_factory.begin() as db:
        eligible = Product(company_id=seed.company_id, name="Verified pilot sweater")
        archived = Product(company_id=seed.company_id, name="PT-123", lifecycle_status="inactive")
        deleted = Product(company_id=seed.company_id, name="PT-123", deleted_at=datetime.now(UTC))
        other = Product(company_id=seed.other_company_id, name="PT-123")
        mismatches = [
            Product(company_id=seed.company_id, name="Unverified supplier product"),
            Product(company_id=seed.company_id, name="Inactive supplier variant"),
        ]
        supplier = Supplier(company_id=seed.company_id, display_name="Pilot supplier")
        db.add_all([eligible, archived, deleted, other, supplier, *mismatches])
        db.flush()
        variant = ProductVariant(company_id=seed.company_id, product_id=mismatches[1].product_id, status="inactive")
        db.add(variant)
        db.flush()
        db.add_all(
            SupplierIdentifier(
                company_id=seed.company_id,
                supplier_id=supplier.supplier_id,
                raw_code="PT-123",
                normalized_code="pt-123",
                product_id=product.product_id,
                variant_id=variant_id,
                verification_status=status,
            )
            for product, variant_id, status in [
                (eligible, None, "verified"),
                (mismatches[0], None, "unverified"),
                (mismatches[1], variant.variant_id, "verified"),
            ]
        )
        product_id = str(eligible.product_id)

    task = write(client, seed.owner, path + "/agent", {"query": "PT-123"}, 202)
    done = run_to_state(client, db_factory, storage, seed.owner, task["task_id"], "succeeded")
    latest = read(client, seed.owner, path)["latest"]
    assert latest["catalog_checked"] and latest["web_search_state"] == "not_needed"
    assert latest["catalog_sources"] == [
        {"product_id": product_id, "title": "Verified pilot sweater", "match": "style_code"}
    ]
    assert latest["agent_sources"] == [] and latest["agent_search"] is None
    assert "Verified pilot sweater" in latest["draft"] and "subject to confirmation" in latest["draft"]
    assert done["result"]["customer_reply_status"] == "pending_review"
    assert [entry["role"] for entry in done["executions"][0]["trace"] if entry["kind"] == "node"] == [
        "orchestrator",
        "catalog",
        "communication",
    ]
    assert read(client, seed.owner, "/agent/usage")["model_calls"] == 0


def test_sync_queues_fresh_product_and_same_sender_followup_but_holds_ambiguous_or_unrelated_mail(
    client, db_factory, seed, storage, monkeypatch, gmail_transport
):
    monkeypatch.setenv("SPECSYNC_GMAIL_AUTO_SOURCING", "1")
    budget = "My budget is 25 USD per unit.\n\nOn Monday Customer wrote:\n> My budget is 180 USD per unit."
    now = GMAIL_MESSAGE.received_at_ms
    gmail_transport.messages = (
        replace(GMAIL_MESSAGE, provider_message_id="budget", body=budget, received_at_ms=now + 2),
        replace(
            GMAIL_MESSAGE,
            provider_message_id="wrong-sender",
            body=budget,
            sender_id="another-buyer@example.test",
            received_at_ms=now + 5,
        ),
        replace(
            GMAIL_MESSAGE,
            provider_message_id="unrelated",
            body=budget,
            thread_id="different-thread",
            received_at_ms=now + 3,
        ),
        replace(GMAIL_MESSAGE, provider_message_id="photo-only", body="I want this.", received_at_ms=now + 6),
        replace(
            GMAIL_MESSAGE,
            body="Could you find an ivory rib-knit quarter-zip sweater?\nAccount reference: Private Example Inc.",
        ),
    )
    calls = []

    def search(query):
        calls.append(query)
        return public_agent_search.AgentSearchResult(
            "gpt-5.4-mini",
            f"response{len(calls)}",
            1,
            (SearchHit(title="Public sweater", url="https://source.example.com/sweater"),),
            40,
            20,
        )

    monkeypatch.setattr(public_agent_search, "web_agent_configured", lambda: True)
    monkeypatch.setattr(public_agent_search, "search_with_agent", search)
    assert write(client, seed.owner, SYNC, {}, 200)["imported"] == len(gmail_transport.messages)
    assert write(client, seed.owner, SYNC, {}, 200)["duplicate"] == len(gmail_transport.messages)
    with db_factory() as db:
        rows = dict(
            db.execute(
                select(ChannelMessage.provider_message_id, WishRequest.wish_id).join(
                    WishRequest, WishRequest.origin_message_id == ChannelMessage.message_id
                )
            ).all()
        )
        assert len(list(db.scalars(select(AgentTask)))) == 2
    assert not any(
        read(client, seed.owner, f"/wishes/{rows[item]}/public-sourcing")["agent_task_id"]
        for item in ("wrong-sender", "unrelated", "photo-only")
    )
    for item in (GMAIL_MESSAGE.provider_message_id, "budget"):
        task_id = read(client, seed.owner, f"/wishes/{rows[item]}/public-sourcing")["agent_task_id"]
        done = run_to_state(client, db_factory, storage, seed.owner, task_id, "succeeded")
        round_result = done["result"]["public_sourcing"]
        assert "https://source.example.com/sweater" in round_result["draft"]
        assert done["result"]["customer_reply_status"] == "pending_review"
        assert round_result["budget"] == ({"max_unit_price": "25", "currency": "USD"} if item == "budget" else None)
        assert read(client, seed.employee, f"/agent/tasks/{task_id}", 404)
    assert calls == ["ivory rib-knit quarter-zip sweater"] * 2
    with db_factory() as db:
        assert set(db.scalars(select(ChannelMessage.direction))) == {"inbound"}
        assert db.scalar(select(SupplierInquiry.inquiry_id)) is None


def test_already_imported_dollar_followup_waits_for_real_product_then_asks_currency(
    client, db_factory, seed, storage, monkeypatch, gmail_transport
):
    monkeypatch.setenv("SPECSYNC_GMAIL_AUTO_SOURCING", "1")
    monkeypatch.setattr(public_agent_search, "web_agent_configured", lambda: False)
    initial = replace(GMAIL_MESSAGE, body="I want this.")
    gmail_transport.messages = (initial,)
    path = _public_inquiry(client, seed)
    write(
        client,
        seed.owner,
        path,
        {"mode": "manual", "query": "Use a product description. Record the customer budget."},
        200,
    )
    gmail_transport.messages = (
        initial,
        replace(
            initial,
            provider_message_id="dollar-reply",
            body="i want price about 25dollars.Anyway just find one for me",
            received_at_ms=initial.received_at_ms + 2,
        ),
    )
    sync = write(client, seed.owner, SYNC, {}, 200)
    assert sync["imported"] == 1 and sync["duplicate"] == 1
    messages = read(client, seed.owner, f"/conversations/{sync['latest_conversation_id']}/messages")
    reply = next(message for message in messages if "25dollars" in message["body_text"])
    followup_path = f"/wishes/{reply['wish_id']}/public-sourcing"
    assert read(client, seed.owner, followup_path)["agent_task_id"] is None

    original = write(client, seed.owner, path + "/agent", {"query": "ivory rib-knit quarter-zip sweater"}, 202)
    assert write(client, seed.owner, SYNC, {}, 200)["duplicate"] == 2
    followup = read(client, seed.owner, followup_path)["agent_task_id"]
    assert followup and followup != original["task_id"]
    assert write(client, seed.owner, SYNC, {}, 200)["duplicate"] == 2
    with db_factory() as db:
        assert len(list(db.scalars(select(AgentTask)))) == 2
    run_to_state(client, db_factory, storage, seed.owner, original["task_id"], "succeeded")
    done = run_to_state(client, db_factory, storage, seed.owner, followup, "succeeded")
    latest = done["result"]["public_sourcing"]
    assert latest["budget"] is None and latest["approximate_dollars"] == "25"
    assert latest["stage"] == "awaiting_budget" and latest["web_search_state"] == "unavailable"
    assert "25 dollars" in latest["draft"]
    assert "confirm the dollar currency" in latest["draft"]
