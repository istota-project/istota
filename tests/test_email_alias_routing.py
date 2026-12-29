"""Who a mail is for in catch-all mode, and who may read it.

A catch-all server delivers to the envelope recipient, which is no header of
the message itself, so the header the server writes it into is read beside To
and Cc. Every mail here is raw text parsed as the IMAP client parses it, and
only the server is faked, so a reader that leaves those headers out fails.
"""

import contextlib
import json
import re
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.utils import format_datetime
from unittest.mock import patch

import pytest
from imap_tools import MailMessage

from istota import db
from istota.config import EmailConfig, UserConfig
from istota.mail import aliases, ownership
from istota.mail.ownership import (
    ALIAS, BOT, PRIVATE_ROUTES, RESERVED, TO_CC, UNKNOWN, USER, classify_recipient,
    exact_recipient_users, has_bare_address, resolve_email_owner,
)
from istota.mail.support import get_email_config
from istota.skills import email as skill
from istota.transport.email.inbound import poll_emails

DOMAIN = "bot.example.com"
BOX = f"istota@{DOMAIN}"
ALICE, BOB = "alice@home.example", "bob@home.example"
SHOP, READER = "noreply@shop.example", "news@reader.example"
NAMESPACE = 7


class Mailbox:
    """The bot's folder: raw messages by UID, answered as an IMAP server would."""

    def __init__(self):
        self.raw: dict[int, bytes] = {}
        self.email_message_class = MailMessage
        self.folder = type("Folder", (), {"set": lambda *a, **k: None})()

    def put(self, *headers, sender=SHOP, subject="Hello", mid=None):
        uid = 101 + len(self.raw)
        lines = [
            ("From", sender), ("Subject", subject),
            ("Date", format_datetime(datetime.now(timezone.utc) - timedelta(minutes=5))),
            ("Message-ID", mid or f"<m{uid}@shop.example>"),
        ]
        text = "\r\n".join(f"{name}: {value}" for name, value in [*headers, *lines])
        self.raw[uid] = f"{text}\r\n\r\nThe body of {subject}.\r\n".encode()
        return str(uid)

    def uids(self, criteria):
        return [str(uid) for uid in sorted(self.raw) if self._found(str(criteria), self.raw[uid])]

    @staticmethod
    def _found(criteria, raw):
        """The search `--scope mine` sends: any of its terms, each a substring
        of one header. Everything else asked here matches every message."""
        terms = [(name, value) for name, value in re.findall(r'\((TO|CC|FROM) "([^"]*)"\)', criteria)]
        terms += re.findall(r'\(HEADER "([^"]*)" "([^"]*)"\)', criteria)
        message = message_from_bytes(raw)
        return not terms or any(
            value.lower() in found.lower()
            for name, value in terms for found in message.get_all(name, [])
        )

    def fetch(self, criteria, limit=None, reverse=False, mark_seen=False, **_):
        asked = re.search(r"UID ([\d,]+)", str(criteria))
        uids = [int(u) for u in asked.group(1).split(",")] if asked else sorted(self.raw)
        uids = [uid for uid in uids if self._found(str(criteria), self.raw[uid])]
        for uid in sorted(uids, reverse=reverse)[:limit]:
            raw = self.raw[uid]
            head = f"{uid} (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode()
            yield self.email_message_class([(head, raw), b")"])


@pytest.fixture
def config(make_config, monkeypatch):
    cfg = make_config(
        users={
            "alice": UserConfig(email_addresses=[ALICE]),
            "bob": UserConfig(email_addresses=[BOB]),
        },
        email=EmailConfig(
            enabled=True, bot_email=BOX, catchall_domain=True, imap_host="imap.example.com",
            imap_user="u", imap_password="p", smtp_host="smtp.example.com",
        ),
    )
    db.init_db(cfg.db_path)
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: cfg)
    for name, value in (("SMTP_HOST", "smtp.example.com"), ("IMAP_HOST", "imap.example.com"),
                        ("IMAP_USER", "u"), ("IMAP_PASSWORD", "p"), ("SMTP_FROM", BOX)):
        monkeypatch.setenv(name, value)
    return cfg


