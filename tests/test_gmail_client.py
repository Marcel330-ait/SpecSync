import base64
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, build_opener

import pytest
from PIL import Image
from specsync.agents import gmail_client as gmail

MAILBOX = "pilot-owner@example.test"
CLIENT_ID = "example-desktop.apps.googleusercontent.com"
REFRESH = "fixture-refresh-token"
TOKEN = "fixture-access-token"
LABEL_ID = "Label_77"


class FixtureTransport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def request(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def desktop_client():
    return gmail._DesktopClient(CLIENT_ID, "test-only-client-secret")


def grant():
    return gmail._Grant(desktop_client(), REFRESH, MAILBOX)


def credentials(**extra):
    return {"access_token": TOKEN, "token_type": "Bearer", "scope": gmail.READONLY_SCOPE, **extra}


def message(identifier, labels):
    body = base64.urlsafe_b64encode(b"Can you find a test jacket?").decode("ascii")
    return {
        "id": identifier,
        "threadId": f"thread-{identifier}",
        "labelIds": labels,
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "From", "value": "Demo Buyer <buyer@example.test>"}],
            "body": {"data": body},
        },
    }


def test_fetch_is_label_scoped_and_revalidates_provider_data_before_parse():
    transport = FixtureTransport(
        [
            credentials(),
            {"emailAddress": MAILBOX},
            {"labels": [{"type": "user", "name": gmail.PILOT_LABEL, "id": LABEL_ID}]},
            {
                "messages": [{"id": key} for key in ("unique", "removed-label", "sent", "deleted", "unique")],
                "nextPageToken": "only-report-that-more-exists",
            },
            message("unique", [LABEL_ID]),
            message("removed-label", ["INBOX"]),
            message("sent", [LABEL_ID, "SENT"]),
            gmail._GoogleResponseError(404, None),
        ]
    )
    result = gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages()
    assert result.mailbox == MAILBOX
    assert result.skipped == 4 and result.has_more
    (parsed,) = result.messages
    assert parsed.body == "Can you find a test jacket?"
    assert parsed.recipient_id == MAILBOX
    assert transport.calls[0][1]["form"]["refresh_token"] == REFRESH
    assert transport.calls[0][0] == "https://oauth2.googleapis.com/token"
    assert transport.calls[1][0] == "https://gmail.googleapis.com/gmail/v1/users/me/profile"
    assert parse_qs(urlsplit(transport.calls[3][0]).query) == {
        "labelIds": [LABEL_ID],
        "includeSpamTrash": ["false"],
        "maxResults": ["10"],
    }
    assert all(parts[1]["access_token"] == TOKEN and TOKEN not in parts[0] for parts in transport.calls[1:])
    assert len(transport.calls) == 8


def thread_message(identifier, timestamp, labels, sender="buyer@example.test", *, thread_id="tracked-thread"):
    raw = message(identifier, labels)
    raw.update(threadId=thread_id, internalDate=str(timestamp))
    raw["payload"]["headers"] = [{"name": "From", "value": sender}]
    return raw


def test_tracked_gmail_thread_fetches_only_later_replies_from_original_sender():
    later = thread_message("budget", 1050, ["INBOX"])
    transport = FixtureTransport(
        [
            credentials(),
            {"emailAddress": MAILBOX},
            {"labels": [{"type": "user", "name": gmail.PILOT_LABEL, "id": LABEL_ID}]},
            {"messages": []},
            {
                "id": "tracked-thread",
                "messages": [
                    later,
                    thread_message("anchor", 1000, [LABEL_ID, "INBOX"]),
                    thread_message("old-unlabeled", 990, ["INBOX"]),
                    thread_message("known", 1001, ["INBOX"]),
                    thread_message("other-party", 1010, ["INBOX"], "other@example.test"),
                    thread_message("sent", 1020, [LABEL_ID, "SENT"]),
                    thread_message("own-email", 1030, ["INBOX"], MAILBOX),
                    thread_message("spam", 1040, ["SPAM"]),
                    thread_message("other-thread", 1060, ["INBOX"], thread_id="another"),
                    thread_message("modified", 1070, ["INBOX"]),
                ],
            },
            later,
            thread_message("modified", 1070, ["INBOX"], "changed@example.test"),
        ]
    )
    tracked = gmail.TrackedGmailThread("tracked-thread", "BUYER@EXAMPLE.TEST", 1000, frozenset({"anchor", "known"}))
    result = gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages(tracked_threads=(tracked,))
    assert result.follow_up_ids == {"budget"}
    assert [item.provider_message_id for item in result.messages] == ["budget"]
    assert result.skipped == 1
    metadata_url = urlsplit(transport.calls[4][0])
    assert metadata_url.path.endswith("/threads/tracked-thread")
    assert parse_qs(metadata_url.query)["format"] == ["metadata"]
    assert parse_qs(metadata_url.query)["metadataHeaders"] == ["From"]
    assert [urlsplit(url).path.rsplit("/", 1)[-1] for url, _ in transport.calls[5:]] == ["budget", "modified"]


