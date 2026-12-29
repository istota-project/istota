"""The probe of the bot's mail server (`istota.mail.probe`).

It sends real mail, so most of what is held here is what it must not do: write
to anybody else, change a setting, leave a mail behind or delete one that is not
its own, run twice at once, or have the poll act on its mail. The server is
faked below the IMAP and SMTP clients' own openers, so the probe goes through
the send seam, the skill's IMAP helpers and the poll as they are.
"""

import argparse
import json
import re
import smtplib
import socket
import sqlite3
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from types import SimpleNamespace

import pytest
from imap_tools import MailMessage

from istota import cli, db, scheduler
from istota.config import EmailConfig, UserConfig
from istota.mail import aliases, connect, ownership, probe
from istota.skills import email as skill
from istota.transport.email import inbound
from tests.test_web_admin_config_edit import BASE, ORIGIN, _client, alice, setup  # noqa: F401 - fixtures

DOMAIN = "bot.example.com"
BOX = f"istota@{DOMAIN}"
PASSWORD = "synthetic-probe-password-5d1c"
BANNER = "synthetic-server-text-8812"
STRANGER = "someone@shop.example"


class Server:
    """A mail server whose behaviour is its attributes."""

    def __init__(self):
        self.folders = {"INBOX": {}, "Junk": {}, "Trash": {}, "Archive": {}}
        self.flags = {"Junk": ("\\Junk",), "Trash": ("\\Trash",)}
        self.next_uid = 101
        self.sent: list[dict] = []
        self.sleeps: list[float] = []
        self.now = 1000.0
        self.on_sleep = None
        # What it does.
        self.catchall = "deliver"  # reject, drop, bounce, junk
        self.recipient_header = "Delivered-To"
        self.other_from = "keep"  # refuse, rewrite, drop
        self.other_envelope = "keep"  # refuse, rewrite
        self.return_path = True
        self.uidplus = True
        self.renames = False
        self.control_error = None
        self.imap_error = None
        self.delay = 0.0
        self.held: list[tuple] = []

    def put(self, raw: bytes, folder="INBOX", flags=()) -> str:
        uid = str(self.next_uid)
        self.next_uid += 1
        self.folders[folder][uid] = [raw, set(flags)]
        return uid

    def mail(self, *, sender=STRANGER, to=BOX, subject="Hello", mid=None, extra="", folder="INBOX", flags=()):
        mid = mid or f"<m{self.next_uid}@shop.example>"
        raw = (f"{extra}From: {sender}\r\nTo: {to}\r\nSubject: {subject}\r\n"
               f"Message-ID: {mid}\r\nDate: Tue, 29 Dec 2026 10:00:00 +0000\r\n\r\nbody\r\n")
        return self.put(raw.encode(), folder, flags)

    def subjects(self) -> list[str]:
        return [str(message_from_bytes(raw)["Subject"])
                for folder in self.folders.values() for raw, _ in folder.values()]

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        due, self.held = [h for h in self.held if h[0] <= self.now], [h for h in self.held if h[0] > self.now]
        for _, raw, folder in due:
            self.put(raw, folder)
        if self.on_sleep:
            self.on_sleep()

    def arrive(self, raw: bytes, folder="INBOX"):
        if self.delay:
            self.held.append((self.now + self.delay, raw, folder))
        else:
            self.put(raw, folder)

    def accept(self, msg, envelope_from, rcpt):
        self.sent.append({"from": str(msg["From"]), "envelope": envelope_from, "to": rcpt,
                          "subject": str(msg["Subject"]), "mid": str(msg["Message-ID"])})
        text = msg.as_bytes().decode().replace("\r\n", "\n").replace("\n", "\r\n")
        shown_from = connect.email.utils.parseaddr(str(msg["From"]))[1]
        if envelope_from != BOX:
            if self.other_envelope == "refuse":
                raise smtplib.SMTPSenderRefused(553, BANNER.encode(), envelope_from)
            if self.other_envelope == "rewrite":
                envelope_from = BOX
        if shown_from != BOX:
            if self.other_from == "refuse":
                raise smtplib.SMTPDataError(550, BANNER.encode())
            if self.other_from == "drop":
                return
            if self.other_from == "rewrite":
                text = re.sub(r"(?m)^From: .*\r$", f"From: {BOX}\r", text)
        if self.renames:
            text = re.sub(r"(?m)^Message-ID: .*\r$", f"Message-ID: <{len(self.sent)}@relay.example>\r", text)
        head = f"{self.recipient_header}: {rcpt}\r\n" if self.recipient_header else ""
        head += f"Return-Path: <{envelope_from}>\r\n" if self.return_path else ""
        folder = "INBOX"
        if rcpt != BOX:
            if self.catchall == "reject":
                raise smtplib.SMTPRecipientsRefused({rcpt: (550, BANNER.encode())})
            if self.catchall == "drop":
                return
            if self.catchall == "bounce":
                self.arrive((
                    f"Return-Path: <>\r\nFrom: MAILER-DAEMON@{DOMAIN}\r\nTo: {BOX}\r\nSubject: Undelivered\r\n"
                    f"Message-ID: <report{len(self.sent)}@{DOMAIN}>\r\n"
                    'Content-Type: multipart/report; report-type=delivery-status; boundary="b"\r\n\r\n'
                    "--b\r\nContent-Type: text/plain\r\n\r\nno such user\r\n"
                    f"--b\r\nContent-Type: message/rfc822\r\n\r\n{text}\r\n--b--\r\n"
                ).encode())
                return
            if self.catchall == "junk":
                folder = "Junk"
        self.arrive((head + text).encode(), folder)

    # The two openers of `mail.connect`.

    def open_imap(self, *_, **__):
        if self.imap_error:
            raise self.imap_error
        return Mailbox(self)

    def open_smtp(self, *_, **__):
        server = self

        class Smtp:
            def login(self, *a):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                [rcpt] = to_addrs
                sender = from_addr or connect.email.utils.parseaddr(str(msg["From"]))[1]
                if server.control_error and not server.sent:
                    server.sent.append({"to": rcpt, "from": sender, "envelope": sender})
                    raise server.control_error
                server.accept(msg, sender, rcpt)

            def quit(self):
                pass

            close = quit

        return Smtp()


