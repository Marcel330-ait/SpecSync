"""Windows-local, read-only Gmail connection for the enterprise pilot."""

import argparse
import base64
import binascii
import ctypes
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import webbrowser
from dataclasses import dataclass
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps

from .channel_intake import (
    _GMAIL_EXCLUDED_LABELS,
    ChannelIntakeError,
    InboundChannelMessage,
    _gmail_parts,
    _gmail_sender,
    _timestamp,
    parse_gmail_message,
)

PILOT_LABEL = "SpecSync-Pilot"
READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN = "https://oauth2.googleapis.com/token"
_REVOKE = "https://oauth2.googleapis.com/revoke"
_MAILBOX = "https://gmail.googleapis.com/gmail/v1/users/me"
_GRANT_NAME = "grant.dpapi"
_SECRET_LIMIT = 32 * 1024
_MESSAGE_LIMIT = 4 * 1024 * 1024
_REFERENCE_LIMIT = 5 * 1024 * 1024
_REFERENCE_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG"}
_BATCH_LIMIT = 10
TRACKED_THREAD_LIMIT = 10
_THREAD_METADATA_LIMIT = 256 * 1024
_HTTP_TIMEOUT = 6
_SYNC_TIMEOUT = 45


class GmailPilotError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class _GoogleResponseError(Exception):
    def __init__(self, status: int, token_error: str | None):
        self.status = status
        self.token_error = token_error


class _NoRedirect(HTTPRedirectHandler):
    # Do not send requests containing tokens to a redirected destination.
    def redirect_request(self, *_args, **_kwargs):
        return None


class _Transport:
    def __init__(self):
        self._opener = build_opener(_NoRedirect)

    def request(
        self,
        url: str,
        *,
        form: dict[str, str] | None = None,
        access_token: str | None = None,
        limit: int = _SECRET_LIMIT,
        expect_json: bool = True,
    ) -> dict:
        headers = {"Accept": "application/json"}
        if access_token is not None:
            headers["Authorization"] = f"Bearer {access_token}"
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = Request(url, data=urlencode(form).encode("ascii") if form is not None else None, headers=headers)
        try:
            with self._opener.open(request, timeout=_HTTP_TIMEOUT) as response:
                if not expect_json:
                    return {}
                data = response.read(limit + 1)
        except HTTPError as exc:
            with exc:
                error = None
                if url in {_TOKEN, _REVOKE}:
                    try:
                        payload = json.loads(exc.read(1024))
                        error = payload.get("error") if isinstance(payload, dict) else None
                    except (ValueError, RecursionError, OSError, HTTPException):
                        pass
                raise _GoogleResponseError(exc.code, error if isinstance(error, str) else None) from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise _unavailable() from None
        if len(data) > limit:
            raise GmailPilotError("gmail_pilot_response_too_large", "A Gmail response exceeded the local pilot limit.")
        return _decode(data)


def _decode(data: bytes) -> dict:
    try:
        result = json.loads(data)
        if isinstance(result, dict):
            return result
    except (ValueError, RecursionError):
        pass
    raise GmailPilotError("gmail_pilot_invalid_response", "Gmail returned data in an unexpected format.")


def _unavailable() -> GmailPilotError:
    return GmailPilotError("gmail_pilot_google_unavailable", "Google could not be reached. Try the Gmail sync again.")


def _reauthorize() -> GmailPilotError:
    return GmailPilotError("gmail_pilot_reauthorize", "Gmail authorization has expired or changed. Reconnect Gmail.")


def _public_error(exc: _GoogleResponseError) -> GmailPilotError:
    if exc.status == 401 or exc.token_error in {"invalid_grant", "invalid_token"}:
        return _reauthorize()
    if exc.status in {400, 403} or exc.token_error == "invalid_client":
        return GmailPilotError(
            "gmail_pilot_access_denied", "Google denied Gmail access. Check the pilot's OAuth setup."
        )
    return _unavailable()