def test_gmail_follow_ups_stop_without_current_label_anchor():
    transport = FixtureTransport(
        [
            credentials(),
            {"emailAddress": MAILBOX},
            {"labels": [{"type": "user", "name": gmail.PILOT_LABEL, "id": LABEL_ID}]},
            {},
            {
                "id": "tracked-thread",
                "messages": [
                    thread_message("removed-label", 1000, ["INBOX"]),
                    thread_message("unlabeled-reply", 1020, ["INBOX"]),
                    thread_message("unrelated-label", 900, [LABEL_ID], "other@example.test"),
                ],
            },
        ]
    )
    tracked = gmail.TrackedGmailThread("tracked-thread", "buyer@example.test", 1000)
    result = gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages(tracked_threads=(tracked,))
    assert result.messages == () and result.follow_up_ids == frozenset() and len(transport.calls) == 5


@pytest.mark.parametrize("scope", ["https://mail.google.com/", f"{gmail.READONLY_SCOPE} other", [], ""])
def test_broader_or_missing_granted_scope_is_rejected_when_google_reports_it(scope):
    transport = FixtureTransport([credentials(scope=scope)])
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages()
    assert caught.value.code == "gmail_pilot_access_denied"
    assert len(transport.calls) == 1


def test_mailbox_identity_is_checked_before_reading_labels_or_messages():
    transport = FixtureTransport([credentials(), {"emailAddress": "wrong-mailbox@example.test"}])
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages()
    assert caught.value.code == "gmail_pilot_account_mismatch"
    assert len(transport.calls) == 2


def test_users_without_pilot_label_must_create_it_before_any_content_is_fetched():
    transport = FixtureTransport(
        [credentials(), {"emailAddress": MAILBOX}, {"labels": [{"type": "system", "name": "INBOX"}]}]
    )
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages()
    assert caught.value.code == "gmail_pilot_label_missing"
    assert len(transport.calls) == 3


