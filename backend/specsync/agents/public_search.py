"""Optional Brave search for an operator-confirmed public product query."""

import json
import os
import re
from dataclasses import dataclass
from html import unescape
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

_ENDPOINT = "https://api.search.brave.com/res/v1/web/search"
_KEY_ENV = "SPECSYNC_BRAVE_SEARCH_KEY"
_RESULT_LIMIT = 5
_RESPONSE_LIMIT = 512 * 1024
_TIMEOUT_SECONDS = 6
_CONTROL_TEXT = re.compile(r"[\x00-\x1f\x7f]")
_DOMAIN_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_DOMAIN_END = r"(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})"
_PUBLIC_HOST = re.compile(rf"(?:{_DOMAIN_LABEL}\.)+{_DOMAIN_END}", re.ASCII)
_PRIVATE_SUFFIXES = (".local", ".localhost", ".internal", ".test", ".invalid", ".example", ".onion", ".arpa")


class PublicSearchError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class SearchHit:
    title: str
    url: str
    description: str | None = None


def is_public_source_url(value: str) -> bool:
    """Validate display links without resolving or opening them on the server."""
    if not isinstance(value, str) or not value or len(value) > 2048 or "\\" in value:
        return False
    if _CONTROL_TEXT.search(value) or any(char.isspace() for char in value):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.username is not None or parsed.port not in (None, 443):
            return False
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return False
    return len(host) <= 253 and bool(_PUBLIC_HOST.fullmatch(host)) and not host.endswith(_PRIVATE_SUFFIXES)


def _configured_key() -> str | None:
    value = os.getenv(_KEY_ENV, "").strip()
    return value if re.fullmatch(r"[!-~]{1,512}", value, re.ASCII) else None


def public_search_configured() -> bool:
    """Report local configuration. Provider access is checked on search."""
    return _configured_key() is not None


class _RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        # A redirected request must not carry the subscriber's API key.
        return None


def _request_error(status: int) -> PublicSearchError:
    if status in (401, 403):
        return PublicSearchError("public_search_access_denied", "The public search provider rejected its credential.")
    if status == 429:
        return PublicSearchError(
            "public_search_rate_limited", "The public search provider is temporarily rate limited."
        )
    return PublicSearchError("public_search_unavailable", "The public search provider could not complete the search.")


def _download_search(query: str, key: str) -> bytes:
    params = urlencode(
        {
            "q": query,
            "count": _RESULT_LIMIT,
            "result_filter": "web",
            "text_decorations": "false",
            "safesearch": "strict",
        }
    )
    request = Request(f"{_ENDPOINT}?{params}", headers={"Accept": "application/json", "X-Subscription-Token": key})
    try:
        with build_opener(_RejectRedirect).open(request, timeout=_TIMEOUT_SECONDS) as response:
            payload = response.read(_RESPONSE_LIMIT + 1)
    except HTTPError as error:
        with error:
            raise _request_error(error.code) from None
    except (URLError, OSError, HTTPException):
        raise _request_error(503) from None
    if len(payload) > _RESPONSE_LIMIT:
        raise PublicSearchError(
            "public_search_response_too_large", "The public search response exceeded its size limit."
        )
    return payload


def _invalid_reply() -> PublicSearchError:
    return PublicSearchError(
        "public_search_invalid_response", "The public search provider returned an invalid response."
    )


def _plain_text(value: object, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    clean = " ".join(_CONTROL_TEXT.sub(" ", unescape(value)).split())
    return clean[:maximum] or None


def _search_hits(payload: bytes) -> tuple[SearchHit, ...]:
    try:
        document = json.loads(payload)
    except (ValueError, RecursionError):
        raise _invalid_reply() from None
    if not isinstance(document, dict):
        raise _invalid_reply()
    web = document.get("web")
    if web is None:
        return ()
    if not isinstance(web, dict) or not isinstance(web.get("results"), list):
        raise _invalid_reply()
    hits: list[SearchHit] = []
    seen: set[str] = set()
    for result in web["results"][:_RESULT_LIMIT]:
        if not isinstance(result, dict):
            continue
        title = _plain_text(result.get("title"), 200)
        url = result.get("url")
        if not title or not isinstance(url, str) or not is_public_source_url(url) or url in seen:
            continue
        seen.add(url)
        hits.append(SearchHit(title, url, _plain_text(result.get("description"), 300)))
    return tuple(hits)


def search_public(query: str) -> tuple[SearchHit, ...]:
    """Return transient reference hits. Only pass an approved, public product description."""
    if not isinstance(query, str) or _CONTROL_TEXT.search(query) or len(query.splitlines()) != 1:
        raise PublicSearchError("public_search_invalid_query", "Enter a single-line public product description.")
    term = query.strip()
    if not term or len(term) > 200 or len(term.split()) > 75 or "@" in term or "://" in term:
        raise PublicSearchError(
            "public_search_invalid_query", "Enter a public product description without contact details."
        )
    key = _configured_key()
    if key is None:
        raise PublicSearchError("public_search_not_configured", "The public search provider has not been configured.")
    return _search_hits(_download_search(term, key))
