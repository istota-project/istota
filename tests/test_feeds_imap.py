"""Reading a folder of a connected mail account into feeds: ``feeds/providers/imap.py``.

The server is in memory (`tests/support/fake_imap.py`) and the client is the real
one, so every test also holds that no command changes the mailbox.
"""

from __future__ import annotations

import socket
import sqlite3
import ssl
import time
from datetime import datetime, timedelta, timezone

import pytest

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.account_access import ERROR_TEXTS, USER_REASONS
from istota.feeds.models import (
    FeedsContext, MailAccountAccess, default_poll_interval_for, detect_source_type,
    imap_label_id, is_source_url, normalize_feed_url, parse_imap_label_id,
    parse_imap_source,
)
from istota.feeds.providers import imap, mail_items
from istota.mail import connect as mail_connect
from tests.support.fake_gmail import newsletter
from tests.support.fake_imap import RECEIVED, FakeImap
from tests.test_auth_mail_reads import (
    CODE, LINK, _as_file, _auth_message, _without_header, _wrapped,
)
from tests.test_email_skill_accounts import HOME_SECRET, WORK_SECRET, store  # noqa: F401 — fixture

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
LEDGER = [("List-Id", "The Weekly Ledger <weekly-ledger.example.com>")]
HOSTS = {"work": "imap.work.example", "home": "imap.home.example"}


def _login(slug, **over):
    secret = {"work": WORK_SECRET, "home": HOME_SECRET}[slug]
    return {"host": HOSTS[slug], "port": 993, "security": "tls",
            "username": f"Alice@{slug}.example", "password": secret, **over}


class Servers(dict):
    """The accounts' servers by host, behind one ``open_imap``."""

    def open(self, config, **kwargs):
        return self[config.imap_host].open(config, **kwargs)


@pytest.fixture
def servers(monkeypatch):
    found = Servers({
        HOSTS["work"]: FakeImap("Newsletters", "Inbox/Läsning", password=WORK_SECRET),
        HOSTS["home"]: FakeImap("Newsletters", password=HOME_SECRET),
    })
    monkeypatch.setattr(mail_connect, "open_imap", found.open)
    yield found
    for server in found.values():
        assert server.asked("SELECT", "STORE", "UID STORE", "UID MOVE", "UID COPY", "EXPUNGE",
                            "APPEND", "CLOSE") == []


@pytest.fixture
def server(servers):
    return servers[HOSTS["work"]]


class Feeds:
    """One user's feeds.db with a folder in it, and polls of it half an hour apart."""

    def __init__(self, path, store, framework):  # noqa: F811
        self.path, self.store, self.framework, self.now = path, store, framework, NOW
        self.ctx = FeedsContext(
            user_id="alice", data_dir=path.parent, db_path=path,
            mail_accounts={store[slug]: MailAccountAccess(imap=_login(slug)) for slug in HOSTS},
        )
        feeds_db.init_db(path)
        self.source_id = self.add("Newsletters")

    def add(self, folder, slug="work", **over):
        url = f"imap:{self.store[slug]}/{folder}"
        with feeds_db.connect(self.path) as conn:
            source = sources.add_source(
                conn, url, label_id=imap_label_id(*parse_imap_source(url)), **over)
            conn.commit()
        return source.id

    def poll(self, *, after=timedelta(minutes=30), **over):
        self.now += after
        args = {"framework_conn": self.framework, "now": self.now, **over}
        return imap.poll_due_imap_sources(self.ctx, **args)

    def access(self, slug="work", **given):
        self.ctx.mail_accounts[self.store[slug]] = MailAccountAccess(**given)

    def change(self, **settings):
        with feeds_db.connect(self.path) as conn:
            sources.update_source(conn, self.source_id, **settings)
            conn.commit()

    def write(self, sql, *args):
        with feeds_db.connect(self.path) as conn:
            conn.execute(sql, args)
            conn.commit()

    def rows(self, sql, *args):
        with feeds_db.connect(self.path) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def source(self, source_id=None):
        [row] = self.rows("SELECT * FROM feed_sources WHERE id = ?", source_id or self.source_id)
        return row

    def entries(self):
        return self.rows(
            "SELECT e.*, f.title AS feed, f.url AS feed_url, f.source_type FROM feed_entries e "
            "JOIN feeds f ON f.id = e.feed_id ORDER BY e.id")

    def titles(self):
        return [e["title"] for e in self.entries()]

    def queue(self):
        return self.rows("SELECT * FROM feed_source_queue ORDER BY message_id")

    def due(self):
        with feeds_db.connect(self.path) as conn:
            return [s.id for s in sources.sources_due_for_poll(conn, self.now + timedelta(seconds=30))]


@pytest.fixture
def feeds(tmp_path, store):  # noqa: F811
    framework = sqlite3.connect(store["path"])
    framework.row_factory = sqlite3.Row
    yield Feeds(tmp_path / "feeds" / "feeds.db", store, framework)
    framework.close()