class Mailbox:
    email_message_class = MailMessage

    def __init__(self, server):
        self.server, self.open = server, "INBOX"
        self.folder = SimpleNamespace(set=self._set, list=self._list, status=self._status)
        self.client = SimpleNamespace(
            capabilities=("IMAP4REV1", *(("UIDPLUS",) if server.uidplus else ())),
            untagged_responses={"UIDVALIDITY": [b"7"]}, capability=lambda: ("OK", [b""]), uid=self._uid,
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        assert password == PASSWORD

    @property
    def messages(self):
        return self.server.folders[self.open]

    def _set(self, folder, readonly=False):
        self.open = folder

    def _list(self):
        return [SimpleNamespace(name=n, delim="/", flags=self.server.flags.get(n, ()))
                for n in self.server.folders]

    def _status(self, folder, options):
        return {"UIDNEXT": self.server.next_uid}

    def uids(self, criteria="ALL"):
        criteria = str(criteria)
        if criteria == "DELETED":
            return [u for u, (_, flags) in self.messages.items() if "\\Deleted" in flags]
        subject = re.fullmatch(r'SUBJECT "(.*)"', criteria)
        if subject:
            return [u for u, (raw, _) in self.messages.items()
                    if subject[1] in str(message_from_bytes(raw)["Subject"])]
        since = re.search(r"UID (\d+):\*", criteria)
        found = sorted(self.messages, key=int)
        if since:
            above = [u for u in found if int(u) >= int(since[1])]
            return above or found[-1:]
        return found

    def fetch(self, criteria, limit=None, reverse=False, mark_seen=False, **_):
        listed = re.search(r"UID ([\d,]+)$", str(criteria).strip("()"))
        uids = [u for u in listed[1].split(",") if u in self.messages] if listed else self.uids(criteria)
        for uid in sorted(uids, key=int, reverse=reverse)[:limit]:
            raw = self.messages[uid][0]
            yield self.email_message_class([(f"{uid} (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode(), raw), b")"])

    def _uid(self, command, uids, *args):
        for uid in uids.split(","):
            if command == "EXPUNGE":
                self.messages.pop(uid, None)
            elif uid in self.messages:
                self.messages[uid][1].add("\\Deleted")
        return "OK", [b""]

    def delete(self, uids):
        self._uid("STORE", ",".join(uids))
        for uid in self.uids("DELETED"):
            del self.messages[uid]


@pytest.fixture
def server(monkeypatch):
    fake = Server()
    monkeypatch.setattr(connect, "open_imap", fake.open_imap)
    monkeypatch.setattr(connect, "open_smtp", fake.open_smtp)
    inbound._reset_message_failures()
    return fake


@pytest.fixture
def config(make_config):
    cfg = make_config(
        users={"alice": UserConfig(email_addresses=["alice@home.example"])},
        email=EmailConfig(
            enabled=True, bot_email=BOX, imap_host="imap.example.com", imap_user="u",
            imap_password=PASSWORD, smtp_host="smtp.example.com",
        ),
    )
    db.init_db(cfg.db_path)
    return cfg


def run(config, server, **kwargs):
    return probe.run_probe(config, clock=lambda: server.now, sleep=server.sleep, **kwargs)


def _kv(config):
    with db.get_db(config.db_path) as conn:
        return {r["key"]: json.loads(r["value"]) for r in db.shared_kv_list(conn, probe.NAMESPACE)}


def _count(config, table):
    with db.get_db(config.db_path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _ledger(config):
    with db.get_db(config.db_path) as conn:
        return [r[0] for r in conn.execute("SELECT routing_method FROM processed_emails ORDER BY id")]


class TestWhatItFinds:
    def test_a_server_that_does_everything(self, config, server):
        result = run(config, server)
        assert (result["ok"], result["catchall"]["state"], result["send_as"]["state"]) == (True, "yes", "full")
        assert result["recipient_header"]["header"] == "Delivered-To"
        assert result["recipient_header"]["state"] == "listed"
        assert server.sleeps == []

    @pytest.mark.parametrize("how, said", [
        ("reject", "refuses"), ("bounce", "undeliverable"), ("drop", "did not arrive"),
    ])
    def test_no_catch_all(self, config, server, how, said):
        server.catchall = how
        result = run(config, server)
        assert result["ok"] and result["catchall"]["state"] == "no"
        assert said in result["catchall"]["message"]
        assert result["recipient_header"]["state"] == "unknown"
        assert result["send_as"]["state"] == "full"
        # Only silence is waited for.
        assert bool(server.sleeps) == (how == "drop")
        assert server.now - 1000 <= probe.WAIT_SECONDS + probe._LAST_WAIT

    def test_filed_as_spam_is_still_a_catch_all(self, config, server):
        server.catchall = "junk"
        result = run(config, server)
        assert result["catchall"]["state"] == "yes" and "spam" in result["catchall"]["message"]
        assert server.subjects() == []

    @pytest.mark.parametrize("header, state", [
        *[(name, "listed") for name in EmailConfig().alias.recipient_headers],
        ("X-Envelope-Recipient", "unlisted"), (None, "none"),
    ])
    def test_the_recipient_header(self, config, server, header, state):
        server.recipient_header = header
        found = run(config, server)["recipient_header"]
        assert (found["state"], found["header"]) == (state, header)

    def test_an_unlisted_header_is_named_for_the_setting(self, config, server):
        config.email.alias.recipient_headers = ["X-Original-To"]
        found = run(config, server)["recipient_header"]
        assert found["state"] == "unlisted" and "Delivered-To" in found["message"]
        assert "recipient_headers" in found["message"]

    @pytest.mark.parametrize("other_from, other_envelope, state", [
        ("keep", "keep", "full"), ("keep", "refuse", "header"), ("keep", "rewrite", "header"),
        ("refuse", "keep", "off"), ("rewrite", "keep", "off"), ("drop", "keep", "off"),
    ])
    def test_send_as(self, config, server, other_from, other_envelope, state):
        server.other_from, server.other_envelope = other_from, other_envelope
        assert run(config, server)["send_as"]["state"] == state

    def test_an_envelope_sender_that_is_not_recorded_is_said(self, config, server):
        server.return_path = False
        found = run(config, server)["send_as"]
        assert found["state"] == "full" and "does not say" in found["message"]

    def test_mail_that_takes_a_while(self, config, server):
        server.delay = 30.0
        result = run(config, server)
        assert result["catchall"]["state"] == "yes" and sum(server.sleeps) < 60

    def test_nothing_arrives(self, config, server):
        server.delay = 10_000.0
        result = run(config, server)
        assert (result["ok"], result["reason"]) == (False, "nothing_arrived")
        assert {result[k]["state"] for k in ("catchall", "recipient_header", "send_as")} == {"unknown"}

    def test_a_temporary_refusal_is_no_answer(self, config, server, monkeypatch):
        real = server.accept

        def busy(msg, envelope, rcpt):
            if rcpt != BOX:
                raise smtplib.SMTPRecipientsRefused({rcpt: (451, BANNER.encode())})
            real(msg, envelope, rcpt)

        monkeypatch.setattr(server, "accept", busy)
        assert run(config, server)["catchall"]["state"] == "unknown"

    @pytest.mark.parametrize("error, reason", [
        (smtplib.SMTPDataError(554, BANNER.encode()), "control_refused"),
        (smtplib.SMTPServerDisconnected(BANNER), "control_unsent"),
    ])
    def test_the_control_stops_the_rest(self, config, server, error, reason):
        server.control_error = error
        result = run(config, server)
        assert (result["ok"], result["reason"], len(server.sent)) == (False, reason, 1)


class TestWhatItMayNotDo:
    def test_it_writes_from_the_mailbox_to_its_own_domain_only(self, config, server):
        run(config, server)
        control, catchall, header, full = server.sent
        assert (control["to"], header["to"], full["to"]) == (BOX, BOX, BOX)
        assert catchall["to"].endswith(f"@{DOMAIN}") and catchall["to"] != BOX
        assert [m["envelope"] for m in (control, catchall, header)] == [BOX] * 3
        assert full["envelope"] in full["from"] and full["envelope"].endswith(f"@{DOMAIN}")
        assert len({m["subject"] for m in server.sent}) == 1
        assert len({m["mid"] for m in server.sent}) == 4
        assert _count(config, "sent_emails") == 0

    @pytest.mark.parametrize("change, reason", [
        ({"enabled": False}, "email_off"), ({"bot_email": ""}, "not_set_up"),
        ({"bot_email": "istota@gmail.com"}, "shared_domain"),
    ])
    def test_it_sends_nothing_where_it_cannot(self, config, server, change, reason):
        for name, value in change.items():
            setattr(config.email, name, value)
        assert run(config, server)["reason"] == reason
        assert server.sent == []

    @pytest.mark.parametrize("error, said", [
        (socket.gaierror(8, BANNER), "imap.example.com"), (TimeoutError(BANNER), "imap.example.com"),
        (connect.MailboxLoginError(("NO", [BANNER.encode()]), "OK"), "username and password"),
    ])
    def test_a_mailbox_that_cannot_be_reached(self, config, server, error, said):
        server.imap_error = error
        result = run(config, server)
        assert (result["ok"], result["reason"], server.sent) == (False, "unreachable", [])
        assert said in result["message"] and BANNER not in json.dumps(result)
        assert "running" not in _kv(config)

    def test_no_server_text_and_no_password_in_what_it_says(self, config, server, caplog):
        caplog.set_level("DEBUG", logger="istota")
        server.catchall, server.other_from, server.other_envelope = "reject", "refuse", "refuse"
        lines = probe.result_lines(run(config, server))
        assert BANNER not in caplog.text + "\n".join(lines)
        assert PASSWORD not in caplog.text + "\n".join(lines)

    def test_it_changes_no_setting(self, config, server):
        before = repr(config)
        run(config, server)
        assert repr(config) == before

    def test_no_mail_is_left_and_no_other_is_touched(self, config, server):
        server.mail(subject=probe.SUBJECT)
        server.mail(subject=f"{probe.SUBJECT} {'ab' * 16}", folder="Archive")
        marked = server.mail(subject="flagged by a client", flags=("\\Deleted",))
        # A server's rule that keeps a copy elsewhere too.
        real = server.arrive

        def copying(raw, folder="INBOX"):
            real(raw, folder)
            server.put(raw, "Archive")

        server.arrive = copying
        run(config, server)
        assert len(server.subjects()) == 3 and marked in server.folders["INBOX"]

    def test_a_copied_subject_is_not_deleted(self, config, server):
        def copy():
            token = server.sent[0]["subject"]
            server.mail(subject=token)
            server.on_sleep = None

        server.delay, server.on_sleep = 5.0, copy
        run(config, server)
        assert [m["subject"] for m in server.sent][:1] == server.subjects()

    def test_without_uidplus_another_clients_mark_is_respected(self, config, server):
        server.uidplus = False
        marked = server.mail(subject="flagged by a client", flags=("\\Deleted",))
        result = run(config, server)
        assert marked in server.folders["INBOX"]
        assert any("may still be in the mailbox" in note for note in result["notes"])
        # With none marked there is nothing to protect.
        del server.folders["INBOX"][marked]
        server.folders["INBOX"].clear()
        run(config, server)
        assert server.subjects() == []

    def test_a_server_that_renames_messages(self, config, server):
        server.renames = True
        result = run(config, server)
        assert not result["ok"] and any("ID of its own" in note for note in result["notes"])
        assert len(server.subjects()) == 4

    @pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
    def test_it_clears_up_when_it_is_stopped(self, config, server, stop):
        def interrupted():
            raise stop

        server.catchall, server.on_sleep = "drop", interrupted
        with pytest.raises(stop):
            run(config, server)
        assert server.subjects() == [] and "running" not in _kv(config)

    def test_a_broken_session_is_opened_again(self, config, server, monkeypatch):
        real, broken = Mailbox.uids, []

        def once(self, criteria="ALL"):
            if server.sent and not broken:
                broken.append(1)
                raise OSError(BANNER)
            return real(self, criteria)

        monkeypatch.setattr(Mailbox, "uids", once)
        assert run(config, server)["ok"] and broken and server.subjects() == []


class TestOneAtATime:
    def test_a_second_run_sends_nothing(self, config, server):
        second = []
        server.catchall = "drop"
        server.on_sleep = lambda: second or second.append(run_inner())

        def run_inner():
            already = len(server.sent)
            answer = probe.run_probe(config, clock=lambda: server.now, sleep=server.sleep)
            assert len(server.sent) == already
            return answer

        assert run(config, server)["ok"]
        assert second[0]["reason"] == "busy"

    def test_the_daemon_takes_its_own_request_up_again(self, config, server):
        leg = probe._legs(config)
        assert probe._begin(config, "a" * 16, "t" * 32, leg, _now())
        assert run(config, server, owner="b" * 16)["reason"] == "busy"
        server.mail(sender=BOX, subject=f"{probe.SUBJECT} {'t' * 32}", mid=leg[0].message_id)
        assert run(config, server, owner="a" * 16)["ok"]
        assert server.subjects() == []

    def test_a_probe_whose_process_died_is_cleared_up_after(self, config, server):
        legs = probe._legs(config)
        assert probe._begin(config, "cli:x", "t" * 32, legs, _now() - probe._LEASE_SECONDS - 1)
        server.mail(sender=BOX, subject=f"{probe.SUBJECT} {'t' * 32}", mid=legs[0].message_id, folder="Archive")
        assert probe.work_waiting(config)
        probe.answer_pending(config)
        assert server.subjects() == [] and "running" not in _kv(config)
        assert not probe.work_waiting(config)


def _now():
    return datetime.now(timezone.utc).timestamp()


@pytest.mark.parametrize("catchall", [True, False])
class TestThePollInTheSameMailbox:
    """Whichever of the two reads a probe's mail first, it is no mail of anybody's."""

    @pytest.fixture(autouse=True)
    def mode(self, config, server, catchall):
        config.email.catchall_domain = catchall
        with db.get_db(config.db_path) as conn:
            self.alias = aliases.mint_alias(conn, config, "alice", "acme").alias if catchall else None
        # Adopts the mailbox, so that a later poll starts at the first new mail.
        server.mail(subject="old")
        inbound.poll_emails(config)
        server.folders["INBOX"].clear()

    def _nothing_happened(self, config, polled):
        assert _ledger(config)[1:] == ["probe"] * polled
        assert _count(config, "tasks") == 0
        assert _count(config, "alias_messages") == 0
        assert _count(config, "sent_emails") == 0
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE created_at >= ?", (self.since,)
            ).fetchone()[0] == self.before

    @pytest.fixture(autouse=True)
    def counted(self, mode, config):
        self.since = ""
        self.before = _count(config, "notifications")

    def test_the_poll_reads_it_first(self, config, server):
        """The poll runs in the middle of the wait, with every mail in the box."""
        server.catchall = "bounce"
        real = probe._look
        seen = []

        def polled_first(*args):
            inbound.poll_emails(config)
            seen.append(len(server.folders["INBOX"]))
            return real(*args)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(probe, "_look", polled_first)
            result = run(config, server)
        assert seen[0] == 4  # the control, the report, and the two sender tests
        assert result["catchall"]["state"] == "no" and result["send_as"]["state"] == "full"
        self._nothing_happened(config, polled=4)
        assert server.subjects() == []

    def test_the_probe_reads_it_first(self, config, server):
        run(config, server)
        inbound.poll_emails(config)
        self._nothing_happened(config, polled=0)

    def test_one_that_arrives_after_the_probe_is_deleted_by_the_poll(self, config, server):
        server.delay = 10_000.0
        run(config, server)
        server.delay, server.now = 0.0, 1e9
        server.sleep(0)
        assert len(server.subjects()) == 4
        inbound.poll_emails(config)
        self._nothing_happened(config, polled=4)
        assert server.subjects() == []

    def test_a_forged_one_is_ordinary_mail(self, config, server):
        """The subject, the header and an id of the right shape, with a token
        nobody issued; and the real token under an id that is not ours."""
        run(config, server)
        token = server.sent[0]["subject"]
        server.mail(subject=f"{probe.SUBJECT} {'ab' * 16}", extra="Auto-Submitted: auto-generated\r\n",
                    mid=f"<{'cd' * 16}@{DOMAIN}>", sender="alice@home.example")
        server.mail(subject=token, sender="alice@home.example")
        # And the real id with another token.
        server.mail(subject="hello", sender="alice@home.example", mid=server.sent[0]["mid"])
        inbound.poll_emails(config)
        assert "probe" not in _ledger(config)
        assert _count(config, "tasks") == 3 and len(server.subjects()) == 3

    def test_no_user_can_read_one(self, config, server):
        """One the poll has not filed yet, asked for by a user's task."""
        server.on_sleep = None
        legs = probe._legs(config)
        probe._begin(config, "cli:x", "t" * 32, legs, _now())
        uid = server.mail(sender="alice@home.example", subject=f"{probe.SUBJECT} {'t' * 32}", mid=legs[0].message_id)
        found = skill.read_email(uid, config=probe_config(config))
        with db.get_db(config.db_path) as conn:
            assert ownership.resolve_email_owner(config, conn, found) == ownership._ALIAS_PRIVATE_OWNER


def probe_config(config):
    from istota.mail.support import get_email_config

    return get_email_config(config)


class TestTheHandOff:
    def _answered(self, config, monkeypatch, **result):
        ran = []
        monkeypatch.setattr(probe, "run_probe", lambda cfg, owner=None: ran.append(owner) or {"ok": True, **result})
        scheduler.poll_mail_probe_requests(config, inflight := {})
        for thread in inflight.values():
            thread.join(10)
        return ran

    def test_a_request_is_answered_once_and_to_its_owner(self, config, monkeypatch):
        request_id = probe.request_probe(config, "alice")
        assert probe.read_state(config, "alice", request_id) == {"status": "pending", "stage": "queued"}
        assert probe.read_state(config, "bob", request_id)["status"] == "unknown"
        assert self._answered(config, monkeypatch) == [request_id]
        assert probe.read_state(config, "alice", request_id) == {"status": "answered", "result": {"ok": True}}
        assert probe.read_state(config, "alice", request_id)["status"] == "unknown"
        assert self._answered(config, monkeypatch) == []

    def test_the_page_can_tell_how_far_it_is(self, config, server):
        request_id = probe.request_probe(config, "alice")
        stages = []
        run(config, server, owner=request_id, progress=lambda _: stages.append(
            probe.read_state(config, "alice", request_id)["stage"]))
        assert stages == ["signing_in", "sending", "waiting", "cleaning_up"]

    def test_one_request_for_everybody(self, config):
        probe.request_probe(config, "alice")
        with pytest.raises(probe.TooManyRequests):
            probe.request_probe(config, "bob")

    def test_none_while_one_runs_from_the_command_line(self, config):
        probe._begin(config, "cli:x", "t" * 32, probe._legs(config), _now())
        with pytest.raises(probe.TooManyRequests):
            probe.request_probe(config, "alice")

    def test_a_request_the_daemon_finds_late_sends_nothing(self, config, server, monkeypatch):
        request_id = probe.request_probe(config, "alice")
        asked = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE shared_kv SET value = ? WHERE key = ?", (
                json.dumps({"id": request_id, "user_id": "alice", "at": asked}), f"request:{request_id}"))
        probe.answer_pending(config)
        assert probe.read_state(config, "alice", request_id)["result"]["reason"] == "too_late"
        assert server.sent == []

    def test_the_hourly_cap(self, config, monkeypatch):
        for _ in range(probe.MAX_PER_HOUR):
            probe.request_probe(config, "alice")
            self._answered(config, monkeypatch)
        with pytest.raises(probe.RateLimited):
            probe.request_probe(config, "alice")


class TestTheRoutes:
    ROUTE = f"{BASE}/mail-probe"

    @pytest.fixture
    def web(self, setup):  # noqa: F811
        setup["config"].email = EmailConfig(
            enabled=True, bot_email=BOX, imap_host="imap.example.com", smtp_host="smtp.example.com")
        return setup["config"]

    async def test_a_request_and_its_answer(self, web, alice):  # noqa: F811
        asked = await alice.post(self.ROUTE, headers=ORIGIN)
        assert asked.status_code == 202 and asked.headers["cache-control"] == "no-store"
        url = f"{self.ROUTE}/{asked.json()['request_id']}"
        assert (await alice.get(url)).json() == {"status": "pending", "stage": "queued"}
        assert (await alice.post(self.ROUTE, headers=ORIGIN)).status_code == 409

    async def test_admins_only_and_only_from_the_page(self, web, alice):  # noqa: F811
        bob = await _client("bob")
        assert (await bob.post(self.ROUTE, headers=ORIGIN)).status_code == 403
        assert (await bob.get(f"{self.ROUTE}/{'a' * 16}")).status_code == 403
        assert (await alice.post(self.ROUTE, headers={"Origin": "https://elsewhere.example"})).status_code == 403
        assert _kv(web) == {}

    async def test_refused_where_it_cannot_run(self, web, alice):  # noqa: F811
        web.email.bot_email = "istota@gmail.com"
        refused = await alice.post(self.ROUTE, headers=ORIGIN)
        assert refused.status_code == 400 and refused.json()["error"] == "shared_domain"

    async def test_the_cap_says_when_to_try_again(self, web, alice, monkeypatch):  # noqa: F811
        monkeypatch.setattr(probe, "MAX_PER_HOUR", 1)
        first = (await alice.post(self.ROUTE, headers=ORIGIN)).json()["request_id"]
        with db.get_db(web.db_path) as conn:
            conn.execute("DELETE FROM shared_kv WHERE key = ?", (f"request:{first}",))
        capped = await alice.post(self.ROUTE, headers=ORIGIN)
        assert capped.status_code == 429 and 0 < capped.json()["retry_after"] <= 3600


class TestTheCommand:
    def _run(self, config, monkeypatch, capsys, as_json=False):
        monkeypatch.setattr(cli, "load_config", lambda *a: config)
        code = 0
        try:
            cli.cmd_email(argparse.Namespace(action="probe", config=None, json=as_json))
        except SystemExit as exc:
            code = exc.code
        return code, capsys.readouterr()

    def test_it_prints_each_answer(self, config, server, monkeypatch, capsys):
        code, out = self._run(config, monkeypatch, capsys)
        assert code == 0 and "RESULT: ok" in out.out
        for said in ("catch-all: yes:", "recipient header: Delivered-To:", "send as: full:"):
            assert said in out.out
        assert "Waiting" in out.err and "Waiting" not in out.out

    def test_a_failure_exits_1_and_json_stays_json(self, config, server, monkeypatch, capsys):
        server.imap_error = TimeoutError(BANNER)
        code, out = self._run(config, monkeypatch, capsys, as_json=True)
        assert code == 1 and json.loads(out.out)["reason"] == "unreachable"

    def test_a_database_that_cannot_be_written(self, config, server, monkeypatch, capsys):
        def locked(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(probe, "_begin", locked)
        code, out = self._run(config, monkeypatch, capsys)
        assert code == 1 and "no test was sent" in out.out and server.sent == []
