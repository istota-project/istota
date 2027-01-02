"""Mail sent to an address of the user's, read into feeds.

The source (``alias:<name>`` in ``feeds/sources.py``), its queue, and the poll
that empties it (``feeds/providers/alias.py``). Mail is put in the queue here by
hand; nothing in this file receives any.
"""

from __future__ import annotations

import json
import sqlite3
import time
import zlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from istota.feeds import alias_mail, sources
from istota.feeds import db as feeds_db
from istota.feeds.alias_mail import AliasMail, pack, unpack
from istota.feeds.cli import cli
from istota.feeds.models import FeedsContext, GmailAccess, parse_alias_source
from istota.feeds.providers import alias, gmail, mail_items
from istota.feeds.providers.mail_items import message_key
from istota.scheduler import _execute_skill_task, _feeds_poll_has_work
from tests.test_feeds_gmail_token import install  # noqa: F401 — fixture

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
ADDRESS = "x7f2k9a3qm4p@example.com"
TOKEN = "token-of-projects"
LEDGER = "The Weekly Ledger <weekly-ledger.example.com>"
MAIL = AliasMail(
    address=ADDRESS, received_at="2026-03-01T11:58:00+00:00", from_name="Harbour Notes",
    from_address="notes@harbour.example.com", subject="Low tide", list_id="", list_post="",
    html="<p>The tide tables are out.</p>", text="",
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing here may ask anybody anything."""
    def refuse(*args, **kwargs):
        raise AssertionError("a request was made")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx, "post", refuse)


class Feeds:
    """One user's feeds.db with an address, and polls of it five minutes apart."""

    def __init__(self, path):
        self.path, self.now, self.count = path, NOW, 0
        self.ctx = FeedsContext(user_id="alice", data_dir=path.parent, db_path=path)
        feeds_db.init_db(path)
        self.source_id = self.add("Projects")

    def write(self, change, *args, **kwargs):
        with feeds_db.connect(self.path) as conn:
            result = change(conn, *args, **kwargs)
            conn.commit()
        return result

    def add(self, name, *, label_id=TOKEN, **over):
        return self.write(sources.add_source, f"alias:{name}", label_id=label_id, **over).id

    def mail(self, *subjects, source_id=None, **over):
        """Queue a message for each subject, a second apart."""
        for subject in subjects:
            self.count += 1
            self.write(
                sources.queue_mail, source_id or self.source_id, f"{self.count:032x}",
                pack(replace(MAIL, subject=subject, **over)),
                now=self.now + timedelta(seconds=self.count))

    def poll(self, *, after=timedelta(minutes=5), **over):
        self.now += after
        return alias.poll_due_alias_sources(self.ctx, **{"now": self.now, **over})

    def rows(self, sql, *args):
        with feeds_db.connect(self.path) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def source(self):
        [row] = self.rows("SELECT * FROM feed_sources WHERE id = ?", self.source_id)
        return row

    def entries(self):
        return self.rows(
            "SELECT e.*, f.title AS feed FROM feed_entries e JOIN feeds f ON f.id = e.feed_id "
            "ORDER BY e.id")

    def posts(self):
        return [(e["feed"], e["title"]) for e in self.entries()]

    def queue(self):
        return self.rows("SELECT * FROM feed_source_queue ORDER BY message_id")

    def due(self, **delta):
        with feeds_db.connect(self.path) as conn:
            now = self.now + timedelta(**(delta or {"seconds": 30}))
            found = [s.id for s in sources.sources_due_for_poll(conn, now)]
            assert feeds_db.has_due_feeds(conn, now) == bool(found)
        return found


@pytest.fixture
def feeds(tmp_path):
    return Feeds(tmp_path / "feeds" / "feeds.db")


@pytest.fixture
def conn(feeds):
    with feeds_db.connect(feeds.path) as c:
        yield c


# ---------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url,name", [
    ("alias:Projects", "Projects"),
    (" Alias:  Bug reports / web? ", "Bug reports / web?"),
    ("alias:" + "é" * 60, "é" * 60),
    ("alias:Home \N{FAMILY}\u200d\N{GIRL}", "Home \N{FAMILY}\u200d\N{GIRL}"),
])
def test_the_name_is_kept_whole(url, name):
    assert parse_alias_source(url) == name