def _issues(server, count, start=1, folder="Newsletters", **over):
    return [server.add(newsletter(subject=f"Issue {n}"), folder, **over)
            for n in range(start, start + count)]


def _bodies(server):
    """The UIDs whose message was downloaded, each time it was."""
    asked = [c for c in server.asked("UID FETCH") if "BODY" in c]
    assert all("BODY.PEEK[]" in c for c in asked)
    return [int(c.split()[2]) for c in asked]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_a_first_poll_makes_a_feed_for_each_mail_feed(feeds, server):
    server.add(newsletter(subject="Issue 12", headers=LEDGER))
    server.add(newsletter(subject="Low tide"))
    server.add(newsletter(subject="Not in the folder"), "INBOX")
    [result] = feeds.poll()
    assert (result.source_id, result.new_entries, result.reason, result.more) == (
        feeds.source_id, 2, None, False)
    entries = feeds.entries()
    assert [(e["feed"], e["title"], e["status"]) for e in entries] == [
        ("The Weekly Ledger", "Issue 12", "unread"), ("Harbour Notes", "Low tide", "unread")]
    assert all(e["guid"].startswith("imap:") and e["url"] is None for e in entries)
    assert all(e["source_type"] == "imap" for e in entries)
    assert all(e["feed_url"].startswith("mail-feed:") for e in entries)
    source = feeds.source()
    assert source["history_id"] == "7:3" and source["mailbox"] == "alice@work.example@imap.work.example"
    assert source["last_read_at"] and source["last_fetched_at"] and source["poll_claimed_until"] is None
    assert feeds.due() == [] and feeds.queue() == []


def test_the_folder_is_examined_and_nothing_else_is_opened(feeds, server):
    _issues(server, 2)
    feeds.poll()
    assert server.asked("EXAMINE") == ['EXAMINE "Newsletters"']
    assert len(server.asked("LOGIN")) == 1 and server.asked("LOGOUT") == ["LOGOUT"]
    assert _bodies(server) == [1, 2]


def test_a_folder_name_goes_out_as_the_protocol_writes_it(feeds, server):
    source_id = feeds.add("Inbox/Läsning")
    _issues(server, 1, folder="Inbox/Läsning")
    feeds.poll()
    assert feeds.source(source_id)["last_error"] is None and feeds.titles() == ["Issue 1"]


def test_the_first_fill_is_bounded_and_spreads_over_runs(feeds, server):
    _issues(server, 1, start=900, received=NOW - timedelta(days=imap.FIRST_FILL_DAYS + 2))
    _issues(server, imap.FIRST_FILL_MESSAGES + 5)
    [first] = feeds.poll()
    assert first.new_entries == mail_items.MAX_MESSAGES_PER_RUN and first.more
    # Oldest first, so that the newest arrives last; the five oldest are past the bound.
    assert feeds.titles()[0] == "Issue 6" and feeds.due() == [feeds.source_id]
    [second] = feeds.poll(after=timedelta(minutes=5))
    assert second.new_entries == 50 and not second.more
    assert feeds.titles() == [f"Issue {n}" for n in range(6, 106)] and feeds.due() == []


def test_a_poll_with_no_news_fetches_nothing(feeds, server):
    """``UID 3:*`` names the last message there is, whose UID is 2."""
    _issues(server, 2)
    feeds.poll()
    server.commands.clear()
    before = feeds.source()
    [result] = feeds.poll()
    assert server.asked("UID SEARCH")[0].endswith("(UID 3:*)")
    assert server.asked("UID FETCH") == []
    after = feeds.source()
    assert result.new_entries == 0 and after["history_id"] == before["history_id"] == "7:3"
    assert after["last_read_at"] > before["last_read_at"]


def test_new_mail_and_mail_moved_in_by_hand_are_found(feeds, server):
    _issues(server, 1)
    feeds.poll()
    server.add(newsletter(subject="Moved in"), received=datetime(2023, 5, 1, tzinfo=timezone.utc))
    server.add(newsletter(subject="Issue 2"))
    assert feeds.poll()[0].new_entries == 2
    assert feeds.titles() == ["Issue 1", "Moved in", "Issue 2"]
    assert feeds.entries()[1]["published_at"].startswith("2023-05-01")


def test_mail_that_arrives_while_the_folder_is_listed_is_read_once(feeds, server):
    _issues(server, 1)
    late = iter([True])

    def arrive(command):
        if next(late, False):
            _issues(server, 1, start=2)

    server.answers["UID SEARCH"] = arrive
    feeds.poll()
    assert feeds.source()["history_id"] == "7:2" and feeds.titles() == ["Issue 1"]
    feeds.poll()
    assert feeds.titles() == ["Issue 1", "Issue 2"]


