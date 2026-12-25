"""A WhatsApp number set up on another phone is held until it is confirmed (#1384).

Driven through the batch and the replies it owes, since what a hold is for is
that nothing on either side of that seam treats the sender as the user.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import Config, EmailConfig, SmsConfig, UserConfig
from istota.transport.whatsapp import holds, outbound
from istota.transport.whatsapp._types import (
    InboundWhatsAppEvent,
    WhatsAppIdentityChange,
    WhatsAppSendResult,
    WhatsAppUserIdentity,
)
from istota.transport.whatsapp.providers import WhatsAppProviderAdapter
from istota.transport.whatsapp.providers.baileys import BAILEYS_CAPS as CAPS
from istota.transport.whatsapp.providers.whatsapp_cloud import CLOUD_CAPS
from istota.transport.whatsapp.webhook import (
    deliver_event_responses,
    handle_whatsapp_batch,
)
from istota.webui import auth, auth_mail

from .support.whatsapp_config import build_whatsapp_config

NUMBER = "+15551234567"
JID = "15551234567@s.whatsapp.net"
LID = "100000000000042@lid"
OTHER_LID = "100000000000099@lid"
KEY, NEW_KEY, THIRD_KEY = "a" * 64, "b" * 64, "c" * 64
BAILEYS = db.WHATSAPP_BAILEYS_PROVIDER
CLOUD = db.WHATSAPP_LEGACY_PROVIDER


@pytest.fixture
def config(tmp_path) -> Config:
    path = tmp_path / "istota.db"
    db.init_db(path)
    config = Config(
        db_path=path, temp_dir=tmp_path / "tmp",
        whatsapp=build_whatsapp_config(
            enabled=True, provider=BAILEYS, business_phone_number="+15551230000",
        ),
        email=EmailConfig(enabled=True, bot_email="bot@example.com"),
        users={"alice": UserConfig(
            display_name="Alice", email_addresses=["alice@example.com"],
        )},
    )
    with db.get_db(path) as conn:
        db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number=NUMBER)
    return config


@pytest.fixture
def sent(monkeypatch):
    requests = []

    async def send(request):
        requests.append(request)
        return WhatsAppSendResult(message_id=f"BOT{len(requests)}")

    adapter = WhatsAppProviderAdapter(
        name="baileys", caps=CAPS, parse_webhook=None, send=send, verify_signature=None,
    )
    monkeypatch.setattr(outbound, "active_adapter", lambda config: adapter)
    return requests


@pytest.fixture
def mailed(monkeypatch):
    mails = []

    def send(config, to, subject, plain, html):
        mails.append((to, plain))
        return True

    monkeypatch.setattr(auth_mail, "send_auth_email", send)
    return mails


_ids = iter(range(1, 10_000))


def _message(text="check the backup", *, lid=LID, key=KEY, kind="text", message_id=None):
    return InboundWhatsAppEvent(
        message_id=message_id or f"M{next(_ids)}", waba_id="", phone_number_id="",
        from_user=WhatsAppUserIdentity(
            bsuid="", wa_id=None, username=None, jid=JID, lid=lid, key=key,
        ),
        message_type=kind, text=text, callback_data=None, reply_to_message_id=None,
        sent_at=datetime.now(timezone.utc),
    )


def _apply(config, *events, provider=BAILEYS):
    with db.get_db(config.db_path) as conn:
        results = handle_whatsapp_batch(conn, config, list(events), provider=provider)
    return results


def _say(config, *args, **kwargs):
    """One message, and the replies it owes."""
    (result,) = _apply(config, _message(*args, **kwargs))
    asyncio.run(deliver_event_responses(config, [result]))
    return result


def _binding(config):
    with db.get_db(config.db_path) as conn:
        return db.get_whatsapp_binding(conn, "alice")


def _tasks(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


def _notice(*, jid=JID, lid="", at=None):
    return WhatsAppIdentityChange(
        jid=jid, lid=lid, changed_at=at or datetime.now(timezone.utc) + timedelta(seconds=5),
    )


def _code(mailed):
    return re.search(r"\b\d{6}\b", mailed[-1][1]).group()


def _bell(config, user_id="alice", source="whatsapp_hold"):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM notifications WHERE user_id = ? AND source = ? "
            "AND state = 'open'", (user_id, source),
        )]


class TestWhatOpensAHold:
    def test_the_first_account_is_learned_and_runs(self, config, sent):
        assert _say(config).disposition == "task"
        binding = _binding(config)
        assert (binding.lid, binding.identity_key, binding.held_at) == (LID, KEY, None)

    @pytest.mark.parametrize("change, reason", [
        ({"key": NEW_KEY}, "key"),
        ({"lid": OTHER_LID}, "account"),
        ({"lid": OTHER_LID, "key": ""}, "account"),
    ])
    def test_another_key_or_account_holds_and_runs_nothing(
        self, config, sent, mailed, change, reason,
    ):
        _say(config)
        result = _say(config, "delete everything", **change)

        assert result.disposition == "number_held"
        assert _tasks(config) == 1
        binding = _binding(config)
        assert binding.held_at and binding.hold_reason == reason
        # The trusted account is kept until somebody confirms the new one.
        assert (binding.lid, binding.identity_key) == (LID, KEY)
        assert len(_bell(config)) == 1

    @pytest.mark.parametrize("silent", [{"key": ""}, {"lid": ""}, {"key": "junk"}])
    def test_a_message_that_says_nothing_about_the_account_runs(self, config, sent, silent):
        _say(config)
        assert _say(config, **silent).disposition == "task"

    def test_a_notice_holds_before_anybody_writes(self, config, sent):
        _say(config)
        (result,) = _apply(config, _notice())
        assert result.disposition == "identity_changed"
        assert _binding(config).hold_reason == "notice"

    def test_a_notice_naming_only_the_lid_finds_the_binding(self, config, sent):
        _say(config)
        _apply(config, _notice(jid="", lid=LID))
        assert _binding(config).held_at

    def test_a_notice_for_somebody_else_or_from_before_enrollment_does_nothing(self, config, sent):
        _apply(config, _notice())
        assert _binding(config).held_at is None  # nothing has written from it yet
        _say(config)
        _apply(config, _notice(jid="15559990000@s.whatsapp.net"))
        _apply(config, _notice(at=datetime.now(timezone.utc) - timedelta(days=1)))
        assert _binding(config).held_at is None

    def test_a_redelivery_opens_nothing_twice(self, config, sent, mailed):
        _say(config)
        _say(config, key=NEW_KEY, message_id="AGAIN")
        hold = _binding(config).hold_id
        assert _say(config, key=NEW_KEY, message_id="AGAIN").disposition == "duplicate"
        assert _binding(config).hold_id == hold and len(mailed) == 1


class TestTheCode:
    def _held(self, config, **change):
        _say(config)
        return _say(config, **(change or {"key": NEW_KEY}))

    def test_the_right_code_trusts_the_new_phone(self, config, sent, mailed):
        self._held(config)
        assert [to for to, _ in mailed] == ["alice@example.com"]
        assert sent[-1].text == holds.CODE_REPLY
        code = _code(mailed)

        assert _say(config, f"{code[:3]} {code[3:]}", key=NEW_KEY).disposition == "number_confirmed"

        assert sent[-1].text == holds.CONFIRMED_REPLY
        binding = _binding(config)
        assert (binding.held_at, binding.identity_key) == (None, NEW_KEY)
        assert _bell(config) == []
        assert _tasks(config) == 1  # neither the code nor the held message ran
        assert _say(config, key=NEW_KEY).disposition == "task"

    def test_the_old_phone_is_the_one_in_doubt_afterwards(self, config, sent, mailed):
        self._held(config)
        _say(config, _code(mailed), key=NEW_KEY)
        assert _say(config, key=KEY).disposition == "number_held"

    def test_neither_reply_names_the_user_or_the_address(self, config, sent, mailed):
        self._held(config)
        assert "alice" not in sent[-1].text.lower() and "@" not in sent[-1].text

    def test_a_wrong_code_says_so_and_keeps_the_hold(self, config, sent, mailed):
        self._held(config)
        wrong = f"{(int(_code(mailed)) + 1) % 10**6:06d}"
        assert _say(config, wrong, key=NEW_KEY).disposition == "number_held"
        assert sent[-1].text == holds.WRONG_CODE_REPLY
        assert _binding(config).held_at and len(mailed) == 1

    def test_a_number_that_keeps_writing_is_mailed_and_answered_once(self, config, sent, mailed):
        self._held(config)
        before = len(sent)
        for _ in range(3):
            _say(config, "hello?", key=NEW_KEY)
        assert len(sent) == before and len(mailed) == 1

    def test_a_third_account_kills_the_code_before_it(self, config, sent, mailed):
        self._held(config)
        first = _code(mailed)

        assert _say(config, first, key=THIRD_KEY).disposition == "number_held"
        assert _binding(config).held_at
        assert len(mailed) == 2

        assert _say(config, _code(mailed), key=THIRD_KEY).disposition == "number_confirmed"
        assert _binding(config).identity_key == THIRD_KEY

    def test_the_guesses_run_out(self, config, sent, mailed):
        self._held(config)
        good = _code(mailed)
        wrong = f"{(int(good) + 1) % 10**6:06d}"
        for _ in range(auth.SIGN_IN_CODE_ATTEMPTS):
            _say(config, wrong, key=NEW_KEY)
        assert _say(config, good, key=NEW_KEY).disposition == "number_held"

    def test_the_guesses_of_a_day_run_out_across_codes(self, config, sent, mailed):
        """Another code does not buy more guesses than the day has."""
        self._held(config)
        hold_id = _binding(config).hold_id
        policy = auth.policy_from_config(config)
        with db.get_db(config.db_path) as conn:
            conn.executemany(
                "INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, 'alice', ?)",
                [(auth._NUMBER_FAILURE_KIND, auth._timestamp())] * auth.SIGN_IN_CODE_DAILY_FAILURES,
            )
            assert auth.redeem_number_code(conn, "alice", hold_id, _code(mailed)) == "dead"
            assert auth.open_number_code(conn, policy, "alice", hold_id, "alice@example.com") is None

    def test_the_mails_of_an_hour_run_out(self, config, sent, mailed):
        self._held(config)
        policy = auth.policy_from_config(config)
        with db.get_db(config.db_path) as conn:
            opened = [
                auth.open_number_code(conn, policy, "alice", f"hold-{n}", "alice@example.com")
                for n in range(auth.NUMBER_MAIL_MAX)
            ]
        assert opened[-1] is None and opened[0] is not None

    def test_a_notice_learns_the_account_from_the_next_message(self, config, sent, mailed):
        _say(config)
        _apply(config, _notice())
        _say(config, key=NEW_KEY)
        _say(config, _code(mailed), key=NEW_KEY)
        assert _binding(config).identity_key == NEW_KEY
        # WhatsApp sends the same notice again to a session that was offline.
        _apply(config, _notice(at=datetime.now(timezone.utc) - timedelta(seconds=30)))
        assert _binding(config).held_at is None

    def test_the_sign_in_address_comes_before_the_profile_one(self, config, sent, mailed):
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO web_auth_identities (user_id, email, password_hash, "
                "credential_epoch, disabled) VALUES ('alice', 'login@example.com', '', 1, 0)",
            )
        self._held(config)
        assert mailed[0][0] == "login@example.com"

    @pytest.mark.parametrize("why", ["no address", "email off", "send failed"])
    def test_with_no_code_the_reply_names_the_other_ways(self, config, sent, monkeypatch, why):
        monkeypatch.setattr(auth_mail, "send_auth_email", lambda *a: False)
        if why == "no address":
            config.users["alice"].email_addresses = []
        elif why == "email off":
            config.email.enabled = False
        self._held(config)
        assert sent[-1].text == holds.NO_CODE_REPLY
        count = len(sent)
        _say(config, "hello?", key=NEW_KEY)
        assert len(sent) == count and _binding(config).held_at

    @pytest.mark.parametrize("kind, text", [("reaction", None), ("text", "STOP"), ("text", "stop")])
    def test_what_is_never_answered(self, config, sent, mailed, kind, text):
        _say(config)
        count = len(sent)
        assert _say(config, text, kind=kind, key=NEW_KEY).disposition == "number_held"
        assert len(sent) == count and mailed == []
        assert _binding(config).opted_out_at is None


class TestNothingIsSentToAHeldNumber:
    def test_a_push_is_refused_and_recorded(self, config, sent):
        _say(config)
        _apply(config, _notice())
        count = len(sent)
        record = asyncio.run(outbound.deliver_whatsapp(
            config, logical_key="push:1", user_id="alice", text="your report",
        ))
        assert record.status == "number_held" and len(sent) == count
        assert outbound.is_whatsapp_configured(config, "alice") is False

    def test_a_hold_between_the_claim_and_the_send_stops_it(self, config, sent, monkeypatch):
        _say(config)
        count, adapter = len(sent), outbound.active_adapter(config)
        gate = outbound._gate

        def then_held(*args, **kwargs):
            answer = gate(*args, **kwargs)
            args[0].execute(
                "UPDATE whatsapp_user_bindings SET held_at = datetime('now'), hold_id = 'h'")
            return answer

        monkeypatch.setattr(outbound, "_gate", then_held)
        record = asyncio.run(outbound.deliver_whatsapp(
            config, logical_key="push:2", user_id="alice", text="your report",
        ))
        assert adapter is not None and len(sent) == count
        assert record.status == "number_held"

    def test_its_file_is_copied_to_no_inbox(self, config, sent):
        from istota.transport.whatsapp import identity

        _say(config)
        with db.get_db(config.db_path) as conn:
            assert identity.resolve_for_precheck(
                conn, _message().from_user, provider=BAILEYS) == "alice"
            assert identity.resolve_for_precheck(
                conn, _message(key=NEW_KEY).from_user, provider=BAILEYS) is None

    def test_a_group_member_in_doubt_is_no_member(self, config, sent):
        from istota.transport.whatsapp import identity

        _say(config)
        event = _message(key=NEW_KEY).from_user
        with db.get_db(config.db_path) as conn:
            assert identity.acting_member(conn, _message().from_user) == "alice"
            assert identity.acting_member(conn, event) is None
            assert identity.bound_user(conn, event, provider=BAILEYS) is None


class TestTheSameNumberOnSms:
    def _sms(self, config, number):
        config.sms = SmsConfig(enabled=True)
        config.users["alice"].sms_phone_number = number

    def test_it_is_held_with_it(self, config, sent):
        from istota.transport.sms.outbound import is_number_held

        self._sms(config, NUMBER)
        _say(config)
        assert is_number_held(config, "alice") is False
        _apply(config, _notice())
        assert is_number_held(config, "alice") is True

    def test_another_number_is_not(self, config, sent):
        from istota.transport.sms.outbound import is_number_held

        self._sms(config, "+15557770000")
        _say(config)
        _apply(config, _notice())
        assert is_number_held(config, "alice") is False


class TestTheOtherWaysToConfirm:
    def _held(self, config):
        _say(config)
        _apply(config, _notice())
        _apply(config, _message(key=NEW_KEY))

    def test_talk(self, config, sent):
        from istota.commands import dispatch

        self._held(config)
        with db.get_db(config.db_path) as conn:
            said = asyncio.run(dispatch(
                config, "alice", "talk-room", "!whatsapp confirm", surface="talk", conn=conn,
            ))
        assert said.text.startswith("Confirmed")
        assert _binding(config).identity_key == NEW_KEY and _bell(config) == []

    def test_a_text_message_cannot(self, config, sent):
        from istota.commands import dispatch

        self._held(config)
        with db.get_db(config.db_path) as conn:
            asyncio.run(dispatch(
                config, "alice", "sms-room", "!whatsapp confirm", surface="sms", conn=conn,
            ))
        assert _binding(config).held_at

    def test_the_admins_are_told_with_commands_that_parse(self, config, sent, monkeypatch):
        from istota.cli import add_user_ensure_arguments

        monkeypatch.setattr("istota.config.load_admin_users", lambda: {"root"})
        self._held(config)
        (alert,) = _bell(config, "root", "task_alert")
        commands = re.findall(r"istota user ensure (--name \S+ --[a-z-]+)", alert["body"])
        assert [c.split()[-1] for c in commands] == ["--confirm-whatsapp-number", "--clear-whatsapp"]
        for command in commands:
            parser = argparse.ArgumentParser()
            add_user_ensure_arguments(parser)
            assert parser.parse_args(command.split()).name == "alice"
        for secret in ("15551234567", LID.split("@")[0], KEY, NEW_KEY):
            assert secret not in repr(alert) + repr(_bell(config))

    @pytest.mark.parametrize("whatsapp_op,number", [("clear", None), ("set", "+15557770000")])
    def test_the_number_cannot_stay_behind_on_sms(self, config, sent, whatsapp_op, number):
        """The hold is on the WhatsApp binding: without it a text from the
        number would run as the user again."""
        from istota.user_profiles import ProvisioningRefused, provision_user

        self._held(config)
        provision_user(config.db_path, "alice", {"sms_phone_number": NUMBER})
        with pytest.raises(ProvisioningRefused) as refused:
            provision_user(config.db_path, "alice", {}, whatsapp_op=whatsapp_op, whatsapp_number=number)
        assert refused.value.lines == [holds.SMS_LEFT_BEHIND]
        assert _binding(config).held_at

        provision_user(
            config.db_path, "alice", {"sms_phone_number": ""},
            whatsapp_op=whatsapp_op, whatsapp_number=number,
        )
        binding = _binding(config)
        assert binding is None or binding.held_at is None

    def test_a_third_account_raises_the_bell_again(self, config, sent):
        self._held(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE notifications SET seen_at = datetime('now')")
        before = _bell(config)[0]
        (result,) = _apply(config, _message(key=THIRD_KEY))
        assert result.pending_alerts
        assert _bell(config)[0]["occurrences"] == before["occurrences"] + 1

    @pytest.mark.parametrize("operation", ["reset", "clear"])
    def test_an_admin_reset_ends_it_too(self, config, sent, operation):
        self._held(config)
        with db.get_db(config.db_path) as conn:
            if operation == "reset":
                db.reset_whatsapp_identity(conn, "alice")
            else:
                db.clear_whatsapp_binding(conn, "alice")
            binding = db.get_whatsapp_binding(conn, "alice")
        assert binding is None or binding.held_at is None


class TestAnotherBusinessIdentityOnCloud:
    def test_it_is_held_and_the_code_moves_the_binding(self, tmp_path, monkeypatch, mailed):
        path = tmp_path / "istota.db"
        db.init_db(path)
        config = Config(
            db_path=path, temp_dir=tmp_path / "tmp",
            whatsapp=build_whatsapp_config(
                enabled=True, provider=CLOUD, waba_id="1", phone_number_id="2",
                business_phone_number="+15551230000", access_token="t", app_secret="s",
                verify_token="v", business_timezone="UTC",
            ),
            email=EmailConfig(enabled=True, bot_email="bot@example.com"),
            users={"alice": UserConfig(email_addresses=["alice@example.com"])},
        )

        def message(text, bsuid):
            return InboundWhatsAppEvent(
                message_id=f"wamid.{next(_ids)}", waba_id="1", phone_number_id="2",
                from_user=WhatsAppUserIdentity(
                    bsuid=bsuid, wa_id="15551234567", username=None, jid=None,
                ),
                message_type="text", text=text, callback_data=None,
                reply_to_message_id=None, sent_at=datetime.now(timezone.utc),
            )

        with db.get_db(path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number=NUMBER)
        assert _apply(config, message("hi", "US.111"), provider=CLOUD)[0].disposition == "task"

        (held,) = _apply(config, message("hi", "US.222"), provider=CLOUD)
        assert held.disposition == "number_held"
        assert _binding(config).bsuid == "US.111"
        assert holds.issue_challenge(config, "alice", held.number_hold_id) == holds.CODE_REPLY

        (done,) = _apply(config, message(_code(mailed), "US.222"), provider=CLOUD)
        assert done.disposition == "number_confirmed"
        assert _binding(config).bsuid == "US.222"

        # The release cleared the old identity's window, and this reply is
        # inside the one the message with the code opened.
        requests = []

        async def send(request):
            requests.append(request)
            return WhatsAppSendResult(message_id="BOT1")

        monkeypatch.setattr(outbound, "active_adapter", lambda config: WhatsAppProviderAdapter(
            name=CLOUD, caps=CLOUD_CAPS, parse_webhook=None, send=send, verify_signature=None,
        ))
        asyncio.run(deliver_event_responses(config, [done]))
        assert [(r.to, r.text) for r in requests] == [("US.222", holds.CONFIRMED_REPLY)]

    def test_the_challenge_goes_to_the_account_that_wrote(self, tmp_path):
        class Binding:
            hold_bsuid = "US.222"

        assert holds.contested_address(Binding, "US.111") == "US.222"


class TestATextFromAHeldNumber:
    """The SMS webhook, with the WhatsApp number and the SMS number the same."""

    def _setup(self, tmp_path):
        from .test_sms_core import _config

        config = _config(tmp_path)
        number = config.sms_phone_number_for("alice")
        jid = f"{number[1:]}@s.whatsapp.net"
        with db.get_db(config.db_path) as conn:
            db.set_whatsapp_binding(conn, "alice", bootstrap_phone_number=number)
            db.latch_whatsapp_jid(conn, "alice", jid=jid)
            holds.note_notice(conn, _notice(jid=jid))
        return config

    def _send(self, config, text, ident, **kwargs):
        from istota.transport.sms.providers._types import SmsSendResult

        from .test_sms_core import _adapter, _handle, _inbound, _providers

        calls = []

        def send(request):
            calls.append(request.text)
            return SmsSendResult(f"opaque-{ident}", "accepted", 1)

        result = asyncio.run(_handle(config, _providers(_adapter(send)), _inbound(
            provider_message_id=f"m-{ident}", provider_event_id=f"e-{ident}", text=text, **kwargs,
        )))
        return result, calls

    def test_it_runs_nothing_and_answers_nothing(self, tmp_path):
        config = self._setup(tmp_path)
        for ident, text in enumerate(("send me the files", "yes", "!status"), start=1):
            result, calls = self._send(config, text, ident)
            assert result.disposition == "number_held" and calls == []
        assert _tasks(config) == 0

    def test_a_stop_still_counts(self, tmp_path):
        """It is about the number, whoever has it now."""
        from istota.transport.sms.outbound import is_opted_out

        config = self._setup(tmp_path)
        self._send(config, "STOP", 9, opt_out_action="stop")
        assert is_opted_out(config, config.sms_phone_number_for("alice"))


class TestNothingPrivateGoesThere:
    def test_a_relay_question_finds_another_way(self, config, sent):
        from istota.relay import destinations
        from istota.relay.requests import RequestError

        _say(config)
        with db.get_db(config.db_path) as conn:
            assert destinations._whatsapp(conn, config, "alice")["kind"] == "whatsapp"
        _apply(config, _notice())
        with db.get_db(config.db_path) as conn, pytest.raises(RequestError):
            destinations._whatsapp(conn, config, "alice")

    def test_a_private_reply_picks_another_room(self, config, sent):
        from istota.rooms import private_replies

        _say(config)
        with db.get_db(config.db_path) as conn:
            assert private_replies._whatsapp_room(conn, "alice") is not None
        _apply(config, _notice())
        with db.get_db(config.db_path) as conn:
            assert private_replies._whatsapp_room(conn, "alice") is None