@pytest.mark.parametrize("url", [
    "alias:", "alias:  ", "alias:" + "x" * 61, "alias:two\nlines", "alias:tab\there",
    "alias:notes@example.com", "Projects", "gmail:Projects", "mail-feed:3", "", None,
])
def test_a_name_that_will_not_do_is_refused(url):
    with pytest.raises(ValueError):
        parse_alias_source(url)


def test_an_address_source_holds_its_token_and_no_cursor(feeds):
    source = feeds.source()
    assert (source["provider"], source["url"], source["label_name"], source["label_id"]) == (
        "alias", "alias:Projects", "Projects", TOKEN)
    assert (source["mailbox"], source["history_id"], source["last_read_at"]) == (None, None, None)
    assert (source["group_by"], source["skip_auth"], source["skip_transactional"]) == ("sender", 1, 1)


def test_two_addresses_cannot_share_a_name_and_a_label_can(feeds, conn):
    with pytest.raises(sources.SourceError, match='"Projects"'):
        sources.add_source(conn, "alias:PROJECTS", label_id="another")
    label = sources.add_source(conn, "gmail:Projects")
    assert sources.find_source(conn, "gmail:Projects").id == label.id
    assert sources.find_source(conn, "alias:projects").id == feeds.source_id
    assert sources.find_source(conn, "alias:Other") is None


def test_a_label_is_not_found_by_the_name_of_an_address(feeds, conn):
    assert sources.find_source(conn, "gmail:Projects") is None
    sources.add_source(conn, "gmail:Projects", label_id="Label_1")


def test_a_source_without_its_token_or_with_a_used_one_is_refused(feeds, conn):
    """Mail finds its source by the token alone."""
    for token in (None, "", TOKEN):
        with pytest.raises(sources.SourceError):
            sources.add_source(conn, "alias:Other", label_id=token)
    assert len(sources.list_sources(conn)) == 1


def test_a_rename_changes_the_name_and_the_url(feeds, conn):
    renamed = sources.update_source(conn, feeds.source_id, name="Work")
    assert (renamed.label_name, renamed.url, renamed.label_id) == ("Work", "alias:Work", TOKEN)
    # Its own name in other letters is no clash.
    assert sources.update_source(conn, feeds.source_id, name=" WORK ").url == "alias:WORK"
    sources.add_source(conn, "alias:Other", label_id="other")
    for taken in ("other", "", "notes@example.com"):
        with pytest.raises(sources.SourceError):
            sources.update_source(conn, feeds.source_id, name=taken)
    assert sources.update_source(conn, feeds.source_id, group_by="label").label_name == "WORK"


def test_a_label_is_not_renamed(feeds, conn):
    label = sources.add_source(conn, "gmail:Newsletters")
    with pytest.raises(sources.SourceError):
        sources.update_source(conn, label.id, name="Reading")


# ---------------------------------------------------------------------------
# When it is due
# ---------------------------------------------------------------------------


def test_an_address_with_nothing_queued_is_never_due(feeds, conn):
    assert feeds.due() == [] and feeds.due(days=400) == []
    assert not sources.claim_source_for_poll(conn, feeds.source_id, now=NOW)
    sources.make_due(conn)
    conn.commit()
    assert feeds.due() == [] and feeds.poll() == []


def test_queued_mail_makes_it_due_once_its_time_has_come(feeds, conn):
    feeds.mail("Low tide")
    assert feeds.due() == [feeds.source_id]
    conn.execute("UPDATE feed_sources SET next_poll_at = ?", ((NOW + timedelta(minutes=9)).isoformat(),))
    conn.commit()
    assert feeds.due() == [] and feeds.due(minutes=9) == [feeds.source_id]


def test_mail_queued_for_one_address_does_not_make_another_due(feeds):
    other = feeds.add("Other", label_id="other")
    feeds.mail("Low tide", source_id=other)
    assert feeds.due() == [other]


def test_every_other_kind_is_due_by_its_time_alone(feeds, conn):
    label = sources.add_source(conn, "gmail:Newsletters")
    # A kind there is no code for yet.
    conn.execute(
        "INSERT INTO feed_sources(id, url, provider, label_name) VALUES (77, 'x:y', 'x', 'y')")
    conn.commit()
    assert feeds.due() == [label.id, 77]
    assert [s.id for s in sources.sources_due_for_poll(conn, NOW, provider="gmail")] == [label.id]
    assert sources.sources_due_for_poll(conn, NOW, provider="alias") == []
    assert sources.claim_source_for_poll(conn, 77, now=NOW)