def test_what_one_run_does_not_list_is_listed_by_the_next(feeds, server, monkeypatch):
    feeds.poll()
    _issues(server, 5)
    monkeypatch.setattr(imap, "MAX_LISTED_PER_RUN", 3)
    monkeypatch.setattr(imap, "MAX_MESSAGES_PER_RUN", 2)
    [result] = feeds.poll()
    assert result.more and feeds.source()["history_id"] == "7:4"
    assert feeds.titles() == ["Issue 1", "Issue 2"] and feeds.due() == [feeds.source_id]
    for _ in range(3):
        feeds.poll(after=timedelta(minutes=5))
    assert feeds.titles() == [f"Issue {n}" for n in range(1, 6)]
    assert feeds.source()["history_id"] == "7:6" and feeds.due() == []


def test_a_listing_that_was_cut_does_not_count_as_a_full_read(feeds, server, monkeypatch):
    feeds.poll()
    read_at = feeds.source()["last_read_at"]
    _issues(server, 5)
    monkeypatch.setattr(imap, "MAX_LISTED_PER_RUN", 3)
    feeds.poll()
    assert feeds.source()["last_read_at"] == read_at


@pytest.mark.parametrize("regroup", [False, True], ids=["as it was", "made one feed since"])
def test_a_folder_numbered_anew_is_listed_again_and_stores_nothing_twice(feeds, server, regroup):
    _issues(server, 1, start=900, received=NOW - timedelta(days=5))
    _issues(server, 3)
    feeds.poll()
    if regroup:
        feeds.change(group_by="label")
    made = feeds.rows("SELECT id FROM feeds")
    server.renumber()
    _issues(server, 1, start=4)
    server.commands.clear()
    assert feeds.poll()[0].new_entries == 1
    assert sorted(feeds.titles()) == ["Issue 1", "Issue 2", "Issue 3", "Issue 4", "Issue 900"]
    # From the day of the last full read, so not the old one.
    assert _bodies(server) == [2, 3, 4, 5]
    assert feeds.source()["history_id"] == "8:6" and feeds.queue() == []
    # Regrouped, Issue 4 is the one that makes a feed.
    assert len(feeds.rows("SELECT id FROM feeds")) == len(made) + regroup


@pytest.mark.parametrize("group_by", ["sender", "label"])
def test_mail_that_is_only_listed_again_makes_no_feed(feeds, server, group_by):
    feeds.change(group_by=group_by)
    _issues(server, 2)
    feeds.poll()
    made = feeds.rows("SELECT id FROM feeds")
    feeds.change(group_by={"sender": "label", "label": "sender"}[group_by])
    server.renumber()
    assert feeds.poll()[0].new_entries == 0 and len(_bodies(server)) == 4
    assert feeds.rows("SELECT id FROM feeds") == made


def test_mail_queued_for_days_survives_a_new_numbering(feeds, server, monkeypatch):
    """Its old number names nothing now, and the last full read is later than it came."""
    _issues(server, 4, received=NOW - timedelta(days=5))
    monkeypatch.setattr(imap, "MAX_MESSAGES_PER_RUN", 1)
    feeds.poll()
    feeds.poll()
    assert len(feeds.titles()) == 2 and len(feeds.queue()) == 2
    server.renumber()
    for _ in range(5):
        feeds.poll()
    assert sorted(feeds.titles()) == [f"Issue {n}" for n in range(1, 5)] and feeds.queue() == []


def test_what_was_queued_under_the_old_numbering_goes_with_it(feeds, server, monkeypatch):
    _issues(server, 3)
    monkeypatch.setattr(imap, "MAX_MESSAGES_PER_RUN", 0)
    feeds.poll()
    assert [q["message_id"][:2] for q in feeds.queue()] == ["7:"] * 3
    server.renumber()
    feeds.poll()
    assert [q["message_id"][:2] for q in feeds.queue()] == ["8:"] * 3


def test_a_message_queued_under_another_numbering_is_never_fetched(feeds, server, monkeypatch):
    _issues(server, 2)
    feeds.poll()
    monkeypatch.setattr(imap, "discover", lambda conn, source, *a, **k: (source, 8, False))
    feeds.write("INSERT INTO feed_source_queue (source_id, message_id, queued_at) "
                "VALUES (?, '7:0000000002', '2026-03-01T00:00:00+00:00')", feeds.source_id)
    server.commands.clear()
    feeds.poll()
    assert server.asked("UID") == [] and feeds.queue() == []
    assert feeds.source()["skipped_unreadable"] == 0