@pytest.fixture
def box(monkeypatch):
    mailbox = Mailbox()

    @contextlib.contextmanager
    def session(_config):
        yield mailbox

    monkeypatch.setattr(skill, "imap_session", session)
    monkeypatch.setattr(skill, "_folder_uidvalidity", lambda *a: NAMESPACE)
    return mailbox


@pytest.fixture
def alias(config):
    with db.get_db(config.db_path) as conn:
        return aliases.mint_alias(conn, config, "alice", "acme").alias


def _classed(config, uid):
    """The answer for the full message, which is also the listing's."""
    settings = get_email_config(config)
    full = skill.read_email(uid, config=settings)
    listed = next(e for e in skill.list_emails(config=settings) if e.id == uid)
    with db.get_db(config.db_path) as conn:
        answer = classify_recipient(config, conn, full)
        assert classify_recipient(config, conn, listed) == answer
    return answer


def _reads(config, monkeypatch, capsys, user, scope, uid):
    """`email read UID --scope SCOPE`, as ``user``'s task runs it."""
    monkeypatch.setenv("ISTOTA_USER_ID", user)
    with contextlib.suppress(SystemExit):
        skill.main(["read", uid, "--scope", scope])
    return json.loads(capsys.readouterr().out)["status"] == "ok"


def _listed(config, monkeypatch, capsys, user, scope):
    """What `email list` shows, which `email search` has to agree with."""
    monkeypatch.setenv("ISTOTA_USER_ID", user)
    answers = []
    for verb in (["list"], ["search", "ALL"]):
        with contextlib.suppress(SystemExit):
            skill.main([*verb, "--scope", scope])
        answers.append({e["subject"] for e in json.loads(capsys.readouterr().out)["emails"]})
    assert answers[0] == answers[1]
    return answers[0]


def _briefing(config, user="bob"):
    from istota.briefings.sources import SourceContext
    from istota.briefings.sources import email as source

    with db.get_db(config.db_path) as conn:
        ctx = SourceContext(user_id=user, app_config=config, conn=conn)
        return {item["subject"] for item in source.resolve({"mode": "shared"}, ctx).items}


@pytest.fixture
def seen(config, monkeypatch, capsys):
    """``seen(uid, subject)``: every scope and user a mail shows up for, through
    the briefing source and the skill's `read`, `list` and `search`."""
    def look(uid, subject):
        found = {"briefing"} if subject in _briefing(config) else set()
        for user in config.users:
            for scope in ("mine", "shared", "all"):
                one = _reads(config, monkeypatch, capsys, user, scope, uid)
                assert one == (subject in _listed(config, monkeypatch, capsys, user, scope))
                if one:
                    found.add((user, scope))
        return found
    return look


SHARED = {"briefing", ("alice", "shared"), ("alice", "all"), ("bob", "shared"), ("bob", "all")}


