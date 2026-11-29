import json
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest
from specsync.agents import public_search

TEST_KEY = "test-credential"


def _install_search_fixture(monkeypatch, opener):
    monkeypatch.setenv("SPECSYNC_BRAVE_SEARCH_KEY", TEST_KEY)
    monkeypatch.setattr(public_search, "build_opener", lambda *_handlers: SimpleNamespace(open=opener))


def test_search_uses_fixed_endpoint_and_bounded_public_query(monkeypatch):
    payload = {
        "web": {
            "results": [
                {
                    "title": " Brand &amp; Company \n Jacket ",
                    "url": "https://brand.example.com/products/abc-123",
                    "description": "Listed for $70.00.",
                    "schema": [{"price": 70, "availability": "InStock"}],
                },
                {"title": "Duplicate", "url": "https://brand.example.com/products/abc-123"},
                {"title": "Invalid link", "url": "javascript:alert(1)"},
                {"title": "Internal host", "url": "https://host.corp.local/products/abc-123"},
                {"title": "Alternative", "url": "https://another-brand.com/catalog/abc-123"},
                {"title": "Beyond result limit", "url": "https://other-brand.com/products/abc-123"},
            ]
        }
    }

    def open_search(request, *, timeout):
        endpoint = urlsplit(request.full_url)
        params = parse_qs(endpoint.query)
        assert (endpoint.scheme, endpoint.netloc, endpoint.path) == (
            "https",
            "api.search.brave.com",
            "/res/v1/web/search",
        )
        assert params == {
            "q": ["ABC-123 工装夹克"],
            "count": ["5"],
            "result_filter": ["web"],
            "text_decorations": ["false"],
            "safesearch": ["strict"],
        }
        assert request.get_method() == "GET"
        assert request.get_header("X-subscription-token") == TEST_KEY
        assert TEST_KEY not in request.full_url
        assert timeout == 6
        return BytesIO(json.dumps(payload).encode())

    _install_search_fixture(monkeypatch, open_search)
    assert public_search.public_search_configured()
    assert public_search.search_public(" ABC-123 工装夹克 ") == (
        public_search.SearchHit(
            "Brand & Company Jacket", "https://brand.example.com/products/abc-123", "Listed for $70.00."
        ),
        public_search.SearchHit("Alternative", "https://another-brand.com/catalog/abc-123"),
    )


def test_search_without_key_stays_offline(monkeypatch):
    monkeypatch.delenv("SPECSYNC_BRAVE_SEARCH_KEY", raising=False)
    assert not public_search.public_search_configured()
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public("linen blazer")
    assert error.value.code == "public_search_not_configured"


@pytest.mark.parametrize(
    "query", [" ", "blazer\nbuyer", "private@address.com blazer", "https://brand.com/product", "x" * 201]
)
def test_search_rejects_invalid_queries_before_network(monkeypatch, query):
    def unexpected_call(*_args, **_kwargs):
        pytest.fail("Invalid query reached the transport")

    _install_search_fixture(monkeypatch, unexpected_call)
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public(query)
    assert error.value.code == "public_search_invalid_query"


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "//brand.com/style",
        "https://owner@brand.com/style",
        "https://brand.com:9999/style",
        "https://brand.com:invalid/style",
        "https://localhost/style",
        "https://supplier.internal/style",
        "https://[::1]/style",
        "https://127.0.0.1/style",
        "https://0177.0.0.1/style",
        "https://brand.com\\@bad.com/style",
        "https://brand.com/\r\nstyle",
    ],
)
def test_public_source_display_link_rejects_unsafe_urls(url):
    assert not public_search.is_public_source_url(url)


def test_public_source_display_link_allows_international_catalog_pages():
    assert public_search.is_public_source_url("https://www.例子.cn/products/ABC123?color=black#price")


@pytest.mark.parametrize(
    ("payload", "code"),
    [(b"[", "public_search_invalid_response"), (b'{"web":{"results":0}}', "public_search_invalid_response")],
)
def test_search_rejects_malformed_provider_responses(monkeypatch, payload, code):
    _install_search_fixture(monkeypatch, lambda *_args, **_kwargs: BytesIO(payload))
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public("light jacket")
    assert error.value.code == code


def test_search_provider_response_size_is_bounded(monkeypatch):
    limit = 512 * 1024

    class OversizeReply(BytesIO):
        def read(self, length=None):
            assert length == limit + 1
            return b" " * length

    _install_search_fixture(monkeypatch, lambda *_args, **_kwargs: OversizeReply())
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public("light jacket")
    assert error.value.code == "public_search_response_too_large"


@pytest.mark.parametrize(
    ("http_status", "code"),
    [(401, "public_search_access_denied"), (429, "public_search_rate_limited"), (302, "public_search_unavailable")],
)
def test_search_transport_errors_are_sanitized(monkeypatch, http_status, code):
    def denied(request, **_kwargs):
        raise HTTPError(request.full_url, http_status, TEST_KEY, {}, BytesIO(b"private upstream error"))

    _install_search_fixture(monkeypatch, denied)
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public("light jacket")
    assert error.value.code == code
    assert TEST_KEY not in str(error.value)
    assert "light jacket" not in str(error.value)
    assert error.value.__suppress_context__


def test_search_network_failure_stays_retryable(monkeypatch):
    def no_connection(*_args, **_kwargs):
        raise URLError("private network details")

    _install_search_fixture(monkeypatch, no_connection)
    with pytest.raises(public_search.PublicSearchError) as error:
        public_search.search_public("light jacket")
    assert error.value.code == "public_search_unavailable"
    assert "private network details" not in str(error.value)