def _ascii_value(value: object, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and re.fullmatch(r"[!-~]+", value) is not None


def _read_small(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(_SECRET_LIMIT + 1)
    if len(data) > _SECRET_LIMIT:
        raise ValueError
    return data


def _dpapi(data: bytes, *, protect: bool) -> bytes:
    """Use the current Windows user's DPAPI key, with no UI and no machine-wide flag."""
    if sys.platform != "win32":
        raise GmailPilotError(
            "gmail_pilot_windows_only", "The local Gmail connection requires Windows user encryption."
        )
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    operation = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    operation.argtypes = [
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.POINTER(Blob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(Blob),
    ]
    operation.restype = wintypes.BOOL
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    try:
        if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise OSError(ctypes.get_last_error())
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(source.data, 0, source.size)
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel32.LocalFree(ctypes.cast(output.data, wintypes.HLOCAL))


@dataclass(frozen=True, slots=True, repr=False)
class _DesktopClient:
    client_id: str
    client_secret: str

    @classmethod
    def from_payload(cls, data: dict):
        client_id = data.get("client_id")
        secret = data.get("client_secret")
        if not (
            isinstance(client_id, str)
            and re.fullmatch(r"[A-Za-z0-9_.-]{1,160}\.apps\.googleusercontent\.com", client_id)
            and _ascii_value(secret, 256)
        ):
            raise ValueError
        return cls(client_id, secret)

    def token_form(self) -> dict[str, str]:
        return {"client_id": self.client_id, "client_secret": self.client_secret}


def _load_desktop_client(path: Path) -> _DesktopClient:
    try:
        payload = _decode(_read_small(path)).get("installed")
        if (
            not isinstance(payload, dict)
            or payload.get("auth_uri")
            not in (
                _AUTHORIZE,
                "https://accounts.google.com/o/oauth2/auth",
            )
            or payload.get("token_uri") != _TOKEN
        ):
            raise ValueError
        return _DesktopClient.from_payload(payload)
    except (GmailPilotError, OSError, ValueError):
        raise GmailPilotError(
            "gmail_pilot_client_invalid",
            "Choose the client JSON downloaded from an authorized Google Desktop OAuth app.",
        ) from None


@dataclass(frozen=True, slots=True, repr=False)
class _Grant:
    client: _DesktopClient
    refresh_token: str
    mailbox: str

    @classmethod
    def load(cls, directory: Path):
        try:
            payload = _decode(_dpapi(_read_small(directory / _GRANT_NAME), protect=False))
            if payload.get("version") != 1 or not _ascii_value(payload.get("refresh_token"), 4096):
                raise ValueError
            return cls(_DesktopClient.from_payload(payload), payload["refresh_token"], _profile_mailbox(payload))
        except FileNotFoundError:
            raise GmailPilotError("gmail_pilot_not_configured", "Connect Gmail before syncing.") from None
        except (GmailPilotError, OSError, ValueError):
            raise GmailPilotError(
                "gmail_pilot_credentials_unreadable",
                "This Windows user could not open the Gmail grant. Reconnect Gmail.",
            ) from None

    def save(self, directory: Path) -> None:
        payload = {
            "version": 1,
            **self.client.token_form(),
            "refresh_token": self.refresh_token,
            "emailAddress": self.mailbox,
        }
        temporary = None
        try:
            encrypted = _dpapi(json.dumps(payload).encode("utf-8"), protect=True)
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=directory, prefix="grant-", suffix=".dpapi.tmp", delete=False
            ) as staged:
                temporary = Path(staged.name)
                staged.write(encrypted)
            os.replace(temporary, directory / _GRANT_NAME)
        except OSError:
            raise GmailPilotError(
                "gmail_pilot_credentials_unreadable", "Windows could not save the Gmail grant."
            ) from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def _access_token(reply: dict) -> str:
    token = reply.get("access_token")
    scope = reply.get("scope")
    if scope is not None and (not isinstance(scope, str) or set(scope.split()) != {READONLY_SCOPE}):
        raise GmailPilotError("gmail_pilot_access_denied", "Grant only the Gmail read-only permission.")
    if not _ascii_value(token, 4096) or reply.get("token_type") != "Bearer":
        raise _reauthorize()
    return token


def _profile_mailbox(profile: dict) -> str:
    email = profile.get("emailAddress")
    if not _ascii_value(email, 200) or email.count("@") != 1 or email.startswith("@") or email.endswith("@"):
        raise GmailPilotError("gmail_pilot_invalid_response", "Google did not return a mailbox identity.")
    return email.casefold()


@dataclass(frozen=True, slots=True, repr=False)
class GmailPollResult:
    mailbox: str
    messages: tuple[InboundChannelMessage, ...]
    skipped: int
    has_more: bool
    follow_up_ids: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True, repr=False)
class TrackedGmailThread:
    thread_id: str
    sender: str
    after_ms: int
    known_ids: frozenset[str] = frozenset()


class GmailPilotClient:
    def __init__(self, grant: _Grant, transport: _Transport | None = None):
        self._grant = grant
        self._transport = transport or _Transport()

    @property
    def mailbox(self) -> str:
        return self._grant.mailbox

    @staticmethod
    def configured(path: Path) -> bool:
        return (path / _GRANT_NAME).is_file()

    @classmethod
    def from_directory(cls, path: Path):
        return cls(_Grant.load(path))

    def fetch_labeled_messages(self, *, tracked_threads: tuple[TrackedGmailThread, ...] = ()) -> GmailPollResult:
        try:
            return self._fetch(tracked_threads)
        except _GoogleResponseError as exc:
            raise _public_error(exc) from None

    def _labeled_access(self) -> tuple[str, str]:
        reply = self._transport.request(
            _TOKEN,
            form={
                **self._grant.client.token_form(),
                "grant_type": "refresh_token",
                "refresh_token": self._grant.refresh_token,
            },
        )
        access = _access_token(reply)
        mailbox = _profile_mailbox(self._transport.request(f"{_MAILBOX}/profile", access_token=access))
        if mailbox != self.mailbox:
            raise GmailPilotError(
                "gmail_pilot_account_mismatch", "The authorized Gmail account changed. Reconnect Gmail."
            )
        label_fields = urlencode({"fields": "labels(id,name,type)"})
        labels = self._transport.request(
            f"{_MAILBOX}/labels?{label_fields}",
            access_token=access,
            limit=256 * 1024,
        ).get("labels", [])
        return access, _pilot_label_id(labels)

    def _fetch(self, tracked_threads: tuple[TrackedGmailThread, ...]) -> GmailPollResult:
        started = monotonic()
        access, label_id = self._labeled_access()
        query = urlencode({"labelIds": label_id, "maxResults": _BATCH_LIMIT, "includeSpamTrash": "false"})
        listing = self._transport.request(f"{_MAILBOX}/messages?{query}", access_token=access)
        entries = listing.get("messages", [])
        if not isinstance(entries, list) or len(entries) > _BATCH_LIMIT:
            raise GmailPilotError("gmail_pilot_invalid_response", "Gmail returned an invalid message list.")
        messages = []
        skipped = 0
        has_more = bool(listing.get("nextPageToken"))
        seen = set()
        for entry in entries:
            if monotonic() - started >= _SYNC_TIMEOUT:
                has_more = True
                break
            identifier = entry.get("id") if isinstance(entry, dict) else None
            if not _ascii_value(identifier, 200) or identifier in {".", ".."} or identifier in seen:
                skipped += 1
                continue
            seen.add(identifier)
            parsed = self._fetch_message(access, label_id, identifier)
            if parsed is None:
                skipped += 1
            else:
                messages.append(parsed)
        follow_up_ids = set()
        for thread in tracked_threads[:TRACKED_THREAD_LIMIT]:
            if monotonic() - started >= _SYNC_TIMEOUT or len(follow_up_ids) >= _BATCH_LIMIT:
                has_more = True
                break
            for timestamp, identifier in self._thread_follow_ups(access, label_id, thread):
                if monotonic() - started >= _SYNC_TIMEOUT or len(follow_up_ids) >= _BATCH_LIMIT:
                    has_more = True
                    break
                if identifier in seen:
                    continue
                seen.add(identifier)
                raw = self._full_message(access, identifier)
                parsed = self._parse_follow_up(raw, thread)
                if parsed is None or parsed.received_at_ms != timestamp:
                    skipped += 1
                else:
                    follow_up_ids.add(identifier)
                    messages.append(parsed)
        return GmailPollResult(self.mailbox, tuple(messages), skipped, has_more, frozenset(follow_up_ids))

    def _thread_follow_ups(self, access: str, label_id: str, thread: TrackedGmailThread) -> list[tuple[int, str]]:
        if not _ascii_value(thread.thread_id, 200) or thread.thread_id in {".", ".."}:
            return []
        query = urlencode(
            {
                "format": "metadata",
                "metadataHeaders": "From",
                "fields": "id,messages(id,threadId,internalDate,labelIds,payload(headers))",
            }
        )
        uri = f"{_MAILBOX}/threads/{quote(thread.thread_id, safe='')}?{query}"
        try:
            result = self._transport.request(uri, access_token=access, limit=_THREAD_METADATA_LIMIT)
        except _GoogleResponseError as exc:
            if exc.status == 404:
                return []
            raise
        except GmailPilotError as exc:
            if exc.code in {"gmail_pilot_response_too_large", "gmail_pilot_invalid_response"}:
                return []
            raise
        entries = result.get("messages")
        if result.get("id") != thread.thread_id or not isinstance(entries, list):
            return []
        has_anchor = False
        later = []
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("threadId") != thread.thread_id:
                continue
            identifier, labels, payload = entry.get("id"), entry.get("labelIds", []), entry.get("payload")
            if (
                not _ascii_value(identifier, 200)
                or identifier in {".", ".."}
                or not isinstance(labels, list)
                or any(label in labels for label in _GMAIL_EXCLUDED_LABELS)
                or not isinstance(payload, dict)
            ):
                continue
            try:
                sender = _gmail_sender(payload).casefold()
                timestamp = _timestamp(entry.get("internalDate"))
            except ChannelIntakeError:
                continue
            if timestamp is None or sender == self.mailbox or sender != thread.sender.casefold():
                continue
            if timestamp > thread.after_ms and identifier not in thread.known_ids:
                later.append((timestamp, identifier))
            elif label_id in labels:
                has_anchor = True
        return sorted(later) if has_anchor else []

    def _parse_follow_up(self, raw: dict | None, thread: TrackedGmailThread) -> InboundChannelMessage | None:
        if raw is None:
            return None
        try:
            parsed = parse_gmail_message(raw, mailbox=self.mailbox)
        except ChannelIntakeError:
            return None
        if (
            parsed is None
            or parsed.thread_id != thread.thread_id
            or parsed.sender_id.casefold() != thread.sender.casefold()
            or parsed.sender_id.casefold() == self.mailbox
            or parsed.received_at_ms is None
            or parsed.received_at_ms <= thread.after_ms
        ):
            return None
        return parsed

    def _full_message(self, access: str, identifier: str) -> dict | None:
        uri = f"{_MAILBOX}/messages/{quote(identifier, safe='')}?format=full"
        try:
            message = self._transport.request(uri, access_token=access, limit=_MESSAGE_LIMIT)
        except _GoogleResponseError as exc:
            if exc.status == 404:
                return None
            raise
        except GmailPilotError as exc:
            if exc.code in {"gmail_pilot_response_too_large", "gmail_pilot_invalid_response"}:
                return None
            raise
        return message if message.get("id") == identifier else None

    def _labeled_message(self, access: str, label_id: str, identifier: str) -> dict | None:
        message = self._full_message(access, identifier)
        labels = message.get("labelIds") if message is not None else None
        if not isinstance(labels, list) or label_id not in labels:
            return None
        return message

    def _fetch_message(self, access: str, label_id: str, identifier: str) -> InboundChannelMessage | None:
        message = self._labeled_message(access, label_id, identifier)
        if message is None:
            return None
        try:
            return parse_gmail_message(message, mailbox=self.mailbox)
        except ChannelIntakeError:
            return None

    def reference_image(
        self, message_id: str, index: int, *, tracked_thread: TrackedGmailThread | None = None
    ) -> bytes:
        """Load an image within the current pilot scope and return an EXIF-free JPEG preview."""
        if not _ascii_value(message_id, 200) or message_id in {".", ".."} or not 0 <= index < 256:
            raise _reference_missing()
        try:
            access, label_id = self._labeled_access()
            if tracked_thread is None:
                raw = self._labeled_message(access, label_id, message_id)
                message = parse_gmail_message(raw, mailbox=self.mailbox) if raw else None
            else:
                eligible = self._thread_follow_ups(access, label_id, tracked_thread)
                if (tracked_thread.after_ms + 1, message_id) not in eligible:
                    raise _reference_missing()
                raw = self._full_message(access, message_id)
                message = self._parse_follow_up(raw, tracked_thread)
            if (
                message is None
                or (tracked_thread is not None and message.received_at_ms != tracked_thread.after_ms + 1)
                or index >= len(message.attachments)
            ):
                raise _reference_missing()
            entry = message.attachments[index]
            format_name = _REFERENCE_FORMATS.get(entry.mime_type)
            if format_name is None or (entry.size_bytes is not None and entry.size_bytes > _REFERENCE_LIMIT):
                raise _reference_invalid()
            attachment_id = entry.provider_attachment_id
            if attachment_id:
                if attachment_id in {".", ".."}:
                    raise _reference_invalid()
                uri = f"{_MAILBOX}/messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
                body = self._transport.request(uri, access_token=access, limit=4 * ((_REFERENCE_LIMIT + 2) // 3) + 2048)
            else:
                parts = [
                    part.get("body")
                    for part, mime, _, filename, _ in _gmail_parts(raw["payload"])
                    if mime == entry.mime_type
                    and filename == entry.filename
                    and (part.get("partId") or None) == entry.part_id
                ]
                if len(parts) != 1 or not isinstance(parts[0], dict):
                    raise _reference_missing()
                body = parts[0]
            return _render_reference(body, format_name)
        except _GoogleResponseError as exc:
            raise (_reference_missing() if exc.status == 404 else _public_error(exc)) from None
        except ChannelIntakeError:
            raise _reference_invalid() from None


def _reference_missing() -> GmailPilotError:
    return GmailPilotError(
        "gmail_reference_not_found", "This image is not available in a currently labeled Gmail message."
    )


def _reference_invalid() -> GmailPilotError:
    return GmailPilotError("gmail_reference_invalid", "The attachment is not a supported Gmail image preview.")


def _render_reference(body: dict, format_name: str) -> bytes:
    encoded = body.get("data")
    size = body.get("size")
    if (
        not isinstance(encoded, str)
        or len(encoded) > 4 * ((_REFERENCE_LIMIT + 2) // 3)
        or re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", encoded) is None
        or (size is not None and (type(size) is not int or not 0 < size <= _REFERENCE_LIMIT))
    ):
        raise _reference_invalid()
    try:
        decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if len(decoded) > _REFERENCE_LIMIT or (size is not None and size != len(decoded)):
            raise _reference_invalid()
        with Image.open(BytesIO(decoded), formats=(format_name,)) as image, BytesIO() as output:
            if image.width * image.height > 12_000_000 or max(image.size) > 6000 or getattr(image, "n_frames", 1) != 1:
                raise _reference_invalid()
            ImageOps.exif_transpose(image, in_place=True)
            image.thumbnail((1600, 1600))
            with image.convert("RGBA") as pixels, Image.new("RGB", image.size, "white") as preview:
                preview.paste(pixels, mask=pixels.getchannel("A"))
                preview.save(output, "JPEG", quality=90)
            return output.getvalue()
    except (binascii.Error, OSError, Image.DecompressionBombError, ValueError, EOFError, SyntaxError):
        raise _reference_invalid() from None


def _pilot_label_id(labels: object) -> str:
    if not isinstance(labels, list):
        raise GmailPilotError("gmail_pilot_invalid_response", "Gmail returned invalid labels.")
    candidates = [
        item.get("id")
        for item in labels
        if isinstance(item, dict) and item.get("type") == "user" and item.get("name") == PILOT_LABEL
    ]
    if len(candidates) == 1 and _ascii_value(candidates[0], 200):
        return candidates[0]
    raise GmailPilotError(
        "gmail_pilot_label_missing", f"Create the Gmail label {PILOT_LABEL} and apply it to a test email."
    )


class _CallbackServer(HTTPServer):
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(3)
        return connection, address


def _find_authorization_callback(path: str, state: str) -> tuple[bool, str | None]:
    if len(path) > 4096:
        return False, None
    try:
        target = urlsplit(path)
        params = parse_qs(target.query, max_num_fields=12)
    except ValueError:
        return False, None
    actual = params.get("state", [])
    if (
        target.scheme
        or target.netloc
        or target.path != "/"
        or len(actual) != 1
        or not actual[0].isascii()
        or not hmac.compare_digest(actual[0], state)
    ):
        return False, None
    code = params.get("code", [])
    if "error" in params:
        return True, None
    if len(code) == 1 and _ascii_value(code[0], 2048):
        return True, code[0]
    return False, None


def _authorize(client: _DesktopClient) -> tuple[str, str, str]:
    state = token_urlsafe(32)
    verifier = token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    outcome = []

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            expected_host = f"127.0.0.1:{self.server.server_port}"
            valid, code = (
                _find_authorization_callback(self.path, state)
                if self.headers.get("Host") == expected_host
                else (False, None)
            )
            if valid:
                outcome.append(code)
            message = (
                b"Authorization response received. Return to SpecSync setup."
                if valid
                else b"This request does not match the active SpecSync authorization."
            )
            try:
                self.send_response(200 if valid else 400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(message)))
                self.end_headers()
                self.wfile.write(message)
            except OSError:
                pass

    with _CallbackServer(("127.0.0.1", 0), Callback) as server:
        server.timeout = 1
        redirect = f"http://127.0.0.1:{server.server_port}/"
        query = urlencode(
            {
                "client_id": client.client_id,
                "redirect_uri": redirect,
                "response_type": "code",
                "scope": READONLY_SCOPE,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent select_account",
            }
        )
        if not webbrowser.open(f"{_AUTHORIZE}?{query}", new=1):
            raise GmailPilotError(
                "gmail_pilot_browser_unavailable", "Windows could not open Google authorization in a browser."
            )
        deadline = monotonic() + 240
        while not outcome and monotonic() < deadline:
            server.handle_request()
    if not outcome:
        raise GmailPilotError(
            "gmail_pilot_authorization_timeout", "Google authorization timed out. Run the setup again."
        )
    if outcome[0] is None:
        raise GmailPilotError(
            "gmail_pilot_access_denied", "Gmail authorization was declined. No credentials were saved."
        )
    return outcome[0], verifier, redirect


def connect(directory: Path, client_file: Path) -> None:
    if sys.platform != "win32":
        raise GmailPilotError(
            "gmail_pilot_windows_only", "The local Gmail connection requires Windows user encryption."
        )
    client = _load_desktop_client(client_file)
    try:
        prior = _Grant.load(directory)
    except GmailPilotError as exc:
        if exc.code not in {"gmail_pilot_not_configured", "gmail_pilot_credentials_unreadable"}:
            raise
        prior = None
    print(
        "Use the Google page in your system browser to select the Gmail account and grant read-only access.", flush=True
    )
    code, verifier, redirect = _authorize(client)
    transport = _Transport()
    try:
        reply = transport.request(
            _TOKEN,
            form={
                **client.token_form(),
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect,
            },
        )
        access = _access_token(reply)
        refresh = reply.get("refresh_token")
        if not _ascii_value(refresh, 4096):
            raise _reauthorize()
        mailbox = _profile_mailbox(transport.request(f"{_MAILBOX}/profile", access_token=access))
    except _GoogleResponseError as exc:
        raise _public_error(exc) from None
    if prior is not None and mailbox != prior.mailbox:
        raise GmailPilotError(
            "gmail_pilot_account_mismatch", "Disconnect the current Gmail account before switching accounts."
        )
    _Grant(client, refresh, mailbox).save(directory)
    print(
        f"Gmail connected for read-only sync. Apply {PILOT_LABEL} to a test email, then open Communications.",
        flush=True,
    )


def disconnect(directory: Path) -> None:
    if not GmailPilotClient.configured(directory):
        print("No local Gmail grant is saved.")
        return
    grant = _Grant.load(directory)
    try:
        _Transport().request(_REVOKE, form={"token": grant.refresh_token}, expect_json=False)
    except _GoogleResponseError as exc:
        if exc.token_error != "invalid_token":
            raise _public_error(exc) from None
    (directory / _GRANT_NAME).unlink(missing_ok=True)
    print("Gmail authorization disconnected. Imported messages are retained.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--client-file", type=Path)
    modes.add_argument("--disconnect", action="store_true")
    args = parser.parse_args()
    try:
        if args.disconnect:
            disconnect(args.directory)
        else:
            connect(args.directory, args.client_file)
    except GmailPilotError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, OSError):
        print("Gmail setup did not finish. Return to the terminal and try again.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