@pytest.mark.parametrize("changed", [{"host": "imap2.work.example"}, {"username": "ada@work.example"}])
def test_an_account_that_became_another_starts_over(feeds, servers, server, changed):
    _issues(server, 3)
    feeds.poll()
    feeds.write("INSERT INTO feed_source_queue (source_id, message_id, queued_at) "
                "VALUES (?, '7:0000000002', '2026-03-01T00:00:00+00:00')", feeds.source_id)
    other = servers["imap2.work.example"] = FakeImap("Newsletters", password=WORK_SECRET)
    if "username" in changed:
        servers[HOSTS["work"]] = other
    other.folders["Newsletters"].uidnext = 2
    other.add(newsletter(subject="Of the other account"), received=NOW - timedelta(days=20))
    feeds.access(imap=_login("work", **changed))
    feeds.poll()
    source = feeds.source()
    assert feeds.titles()[3:] == ["Of the other account"] and source["history_id"] == "7:3"
    assert source["label_id"] == f"{feeds.store['work']}:Newsletters" and feeds.queue() == []


def test_the_same_account_written_in_another_case_does_not(feeds, servers, server):
    _issues(server, 1)
    feeds.poll()
    server.commands.clear()
    feeds.access(imap=_login("work", username="ALICE@work.example"))
    feeds.poll()
    assert "UID 2:*" in server.asked("UID SEARCH")[0]


@pytest.mark.parametrize("said", [b"", b"* OK [UIDVALIDITY 7] ok\r\n", b"* OK [UIDNEXT 3] ok\r\n",
                                  b"* OK [UIDVALIDITY 99999999999] ok\r\n* OK [UIDNEXT 3] ok\r\n"])
def test_a_server_that_gives_no_position_is_an_error(feeds, server, said):
    _issues(server, 2)
    server.answers["EXAMINE"] = said + b"\0 OK done\r\n"
    server.answers["STATUS"] = "NO"
    [result] = feeds.poll()
    assert result.reason == "no_position" and feeds.entries() == [] and feeds.queue() == []
    assert feeds.source()["last_error"] == "The mail server does not say where its mail continues."


# ---------------------------------------------------------------------------
# Accounts, and what stops them
# ---------------------------------------------------------------------------


def test_the_connection_is_checked_as_the_accounts_settings_say(feeds, server):
    feeds.ctx.mail_private_hosts = ["imap.work.example"]
    feeds.poll()
    [opened] = server.opened
    assert opened["check_public"] is True and opened["private_hosts"] == ("imap.work.example",)
    assert 0 < opened["timeout"] <= 30


def test_two_folders_of_an_account_are_one_sign_in_and_two_feeds(feeds, server):
    other = feeds.add("INBOX")
    for folder in ("Newsletters", "INBOX"):
        server.add(newsletter(subject="In both"), folder)
    results = feeds.poll()
    assert [(r.source_id, r.new_entries) for r in results] == [(feeds.source_id, 1), (other, 1)]
    assert feeds.titles() == ["In both", "In both"] and len(server.opened) == 1


@pytest.mark.parametrize("answer", ["NO", "BAD"])
def test_a_folder_that_is_gone_is_named_and_the_other_is_read(feeds, server, answer):
    other = feeds.add("INBOX")
    del server.folders["Newsletters"]
    server.answers['EXAMINE "Newsletters"'] = answer
    _issues(server, 1, folder="INBOX")
    gone, read = feeds.poll()
    assert gone.reason == "folder_not_found" and (read.source_id, read.new_entries) == (other, 1)
    source = feeds.source()
    assert source["last_error"] == "No folder named Newsletters in this mail account."
    assert source["error_count"] == 1 and feeds.due() == []


@pytest.mark.parametrize("reason", sorted(imap.ACCESS_REASONS))
def test_what_the_user_has_to_put_right_is_no_error(feeds, server, servers, reason):
    _issues(server, 1)
    _issues(servers[HOSTS["home"]], 1, start=5)
    other = feeds.add("Newsletters", "home")
    feeds.access(refused=reason)
    refused, read = feeds.poll()
    assert (refused.reason, read.source_id, read.new_entries) == (reason, other, 1)
    source = feeds.source()
    assert source["last_error_reason"] == reason and source["last_error"]
    assert source["error_count"] == 0 and server.opened == []
    assert feeds.due() == []
    feeds.access(imap=_login("work"))
    feeds.poll()
    source = feeds.source()
    assert source["last_error"] is None and source["last_error_reason"] is None
    assert feeds.titles() == ["Issue 5", "Issue 1"]


def test_an_account_removed_since_the_run_began_is_refused(feeds, server):
    with sqlite3.connect(feeds.store["path"]) as conn:
        conn.execute("DELETE FROM mail_accounts WHERE id = ?", (feeds.store["work"],))
    assert feeds.poll()[0].reason == "account_not_found" and server.opened == []


def test_another_users_account_is_never_signed_in_to(feeds, servers):
    """Were the daemon to hand over its login all the same."""
    feeds.store["theirs"] = feeds.store["bob"]
    source_id = feeds.add("Newsletters", "theirs")
    feeds.ctx.mail_accounts[feeds.store["bob"]] = MailAccountAccess(imap=_login("home"))
    assert [r.reason for r in feeds.poll()] == [None, "account_not_found"]
    assert feeds.source(source_id)["error_count"] == 0
    assert servers[HOSTS["home"]].opened == []