def test_the_scheduler_queues_no_poll_for_an_address_without_mail(install):  # noqa: F811
    with install.feeds() as conn:
        source = sources.add_source(conn, "alias:Projects", label_id=TOKEN)
        conn.commit()
        assert not _feeds_poll_has_work(install.config, "alice")
        sources.queue_mail(conn, source.id, "k1", pack(MAIL), now=NOW)
        conn.commit()
    assert _feeds_poll_has_work(install.config, "alice")


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def test_a_message_queued_or_read_before_is_not_queued_again(feeds):
    def queue():
        return feeds.write(sources.queue_mail, feeds.source_id, "k1", pack(MAIL), now=NOW)

    assert queue() is True
    assert queue() is False
    assert feeds.poll()[0].new_entries == 1
    assert queue() is False
    assert feeds.queue() == [] and [e["guid"] for e in feeds.entries()] == ["alias:k1"]


def test_the_key_tells_two_mails_apart_and_knows_one_again():
    first = message_key("<1@example.com>", "Sun, 1 Mar 2026 11:58:00 +0000", "Low tide")
    assert len(first) == 32 and int(first, 16)
    # A header folded on the way is the same header.
    assert first == message_key("<1@example.com>", "Sun,  1 Mar 2026\r\n 11:58:00 +0000", "Low tide ")
    others = {
        message_key("<1@example.com>", "Sun, 1 Mar 2026 11:58:00 +0000", "High tide"),
        message_key("<1@example.com>", "Mon, 2 Mar 2026 11:58:00 +0000", "Low tide"),
        message_key("<2@example.com>", "Sun, 1 Mar 2026 11:58:00 +0000", "Low tide"),
        message_key("", "", "a b"), message_key("", "a", "b"), message_key("a", "", "b"),
    }
    assert len(others) == 6 and first not in others
    assert message_key("", "", "\udce9t\xe9")


def test_what_is_queued_comes_back_as_it_was():
    mail = replace(MAIL, subject="Été à la mer", list_id=LEDGER, list_post="<mailto:l@example.com>")
    assert unpack(pack(mail)) == mail
    stored = json.loads(zlib.decompress(pack(mail)))
    assert stored.pop("v") == 1
    assert set(stored) == {
        "address", "received_at", "from_name", "from_address", "subject", "list_id",
        "list_post", "html", "text"}


def test_what_cannot_be_read_anyway_is_not_carried(monkeypatch):
    monkeypatch.setattr(alias_mail, "MAX_BODY_CHARS", 10)
    kept = unpack(pack(replace(MAIL, html="<p>12</p>!", text="0123456789")))
    assert (kept.html, kept.text) == ("<p>12</p>!", "0123456789")
    # HTML cut in the middle cannot be parsed; text can be read up to there.
    cut = unpack(pack(replace(MAIL, html="<p>123</p>!", text="0123456789X")))
    assert (cut.html, cut.text) == ("", "0123456789")


def test_a_character_no_database_takes_does_not_cost_the_message(feeds):
    feeds.mail("Caf\udce9 news")
    feeds.poll()
    assert [title for _, title in feeds.posts()] == ["Caf? news"]


# ---------------------------------------------------------------------------
# One message
# ---------------------------------------------------------------------------


def test_a_message_becomes_a_post(feeds):
    feeds.mail("Low  tide", html=(
        '<div style="display:none">hidden preview</div>'
        '<p>Tables <a href="https://harbour.example.com/12?utm_source=mail">here</a></p>'))
    [result] = feeds.poll()
    assert (result.source_id, result.new_entries, result.reason, result.more) == (
        feeds.source_id, 1, None, False)
    [entry] = feeds.entries()
    assert (entry["feed"], entry["title"], entry["status"]) == ("Harbour Notes", "Low tide", "unread")
    assert entry["guid"] == f"alias:{1:032x}" and entry["author"] == "Harbour Notes"
    assert entry["published_at"] == MAIL.received_at
    assert entry["url"] is None
    assert "hidden preview" not in entry["content_html"]
    assert 'href="https://harbour.example.com/12"' in entry["content_html"]
    [feed] = feeds.rows("SELECT id, url, source_type, source_id, category_id FROM feeds")
    [mail_feed] = feeds.rows("SELECT id FROM mail_feeds")
    assert feed["url"] == f"mail-feed:{mail_feed['id']}"
    assert (feed["source_type"], feed["source_id"]) == ("alias", feeds.source_id)
    assert feeds.queue() == [] and feeds.due() == []


