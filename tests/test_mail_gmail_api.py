"""The Gmail REST client: `istota.mail.gmail_api`.

What matters: a send is a media upload of the RFC 822 bytes (not the base64
`raw` field), on the thread asked for; Gmail's own Message-ID is read back; an
id that is not Gmail-shaped is refused before any request; every failure is a
reason from a closed set and nothing Google wrote reaches the error.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from istota import db
from istota.config import Config, GoogleWorkspaceConfig
from istota.mail import gmail_api
from istota.mail.gmail_api import GmailError

TOKEN = "ya29.test-token"
UPSTREAM_TEXT = "quota exceeded for project 1234 user alice@example.org"


@pytest.fixture
def requests(monkeypatch):
    """Every request recorded; ``answers`` decides each reply by path."""
    calls: list[httpx.Request] = []
    answers: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        for suffix, reply in answers.items():
            if request.url.path.endswith(suffix):
                return reply(request) if callable(reply) else reply
        return httpx.Response(200, json={})

    def new_client():
        return httpx.Client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(gmail_api, "new_client", new_client)
    return {"calls": calls, "answers": answers}


def _parts(request: httpx.Request) -> list[tuple[str, bytes]]:
    """The multipart/related body as ``(content type, payload)`` pairs."""
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/related; boundary=")
    boundary = content_type.split("boundary=", 1)[1].encode()
    pieces = request.content.split(b"--" + boundary)
    assert pieces[-1].strip() == b"--"
    parsed = []
    for piece in pieces[1:-1]:
        head, _, payload = piece.lstrip(b"\r\n").partition(b"\r\n\r\n")
        parsed.append((head.decode().split(":", 1)[1].strip(), payload.rstrip(b"\r\n")))
    return parsed


class TestTheClient:
    def test_it_ignores_the_environment_and_follows_no_redirect(self):
        with gmail_api.new_client() as client:
            assert client.trust_env is False
            assert client.follow_redirects is False

    def test_the_token_is_a_bearer_header(self, requests):
        gmail_api.list_labels(TOKEN)
        [request] = requests["calls"]
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.url.host == "gmail.googleapis.com"
        assert request.url.path == "/gmail/v1/users/me/labels"


class TestSend:
    MESSAGE = b"From: alice@example.org\r\nTo: dana@example.net\r\nSubject: hi\r\n\r\nhello\r\n"

    def test_a_send_is_a_media_upload_of_the_message_bytes(self, requests):
        requests["answers"]["/messages/send"] = httpx.Response(
            200, json={"id": "18c0ffee", "threadId": "18c0beef"},
        )
        answer = gmail_api.send_raw(TOKEN, self.MESSAGE)
        [request] = requests["calls"]
        assert request.method == "POST"
        assert request.url.path == "/upload/gmail/v1/users/me/messages/send"
        assert request.url.params["uploadType"] == "multipart"
        [(meta_type, meta), (body_type, body)] = _parts(request)
        assert meta_type.startswith("application/json")
        assert json.loads(meta) == {}
        assert body_type == "message/rfc822"
        assert body == self.MESSAGE.rstrip(b"\r\n")
        assert b"raw" not in meta
        assert answer == {"id": "18c0ffee", "threadId": "18c0beef"}

    def test_a_reply_names_its_thread(self, requests):
        requests["answers"]["/messages/send"] = httpx.Response(
            200, json={"id": "18c0ffee", "threadId": "18c0beef"},
        )
        gmail_api.send_raw(TOKEN, self.MESSAGE, thread_id="18c0beef")
        [(_, meta), _] = _parts(requests["calls"][0])
        assert json.loads(meta) == {"threadId": "18c0beef"}

    def test_a_malformed_thread_id_sends_nothing(self, requests):
        with pytest.raises(GmailError) as raised:
            gmail_api.send_raw(TOKEN, self.MESSAGE, thread_id="../../evil")
        assert raised.value.reason == "not_found"
        assert requests["calls"] == []

    def test_a_message_over_gmails_limit_is_refused_before_the_upload(self, requests, monkeypatch):
        monkeypatch.setattr(gmail_api, "MAX_MESSAGE_BYTES", 64)
        with pytest.raises(GmailError) as raised:
            gmail_api.send_raw(TOKEN, b"x" * 65)
        assert raised.value.reason == "message_too_large"
        assert requests["calls"] == []

    def test_gmails_own_size_refusal_is_message_too_large(self, requests):
        requests["answers"]["/messages/send"] = httpx.Response(413, text=UPSTREAM_TEXT)
        with pytest.raises(GmailError) as raised:
            gmail_api.send_raw(TOKEN, self.MESSAGE)
        assert raised.value.reason == "message_too_large"
        assert raised.value.status == 413


class TestTheMessageIdReadBack:
    def test_the_stored_header_is_read_with_a_metadata_get(self, requests):
        requests["answers"]["/messages/18c0ffee"] = httpx.Response(200, json={
            "id": "18c0ffee",
            "payload": {"headers": [{"name": "Message-Id", "value": "<CAG123@mail.gmail.com>"}]},
        })
        assert gmail_api.message_id_header(TOKEN, "18c0ffee") == "<CAG123@mail.gmail.com>"
        [request] = requests["calls"]
        assert request.method == "GET"
        assert request.url.params["format"] == "metadata"
        assert request.url.params.get_list("metadataHeaders") == ["Message-ID"]

    def test_no_header_reads_as_none(self, requests):
        requests["answers"]["/messages/18c0ffee"] = httpx.Response(200, json={"payload": {}})
        assert gmail_api.message_id_header(TOKEN, "18c0ffee") is None


class TestIds:
    @pytest.mark.parametrize("bad", [
        "", "../labels", "18c0ffee?alt=media", "18c0ffee/attachments", "a" * 65,
        "18c0 ffee", "18c0ffee#x", "18c0ffee\\x", 123, None,
    ])
    def test_a_malformed_message_id_is_refused_before_any_request(self, requests, bad):
        for call in (
            lambda: gmail_api.get_message(TOKEN, bad),
            lambda: gmail_api.get_thread(TOKEN, bad),
            lambda: gmail_api.trash(TOKEN, bad),
            lambda: gmail_api.modify_labels(TOKEN, bad, add=["STARRED"]),
            lambda: gmail_api.get_attachment(TOKEN, bad, "ANGjdJ_attachment-1"),
            lambda: gmail_api.message_id_header(TOKEN, bad),
        ):
            with pytest.raises(GmailError) as raised:
                call()
            assert raised.value.reason == "not_found"
        assert requests["calls"] == []

    @pytest.mark.parametrize("bad", ["", "../x", "a/b", "a?b", "a#b", "a" * 2049])
    def test_a_malformed_attachment_id_is_refused(self, requests, bad):
        with pytest.raises(GmailError):
            gmail_api.get_attachment(TOKEN, "18c0ffee", bad)
        assert requests["calls"] == []

    def test_an_attachment_id_may_carry_url_safe_characters(self, requests):
        requests["answers"]["/attachments/ANGjdJ_a-b"] = httpx.Response(200, json={"size": 3})
        assert gmail_api.get_attachment(TOKEN, "18c0ffee", "ANGjdJ_a-b") == {"size": 3}

    def test_a_malformed_label_id_is_refused(self, requests):
        with pytest.raises(GmailError):
            gmail_api.modify_labels(TOKEN, "18c0ffee", add=["INBOX&x=1"])
        assert requests["calls"] == []


class TestReads:
    def test_list_messages_passes_the_query_and_labels(self, requests):
        requests["answers"]["/messages"] = httpx.Response(200, json={"messages": [{"id": "a1"}]})
        answer = gmail_api.list_messages(TOKEN, q="from:dana", label_ids=["INBOX", "UNREAD"],
                                         max_results=5)
        [request] = requests["calls"]
        assert request.url.params["q"] == "from:dana"
        assert request.url.params.get_list("labelIds") == ["INBOX", "UNREAD"]
        assert request.url.params["maxResults"] == "5"
        assert answer == {"messages": [{"id": "a1"}]}

    def test_modify_and_trash_are_posts(self, requests):
        gmail_api.modify_labels(TOKEN, "18c0ffee", add=["STARRED"], remove=["UNREAD"])
        gmail_api.trash(TOKEN, "18c0ffee")
        modify, trash = requests["calls"]
        assert modify.method == "POST" and modify.url.path.endswith("/messages/18c0ffee/modify")
        assert json.loads(modify.content) == {"addLabelIds": ["STARRED"], "removeLabelIds": ["UNREAD"]}
        assert trash.method == "POST" and trash.url.path.endswith("/messages/18c0ffee/trash")

    def test_profile(self, requests):
        requests["answers"]["/profile"] = httpx.Response(200, json={"emailAddress": "a@example.org"})
        assert gmail_api.profile(TOKEN) == {"emailAddress": "a@example.org"}

    def test_the_account_address_is_the_profiles(self, requests):
        requests["answers"]["/profile"] = httpx.Response(200, json={"emailAddress": "a@example.org"})
        assert gmail_api.account_address(TOKEN) == "a@example.org"

    @pytest.mark.parametrize("answer", [{}, {"emailAddress": ""}, {"emailAddress": "a@b\r\nBcc: x"}])
    def test_a_profile_with_no_usable_address_is_unavailable(self, requests, answer):
        requests["answers"]["/profile"] = httpx.Response(200, json=answer)
        with pytest.raises(GmailError) as raised:
            gmail_api.account_address(TOKEN)
        assert raised.value.reason == "gmail_unavailable"


class TestErrors:
    @pytest.mark.parametrize("status, reason", [
        (401, "reconnect"), (403, "gmail_refused"), (404, "not_found"),
        (413, "message_too_large"), (400, "gmail_unavailable"), (429, "gmail_unavailable"),
        (500, "gmail_unavailable"), (503, "gmail_unavailable"), (302, "gmail_unavailable"),
    ])
    def test_a_status_maps_to_one_reason(self, requests, status, reason):
        requests["answers"]["/labels"] = httpx.Response(
            status, json={"error": {"message": UPSTREAM_TEXT}},
            headers={"location": "https://elsewhere.example/"} if status == 302 else {},
        )
        with pytest.raises(GmailError) as raised:
            gmail_api.list_labels(TOKEN)
        assert raised.value.reason == reason
        assert raised.value.reason in gmail_api.REASONS
        assert raised.value.status == status

    def test_nothing_google_wrote_reaches_the_error_or_the_log(self, requests, caplog):
        requests["answers"]["/labels"] = httpx.Response(500, json={"error": {"message": UPSTREAM_TEXT}})
        with caplog.at_level("DEBUG"):
            with pytest.raises(GmailError) as raised:
                gmail_api.list_labels(TOKEN)
        assert UPSTREAM_TEXT not in str(raised.value)
        assert UPSTREAM_TEXT not in repr(raised.value)
        assert UPSTREAM_TEXT not in caplog.text
        assert TOKEN not in caplog.text

    def test_a_network_failure_is_unavailable(self, monkeypatch):
        def handler(request):
            raise httpx.ConnectError("boom", request=request)
        monkeypatch.setattr(gmail_api, "new_client",
                            lambda: httpx.Client(transport=httpx.MockTransport(handler)))
        with pytest.raises(GmailError) as raised:
            gmail_api.list_labels(TOKEN)
        assert raised.value.reason == "gmail_unavailable"
        assert raised.value.status is None

    def test_an_unreadable_answer_is_unavailable(self, requests):
        requests["answers"]["/labels"] = httpx.Response(200, text="<html>")
        with pytest.raises(GmailError) as raised:
            gmail_api.list_labels(TOKEN)
        assert raised.value.reason == "gmail_unavailable"

    def test_a_passed_client_is_used_and_left_open(self, requests):
        calls = []
        client = httpx.Client(transport=httpx.MockTransport(
            lambda r: calls.append(r) or httpx.Response(200, json={"labels": []})))
        gmail_api.list_labels(TOKEN, client=client)
        gmail_api.list_labels(TOKEN, client=client)
        assert len(calls) == 2 and requests["calls"] == []
        client.close()


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


class TestBodies:
    def test_the_first_plain_and_html_parts(self):
        payload = {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "multipart/alternative", "parts": [
                {"mimeType": "text/plain", "body": {"data": _b64("plain one")}},
                {"mimeType": "text/html", "body": {"data": _b64("<p>html</p>")}},
            ]},
            {"mimeType": "text/html", "body": {"data": _b64("<p>second</p>")}},
        ]}
        # Breadth first: the shallower html part wins, the nested plain one is
        # the only plain part.
        assert gmail_api.message_bodies(payload) == ("plain one", "<p>second</p>")

    def test_unpadded_and_broken_data(self):
        assert gmail_api.b64url_decode(_b64("héllo")) == "héllo"
        assert gmail_api.b64url_decode("!!!") == ""


class TestGmailLevel:
    GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
    GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
    DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"

    @pytest.fixture
    def setup(self, tmp_path):
        config = Config(
            db_path=tmp_path / "istota.db",
            google_workspace=GoogleWorkspaceConfig(
                enabled=True, client_id="id", client_secret="secret",
                scopes=[self.GMAIL_READONLY, self.GMAIL_MODIFY, self.DRIVE_READONLY],
            ),
        )
        db.init_db(config.db_path)
        return config

    def _grant(self, config, scopes, *, refused=False):
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, "
                "token_expiry, scopes, refused_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("alice", b"x", b"x", "2099-01-01T00:00:00", json.dumps(scopes),
                 "2026-01-01 00:00:00" if refused else None),
            )
            conn.commit()

    def _access(self, config):
        with db.get_db(config.db_path) as conn:
            return gmail_api.gmail_access(conn, config, "alice")

    def test_no_row_is_none(self, setup):
        assert self._access(setup) is None

    def test_no_gmail_scope_is_none(self, setup):
        self._grant(setup, [self.DRIVE_READONLY])
        assert self._access(setup) is None

    def test_readonly_and_full(self, setup):
        self._grant(setup, [self.GMAIL_READONLY])
        access = self._access(setup)
        assert (access.level, access.permission, access.refused) == ("readonly", "read", False)
        with db.get_db(setup.db_path) as conn:
            conn.execute("UPDATE google_oauth_tokens SET scopes = ?",
                         (json.dumps([self.GMAIL_MODIFY]),))
            conn.commit()
        access = self._access(setup)
        assert (access.level, access.permission) == ("full", "read_send")

    def test_the_ceiling_cuts_the_grant(self, setup):
        self._grant(setup, [self.GMAIL_READONLY, self.GMAIL_MODIFY])
        setup.google_workspace.scopes = [self.GMAIL_READONLY, self.DRIVE_READONLY]
        assert self._access(setup).level == "readonly"
        setup.google_workspace.scopes = [self.DRIVE_READONLY]
        assert self._access(setup) is None

    def test_a_refused_row_is_marked(self, setup):
        self._grant(setup, [self.GMAIL_READONLY], refused=True)
        assert self._access(setup).refused is True

    def test_google_off_is_none(self, setup):
        self._grant(setup, [self.GMAIL_MODIFY])
        setup.google_workspace.enabled = False
        assert self._access(setup) is None