def test_a_source_the_daemon_said_nothing_about_stays_due(feeds, server):
    del feeds.ctx.mail_accounts[feeds.store["work"]]
    assert feeds.poll() == [] and server.opened == []
    assert feeds.due() == [feeds.source_id] and feeds.source()["last_error"] is None


def test_a_row_that_names_no_account_is_refused(feeds, server):
    feeds.write("UPDATE feed_sources SET label_id = 'nonsense'")
    assert feeds.poll()[0].reason == "account_not_found" and server.opened == []


def test_a_wrong_password_is_not_tried_at_every_tick(feeds, server):
    other = feeds.add("INBOX")
    server.password = "changed"
    results = feeds.poll()
    assert [(r.source_id, r.reason) for r in results] == [
        (feeds.source_id, "auth_failed"), (other, "auth_failed")]
    assert len(server.asked("LOGIN")) == 1
    assert "Settings" in feeds.source()["last_error"]
    assert feeds.poll(after=timedelta(minutes=5)) == [] and len(server.asked("LOGIN")) == 1

    waits = []
    for _ in range(3):
        due = datetime.fromisoformat(feeds.source()["next_poll_at"])
        feeds.poll(after=due + timedelta(minutes=1) - feeds.now)
        waits.append(datetime.fromisoformat(feeds.source()["next_poll_at"]) - feeds.now)
    assert waits[0] > timedelta(minutes=13)
    assert waits[1] > 1.5 * waits[0] and waits[2] > 1.5 * waits[1]


@pytest.mark.parametrize("error,reason", [
    (mail_connect.ConnectRefused("address_not_public", "imap.work.example"), "address_not_public"),
    (socket.gaierror(8, "imap.work.example"), "dns_failed"),
    (ConnectionRefusedError("imap.work.example"), "connect_failed"),
    (ssl.SSLError("imap.work.example"), "tls_failed"),
    (TimeoutError("imap.work.example"), "timeout"),
])
def test_a_server_that_cannot_be_reached_stops_its_account_alone(
    feeds, servers, server, error, reason, caplog,
):
    caplog.set_level("DEBUG", logger="istota")
    other = feeds.add("Newsletters", "home")
    _issues(servers[HOSTS["home"]], 1)
    server.unreachable = error
    failed, read = feeds.poll()
    assert failed.reason == reason and (read.source_id, read.new_entries) == (other, 1)
    source = feeds.source()
    assert source["error_count"] == 1 and source["last_error"]
    for private in ("work.example", WORK_SECRET, "alice"):
        assert private not in source["last_error"].lower() + caplog.text.lower()


def test_a_sign_in_that_outlasts_the_run_is_still_stored_as_failed(feeds, server, monkeypatch):
    """Left due, the account would be signed in to at every tick."""
    server.unreachable = TimeoutError()
    past = iter([False])
    monkeypatch.setattr(imap, "_past", lambda deadline: next(past, True))
    assert [r.reason for r in feeds.poll()] == ["timeout"] and feeds.due() == []


def test_an_account_that_cannot_be_used_at_all_does_not_stop_the_next(feeds, servers, server):
    other = feeds.add("Newsletters", "home")
    _issues(servers[HOSTS["home"]], 1)
    feeds.access(imap={"host": HOSTS["work"]})
    assert [(r.source_id, r.reason) for r in feeds.poll()] == [
        (feeds.source_id, "account_error"), (other, None)]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def test_a_connection_lost_while_reading_counts_against_the_message_it_was_lost_on(feeds, server):
    other = feeds.add("INBOX")
    _issues(server, 3)
    _issues(server, 1, start=9, folder="INBOX")
    server.answers["UID FETCH 2 "] = "DROP"
    [result] = feeds.poll()
    assert (result.source_id, result.new_entries, result.reason) == (
        feeds.source_id, 1, "connect_failed")
    assert [q["attempts"] for q in feeds.queue()] == [1, 0] and len(server.opened) == 1
    # Not read in this run, and not failed by it either.
    assert feeds.source(other)["last_error"] is None and other in feeds.due()
    server.answers.clear()
    feeds.poll()
    assert sorted(feeds.titles()) == ["Issue 1", "Issue 2", "Issue 3", "Issue 9"]
    assert feeds.source()["last_error"] is None


def test_a_message_that_always_drops_the_connection_is_given_up(feeds, server):
    _issues(server, 3)
    server.answers["UID FETCH 2 (BODY"] = "DROP"
    for _ in range(8):
        due = datetime.fromisoformat(feeds.source()["next_poll_at"] or NOW.isoformat())
        feeds.now = max(feeds.now, due)
        feeds.poll(after=timedelta(minutes=1))
    assert sorted(feeds.titles()) == ["Issue 1", "Issue 3"] and feeds.queue() == []
    assert feeds.source()["skipped_unreadable"] == 1 and feeds.source()["error_count"] == 0


