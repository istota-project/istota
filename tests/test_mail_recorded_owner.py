"""Mail in the bot's mailbox keeps the owner it was filed under (ISSUE-1488).

The rooms, addresses and accounts a mail's owner is worked out from change
while the mail is still there. Mail comes in through `poll_emails` and is read
through the `email` skill and the `email` briefing source; only IMAP is faked.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from istota import db, user_profiles
from istota.config import Config, EmailConfig, UserConfig
from istota.mail.ownership import owner_in_scope, resolve_email_owner
from istota.maintenance import removal_archive
from istota.sandbox.user_scope import is_scopable_user_id
from istota.skills import email as skill
from istota.skills.email import Email, EmailEnvelope
from istota.transport.email.inbound import poll_emails

BOT = "bot@example.com"
ALICE, BOB = "alice@example.com", "bob@example.com"
FRIEND = "friend@outside.example"
STRANGER = "stranger@elsewhere.example"
ROOT, REPLY = "<root@example.com>", "<reply-1@outside.example>"
NAMESPACE = 7


@pytest.fixture
def config(tmp_path, monkeypatch):
    c = Config()
    (tmp_path / "state").mkdir()
    c.db_path = tmp_path / "state" / "istota.db"
    db.init_db(c.db_path)
    c.workspace_path = None
    c.temp_dir = tmp_path / "temp"
    c.temp_dir.mkdir()
    c.skills_dir = tmp_path / "skills"
    c.skills_dir.mkdir()
    c.email = EmailConfig(
        enabled=True, imap_host="imap.test", imap_port=993, imap_user="u",
        imap_password="p", smtp_host="smtp.test", smtp_port=587, bot_email=BOT,
    )
    c.users = {
        "alice": UserConfig(email_addresses=[ALICE], trusted_email_senders=[FRIEND]),
        "bob": UserConfig(email_addresses=[BOB]),
    }
    for user in c.users:
        user_profiles.ensure_profile(c.db_path, user)
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: c)
    for name, value in (("SMTP_HOST", "smtp.test"), ("IMAP_HOST", "imap.test"),
                        ("IMAP_USER", "u"), ("IMAP_PASSWORD", "p"), ("SMTP_FROM", BOT)):
        monkeypatch.setenv(name, value)
    return c


class Mailbox:
    """What is in the folder: polled once each, listed by every read."""

    def __init__(self, config, monkeypatch):
        self.config, self.monkeypatch, self.mails = config, monkeypatch, []

    def deliver(self, *, sender, to=(BOT,), cc=(), mid, refs=None, irt=None, subject,
                namespace=NAMESPACE, poll=True):
        uid = str(100 + len(self.mails))
        shared = dict(
            id=uid, subject=subject, sender=sender, date=datetime.now(timezone.utc),
            to=tuple(to), cc=tuple(cc), message_id=mid, references=refs,
            in_reply_to=irt, uidvalidity=namespace,
        )
        envelope = EmailEnvelope(is_read=False, **shared)
        email = Email(body="hello", attachments=[], **shared)
        self.mails.append((envelope, email))
        if poll:
            self.poll(envelope, email)
        return email

    def poll(self, envelope, email):
        module = "istota.transport.email.inbound."
        with (patch(module + "list_emails", return_value=[envelope]),
              patch(module + "read_email", return_value=email),
              patch(module + "download_attachments", return_value=[]),
              patch(module + "_deliver_confirmation_prompts"),
              patch(module + "_deliver_dmarc_alerts")):
            return poll_emails(self.config)

    def listed(self, user):
        self.monkeypatch.setenv("ISTOTA_USER_ID", user)
        args = MagicMock(account=None, folder=None, scope="all", limit=50,
                         since=None, from_addr=None, unread=False)
        with patch.object(skill, "list_emails", return_value=[e for e, _ in self.mails]):
            return [e["subject"] for e in skill.cmd_list(args)["emails"]]

    def reads(self, user, email):
        self.monkeypatch.setenv("ISTOTA_USER_ID", user)
        with patch.object(skill, "read_email", return_value=email):
            found, _error = skill._read_scoped(
                self.config, user, "all", SimpleNamespace(), email.id)
        return found is not None

    def briefing(self, user="bob"):
        from istota.briefings.sources import SourceContext
        from istota.briefings.sources import email as source

        with (db.get_db(self.config.db_path) as conn,
              patch.object(skill, "list_emails", return_value=[e for e, _ in self.mails]),
              patch.object(skill, "fetch_emails_full", return_value=[m for _, m in self.mails])):
            ctx = SourceContext(
                user_id=user, app_config=self.config, conn=conn, reads_bot_mail=True)
            return [item["subject"] for item in source.resolve({}, ctx).items]


@pytest.fixture
def box(config, monkeypatch):
    return Mailbox(config, monkeypatch)


def _owner(config, email):
    with db.get_db(config.db_path) as conn:
        return resolve_email_owner(config, conn, email)


def _nobody_reads(config, email):
    owner = _owner(config, email)
    return not any(owner_in_scope(owner, scope, user, reads_bot_mail=True)
                   for scope in ("mine", "shared", "bot", "all") for user in config.users)


def _start_thread(box):
    """Alice and a friend write to each other, the bot in Cc."""
    box.deliver(sender=ALICE, to=(FRIEND,), cc=(BOT,), mid=ROOT, subject="Trip")
    box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid=REPLY, refs=ROOT, subject="Re: Trip")


def _delete_room(config):
    with db.get_db(config.db_path) as conn:
        token = db.resolve_room_token(conn, "email", ROOT)
        assert token
        db._delete_room_rows(conn, token)
        assert db.resolve_room_token(conn, "email", ROOT) is None


class TestAThreadWhoseRoomIsGone:
    def test_its_mail_stays_with_its_owner(self, config, box):
        _start_thread(box)
        _delete_room(config)

        assert box.listed("bob") == [] and box.briefing() == []
        assert box.listed("alice") == ["Trip", "Re: Trip"]
        assert not box.reads("bob", box.mails[1][1])

    def test_so_do_later_replies_each_naming_only_the_one_before(self, config, box):
        _start_thread(box)
        _delete_room(config)

        box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid="<r2@outside.example>",
                    irt=REPLY, subject="second")
        box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid="<r3@outside.example>",
                    irt="<r2@outside.example>", subject="third")

        assert box.listed("bob") == [] and box.briefing() == []
        assert {"second", "third"} <= set(box.listed("alice"))
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE prompt LIKE '%third%'").fetchone()[0] == 0

    def test_mail_dropped_while_the_bot_was_off_there_is_filed_as_its_owners(self, config, box):
        from istota.rooms import veto

        _start_thread(box)
        with db.get_db(config.db_path) as conn:
            token = db.resolve_room_token(conn, "email", ROOT)
        with patch.object(veto, "is_vetoed", return_value=True):
            box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid="<off@outside.example>",
                        refs=ROOT, subject="while off")
        with db.get_db(config.db_path) as conn:
            row = conn.execute("SELECT * FROM processed_emails ORDER BY id DESC").fetchone()
            assert (row["routing_method"], row["user_id"], row["thread_id"]) == (
                "room_off", "alice", token)
        _delete_room(config)
        after = box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid="<on@outside.example>",
                            irt="<off@outside.example>", subject="after")
        assert _owner(config, after) == "alice"

    def test_a_room_another_user_starts_on_it_takes_no_mail_filed_before(self, config, box):
        _start_thread(box)
        _delete_room(config)
        answer = box.deliver(sender=BOB, to=(ALICE,), cc=(BOT,), mid="<b1@example.com>",
                             refs=ROOT, subject="Bob's answer")

        assert _owner(config, answer) == "bob"
        assert box.listed("bob") == ["Bob's answer"]
        assert box.listed("alice") == ["Trip", "Re: Trip"]

    def test_a_thread_root_named_by_a_trusted_sender_takes_no_mail(self, config, box):
        config.users["bob"].trusted_email_senders = [STRANGER]
        box.deliver(sender=ALICE, mid=ROOT, subject="Appointment")
        box.deliver(sender=STRANGER, to=("bot+bob@example.com",), mid="<x@elsewhere.example>",
                    refs=ROOT, subject="x")
        assert box.listed("alice") == ["Appointment"]
        assert box.listed("bob") == ["x"]


class TestAnAddressThatChanged:
    def test_mail_from_the_old_address_stays_its_owners(self, config, box):
        box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        config.users["alice"].email_addresses = ["alice@new.example"]

        assert box.listed("bob") == [] and box.briefing() == []
        assert box.listed("alice") == ["Appointment"]
        assert not box.reads("bob", box.mails[0][1])

    def test_an_address_taken_over_by_another_user_brings_no_old_mail(self, config, box):
        box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        config.users["alice"].email_addresses = []
        config.users["bob"].email_addresses.append(ALICE)
        box.deliver(sender=ALICE, mid="<q@example.com>", subject="From Bob now")

        assert box.listed("bob") == ["From Bob now"]
        assert box.listed("alice") == ["Appointment"]

    @pytest.mark.parametrize("route", ["is_quiet_email_sender", "_budget_exceeded"])
    def test_a_copy_of_a_mail_filed_without_a_task_is_found_by_its_id(self, config, box, route):
        target = (patch.object(Config, route, return_value=True) if route.startswith("is_")
                  else patch(f"istota.transport.email.inbound.{route}", return_value="full"))
        with target:
            box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        config.users["alice"].email_addresses = []
        copy = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment",
                           namespace=99, poll=False)
        assert _owner(config, copy) == "alice"

    def test_a_uid_of_another_folder_is_not_this_message(self, config, box):
        """Some servers use one UIDVALIDITY for every folder."""
        mail = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        other = Email(id=mail.id, uidvalidity=NAMESPACE, subject="News", sender=STRANGER,
                      date="", body="", attachments=[], to=(BOT,), message_id="<n@elsewhere.example>")
        assert _owner(config, other) is None

    def test_a_mailbox_polled_from_the_start_again_keeps_the_owner(self, config, box):
        box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        config.users["alice"].email_addresses = []
        again = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment",
                            namespace=99)
        assert _owner(config, again) == "alice"

    def test_so_does_one_whose_address_is_another_users_by_then(self, config, box):
        box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        config.users["alice"].email_addresses = []
        config.users["bob"].email_addresses.append(ALICE)
        again = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment",
                            namespace=99)
        assert _owner(config, again) == "alice"

    def test_copies_sent_to_two_users_and_the_bare_address_stay_apart(self, config, box):
        copies = [box.deliver(sender=STRANGER, to=(to,), mid="<list@elsewhere.example>",
                              subject="Digest", namespace=namespace)
                  for namespace in (NAMESPACE, 99)
                  for to in ("bot+alice@example.com", "bot+bob@example.com", BOT)]
        assert [_owner(config, mail) for mail in copies[:3]] == ["alice", "bob", None]
        assert [_owner(config, mail) for mail in copies[3:5]] == ["alice", "bob"]

    def test_mail_that_could_not_be_read_is_filed_under_its_sender(self, config, box):
        from istota.transport.email import inbound

        mail = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment", poll=False)
        envelope = box.mails[0][0]
        with patch.object(inbound, "_MAX_MESSAGE_ATTEMPTS", 1):
            assert inbound._record_message_failure(config, envelope, NAMESPACE, ValueError("x"))
        config.users["alice"].email_addresses = []
        assert _owner(config, mail) == "alice"


class TestARemovedAccount:
    def _remove(self, config, user="alice"):
        report = removal_archive.remove_user(config, user)
        del config.users[user]
        return report

    def test_its_mail_is_nobodys_to_read(self, config, box):
        own = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        plus = box.deliver(sender=STRANGER, to=("bot+alice@example.com",),
                           mid="<s@elsewhere.example>", subject="Statement")
        self._remove(config)
        late = box.deliver(sender=STRANGER, to=("bot+alice@example.com",),
                           mid="<t@elsewhere.example>", subject="Next statement")

        assert box.listed("bob") == [] and box.briefing() == []
        assert all(_nobody_reads(config, mail) for mail in (own, plus, late))

    def test_an_account_with_the_same_id_does_not_get_it(self, config, box):
        old = [
            box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment"),
            box.deliver(sender=STRANGER, to=("bot+alice@example.com",),
                        mid="<s@elsewhere.example>", subject="Statement"),
        ]
        self._remove(config)
        user_profiles.ensure_profile(config.db_path, "alice")
        config.users["alice"] = UserConfig(email_addresses=[ALICE])
        old.append(box.deliver(sender=STRANGER, mid="<u@elsewhere.example>",
                               irt="<s@elsewhere.example>", subject="Re: Statement"))

        assert all(_nobody_reads(config, mail) for mail in old)
        new = box.deliver(sender=STRANGER, to=("bot+alice@example.com",),
                          mid="<v@elsewhere.example>", subject="Welcome")
        assert _owner(config, new) == "alice"

    def test_nor_when_the_mailbox_is_renumbered(self, config, box):
        plus = dict(sender=STRANGER, to=("bot+alice@example.com",),
                    mid="<s@elsewhere.example>", subject="Statement")
        box.deliver(**plus)
        self._remove(config)
        user_profiles.ensure_profile(config.db_path, "alice")
        config.users["alice"] = UserConfig(email_addresses=["alice@new.example"])
        assert _nobody_reads(config, box.deliver(**plus, namespace=99))

    def test_a_late_reply_to_mail_the_bot_sent_for_it_is_nobodys(self, config, box):
        from istota.transport.email import threads

        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Mine").token
            db.record_sent_email(conn, user_id="alice", message_id="<sent@example.com>",
                                 to_addr=FRIEND, conversation_token=room)
            assert threads.register_sent_thread(
                conn, config, user_id="alice", message_id="<sent@example.com>",
                to=(FRIEND,), subject="Hi", body="x")
        self._remove(config)
        first = box.deliver(sender=FRIEND, mid="<e2@outside.example>",
                            irt="<sent@example.com>", subject="late")
        second = box.deliver(sender=FRIEND, mid="<e3@outside.example>",
                             irt="<e2@outside.example>", subject="later")

        assert box.listed("bob") == [] and box.briefing() == []
        assert _nobody_reads(config, first) and _nobody_reads(config, second)

    def test_a_reply_to_its_sent_mail_with_no_thread_room_starts_no_task(self, config, box):
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id="alice", message_id="<sent@example.com>",
                                 to_addr=FRIEND, subject="Appointment")
        self._remove(config)
        first = box.deliver(sender=FRIEND, mid="<e2@outside.example>",
                            irt="<sent@example.com>", subject="late")
        user_profiles.ensure_profile(config.db_path, "alice")
        config.users["alice"] = UserConfig(email_addresses=["alice@new.example"],
                                           trusted_email_senders=[FRIEND])
        second = box.deliver(sender=FRIEND, mid="<e3@outside.example>",
                             refs="<sent@example.com>", subject="later")

        third = box.deliver(sender=FRIEND, to=("bot+alice@example.com",), poll=False,
                            mid="<e4@outside.example>", irt="<sent@example.com>", subject="late too")
        assert _owner(config, third) not in (None, "alice", "bob")
        box.poll(*box.mails[-1])

        assert box.listed("bob") == [] and box.listed("alice") == []
        assert all(_nobody_reads(config, mail) for mail in (first, second, third))
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
            assert [tuple(r) for r in conn.execute(
                "SELECT user_id, routing_method FROM processed_emails")] == [
                    (db.REMOVED_MAIL_OWNER, "discarded")] * 3
            row = conn.execute("SELECT * FROM sent_emails").fetchone()
        assert (row["user_id"], row["message_id"], row["to_addr"], row["subject"]) == (
            db.REMOVED_MAIL_OWNER, "<sent@example.com>", "", None)

    def test_the_ledger_rows_stay_and_the_archive_has_the_originals(self, config, box):
        import sqlite3

        box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        box.deliver(sender=BOB, mid="<b@example.com>", subject="Bob's")
        report = self._remove(config)

        with db.get_db(config.db_path) as conn:
            assert [r[0] for r in conn.execute(
                "SELECT user_id FROM processed_emails ORDER BY id")] == [
                    db.REMOVED_MAIL_OWNER, "bob"]
        archived = sqlite3.connect(report.archive / removal_archive.ROWS_FILE)
        assert archived.execute("SELECT user_id, subject FROM processed_emails").fetchall() == [
            ("alice", "Appointment")]
        archived.close()
        assert not is_scopable_user_id(db.REMOVED_MAIL_OWNER)

    def test_an_account_only_missing_from_the_config_has_its_mail_when_it_is_back(self, config, box):
        mail = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Appointment")
        user = config.users.pop("alice")
        assert _nobody_reads(config, mail)
        config.users["alice"] = user
        assert _owner(config, mail) == "alice"


class TestMailThatNeverHadAnOwner:
    def test_a_strangers_mail_to_the_bare_address_is_the_admins(self, config, box):
        config.admin_users = {"alice"}
        news = box.deliver(sender=STRANGER, mid="<n@elsewhere.example>", subject="News")
        box.deliver(sender=STRANGER, mid="<n2@elsewhere.example>",
                    refs="<n@elsewhere.example> <unseen@elsewhere.example>", subject="Re: News")

        assert (box.listed("alice"), box.listed("bob")) == (["News", "Re: News"], [])
        assert box.briefing() == ["News", "Re: News"]
        assert (box.reads("alice", news), box.reads("bob", news)) == (True, False)


class TestIdsTheSenderWrote:
    """References, In-Reply-To and Message-ID place the mail that carries them
    and no other."""

    def test_a_known_id_moves_no_owned_mail(self, config, box):
        _start_thread(box)
        _delete_room(config)
        for mid in (ROOT, REPLY):
            box.deliver(sender=STRANGER, to=("bot+bob@example.com",), mid=mid, subject="taken")
        later = box.deliver(sender=FRIEND, to=(ALICE,), cc=(BOT,), mid="<r2@outside.example>",
                            irt=REPLY, subject="second")

        assert [_owner(config, mail) for _, mail in box.mails[:2]] == ["alice", "alice"]
        assert _owner(config, later) == "alice"

    def test_a_known_id_hides_no_unowned_mail(self, config, box):
        news = box.deliver(sender=STRANGER, mid="<n@elsewhere.example>", subject="News")
        box.deliver(sender=STRANGER, to=("bot+bob@example.com",),
                    mid="<n@elsewhere.example>", subject="taken")
        followup = box.deliver(sender=STRANGER, mid="<n2@elsewhere.example>",
                               refs="<n@elsewhere.example>", subject="More news")

        assert _owner(config, news) is None
        assert _owner(config, followup) is None

    def test_a_name_in_references_does_not_beat_a_live_rule(self, config, box):
        box.deliver(sender=ALICE, mid=ROOT, subject="Appointment")
        by_plus = box.deliver(sender=STRANGER, to=("bot+bob@example.com",),
                              mid="<x@elsewhere.example>", refs=ROOT, subject="x", poll=False)
        by_sender = box.deliver(sender=BOB, mid="<y@example.com>", refs=ROOT,
                                subject="y", poll=False)
        with db.get_db(config.db_path) as conn:
            db.record_sent_email(conn, user_id="bob", message_id="<sent@example.com>",
                                 to_addr=STRANGER)
        by_thread = box.deliver(sender=STRANGER, mid="<z@elsewhere.example>",
                                refs=f"{ROOT} <sent@example.com>", subject="z", poll=False)

        assert [_owner(config, m) for m in (by_plus, by_sender, by_thread)] == ["bob"] * 3
        assert _owner(config, box.mails[0][1]) == "alice"

    def test_the_root_decides_between_two_named_owners(self, config, box):
        box.deliver(sender=ALICE, mid=ROOT, subject="Alice's")
        box.deliver(sender=BOB, mid="<b@example.com>", subject="Bob's")
        mail = box.deliver(sender=STRANGER, mid="<x@elsewhere.example>",
                           refs=f"{ROOT} <b@example.com>", subject="x")
        assert _owner(config, mail) == "alice"


def test_a_report_is_still_placed_by_the_mail_it_returns(config, box):
    """The poll files a report by its sender or thread; reads do not follow it."""
    from istota.mail.marks import MessageMarks

    mail = box.deliver(sender=ALICE, mid="<p@example.com>", subject="Undelivered", poll=False)
    with db.get_db(config.db_path) as conn:
        db.record_sent_email(conn, user_id="bob", message_id="<sent@example.com>", to_addr=FRIEND)
        db.mark_email_processed(conn, mail.id, ALICE, message_id=mail.message_id,
                                user_id="alice", uidvalidity=NAMESPACE)
    mail.marks = MessageMarks(report=True, reported_id="<sent@example.com>")
    assert _owner(config, mail) == "bob"


def test_a_message_read_alone_carries_its_folders_namespace():
    message = MagicMock(uid="5", from_values=None, to_values=(), cc_values=(), attachments=[],
                        obj=None, headers={}, to=(), cc=())
    mailbox = MagicMock()
    mailbox.client.untagged_responses = {"UIDVALIDITY": [b"7"]}
    mailbox.fetch.return_value = [message]
    session = MagicMock()
    session.__enter__.return_value = mailbox
    account = SimpleNamespace(expected_uidvalidity=0, readonly=True, recipient_headers=())
    with patch.object(skill, "imap_session", return_value=session):
        read = skill.read_email("5", config=account)
        [full] = skill.fetch_emails_full(config=account)
    assert read.uidvalidity == full.uidvalidity == 7