def test_the_mails_own_page_is_the_link(feeds):
    feeds.mail("Issue 12", list_id=LEDGER, list_post="<https://ledger.example.com/p/12>")
    feeds.poll()
    [entry] = feeds.entries()
    assert (entry["feed"], entry["url"]) == ("The Weekly Ledger", "https://ledger.example.com/p/12")


def test_the_address_is_in_no_post(feeds):
    """Whoever has the address can write to the source."""
    feeds.mail("Low tide", html=(
        f'<p>Tables <a href="https://harbour.example.com/12?email={ADDRESS}">here</a> and '
        f'<a href="https://harbour.example.com/13?u={ADDRESS.replace("@", "%40")}">there</a></p>'
        f'<p>Sent to {ADDRESS}</p>'))
    feeds.poll()
    [entry] = feeds.entries()
    assert "Tables" in entry["content_text"]
    assert ADDRESS.partition("@")[0] not in str(entry)


def test_each_sender_and_list_has_a_feed(feeds):
    feeds.mail("Low tide")
    feeds.mail("Issue 12", list_id=LEDGER)
    feeds.mail("Hello", from_name='Ann "Annie" Lee, (Harbour)', from_address="ann@example.com")
    feeds.mail("Bare", from_name="", from_address="bot@example.com")
    feeds.mail("High tide", from_name="Harbour Notes again")
    feeds.mail("Été", from_name="Café à côté", from_address="cafe@example.com")
    feeds.mail("No sender", from_name="", from_address="")
    feeds.poll()
    assert feeds.posts() == [
        ("Harbour Notes", "Low tide"), ("The Weekly Ledger", "Issue 12"),
        ('Ann "Annie" Lee, (Harbour)', "Hello"), ("bot@example.com", "Bare"),
        ("Harbour Notes", "High tide"), ("Café à côté", "Été"), ("unknown sender", "No sender")]


def test_a_new_grouping_is_for_later_mail(feeds, conn):
    feeds.mail("One")
    feeds.poll()
    sources.update_source(conn, feeds.source_id, group_by="label")
    conn.commit()
    feeds.mail("Two")
    feeds.mail("Three", from_name="", from_address="nicki@example.com")
    feeds.poll()
    assert feeds.posts() == [
        ("Harbour Notes", "One"), ("Projects", "Two"), ("Projects", "Three")]
    assert [e["author"] for e in feeds.entries()] == [
        "Harbour Notes", "Harbour Notes", "nicki@example.com"]


def test_what_was_let_in_on_arrival_is_not_left_out_later(feeds):
    """The filters hold mail where the user can read it. Nothing holds it here,
    so a filter turned on meanwhile must not drop what is queued."""
    feeds.mail("Your login link", "Your receipt from Harbour Notes")
    feeds.poll()
    assert [title for _, title in feeds.posts()] == [
        "Your login link", "Your receipt from Harbour Notes"]
    assert (feeds.source()["skipped_auth"], feeds.source()["skipped_transactional"]) == (0, 0)


def test_mail_for_a_removed_feed_is_dropped(feeds, conn):
    feeds.mail("One")
    feeds.poll()
    [mail_feed] = sources.list_mail_feeds(conn)
    sources.remove_mail_feed(conn, mail_feed.id, now=NOW)
    conn.commit()
    feeds.mail("Two")
    [result] = feeds.poll()
    assert result.new_entries == 0 and feeds.posts() == [] and feeds.queue() == []


# ---------------------------------------------------------------------------
# The limit on feeds
# ---------------------------------------------------------------------------


def _from(n):
    return {"from_name": "", "from_address": f"s{n}@example.com"}