def test_a_connection_lost_while_listing_moves_no_cursor(feeds, server):
    feeds.poll()
    _issues(server, 1)
    server.answers["UID SEARCH"] = "DROP"
    assert feeds.poll()[0].reason == "connect_failed"
    assert feeds.source()["history_id"] == "7:1"
    server.answers.clear()
    feeds.poll()
    assert feeds.titles() == ["Issue 1"]


def test_a_sign_out_that_fails_is_no_error(feeds, server):
    _issues(server, 1)
    server.answers["LOGOUT"] = "DROP"
    [result] = feeds.poll()
    assert result.reason is None and feeds.titles() == ["Issue 1"]


def test_a_message_that_is_gone_is_dropped(feeds, server):
    _issues(server, 2)
    box = server.folders["Newsletters"]

    def gone(command):
        box.messages.pop(1, None)

    server.answers["UID FETCH 1 "] = gone
    assert feeds.poll()[0].new_entries == 1
    assert feeds.queue() == [] and feeds.source()["skipped_unreadable"] == 0


@pytest.mark.parametrize("where", ["UID FETCH 1 (UID", "UID FETCH 1 (BODY"])
def test_a_message_the_server_refuses_is_given_up_after_three_runs(feeds, server, where):
    server.answers[where] = "NO"
    for attempt in range(1, mail_items.MAX_MESSAGE_ATTEMPTS + 1):
        _issues(server, 2, start=attempt * 10)
        assert feeds.poll()[0].reason is None
    assert feeds.queue() == [] and feeds.source()["skipped_unreadable"] == 1
    assert "Issue 10" not in feeds.titles() and len(feeds.titles()) == 5


def test_a_server_that_refuses_every_message_is_an_error_of_its_own(feeds, server):
    _issues(server, 3)
    server.answers["UID FETCH"] = "NO"
    [result] = feeds.poll()
    assert result.reason == "connect_failed"
    assert [q["attempts"] for q in feeds.queue()] == [0, 0, 0]


def test_a_message_that_cannot_be_cleaned_is_tried_again(feeds, server, monkeypatch):
    clean = mail_items.render

    def fail(body, options):
        if options.subject == "Issue 1":
            raise ValueError("Issue 1")
        return clean(body, options)

    monkeypatch.setattr(mail_items, "render", fail)
    _issues(server, 2)
    [result] = feeds.poll()
    assert result.reason is None and feeds.titles() == ["Issue 2"]
    assert [q["attempts"] for q in feeds.queue()] == [1]


def test_a_message_over_the_limit_is_never_downloaded(feeds, server):
    server.add(newsletter(subject="Huge"), size=imap.MAX_MESSAGE_BYTES + 1)
    _issues(server, 1)
    feeds.poll()
    assert _bodies(server) == [2]
    assert feeds.source()["skipped_unreadable"] == 1 and feeds.queue() == []


def test_a_message_bigger_than_the_server_said_is_not_read(feeds, server, monkeypatch):
    """Nor anything else on that connection, whose next bytes are that message's."""
    monkeypatch.setattr(imap, "MAX_ANSWER_BYTES", 2000)
    server.add(newsletter(subject="Huge", html="<p>" + "tide " * 5000), size=100)
    _issues(server, 1)
    feeds.poll()
    assert feeds.source()["skipped_unreadable"] == 1 and len(feeds.queue()) == 1
    server.commands.clear()
    feeds.poll(after=timedelta(hours=1))
    assert feeds.titles() == ["Issue 1"] and feeds.queue() == []
    assert _bodies(server) == [2]


@pytest.mark.parametrize("asked,line", [
    ("CAPABILITY", b"* CAPABILITY IMAP4rev1\r\n"), ("LOGIN", b"* OK wait\r\n"),
])
def test_an_endless_answer_before_the_sign_in_ends_the_run(feeds, server, monkeypatch, asked, line):
    monkeypatch.setattr(imap, "MAX_ANSWER_BYTES", 2000)
    server.answers[asked] = line * 5000 + b"\0 OK done\r\n"
    assert feeds.poll()[0].reason == "connect_failed"
    assert server.asked("EXAMINE") == [] and feeds.source()["error_count"] == 1


def test_an_endless_listing_ends_the_run(feeds, server, monkeypatch):
    monkeypatch.setattr(imap, "MAX_ANSWER_BYTES", 2000)
    _issues(server, 1)
    server.answers["UID SEARCH"] = b"* SEARCH 1\r\n" * 5000 + b"\0 OK done\r\n"
    assert feeds.poll()[0].reason == "connect_failed"
    assert feeds.queue() == [] and feeds.source()["history_id"] is None


