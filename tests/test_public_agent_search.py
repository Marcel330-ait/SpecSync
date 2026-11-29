import json
from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest
from specsync.agents import public_agent_search as agent

PUBLIC_QUERY = "cream long-sleeve cotton polo shirt"
PUBLIC_PRODUCT = "https://shop.example.com/products/cream-polo"


def cited(url=PUBLIC_PRODUCT, title="Product &amp; colors"):
    return {"type": "url_citation", "url": url, "title": title, "start_index": 0, "end_index": 40}


def completed_response(*, citations=None, with_search=True):
    assistant = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": "Possible article at https://not-in-an-annotation.com/fabric, supposedly USD 99.",
                "annotations": [cited()] if citations is None else citations,
            }
        ],
    }
    search = {"id": "ws_example", "type": "web_search_call", "status": "completed", "action": {"type": "search"}}
    return {
        "id": "resp_example",
        "model": "gpt-5.4-mini-2026-03-17",
        "status": "completed",
        "output": [search, assistant] if with_search else [assistant],
        "usage": {"input_tokens": 431, "output_tokens": 121},
    }


def parsed(payload):
    return agent._parse_reply(json.dumps(payload).encode())


def test_request_to_hosted_responses_restricts_tools_and_uses_only_the_public_query(monkeypatch):
    monkeypatch.setenv("SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY", "test-key")
    monkeypatch.delenv("SPECSYNC_PUBLIC_SOURCING_OPENAI_MODEL", raising=False)

    class FixtureOpener:
        def open(self, request, *, timeout):
            assert request.get_method() == "POST"
            assert request.full_url == "https://api.openai.com/v1/responses"
            assert request.headers["Authorization"] == "Bearer test-key"
            assert 0 < timeout < 60
            body = json.loads(request.data)
            assert body["model"] == "gpt-5.4-mini"
            assert body["store"] is False
            assert body["input"] == PUBLIC_QUERY
            assert body["tools"] == [{"type": "web_search", "external_web_access": True, "search_context_size": "low"}]
            assert body["tool_choice"] == "required"
            assert body["reasoning"] == {"effort": "low"}
            assert body["max_tool_calls"] == 3
            assert not ({"metadata", "previous_response_id", "conversation"} & body.keys())
            return BytesIO(json.dumps(completed_response()).encode())

    monkeypatch.setattr(agent, "build_opener", lambda *_: FixtureOpener())
    assert agent.web_agent_configured()
    result = agent.search_with_agent(PUBLIC_QUERY)
    assert (result.model, result.response_id, result.web_search_calls) == ("gpt-5.4-mini-2026-03-17", "resp_example", 1)
    assert (result.input_tokens, result.output_tokens) == (431, 121)
    assert result.sources == (agent.SearchHit("Product & colors", PUBLIC_PRODUCT),)


@pytest.mark.parametrize("query", [" ", "seller@example.com", "red\nblue", "https://example.com/polo", "a" * 201])
def test_invalid_public_query_is_rejected_before_any_network_access(monkeypatch, query):
    monkeypatch.setattr(agent, "build_opener", lambda *_: pytest.fail("invalid query attempted a network request"))
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        agent.search_with_agent(query)
    assert caught.value.code == "public_agent_search_invalid_query"


def test_gmail_public_search_does_not_fall_back_to_a_general_openai_credential(monkeypatch):
    monkeypatch.delenv("SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY", raising=False)
    monkeypatch.setenv("SPECSYNC_AGENT_API_KEY", "general-test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "other-test-key")
    assert not agent.web_agent_configured()
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        agent.search_with_agent(PUBLIC_QUERY)
    assert caught.value.code == "public_agent_search_not_configured"


@pytest.mark.parametrize(
    "web_tool", [None, {"action": {"type": "search"}, "status": "in_progress"}, {"action": {"type": "open_page"}}]
)
def test_citations_without_a_completed_search_are_rejected(web_tool):
    payload = completed_response(with_search=web_tool is not None)
    if web_tool is not None:
        payload["output"][0].update(web_tool)
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        parsed(payload)
    assert caught.value.code == "public_agent_search_missing_tool_call"


def test_sources_are_unique_bounded_safe_public_annotations_and_usage_is_optional():
    annotations = [cited(), cited(title="duplicate"), cited("https://127.0.0.1/private"), cited("javascript:run()")]
    annotations += [cited(f"https://shop.example.com/product/{index}") for index in range(10)]
    payload = completed_response(citations=annotations)
    payload["usage"] = {"input_tokens": True, "output_tokens": -1}
    result = parsed(payload)
    assert len(result.sources) == 5
    assert {source.url for source in result.sources} == {PUBLIC_PRODUCT} | {
        f"https://shop.example.com/product/{i}" for i in range(4)
    }
    assert all(source.description is None for source in result.sources)
    assert (result.input_tokens, result.output_tokens) == (None, None)


def test_web_search_with_no_citations_preserves_zero_results():
    assert parsed(completed_response(citations=[])).sources == ()


def test_incomplete_response_cannot_be_treated_as_completed_research():
    payload = completed_response()
    payload["status"] = "incomplete"
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        parsed(payload)
    assert caught.value.code == "public_agent_search_invalid_response"


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (401, "access_denied"),
        (400, "model_unavailable"),
        (429, "rate_limited"),
        (503, "unavailable"),
        (None, "timeout"),
    ],
)
def test_credential_and_upstream_response_are_absent_from_errors(monkeypatch, failure, expected):
    class BrokenOpener:
        def open(self, request, *, timeout):
            if failure is None:
                raise URLError(TimeoutError("upstream credential information"))
            raise HTTPError(request.full_url, failure, "upstream credential information", {}, BytesIO(b"sensitive"))

    monkeypatch.setenv("SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY", "secret-fixture-credential")
    monkeypatch.setattr(agent, "build_opener", lambda *_: BrokenOpener())
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        agent.search_with_agent(PUBLIC_QUERY)
    assert caught.value.code == f"public_agent_search_{expected}"
    assert all(token not in str(caught.value) for token in ["upstream", "sensitive", "secret-fixture"])


def test_provider_body_limit_is_enforced(monkeypatch):
    class OversizeOpener:
        def open(self, request, *, timeout):
            return BytesIO(b"x" * 129)

    monkeypatch.setenv("SPECSYNC_PUBLIC_SOURCING_OPENAI_KEY", "test-key")
    monkeypatch.setattr(agent, "_MAX_RESPONSE_BYTES", 128)
    monkeypatch.setattr(agent, "build_opener", lambda *_: OversizeOpener())
    with pytest.raises(agent.PublicAgentSearchError) as caught:
        agent.search_with_agent(PUBLIC_QUERY)
    assert caught.value.code == "public_agent_search_response_too_large"