def test_past_the_limit_unknown_senders_share_one_feed(feeds, conn, monkeypatch):
    assert sources.MAX_FEEDS_PER_ALIAS == 200
    monkeypatch.setattr(sources, "MAX_FEEDS_PER_ALIAS", 2)
    feeds.mail("1", **_from(1))
    feeds.mail("2", **_from(2))
    feeds.poll()
    # A removed feed still counts, or mail from ever new senders would go on for good.
    sources.remove_mail_feed(conn, sources.list_mail_feeds(conn)[0].id, now=NOW)
    conn.commit()
    feeds.mail("1 again", **_from(1))
    feeds.mail("2 again", **_from(2))
    feeds.mail("3", **_from(3))
    feeds.mail("4", list_id=LEDGER)
    feeds.poll()
    assert feeds.posts() == [
        ("s2@example.com", "2"), ("s2@example.com", "2 again"), ("Projects", "3"), ("Projects", "4")]
    # Such a feed is not its sender's alone, so the post says who wrote.
    assert feeds.entries()[2]["author"] == "s3@example.com"
    assert [n.identity for n in sources.list_mail_feeds(conn) if n.title == "Projects"] == ["label:all"]

    rest = next(n for n in sources.list_mail_feeds(conn) if n.identity == "label:all")
    sources.remove_mail_feed(conn, rest.id, now=NOW)
    conn.commit()
    feeds.mail("5", **_from(5))
    feeds.poll()
    assert len(feeds.posts()) == 2 and len(sources.list_mail_feeds(conn)) == 3


def test_a_label_has_no_such_limit(feeds, conn, monkeypatch):
    monkeypatch.setattr(sources, "MAX_FEEDS_PER_ALIAS", 1)
    label = sources.add_source(conn, "gmail:Newsletters")
    for n in range(3):
        sources.route_identity(
            conn, label.id, identity=f"from:{n}@example.com", title=str(n), subject="", text="",
            now=NOW)
    assert len(sources.list_mail_feeds(conn, label.id)) == 3


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def test_a_long_queue_is_read_over_several_runs_oldest_first(feeds, monkeypatch):
    assert alias.MAX_MESSAGES_PER_RUN == 50
    monkeypatch.setattr(alias, "MAX_MESSAGES_PER_RUN", 2)
    feeds.mail("One", "Two", "Three")
    [first] = feeds.poll()
    assert (first.new_entries, first.more) == (2, True) and feeds.due() == [feeds.source_id]
    [second] = feeds.poll()
    assert (second.new_entries, second.more) == (1, False) and feeds.due() == []
    assert [title for _, title in feeds.posts()] == ["One", "Two", "Three"]


def test_after_a_run_later_mail_need_not_wait(feeds):
    feeds.mail("One")
    feeds.poll()
    source = feeds.source()
    assert source["last_fetched_at"] and source["poll_claimed_until"] is None
    assert source["last_error"] is None and source["history_id"] is None
    feeds.mail("Two")
    assert feeds.due() == [feeds.source_id]


def test_a_message_that_cannot_be_read_waits_and_is_given_up_after_three_runs(feeds, monkeypatch):
    clean = mail_items.clean_mail

    def clean_or_fail(html, *args, **kwargs):
        if "bad" in html:
            raise RecursionError
        return clean(html, *args, **kwargs)

    monkeypatch.setattr(mail_items, "clean_mail", clean_or_fail)
    feeds.mail("Bad", html="<p>bad</p>")
    feeds.mail("Good")
    [result] = feeds.poll()
    assert (result.new_entries, result.more, result.reason) == (1, False, None)
    assert [q["attempts"] for q in feeds.queue()] == [1]
    # Nothing else is left, so its next try waits.
    assert feeds.due() == [] and feeds.due(minutes=14) == []
    assert feeds.due(minutes=16) == [feeds.source_id]
    feeds.poll(after=timedelta(minutes=16))
    assert [q["attempts"] for q in feeds.queue()] == [2] and feeds.source()["skipped_unreadable"] == 0
    feeds.poll(after=timedelta(minutes=16))
    assert feeds.queue() == [] and feeds.source()["skipped_unreadable"] == 1
    assert feeds.source()["last_error"] is None and feeds.source()["error_count"] == 0


@pytest.mark.parametrize("payload", [
    None, b"", b"not zlib", zlib.compress(b"not json"), zlib.compress(b"[]"),
    zlib.compress(b'{"v": 2}'), zlib.compress(b'{"v": 1, "subject": "x"}'),
    zlib.compress(json.dumps({**json.loads(zlib.decompress(pack(MAIL))), "html": 5}).encode()),
])
def test_a_payload_that_cannot_be_unpacked_is_given_up_at_once(feeds, conn, payload):
    sources.queue_mail(conn, feeds.source_id, "k1", payload, now=NOW)
    conn.commit()
    feeds.mail("Good")
    [result] = feeds.poll()
    assert result.new_entries == 1 and feeds.queue() == []
    assert feeds.source()["skipped_unreadable"] == 1