def test_what_a_search_names_that_is_no_uid_is_left_out(feeds, server):
    feeds.poll()
    _issues(server, 1)
    server.answers["UID SEARCH CHARSET US-ASCII (UID 1:*)"] = b"* SEARCH 1 x -4 99999999999 0\r\n\0 OK done\r\n"
    feeds.poll()
    assert feeds.titles() == ["Issue 1"] and feeds.source()["history_id"] == "7:2"


def test_an_answer_without_a_size_is_not_followed_by_a_download(feeds, server):
    _issues(server, 1)
    server.answers["UID FETCH 1 "] = b"* 1 FETCH (UID 1)\r\n\0 OK done\r\n"
    feeds.poll()
    assert _bodies(server) == [] and [q["attempts"] for q in feeds.queue()] == [1]


@pytest.mark.parametrize("given,published", [
    ({"internaldate": " 1-Mar-2026 11:30:00 +0200"}, "2026-03-01T09:30:00"),
    ({"internaldate": "nonsense"}, None),
    ({"internaldate": "01-Xyz-2026 11:30:00 +0200"}, None),
    ({"received": RECEIVED + timedelta(days=90)}, None),
])
def test_a_post_has_the_time_the_server_received_it_and_never_a_later_one(
    feeds, server, given, published,
):
    message = newsletter(subject="Issue 1")
    message["Date"] = "Fri, 01 Jan 2038 00:00:00 +0000"
    server.add(message, **given)
    feeds.poll()
    [entry] = feeds.entries()
    assert entry["published_at"].startswith(published or feeds.now.isoformat()[:16])


def test_the_sources_settings_are_asked_as_for_a_label(feeds, server):
    server.add(newsletter(subject="Your receipt from Harbour"))
    server.add(newsletter(subject="Your login code is 123456"))
    _issues(server, 1)
    feeds.poll()
    source = feeds.source()
    assert (source["skipped_transactional"], source["skipped_auth"]) == (1, 1)
    assert feeds.titles() == ["Issue 1"]


def test_the_address_the_cleaning_looks_for_is_the_accounts(feeds, servers, monkeypatch):
    """Its sending address, or the user name it signs in with when it has none."""
    asked, clean = [], mail_items.render
    monkeypatch.setattr(
        mail_items, "render",
        lambda body, options: (asked.append(options.own_address), clean(body, options))[1])
    feeds.add("Newsletters", "home")
    for server in servers.values():
        _issues(server, 1)
    with sqlite3.connect(feeds.store["path"]) as conn:
        conn.execute("UPDATE mail_accounts SET from_address = 'ada@example.com' WHERE id = ?",
                     (feeds.store["home"],))
        conn.execute("UPDATE mail_accounts SET from_address = '' WHERE id = ?",
                     (feeds.store["work"],))
    feeds.poll()
    assert sorted(asked) == ["ada@example.com", "alice@work.example"]


@pytest.mark.parametrize("shape", [
    lambda m: m, _without_header, lambda m: _wrapped(_as_file(m))], ids=["sent", "by id", "carried"])
@pytest.mark.parametrize("filters", [True, False])
def test_istotas_own_sign_in_mail_is_never_stored(feeds, server, shape, filters):
    feeds.change(skip_auth=filters, skip_transactional=filters)
    server.add(shape(_auth_message(feeds.store["config"])))
    _issues(server, 1)
    feeds.poll()
    assert feeds.titles() == ["Issue 1"] and feeds.source()["skipped_auth"] == 1
    stored = str(feeds.entries()) + str(feeds.queue()) + str(feeds.rows("SELECT * FROM mail_feeds"))
    assert CODE not in stored and LINK not in stored


@pytest.mark.parametrize("break_check", ["no connection", "error"])
def test_when_the_check_cannot_be_made_nothing_is_stored(feeds, server, monkeypatch, break_check):
    _issues(server, 2)
    framework = None
    if break_check == "error":
        framework = feeds.framework

        def fail(*args):
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(imap, "is_auth_mail", fail)
    [result] = feeds.poll(framework_conn=framework)
    assert result.reason == "mail_check_unavailable" and feeds.entries() == []
    if break_check == "error":
        assert [q["attempts"] for q in feeds.queue()] == [0, 0]
    monkeypatch.undo()


def test_a_source_removed_during_its_poll_ends_it(feeds, server, monkeypatch):
    other = feeds.add("INBOX")
    _issues(server, 1)
    _issues(server, 1, start=2, folder="INBOX")
    clean = mail_items.render

    def remove(*args, **kwargs):
        feeds.write("DELETE FROM feed_sources WHERE id = ?", feeds.source_id)
        return clean(*args, **kwargs)

    monkeypatch.setattr(mail_items, "render", remove)
    assert [r.source_id for r in feeds.poll()] == [other]


def test_past_the_deadline_nothing_is_started(feeds, server):
    _issues(server, 2)
    assert feeds.poll(deadline=time.monotonic() - 1) == [] and server.opened == []
    assert feeds.due() == [feeds.source_id]