class TestTheHeaderShapes:
    """The live alias is found wherever the server or the sender named it."""

    def test_named_by_the_servers_header_alone(self, config, box, alias):
        uid = box.put(("Delivered-To", alias), ("To", "list@reader.example"))
        assert _classed(config, uid) == ownership.Recipient(ALIAS, alias, "Delivered-To")

    def test_named_in_to_with_no_header(self, config, box, alias):
        uid = box.put(("To", f"Alice <{alias.upper()}>"))
        assert _classed(config, uid) == ownership.Recipient(ALIAS, alias, TO_CC)

    def test_named_in_cc(self, config, box, alias):
        uid = box.put(("To", READER), ("Cc", alias))
        assert _classed(config, uid).address == alias

    @pytest.mark.parametrize("headers, source", [
        ([("Delivered-To", BOX), ("X-Original-To", "{alias}")], "X-Original-To"),
        ([("X-Original-To", BOX), ("Delivered-To", "{alias}")], "Delivered-To"),
        ([("Delivered-To", BOX), ("To", "{alias}")], TO_CC),
        # A server before ours wrote its own, and only the topmost one is read.
        ([("Delivered-To", "{alias}"), ("Delivered-To", "me@old.example")], "Delivered-To"),
        ([("Delivered-To", "me@old.example"), ("X-Original-To", "{alias}")], "X-Original-To"),
        ([("Delivered-To", "me@old.example"), ("Delivered-To", BOX), ("To", "{alias}")], TO_CC),
        ([("Envelope-To", "<{alias}>,\r\n " + BOX), ("To", READER)], "Envelope-To"),
    ])
    def test_beside_a_header_that_names_something_else(self, config, box, alias, headers, source):
        uid = box.put(*[(name, value.format(alias=alias)) for name, value in headers])
        assert _classed(config, uid) == ownership.Recipient(ALIAS, alias, source)

    def test_only_the_topmost_of_a_repeated_header_counts(self, config, box, alias):
        uid = box.put(("Delivered-To", BOX), ("Delivered-To", alias), ("To", READER))
        assert _classed(config, uid).kind == BOT

    def test_in_the_header_the_operator_names(self, config, box, alias, seen):
        mail = (("X-Rcpt", alias), ("To", READER))
        config.email.catchall_domain = False
        assert seen(box.put(*mail, subject="Reset"), "Reset") == SHARED
        config.email.alias.recipient_headers = ["X-Rcpt"]
        assert _classed(config, box.put(*mail)).source == "X-Rcpt"
        assert seen("101", "Reset") == set()

    def test_nor_can_it_be_deleted_there(self, config, box, alias, monkeypatch, capsys):
        config.email.catchall_domain = False
        config.email.alias.recipient_headers = ["X-Rcpt"]
        uid = box.put(("X-Rcpt", alias), ("To", READER))
        monkeypatch.setenv("ISTOTA_USER_ID", "bob")
        monkeypatch.setattr(skill, "delete_email", lambda *a, **k: pytest.fail("deleted"))
        with contextlib.suppress(SystemExit):
            skill.main(["delete", uid, "--confirmed"])
        assert json.loads(capsys.readouterr().out)["status"] == "not_found"

    def test_an_alias_wins_over_the_bot_and_a_user(self, config, box, alias):
        for headers in ([("To", f"{BOX}, istota+bob@{DOMAIN}"), ("Cc", alias)],
                        [("Delivered-To", f"bob@{DOMAIN}"), ("To", alias)],
                        [("Delivered-To", BOX), ("To", f"{BOX}, {alias}")]):
            assert _classed(config, box.put(*headers)).kind == ALIAS

    def test_a_revoked_one_and_one_a_user_id_shadows_are_still_aliases(self, config, box, alias):
        with db.get_db(config.db_path) as conn:
            row = aliases.get_alias_by_address(conn, alias)
            assert aliases.revoke_alias(conn, "alice", row.id)
        config.users[alias.split("@")[0]] = UserConfig()
        assert _classed(config, box.put(("To", alias))).kind == ALIAS

    def test_a_listing_that_cannot_read_a_message_whole_keeps_its_recipient(
        self, config, box, alias,
    ):
        uid = box.put(("Delivered-To", alias), ("To", READER))
        with patch.object(skill, "_msg_to_envelope", side_effect=ValueError("malformed")):
            listed = skill.list_emails(config=get_email_config(config))
        assert [(e.id, e.delivered_to) for e in listed] == [(uid, (("Delivered-To", alias),))]

    def test_an_address_no_database_can_hold_is_passed_over(self, config, box, alias):
        uid = box.put(("To", READER), ("Delivered-To", alias))
        email = skill.read_email(uid, config=get_email_config(config))
        email.to = (f"bad\udcff@{DOMAIN}",)
        with db.get_db(config.db_path) as conn:
            assert classify_recipient(config, conn, email).address == alias