def test_every_address_with_mail_is_read_and_no_label(feeds, conn):
    label = sources.add_source(conn, "gmail:Newsletters")
    conn.commit()
    other = feeds.add("Other", label_id="other")
    feeds.mail("One")
    feeds.mail("Two", source_id=other)
    assert [r.source_id for r in feeds.poll()] == [feeds.source_id, other]
    assert sources.get_source(conn, label.id) == label


def test_a_source_removed_while_it_is_read_ends_the_run(feeds, monkeypatch):
    feeds.mail("One", "Two")
    clean, read = mail_items.clean_mail, []

    def remove(*args, **kwargs):
        read.append(1)
        feeds.write(sources.delete_source, feeds.source_id)
        return clean(*args, **kwargs)

    monkeypatch.setattr(mail_items, "clean_mail", remove)
    assert feeds.poll() == [] and read == [1]
    assert feeds.entries() == [] and feeds.queue() == []


def test_past_the_deadline_nothing_is_started(feeds, monkeypatch):
    feeds.mail("One", "Two", "Three")
    assert feeds.poll(deadline=time.monotonic() - 1) == []
    assert feeds.due() == [feeds.source_id]
    past = iter([False, False, True])
    monkeypatch.setattr(alias, "_past", lambda deadline: next(past))
    [result] = feeds.poll(deadline=1.0)
    assert (result.new_entries, result.more) == (1, True)
    assert len(feeds.queue()) == 2 and feeds.due() == [feeds.source_id]


def test_a_source_another_poll_holds_is_left_alone(feeds, conn):
    feeds.mail("One")
    assert sources.claim_source_for_poll(conn, feeds.source_id, now=NOW + timedelta(minutes=4))
    conn.commit()
    assert feeds.poll() == [] and len(feeds.queue()) == 1


def test_nothing_is_locked_while_a_message_is_cleaned(feeds, monkeypatch):
    feeds.mail("One")
    clean = mail_items.clean_mail

    def write_meanwhile(*args, **kwargs):
        with sqlite3.connect(feeds.path, timeout=0) as other:
            other.execute("UPDATE feed_sources SET category_id = NULL")
        return clean(*args, **kwargs)

    monkeypatch.setattr(mail_items, "clean_mail", write_meanwhile)
    assert feeds.poll()[0].new_entries == 1


def test_a_naive_clock_is_refused(feeds):
    with pytest.raises(ValueError):
        feeds.poll(now=datetime(2026, 3, 1))


def test_nothing_about_the_mail_reaches_the_log(feeds, conn, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="istota")

    def clean(*args, **kwargs):
        raise ValueError("Low tide from notes@harbour.example.com https://harbour.example.com")

    monkeypatch.setattr(mail_items, "clean_mail", clean)
    sources.queue_mail(conn, feeds.source_id, "k1", b"Low tide", now=NOW)
    conn.commit()
    feeds.mail("Low tide")
    feeds.poll()
    assert "ValueError" in caplog.text
    for private in ("tide", "harbour", "Harbour", "Projects", ADDRESS, TOKEN, "https://"):
        assert private not in caplog.text


# ---------------------------------------------------------------------------
# The scheduled run, and who is given a Gmail token
# ---------------------------------------------------------------------------


def _run_scheduled(feeds, monkeypatch, *, token=None):
    from click.testing import CliRunner

    monkeypatch.setenv("ISTOTA_FEEDS_SKIP_DEFAULT_SEED", "1")
    monkeypatch.delenv("ISTOTA_DB_PATH", raising=False)
    feeds.ctx.gmail = token
    ran = CliRunner().invoke(cli, ["run-scheduled"], obj=feeds.ctx, standalone_mode=False)
    assert ran.exit_code == 0 and ran.exception is None, ran.exception
    return json.loads(ran.stdout)