@pytest.mark.parametrize("remote", [False, True])
def test_labeled_reference_image_preview_validates_and_reencodes_jpeg(remote):
    with Image.new("RGB", (20, 30), "red") as image, BytesIO() as buffer:
        exif = Image.Exif()
        exif[274] = 6
        image.save(buffer, "JPEG", exif=exif)
        data = buffer.getvalue()
    reference = {"size": len(data), "data": base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")}
    raw = message("photo", [LABEL_ID])
    raw["payload"].update(
        mimeType="image/jpeg",
        filename="reference.jpeg",
        body={"size": len(data), "attachmentId": "attachment"} if remote else reference,
    )
    transport = FixtureTransport(
        [
            credentials(),
            {"emailAddress": MAILBOX},
            {"labels": [{"type": "user", "name": gmail.PILOT_LABEL, "id": LABEL_ID}]},
            raw,
        ]
        + ([reference] if remote else [])
    )
    preview = gmail.GmailPilotClient(grant(), transport).reference_image("photo", 0)
    with Image.open(BytesIO(preview)) as image:
        assert image.format == "JPEG" and image.size == (30, 20) and not image.getexif()
    assert len(transport.calls) == (5 if remote else 4)


def test_reference_requires_current_label_before_remote_attachment_fetch():
    transport = FixtureTransport(
        [
            credentials(),
            {"emailAddress": MAILBOX},
            {"labels": [{"type": "user", "name": gmail.PILOT_LABEL, "id": LABEL_ID}]},
            message("photo", ["INBOX"]),
        ]
    )
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient(grant(), transport).reference_image("photo", 0)
    assert caught.value.code == "gmail_reference_not_found" and len(transport.calls) == 4


def test_token_error_summarizes_expiration_without_exposing_oauth_details():
    transport = FixtureTransport([gmail._GoogleResponseError(400, "invalid_grant")])
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient(grant(), transport).fetch_labeled_messages()
    assert caught.value.code == "gmail_pilot_reauthorize"
    assert REFRESH not in str(caught.value)


def test_desktop_credentials_cannot_configure_arbitrary_auth_or_token_server(tmp_path):
    path = tmp_path / "client.json"
    client = {
        "client_id": CLIENT_ID,
        "client_secret": "test-only-client-secret",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    path.write_text(json.dumps({"installed": client}), encoding="utf-8")
    assert gmail._load_desktop_client(path).client_id == CLIENT_ID
    for payload in (
        {"web": client},
        {"installed": {**client, "token_uri": "https://untrusted.example.test/token"}},
        {"installed": {**client, "auth_uri": []}},
    ):
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(gmail.GmailPilotError) as caught:
            gmail._load_desktop_client(path)
        assert caught.value.code == "gmail_pilot_client_invalid"


def test_callback_rejects_invalid_state_and_pkce_verifier_matches_challenge(monkeypatch):
    received = {}
    with ThreadPoolExecutor(max_workers=1) as executor:

        def open_google(url, *, new):
            assert new == 1
            parsed = urlsplit(url)
            assert parsed.hostname == "accounts.google.com" and parsed.scheme == "https"
            for key, values in parse_qs(parsed.query).items():
                received[key] = values[0]

            def complete_browser_flow():
                browser = build_opener(ProxyHandler({}))
                redirect = received["redirect_uri"]
                with pytest.raises(HTTPError) as rejected:
                    browser.open(redirect + "?state=wrong&code=attacker", timeout=4)
                assert rejected.value.code == 400
                query = urlencode({"state": received["state"], "code": "test-authorization-code"})
                with browser.open(f"{redirect}?{query}", timeout=4) as saved:
                    assert saved.status == 200
                    assert saved.headers["Cache-Control"] == "no-store"
                    assert b"test-authorization-code" not in saved.read()

            received["response"] = executor.submit(complete_browser_flow)
            return True

        monkeypatch.setattr(gmail.webbrowser, "open", open_google)
        code, verifier, redirect = gmail._authorize(desktop_client())
        received["response"].result(timeout=5)
    assert code == "test-authorization-code"
    assert redirect == received["redirect_uri"]
    assert urlsplit(redirect).hostname == "127.0.0.1"
    assert received["scope"] == gmail.READONLY_SCOPE
    assert received["code_challenge_method"] == "S256"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    assert challenge.rstrip(b"=").decode("ascii") == received["code_challenge"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI is available only on Windows")
def test_current_windows_user_encryption_round_trip_and_revocation(tmp_path, monkeypatch):
    assert not gmail.GmailPilotClient.configured(tmp_path)
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.GmailPilotClient.from_directory(tmp_path)
    assert caught.value.code == "gmail_pilot_not_configured"

    grant().save(tmp_path)
    assert gmail.GmailPilotClient.configured(tmp_path)
    (stored,) = tmp_path.iterdir()
    assert REFRESH.encode("ascii") not in stored.read_bytes()
    assert MAILBOX.encode("ascii") not in stored.read_bytes()
    assert gmail.GmailPilotClient.from_directory(tmp_path).mailbox == MAILBOX
    assert gmail._Grant.load(tmp_path).refresh_token == REFRESH
    assert REFRESH not in repr(gmail._Grant.load(tmp_path))

    transport = FixtureTransport([{}])
    monkeypatch.setattr(gmail, "_Transport", lambda: transport)
    gmail.disconnect(tmp_path)
    assert transport.calls == [
        ("https://oauth2.googleapis.com/revoke", {"form": {"token": REFRESH}, "expect_json": False})
    ]
    assert not gmail.GmailPilotClient.configured(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI is available only on Windows")
def test_disconnect_provider_failure_leaves_encrypted_grant_available_for_retry(tmp_path, monkeypatch):
    grant().save(tmp_path)
    monkeypatch.setattr(gmail, "_Transport", lambda: FixtureTransport([gmail._GoogleResponseError(503, None)]))
    with pytest.raises(gmail.GmailPilotError) as caught:
        gmail.disconnect(tmp_path)
    assert caught.value.code == "gmail_pilot_google_unavailable"
    assert gmail.GmailPilotClient.configured(tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI is available only on Windows")
def test_fresh_consent_recovers_a_corrupt_local_grant(tmp_path, monkeypatch):
    client = desktop_client()
    client_file = tmp_path / "credentials.json"
    client_file.write_text(
        json.dumps(
            {
                "installed": {
                    **client.token_form(),
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            }
        ),
        encoding="utf-8",
    )
    directory = tmp_path / "local"
    directory.mkdir()
    (directory / "grant.dpapi").write_bytes(b"corrupt-local-credential")
    oauth_reply = credentials(refresh_token=REFRESH)
    transport = FixtureTransport([oauth_reply, {"emailAddress": MAILBOX}])
    monkeypatch.setattr(gmail, "_authorize", lambda _client: ("test-code", "test-verifier", "http://127.0.0.1:9876/"))
    monkeypatch.setattr(gmail, "_Transport", lambda: transport)
    gmail.connect(directory, client_file)
    assert transport.calls[0][1]["form"] == {
        **client.token_form(),
        "grant_type": "authorization_code",
        "code": "test-code",
        "code_verifier": "test-verifier",
        "redirect_uri": "http://127.0.0.1:9876/",
    }
    assert gmail._Grant.load(directory).mailbox == MAILBOX
    assert REFRESH.encode("ascii") not in (directory / "grant.dpapi").read_bytes()