class TestTheOtherClasses:
    @pytest.mark.parametrize("header", [(), (("Delivered-To", BOX),),
                                        (("Delivered-To", f"typo@{DOMAIN}"),)])
    def test_the_bot_in_to_outranks_a_mistyped_address_in_cc(self, config, box, header):
        uid = box.put(*header, ("To", BOX), ("Cc", f"typo@{DOMAIN}"))
        assert _classed(config, uid) == ownership.Recipient(BOT, BOX, TO_CC)

    def test_a_user_in_a_header_outranks_to(self, config, box):
        uid = box.put(("Delivered-To", f"Alice@{DOMAIN}"), ("To", f"bob@{DOMAIN}, {BOX}"))
        assert _classed(config, uid) == ownership.Recipient(
            USER, f"alice@{DOMAIN}", "Delivered-To", "alice")

    @pytest.mark.parametrize("to, address, user", [
        (f"alice+shop@{DOMAIN}", f"alice+shop@{DOMAIN}", "alice"),
        (f"{BOX}, bob@{DOMAIN}, alice@{DOMAIN}", f"bob@{DOMAIN}", "bob"),
        (f"istota+bob@{DOMAIN}, alice@{DOMAIN}", f"istota+bob@{DOMAIN}", "bob"),
    ])
    def test_the_first_user_named_in_to_decides(self, config, box, to, address, user):
        found = _classed(config, box.put(("To", to)))
        assert (found.address, found.source, found.user_id) == (address, TO_CC, user)

    def test_an_id_with_a_plus_is_compared_whole_first(self, config, box):
        config.users["alice+work"] = UserConfig()
        assert _classed(config, box.put(("To", f"alice+work@{DOMAIN}"))).user_id == "alice+work"
        assert _classed(config, box.put(("To", f"alice+shop@{DOMAIN}"))).user_id == "alice"

    @pytest.mark.parametrize("address, kind", [
        (f"postmaster@{DOMAIN}", RESERVED),
        (f"guessed@{DOMAIN}", UNKNOWN),
        (f"guessed@{DOMAIN}, abuse@{DOMAIN}", RESERVED),
    ])
    def test_reserved_and_unknown(self, config, box, address, kind):
        assert _classed(config, box.put(("To", address))).kind == kind
        assert _classed(config, box.put(("Envelope-To", address), ("To", READER))).kind == kind

    @pytest.mark.parametrize("headers, address, source", [
        ([("Delivered-To", BOX), ("To", READER)], BOX, "Delivered-To"),
        ([("To", READER)], None, None),
        ([("Delivered-To", f"istota@sub.{DOMAIN}"), ("To", "undisclosed-recipients:;")], None, None),
    ])
    def test_mail_that_names_nobody_at_the_domain(self, config, box, headers, address, source):
        assert _classed(config, box.put(*headers)) == ownership.Recipient(BOT, address, source)

    def test_without_the_mode_only_an_alias_is_classed(self, config, box, alias):
        config.email.catchall_domain = False
        assert _classed(config, box.put(("Delivered-To", alias))).kind == ALIAS
        for address in (BOX, f"alice@{DOMAIN}", f"postmaster@{DOMAIN}", f"guessed@{DOMAIN}"):
            assert _classed(config, box.put(("Delivered-To", address), ("To", address))) is None

    @pytest.mark.parametrize("user_id, bare", [
        ("alice", True), ("first.last", True), ("alice+work", True), ("x" * 64, True),
        ("Istota", False), ("istota+x", False), ("Abuse", False), ("DOMAIN\\alice", False),
        ("two words", False), ("a@b", False), (".dot", False), ("a..b", False),
        ("ren\u00e9e", False), ("x" * 65, False), ("", False),
    ])
    def test_which_user_ids_have_a_bare_address(self, config, user_id, bare):
        assert has_bare_address(config, user_id) is bare