def test_a_deadline_reached_during_a_poll_leaves_the_rest_due(feeds, server, monkeypatch):
    _issues(server, 3)
    past = iter([False, False, False, True])
    monkeypatch.setattr(imap, "_past", lambda deadline: next(past))
    [result] = feeds.poll(deadline=time.monotonic() + 60)
    assert result.new_entries == 1 and result.more and result.reason is None
    assert len(feeds.queue()) == 2 and feeds.due() == [feeds.source_id]


def test_a_server_that_answers_too_slowly_is_left_past_the_deadline(feeds, server, monkeypatch):
    """A byte at a time keeps every socket timeout from being reached."""
    _issues(server, 1)
    assert feeds.poll(deadline=1e9)[0].reason is None
    _issues(server, 1, start=2)
    monkeypatch.setattr(mail_connect, "monotonic", lambda: 2e9)
    [result] = feeds.poll(deadline=1e9)
    assert result.reason == "timeout" and feeds.titles() == ["Issue 1"]


def test_nothing_private_reaches_the_log_or_the_error(feeds, server, caplog, monkeypatch):
    """The server's refusals name the account and its host."""
    caplog.set_level("DEBUG", logger="istota")
    other = feeds.add("INBOX")
    _issues(server, 2)
    server.add(_auth_message(feeds.store["config"]))
    server.answers["UID FETCH 1 "] = "NO"
    server.answers['EXAMINE "INBOX"'] = b"\0 OK done\r\n"
    server.answers["STATUS"] = "NO"
    errors = [str(feeds.poll())]
    errors += [str(feeds.source(n)["last_error"]) for n in (feeds.source_id, other)]
    server.answers.clear()
    server.password = "changed"
    feeds.poll(after=timedelta(hours=2))
    errors += [str(feeds.source()["last_error"])]
    said = caplog.text + "".join(errors)
    assert "did not give" in said and "Could not read UIDVALIDITY" in said
    for private in ("imap.work", "alice", ".example", WORK_SECRET, "Issue", "Harbour", CODE):
        assert private.lower() not in said.lower()
    assert WORK_SECRET not in repr(feeds.ctx)


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def test_a_folder_is_stored_by_its_account_and_name(feeds):
    row = feeds.source(feeds.add("Inbox/Läsning: a"))
    account = feeds.store["work"]
    assert (row["url"], row["provider"], row["label_id"], row["label_name"]) == (
        f"imap:{account}/Inbox/Läsning: a", "imap", f"{account}:Inbox/Läsning: a", "Inbox/Läsning: a")
    assert parse_imap_label_id(row["label_id"]) == (account, "Inbox/Läsning: a")
    with feeds_db.connect(feeds.path) as conn:
        assert sources.find_source(conn, row["url"]).id == row["id"]
        assert sources.find_source(conn, f"imap:{account}/Elsewhere") is None
        with pytest.raises(sources.SourceError, match="in the mail account"):
            sources.update_source(conn, row["id"], name="Other")
    # A folder and a label may share a name.
    with feeds_db.connect(feeds.path) as conn:
        assert sources.add_source(conn, "gmail:Newsletters").provider == "gmail"


@pytest.mark.parametrize("url,label_id", [
    ("imap:1/Other", None), ("imap:1/Other", "2:Other"), ("imap:1/Other", "1:Another"),
    ("imap:work/Other", "1:Other"), ("imap:1/", "1:"), ("imap:1", "1:"), ("imap:", None),
    ("imap:1/a\r\nb", "1:a\r\nb"), ("imap:1/" + "x" * 300, "1:" + "x" * 300),
])
def test_what_names_no_folder_is_refused(feeds, url, label_id):
    with feeds_db.connect(feeds.path) as conn, pytest.raises(ValueError):
        sources.add_source(conn, url, label_id=label_id)


@pytest.mark.parametrize("again", ["Newsletters", "INBOX", "inbox", "Inbox"])
def test_a_folder_is_added_once(feeds, again):
    feeds.add("INBOX")
    with pytest.raises(sources.SourceError, match="already added"):
        feeds.add(again)


@pytest.mark.parametrize("value", [None, "", "1", ":x", "x:y", "-1:y", "1:", " 1:y", "1" * 30 + ":y", 7])
def test_a_label_id_that_is_no_folders(value):
    assert parse_imap_label_id(value) is None


def test_every_reason_has_a_text():
    reasons = imap.ACCESS_REASONS | set(mail_connect.ERROR_REASONS) | USER_REASONS
    assert reasons <= set(ERROR_TEXTS)


def test_the_scheme_is_known_wherever_a_url_is_read():
    assert is_source_url("IMAP:3/INBOX") and detect_source_type("imap:3/INBOX") == "imap"
    assert normalize_feed_url(" IMAP:3/Inbox/A?b#c ") == "imap:3/Inbox/A?b#c"
    assert normalize_feed_url("imap:3") == "" and default_poll_interval_for("imap") == 15

