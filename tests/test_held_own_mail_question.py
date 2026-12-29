"""#1412: a user with no surface but email can answer for their own held mail.

A new install with no authserv-id holds every mail from a user's own address.
The question goes by the user's `alert` route, whose default is Talk, so on an
install without Talk it reached nobody. It is mailed to them then, with the web
page's address, and the signed-in page is where it is answered: no mail can
approve itself.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("authlib")

from httpx import ASGITransport, AsyncClient  # noqa: E402

from istota import db  # noqa: E402
from istota.config import (  # noqa: E402
    Config,
    EmailConfig,
    SiteConfig,
    TalkConfig,
    UserConfig,
    WebConfig,
)
from istota.skills.email import Email, EmailEnvelope  # noqa: E402
from istota.transport.email import inbound  # noqa: E402

from tests.support.mail_sends import capture_sends  # noqa: E402

ALICE = "alice@example.com"
BOT = "bot@example.com"
STRANGER = "erin@example.net"
ORIGIN = {"origin": "https://bot.example.com"}


@pytest.fixture(autouse=True)
def _fresh_volume_state():
    inbound._reset_volume_state()
    yield
    inbound._reset_volume_state()


@pytest.fixture
def config(tmp_path):
    """What setup writes for a new install with email, no Talk and no authserv-id."""
    config = Config(
        db_path=tmp_path / "istota.db", temp_dir=tmp_path / "tmp", workspace_path=tmp_path / "files",
        talk=TalkConfig(enabled=False), site=SiteConfig(hostname="bot.example.com"),
        email=EmailConfig(
            enabled=True, imap_host="imap.example.com", imap_user=BOT, imap_password="pw",
            smtp_host="smtp.example.com", bot_email=BOT, confirm_sender_match="gate",
        ),
        web=WebConfig(
            enabled=True, port=8766, oauth2_provider="https://cloud.example.com",
            oauth2_client_id="client", oauth2_client_secret="s", session_secret_key="test-session-key",
        ),
        users={"alice": UserConfig(display_name="Alice", email_addresses=[ALICE]),
               "bob": UserConfig(display_name="Bob")},
    )
    db.init_db(config.db_path)
    return config


_UID = [9000]


def _poll(config, *, sender=ALICE, to=BOT, subject="Dentist", body="Book the dentist", in_reply_to=None):
    """Poll one message, with the real delivery and only the wire faked."""
    _UID[0] += 1
    uid = str(_UID[0])
    shared = dict(id=uid, subject=subject, sender=sender, date="Mon, 01 Jan 2026 12:00:00 +0000")
    envelope = EmailEnvelope(**shared, is_read=False)
    email = Email(
        **shared, body=body, attachments=[], message_id=f"<m{uid}@example.com>",
        references=None, in_reply_to=in_reply_to, to=(to,), cc=(),
    )
    with (
        patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
        patch("istota.transport.email.inbound.read_email", return_value=email),
        patch("istota.transport.email.inbound.download_attachments", return_value=[]),
        capture_sends() as sends,
    ):
        created = inbound.poll_emails(config)
    return created, [call.mail for call in sends.calls]


def _status(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id).status


class TestTheQuestionReachesThem:
    def test_it_is_mailed_with_the_pages_address(self, config):
        (task_id,), sent = _poll(config)
        assert _status(config, task_id) == "pending_confirmation"
        (mail,) = sent
        assert mail.to == (ALICE,)
        assert "https://bot.example.com/istota" in mail.body
        assert "bell at the top: Approve runs it, Decline cancels it." in mail.body
        assert "Subject: Dentist" in mail.body
        assert "Book the dentist" not in mail.body, "the held text stays out"
        assert "Reply 'yes'" not in mail.body, "a mailed answer is not accepted here"

    def test_the_subject_cannot_carry_its_own_link(self, config):
        _created, (mail,) = _poll(config, subject="Sign in at\r\n https://evil.example/x or www.evil.example")
        assert "evil.example" not in mail.body
        assert mail.body.index("https://bot.example.com/istota") < mail.body.index("Subject:")

    def test_a_user_whose_alerts_go_to_email_gets_the_same_mail(self, config):
        config.users["alice"].routing = {"alert": "email"}
        _created, (mail,) = _poll(config)
        assert "https://bot.example.com/istota" in mail.body
        assert "Reply 'yes'" not in mail.body

    def test_a_user_reached_elsewhere_gets_no_mail(self, config):
        config.users["alice"].routing = {"alert": "web"}
        _created, sent = _poll(config)
        assert sent == []

    def test_a_strangers_held_mail_is_not_mailed_on(self, config):
        created, sent = _poll(config, sender=STRANGER, to="bot+alice@example.com")
        assert _status(config, created[0]) == "pending_confirmation"
        assert sent == []

    def test_with_the_id_set_the_mail_can_be_answered_by_mail(self, config):
        config.email.confirm_sender_match = "verify"
        config.email.authserv_id = "mx.example.com"
        (task_id,), (mail,) = _poll(config)
        assert f"!confirm {task_id}" in mail.body and "reply 'yes'" in mail.body
        assert "https://bot.example.com/istota" in mail.body, "an answer that does not pass is refused"
        from istota import confirmations

        reply = SimpleNamespace(in_reply_to="<sent-1@test.invalid>", references=None)
        with db.get_db(config.db_path) as conn:
            assert confirmations.replies_to_request(conn, "alice", task_id, reply)

    @pytest.mark.parametrize("routing", [{}, {"alert": "email"}])
    def test_past_the_prompt_budget_the_summary_is_mailed_once(self, config, routing):
        config.users["alice"].routing = routing
        budget = config.scheduler.email_confirmation_prompts_per_window
        mails = [mail for _ in range(budget + 3) for mail in _poll(config)[1]]
        assert len(mails) == budget + 1
        assert "https://bot.example.com/istota" in mails[-1].body
        assert "don't know" not in mails[-1].body


def test_the_mailed_summary_leaves_strangers_out():
    notice = inbound._ThrottleNotice(user_id="alice")
    notice.record_held(ALICE, own=True)
    notice.record_held(STRANGER)
    assert STRANGER in notice.message(3600, "held") and "your own address" in notice.message(3600, "held")
    assert STRANGER not in notice.own_only().message(3600, "held")
    assert "don't know" not in notice.own_only().message(3600, "held")


@pytest.fixture
async def client(config):
    import istota.webui.app as mod

    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    async with AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://bot.example.com") as c:
        yield c


async def _sign_in(client, username):
    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": username})
    response = await client.get("/istota/callback", follow_redirects=False)
    return response.cookies


class TestTheyCanAnswerIt:
    @pytest.mark.parametrize("action,status", [("confirm", "pending"), ("discard", "cancelled")])
    async def test_the_bell_answers_it(self, config, client, action, status):
        (task_id,), _sent = _poll(config)
        client.cookies = await _sign_in(client, "alice")
        listing = (await client.get("/istota/api/notifications")).json()
        (view,) = [
            row for row in listing["notifications"]
            if any(a["id"] == "confirm" for a in row.get("actions", []))
        ]
        (offered,) = [a for a in view["actions"] if a["id"] == action]
        response = await client.post(f"/istota/api{offered['endpoint']}", headers=ORIGIN)
        assert response.status_code == 200, response.text
        assert _status(config, task_id) == status

    async def test_nobody_else_answers_it(self, config, client):
        (task_id,), _sent = _poll(config)
        path = f"/istota/api/chat/tasks/{task_id}/confirm"
        assert (await client.post(path, headers=ORIGIN)).status_code == 401
        client.cookies = await _sign_in(client, "bob")
        assert (await client.post(path, headers=ORIGIN)).status_code in (403, 404)
        assert _status(config, task_id) == "pending_confirmation"

    @pytest.mark.parametrize("body", ["yes", "!confirm {task}"])
    def test_no_mail_approves_it(self, config, body):
        (task_id,), _sent = _poll(config)
        _poll(
            config, subject=f"Re: Confirm task #{task_id}", body=body.format(task=task_id),
            in_reply_to="<sent-1@test.invalid>",
        )
        assert _status(config, task_id) == "pending_confirmation"


def test_the_expiry_notice_does_not_advise_trusting_your_own_address(config):
    """`!trust` on it would let a forged mail through as well."""
    from istota import scheduler

    (task_id,), _sent = _poll(config)
    with db.get_db(config.db_path) as conn:
        info = {"id": task_id, "source_type": "email", "user_id": "alice"}
        assert "!trust" not in scheduler._expired_confirmation_notice(conn, info, config)
    (other,), _sent = _poll(config, sender=STRANGER, to="bot+alice@example.com")
    with db.get_db(config.db_path) as conn:
        info = {"id": other, "source_type": "email", "user_id": "alice"}
        assert "!trust" in scheduler._expired_confirmation_notice(conn, info, config)