class TestWhoReadsIt:
    """Through the briefing's `email` source and the skill's reading verbs."""

    @pytest.fixture(params=["live", "revoked", "unknown", "reserved", "bcc", "unnamed"])
    def headers(self, request, config, alias):
        if request.param == "revoked":
            with db.get_db(config.db_path) as conn:
                conn.execute("UPDATE email_aliases SET status = 'revoked'")
        return {
            "live": [("To", alias)], "revoked": [("Delivered-To", BOX), ("To", alias)],
            "unknown": [("To", f"guessed@{DOMAIN}")], "reserved": [("To", f"postmaster@{DOMAIN}")],
            "bcc": [("Delivered-To", alias), ("To", READER)],
            "unnamed": [("Delivered-To", BOX), ("To", READER)],
        }[request.param]

    def test_mail_for_an_alias_or_for_nobody_is_in_no_scope(self, box, seen, headers):
        assert seen(box.put(*headers, subject="Reset"), "Reset") == set()

    def test_a_strangers_mail_to_the_bot_is_still_shared(self, box, seen):
        assert seen(box.put(("To", BOX), subject="Digest", sender=READER), "Digest") == SHARED

    @pytest.mark.parametrize("header", ["To", "Delivered-To"])
    def test_a_users_mail_is_never_shared(self, config, box, seen, header):
        uid = box.put((header, f"alice@{DOMAIN}"), subject="Statement")
        assert seen(uid, "Statement") <= {("alice", "mine"), ("alice", "all")}

    def test_mail_that_names_nobody_is_still_its_senders(self, box, seen):
        uid = box.put(("Delivered-To", BOX), ("To", READER), subject="Copy", sender=ALICE)
        assert seen(uid, "Copy") == {("alice", "mine"), ("alice", "all")}

    def test_an_alias_outranks_the_thread_and_the_record_it_is_on(self, config, box, alias, seen):
        uid = box.put(("To", alias), subject="Re: order", sender=ALICE, mid="<r@shop.example>")
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, uid, ALICE, user_id="alice", message_id="<r@shop.example>",
                                    routing_method="sender_match", uidvalidity=NAMESPACE)
        assert seen(uid, "Re: order") == set()

    @pytest.mark.parametrize("header", ["To", "Delivered-To"])
    def test_alias_mail_stays_private_with_the_mode_off(self, config, box, alias, seen, header):
        config.email.catchall_domain = False
        uid = box.put((header, alias), subject="Reset")
        assert seen(uid, "Reset") == set()
        # An address that never was one follows the rules of that mode.
        assert seen(box.put((header, f"guessed@{DOMAIN}"), subject="Offer"), "Offer") == SHARED

    @pytest.mark.parametrize("route", sorted(PRIVATE_ROUTES))
    @pytest.mark.parametrize("catchall", [True, False])
    def test_so_does_mail_filed_as_such(self, config, box, seen, route, catchall):
        """The row alone answers: the alias may be gone, and the address now a user's."""
        config.email.catchall_domain = catchall
        uid = box.put(("To", f"{BOX}, istota+bob@{DOMAIN}"), subject="Filed")
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, uid, SHOP, routing_method=route, uidvalidity=NAMESPACE)
        assert seen(uid, "Filed") == set()

    def test_a_renumbered_mailbox_does_not_open_it(self, config, box, seen):
        config.email.catchall_domain = False
        uid = box.put(("To", BOX), subject="Filed", mid="<f@shop.example>")
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, "9", SHOP, routing_method="alias", uidvalidity=3,
                                    message_id="<f@shop.example>")
        assert seen(uid, "Filed") == set()
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, uid, SHOP, routing_method="discarded",
                                    message_id="<f@shop.example>", uidvalidity=NAMESPACE)
        assert seen(uid, "Filed") == set()

    def test_another_copy_of_one_mail_keeps_its_own_answer(self, config, box, seen):
        config.email.catchall_domain = False
        uid = box.put(("To", BOX), subject="Digest", mid="<d@shop.example>")
        with db.get_db(config.db_path) as conn:
            for email_id, route in (("9", "alias"), (uid, "discarded")):
                db.mark_email_processed(conn, email_id, SHOP, routing_method=route,
                                        message_id="<d@shop.example>", uidvalidity=NAMESPACE)
        assert seen(uid, "Digest") == SHARED