@pytest.mark.parametrize("access", [
    None, GmailAccess(token="placeholder"), GmailAccess(refused="not_connected"),
])
def test_the_scheduled_run_reads_addresses_whatever_it_was_told_of_gmail(
    feeds, monkeypatch, access,
):
    """No request is made either, which the fixture above holds."""
    feeds.mail("One")
    out = _run_scheduled(feeds, monkeypatch, token=access)
    assert (out["status"], out["errors"], out["new_entries"]) == ("ok", 0, 1)
    assert [s["source_id"] for s in out["sources"]] == [feeds.source_id]
    assert feeds.source()["last_error"] is None and feeds.source()["last_error_reason"] is None


@pytest.mark.parametrize("access", [
    GmailAccess(token="placeholder"), GmailAccess(refused="not_connected"),
])
def test_an_address_gets_no_gmail_error_and_a_label_none_of_its_mail(feeds, conn, access):
    sources.add_source(conn, "gmail:Newsletters", label_id="Label_1")
    conn.execute("UPDATE feed_sources SET next_poll_at = ? WHERE provider = 'gmail'",
                 ((NOW + timedelta(days=1)).isoformat(),))
    conn.commit()
    feeds.mail("One")
    assert gmail.poll_due_sources(
        feeds.ctx, token=access.token, refused=access.refused, framework_conn=None,
        now=NOW + timedelta(minutes=5)) == []
    assert feeds.source()["last_error_reason"] is None and len(feeds.queue()) == 1


def test_one_kind_of_source_failing_does_not_stop_the_other(feeds, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("locked Projects")

    feeds.mail("One")
    with monkeypatch.context() as patched:
        patched.setattr(gmail, "poll_due_sources", fail)
        out = _run_scheduled(feeds, patched, token=GmailAccess(token="placeholder"))
    assert (out["status"], out["errors"], out["new_entries"]) == ("partial_error", 1, 1)
    assert out["sources_error"] == "OperationalError" and len(out["sources"]) == 1
    assert "Projects" not in caplog.text

    asked = []
    feeds.mail("Two")
    monkeypatch.setattr(alias, "poll_due_alias_sources", fail)
    monkeypatch.setattr(gmail, "poll_due_sources", lambda *a, **k: asked.append(1) or [])
    out = _run_scheduled(feeds, monkeypatch, token=GmailAccess(token="placeholder"))
    assert asked == [1] and (out["status"], out["errors"]) == ("partial_error", 1)


def test_the_feeds_leave_time_for_queued_mail(feeds, monkeypatch):
    given = []
    monkeypatch.setattr(
        "istota.feeds.poller.poll_due_feeds",
        lambda conn, **kwargs: given.append(kwargs["max_run_seconds"]) or [])
    _run_scheduled(feeds, monkeypatch)
    feeds.mail("One")
    _run_scheduled(feeds, monkeypatch)
    assert given == [180, 120]


def test_a_user_with_an_address_alone_is_never_asked_about_google(install, monkeypatch):  # noqa: F811
    """The module job's own process: no token, no refusal, and the post is there."""
    monkeypatch.setattr("istota.scheduler.discover_calendars_for_task", lambda *a: [])
    with install.feeds() as conn:
        source = sources.add_source(conn, "alias:Projects", label_id=TOKEN)
        sources.queue_mail(conn, source.id, "k1", pack(MAIL), now=NOW)
        conn.commit()
    assert install.run(monkeypatch) == (None, None)
    install.grant("https://www.googleapis.com/auth/gmail.readonly")
    assert install.run(monkeypatch) == (None, None)
    assert install.google.asked == []

    ran = _execute_skill_task(install.task(), install.config)
    assert ran.ok, ran.output + ran.stderr
    report = json.loads(ran.output)
    assert (report["status"], report["new_entries"]) == ("ok", 1), report
    with install.feeds() as conn:
        [source] = sources.list_sources(conn)
        [entry] = conn.execute("SELECT title, guid FROM feed_entries").fetchall()
    assert tuple(entry) == ("Low tide", "alias:k1")
    assert source.last_error is None and source.last_error_reason is None


def test_no_command_makes_a_source_without_an_address(feeds, monkeypatch):
    from click.testing import CliRunner

    ran = CliRunner().invoke(
        cli, ["add", "--url", "alias:Other", "--category", "work"], obj=feeds.ctx,
        standalone_mode=False)
    assert json.loads(ran.stdout)["status"] == "error"
    assert len(feeds.rows("SELECT id FROM feed_sources")) == 1
    assert feeds.rows("SELECT id FROM feed_categories") == []