class TestMailThatClaimsTheDomain:
    """Nobody has a mailbox there, so a person never writes from it."""

    @pytest.mark.parametrize("sender", [f"Alice <alice@{DOMAIN}>", BOX, f"guessed@{DOMAIN.upper()}"])
    def test_it_is_in_nobodys_view(self, config, box, seen, sender):
        report = [("Return-Path", "<>"), ("Content-Type", "multipart/report; boundary=x"),
                  ("MIME-Version", "1.0")]
        for number, extra in enumerate(([], report)):
            subject = f"Claim {number}"
            uid = box.put(*extra, ("To", f"istota+alice@{DOMAIN}"), subject=subject, sender=sender)
            assert seen(uid, subject) == set()

    @pytest.mark.parametrize("local", ["MAILER-DAEMON", "postmaster"])
    def test_a_delivery_report_takes_the_usual_rules(self, config, box, seen, local):
        uid = box.put(("To", f"istota+alice@{DOMAIN}"), subject="Returned",
                      sender=f"{local}@{DOMAIN}")
        assert seen(uid, "Returned") == {("alice", "mine"), ("alice", "all")}

    def test_without_the_mode_it_does_too(self, config, box, seen):
        config.email.catchall_domain = False
        uid = box.put(("To", f"istota+alice@{DOMAIN}"), subject="Note", sender=f"x@{DOMAIN}")
        assert seen(uid, "Note") == {("alice", "mine"), ("alice", "all")}


class TestTheLedger:
    def test_a_row_keeps_the_address_that_decided_and_where_it_was(self, config):
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, "1", SHOP, task_id=41, recipient=f"alice@{DOMAIN}",
                                    recipient_source="Delivered-To")
            db.mark_email_processed(conn, "2", SHOP, task_id=42)
            kept, bare = db.get_email_for_task(conn, 41), db.get_email_for_task(conn, 42)
        assert (kept.recipient, kept.recipient_source) == (f"alice@{DOMAIN}", "Delivered-To")
        assert (bare.recipient, bare.recipient_source) == (None, None)

    def test_an_older_database_gains_both_columns(self, config):
        with db.get_db(config.db_path) as conn:
            for column in ("recipient", "recipient_source"):
                conn.execute(f"ALTER TABLE processed_emails DROP COLUMN {column}")
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            names = {row["name"] for row in conn.execute("PRAGMA table_info(processed_emails)")}
        assert {"recipient", "recipient_source"} <= names


def test_without_a_connection_an_alias_reads_as_unknown_which_is_private_too(config, box):
    email = skill.read_email(box.put(("To", f"guessed@{DOMAIN}")), config=get_email_config(config))
    assert resolve_email_owner(config, None, email) is not None


BARE, PLUS = f"alice@{DOMAIN}", f"istota+alice@{DOMAIN}"


class TestUserAddresses:
    """`{user_id}@` is a second spelling of the plus address, through the poll."""

    @pytest.fixture(autouse=True)
    def talk_is_off(self, config):
        config.talk.enabled = False

    @staticmethod
    def _filed(config, uid):
        """What the poll made of a mail: its ledger row, and the task it opened."""
        with db.get_db(config.db_path) as conn:
            row = conn.execute(
                "SELECT p.user_id, p.routing_method, t.user_id, t.status, t.source_type "
                "FROM processed_emails p LEFT JOIN tasks t ON t.id = p.task_id "
                "WHERE p.uidvalidity = ? AND p.email_id = ?", (NAMESPACE, uid),
            ).fetchone()
        return tuple(row)

    HELD = ("alice", "plus_address", "alice", "pending_confirmation", "email")

    @pytest.mark.parametrize("headers", [
        [("To", PLUS)], [("To", BARE)], [("To", BARE.upper())], [("Cc", BARE), ("To", READER)],
        [("To", f"alice+news@{DOMAIN}")], [("Delivered-To", BARE), ("To", READER)],
        [("Delivered-To", BARE), ("To", f"bob@{DOMAIN}")], [("To", BARE), ("Cc", PLUS)],
        [("To", BARE), ("Cc", f"bob@{DOMAIN}")], [("To", PLUS), ("Cc", f"istota+bob@{DOMAIN}")],
        [("Delivered-To", BOX), ("To", BARE)],
    ], ids=[
        "plus", "bare", "bare in capitals", "bare in cc", "bare with a tag", "bcc", "header over to",
        "both spellings", "two users", "two users by plus", "a header naming the box",
    ])
    def test_a_strangers_mail_is_held_for_the_user_it_names(self, config, box, seen, headers):
        uid = box.put(*headers, subject="Offer")
        poll_emails(config)
        assert self._filed(config, uid) == self.HELD
        assert seen(uid, "Offer") == {("alice", "mine"), ("alice", "all")}

    @pytest.mark.parametrize("headers", [
        [("To", BARE)], [("To", f"alice+news@{DOMAIN}")], [("Cc", BARE), ("To", READER)],
        [("Delivered-To", BARE), ("To", READER)], [("Envelope-To", f"alice+news@{DOMAIN}")],
    ])
    def test_it_is_the_users_before_the_poll_files_it_too(self, box, seen, headers):
        uid = box.put(*headers, subject="Offer")
        assert seen(uid, "Offer") == {("alice", "mine"), ("alice", "all")}

    def test_both_spellings_name_one_owner(self, config, box):
        uid = box.put(("Delivered-To", BARE), ("To", f"{PLUS}, {BARE}, bob@{DOMAIN}"))
        email = skill.read_email(uid, config=get_email_config(config))
        assert exact_recipient_users(config, email) == ["alice", "bob"]

    def test_both_spellings_spend_one_budget(self, config, box):
        config.scheduler.email_sender_rate_limit_messages = 1
        first, second = box.put(("To", PLUS)), box.put(("Delivered-To", BARE))
        poll_emails(config)
        assert self._filed(config, first) == self.HELD
        assert self._filed(config, second) == ("alice", "throttled", None, None, None)

    def test_a_trusted_sender_needs_no_yes(self, config, box):
        config.users["alice"].trusted_email_senders = [SHOP]
        uid = box.put(("To", BARE))
        poll_emails(config)
        assert self._filed(config, uid)[:4] == ("alice", "plus_address", "alice", "pending")

    def test_an_id_with_a_plus_is_not_its_first_half(self, config, box, seen):
        config.users["alice+work"] = UserConfig()
        uid = box.put(("To", f"alice+work@{DOMAIN}"), subject="Offer")
        poll_emails(config)
        assert self._filed(config, uid)[:2] == ("alice+work", "plus_address")
        assert seen(uid, "Offer") == {("alice+work", "mine"), ("alice+work", "all")}

    def test_with_the_mode_off_it_is_nobodys(self, config, box):
        config.email.catchall_domain = False
        bare, header, plus = (
            box.put(("To", BARE)), box.put(("Delivered-To", BARE)), box.put(("To", PLUS)))
        poll_emails(config)
        assert self._filed(config, bare) == (None, "discarded", None, None, None)
        assert self._filed(config, header) == (None, "discarded", None, None, None)
        assert self._filed(config, plus) == self.HELD
        with db.get_db(config.db_path) as conn:
            assert "Delivered-To" not in str(skill._mine_criteria(config, config.email, "alice", conn))
