"""Reading a Gmail label into feeds: ``feeds/providers/gmail.py``.

Gmail is faked at the HTTP boundary (`tests/support/fake_gmail.py`), so every
test also holds that no request changes the mailbox.
"""

from __future__ import annotations

import ast
import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from email.mime.message import MIMEMessage

import httpx
import pytest

from istota import db
from istota.feeds import db as feeds_db
from istota.feeds import gmail_access, sources
from istota.feeds.models import FeedsContext
from istota.feeds.providers import gmail, mail_items
from istota.mail import gmail_api, gmail_message
from tests.support.drift import source_of
from tests.support.fake_gmail import OWNER, FakeGmail, newsletter
from tests.test_auth_mail_reads import (
    CODE, LINK, _as_file, _auth_message, _without_header, _wrapped,
)
from tests.test_email_skill_accounts import store  # noqa: F401 — fixture

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
LEDGER = [("List-Id", "The Weekly Ledger <weekly-ledger.example.com>")]


@pytest.fixture
def mailbox(monkeypatch):
    fake = FakeGmail()
    monkeypatch.setattr(gmail_api, "new_client", lambda: fake.client())
    return fake


class Feeds:
    """One user's feeds.db with a source, and polls of it a quarter apart."""

    def __init__(self, path, framework):
        self.path, self.framework, self.now = path, framework, NOW
        self.ctx = FeedsContext(user_id="alice", data_dir=path.parent, db_path=path)
        feeds_db.init_db(path)
        self.source_id = self.add("Newsletters")

    def add(self, label, **over):
        with feeds_db.connect(self.path) as conn:
            source = sources.add_source(conn, f"gmail:{label}", **over)
            conn.commit()
        return source.id

    def poll(self, *, after=timedelta(minutes=30), **over):
        self.now += after
        args = {"token": "token", "refused": None, "framework_conn": self.framework,
                "now": self.now, **over}
        return gmail.poll_due_sources(self.ctx, **args)

    def change(self, **settings):
        with feeds_db.connect(self.path) as conn:
            sources.update_source(conn, self.source_id, **settings)
            conn.commit()

    def rows(self, sql, *args):
        with feeds_db.connect(self.path) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def source(self, source_id=None):
        [row] = self.rows("SELECT * FROM feed_sources WHERE id = ?", source_id or self.source_id)
        return row

    def entries(self):
        return self.rows(
            "SELECT e.*, f.title AS feed FROM feed_entries e JOIN feeds f ON f.id = e.feed_id "
            "ORDER BY e.id")

    def titles(self):
        return [e["title"] for e in self.entries()]

    def queue(self):
        return self.rows("SELECT * FROM feed_source_queue ORDER BY message_id")

    def due(self):
        """The sources the next tick would poll."""
        with feeds_db.connect(self.path) as conn:
            return [s.id for s in sources.sources_due_for_poll(conn, self.now + timedelta(seconds=30))]


@pytest.fixture
def feeds(tmp_path, store):  # noqa: F811
    framework = sqlite3.connect(store["path"])
    framework.row_factory = sqlite3.Row
    yield Feeds(tmp_path / "feeds" / "feeds.db", framework)
    framework.close()


def _issues(mailbox, count, start=1, at=1_772_362_800, **over):
    return [mailbox.add(newsletter(subject=f"Issue {n}", **over), at=at)
            for n in range(start, start + count)]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_a_first_poll_makes_a_feed_for_each_mail_feed(feeds, mailbox):
    mailbox.add(newsletter(subject="Issue 12", headers=LEDGER))
    mailbox.add(newsletter(subject="Low tide"))
    mailbox.add(newsletter(subject="Not under the label"), labels=("INBOX", "Label_2"))
    [result] = feeds.poll()
    assert (result.source_id, result.new_entries, result.reason, result.more) == (
        feeds.source_id, 2, None, False)
    assert [(e["feed"], e["title"], e["status"]) for e in feeds.entries()] == [
        ("The Weekly Ledger", "Issue 12", "unread"), ("Harbour Notes", "Low tide", "unread")]
    source = feeds.source()
    assert source["label_id"] == "Label_1" and source["mailbox"] == OWNER
    assert source["history_id"] == str(mailbox.history_id)
    assert source["last_read_at"] == feeds.now.isoformat()[:19] + source["last_read_at"][19:]
    assert source["last_fetched_at"] and source["poll_claimed_until"] is None
    assert feeds.due() == [] and feeds.queue() == []


def test_the_first_fill_is_bounded_and_spreads_over_runs(feeds, mailbox):
    _issues(mailbox, gmail.FIRST_FILL_MESSAGES + 5)
    [first] = feeds.poll()
    [listing] = mailbox.asked("messages")
    assert listing.url.params["q"] == "newer_than:30d"
    assert first.new_entries == gmail.MAX_MESSAGES_PER_RUN and first.more
    # Oldest first, so that the newest arrives last; the five oldest are past the bound.
    assert feeds.titles()[0] == "Issue 6"
    assert feeds.due() == [feeds.source_id]
    [second] = feeds.poll(after=timedelta(minutes=5))
    assert second.new_entries == 50 and not second.more
    assert feeds.titles() == [f"Issue {n}" for n in range(6, 106)]
    assert feeds.due() == []


def test_a_poll_with_no_news_is_one_request(feeds, mailbox):
    _issues(mailbox, 2)
    feeds.poll()
    mailbox.calls.clear()
    before = feeds.source()
    [result] = feeds.poll()
    assert [c.url.path.rsplit("/", 1)[1] for c in mailbox.calls] == ["history"]
    assert mailbox.calls[0].url.params.get_list("historyTypes") == ["messageAdded", "labelAdded"]
    assert result.new_entries == 0 and result.reason is None
    after = feeds.source()
    assert after["last_fetched_at"] > before["last_fetched_at"]
    assert after["last_read_at"] > before["last_read_at"]


def test_new_mail_and_newly_labelled_mail_are_found(feeds, mailbox):
    old = mailbox.add(newsletter(subject="From the inbox"), labels=("INBOX",), at=1_700_000_000)
    feeds.poll()
    assert feeds.titles() == []
    mailbox.add(newsletter(subject="Issue 13"))
    mailbox.add(newsletter(subject="Elsewhere"), labels=("INBOX", "Label_2"))
    mailbox.label(old)
    mailbox.label(old, "Label_2")
    [result] = feeds.poll()
    assert result.new_entries == 2
    assert sorted(feeds.titles()) == ["From the inbox", "Issue 13"]
    moved = next(e for e in feeds.entries() if e["title"] == "From the inbox")
    assert moved["published_at"].startswith("2023-") and moved["fetched_at"].startswith("2026-03")


def test_a_stored_message_gmail_names_again_is_not_read_again(feeds, mailbox):
    [mid] = _issues(mailbox, 1)
    feeds.poll()
    mailbox.unlabel(mid)
    mailbox.label(mid)
    mailbox.calls.clear()
    feeds.poll()
    assert mailbox.asked("message") == [] and feeds.titles() == ["Issue 1"]


def test_history_is_read_page_by_page(feeds, mailbox, monkeypatch):
    feeds.poll()
    _issues(mailbox, 5)
    mailbox.page_size = 2
    monkeypatch.setattr(gmail, "MAX_HISTORY_PAGES", 2)
    read_at = feeds.source()["last_read_at"]
    [result] = feeds.poll()
    # Four are written down, and the cursor stands at the fourth.
    assert result.new_entries == 4 and result.more
    assert feeds.source()["history_id"] == mailbox.history[3]["id"]
    assert feeds.source()["last_read_at"] == read_at
    assert feeds.due() == [feeds.source_id]
    [result] = feeds.poll()
    assert result.new_entries == 1 and not result.more
    assert feeds.titles() == [f"Issue {n}" for n in range(1, 6)]
    assert feeds.source()["history_id"] == str(mailbox.history_id)


def test_a_run_that_dies_between_the_two_halves_loses_nothing(feeds, mailbox, monkeypatch):
    _issues(mailbox, 3)

    def died(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as broken:
        broken.setattr(gmail, "drain", died)
        with pytest.raises(KeyboardInterrupt):
            feeds.poll()
    assert feeds.source()["history_id"] and len(feeds.queue()) == 3
    mailbox.calls.clear()
    feeds.poll()
    assert feeds.titles() == ["Issue 1", "Issue 2", "Issue 3"]
    assert mailbox.asked("messages") == []


def test_a_cursor_too_old_lists_again_without_bringing_back_what_was_pruned(feeds, mailbox):
    at = int(feeds.now.timestamp())
    mailbox.add(newsletter(subject="Pruned"), at=at - 86400)
    feeds.poll()
    with feeds_db.connect(feeds.path) as conn:
        conn.execute("DELETE FROM feed_entries")
        conn.commit()
    read_at = int(datetime.fromisoformat(feeds.source()["last_read_at"]).timestamp())
    mailbox.add(newsletter(subject="Missed"), at=read_at + 60)
    mailbox.expire_history()
    mailbox.calls.clear()
    [result] = feeds.poll()
    [listing] = mailbox.asked("messages")
    assert listing.url.params["q"] == f"after:{read_at - gmail.RELIST_OVERLAP_SECONDS}"
    assert result.reason is None and feeds.titles() == ["Missed"]
    assert feeds.source()["history_id"] == str(mailbox.history_id)


def test_a_relist_is_bounded(feeds, mailbox, monkeypatch):
    monkeypatch.setattr(gmail, "RELIST_MESSAGES", 7)
    monkeypatch.setattr(gmail, "MAX_MESSAGES_PER_RUN", 0)
    feeds.poll()
    _issues(mailbox, 10, at=int(feeds.now.timestamp()))
    mailbox.expire_history()
    mailbox.page_size = 3
    feeds.poll()
    assert [q["message_id"] for q in feeds.queue()] == list(mailbox.messages)[3:]


# ---------------------------------------------------------------------------
# The label and the mailbox
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["Unknown", "INBOX", "inbox", "newsletters"])
def test_only_a_label_the_user_made_is_read(feeds, mailbox, label):
    _issues(mailbox, 1)
    source_id = feeds.add(label)
    results = {r.source_id: r for r in feeds.poll()}
    assert results[source_id].reason == "label_not_found"
    assert results[feeds.source_id].new_entries == 1
    source = feeds.source(source_id)
    assert source["last_error"] == f"No label named {label} in Gmail."
    assert source["error_count"] == 1 and source["label_id"] is None
    assert source["next_poll_at"] > feeds.now.isoformat()


def test_a_renamed_label_is_followed(feeds, mailbox):
    feeds.poll()
    mailbox.labels[1]["name"] = "Weekend reading"
    _issues(mailbox, 1)
    feeds.poll()
    assert feeds.titles() == ["Issue 1"]
    mailbox.expire_history()
    feeds.poll()
    source = feeds.source()
    assert source["label_name"] == "Weekend reading" and source["url"] == "gmail:Newsletters"


def test_a_deleted_label_is_an_error_until_one_of_its_name_is_back(feeds, mailbox):
    feeds.poll()
    gone = mailbox.labels.pop(1)
    [result] = feeds.poll()
    assert result.reason == "label_not_found" and feeds.source()["label_id"] is None
    mailbox.labels.append({**gone, "id": "Label_9"})
    mailbox.add(newsletter(subject="Issue 2"), labels=("Label_9",))
    [result] = feeds.poll()
    assert result.reason is None and feeds.titles() == ["Issue 2"]
    source = feeds.source()
    assert source["label_id"] == "Label_9"
    assert (source["last_error"], source["last_error_reason"], source["error_count"]) == (None, None, 0)


def test_a_refused_request_with_the_label_still_there_is_no_reason_to_list(feeds, mailbox):
    feeds.poll()
    cursor = feeds.source()["history_id"]
    _issues(mailbox, 1)
    mailbox.failures["history"] = 400
    mailbox.calls.clear()
    [result] = feeds.poll()
    assert result.reason == "gmail_unavailable" and mailbox.asked("messages") == []
    assert feeds.source()["history_id"] == cursor and feeds.source()["label_id"] == "Label_1"


def test_a_label_two_sources_name_is_read_once(feeds, mailbox):
    feeds.poll()
    mailbox.labels[1]["name"] = "Renamed"
    second = feeds.add("Renamed")
    result = next(r for r in feeds.poll() if r.source_id == second)
    assert result.reason == "label_already_added"
    assert feeds.source(second)["last_error"] == "This label is already added."


def test_another_mailbox_starts_over(feeds, mailbox):
    _issues(mailbox, 1)
    feeds.poll()
    with feeds_db.connect(feeds.path) as conn:
        sources.queue_messages(conn, feeds.source_id, ["18cabc"], now=NOW)
        conn.commit()
    # The other account has a label with the old one's id, and a history that
    # reaches back past the old cursor, so nothing Gmail answers is an error.
    mailbox.address = "alice@other.example"
    mailbox.labels[1:] = [{"id": "Label_1", "name": "Bank", "type": "user"},
                          {"id": "Label_7", "name": "Newsletters", "type": "user"}]
    mailbox.messages.clear()
    at = int(feeds.now.timestamp())
    mailbox.add(newsletter(subject="Your balance"), labels=("Label_1",), at=at, mid="18d001")
    mailbox.add(newsletter(subject="Issue 40"), labels=("Label_7",), at=at, mid="18d002")
    mailbox.calls.clear()
    [result] = feeds.poll()
    assert result.reason is None and feeds.titles() == ["Issue 1", "Issue 40"]
    source = feeds.source()
    assert source["mailbox"] == "alice@other.example" and source["label_id"] == "Label_7"
    # Neither the other label's mail nor the old mailbox's queue was asked for.
    assert [c.url.path.rsplit("/", 1)[1] for c in mailbox.asked("message")] == ["18d002"]


def test_another_mailbox_is_noticed_where_the_old_label_id_has_no_news(feeds, mailbox):
    feeds.poll()
    mailbox.address = "alice@other.example"
    mailbox.labels[1:] = [{"id": "Label_1", "name": "Bank", "type": "user"},
                          {"id": "Label_7", "name": "Newsletters", "type": "user"}]
    mailbox.add(newsletter(subject="Issue 40"), labels=("Label_7",),
                at=int(feeds.now.timestamp()) + 60)
    feeds.poll(after=timedelta(days=1))
    assert feeds.titles() == ["Issue 40"] and feeds.source()["label_id"] == "Label_7"


# ---------------------------------------------------------------------------
# One message
# ---------------------------------------------------------------------------


def test_an_issue_is_stored_as_the_reader_wants_it(feeds, mailbox):
    mid = mailbox.add(newsletter(
        subject="Issue  12", html=(
            '<div style="display:none">hidden preview</div>'
            '<p>Tide tables <a href="https://harbour.example.com/12?utm_source=mail">here</a></p>'
            f'<p>Sent to {OWNER}</p>'),
    ), at=1_772_362_800)
    feeds.poll()
    [entry] = feeds.entries()
    assert entry["guid"] == f"gmail:{mid}" and entry["title"] == "Issue 12"
    assert entry["author"] == "Harbour Notes"
    assert entry["url"] == f"https://mail.google.com/mail/#all/{mid}"
    assert entry["published_at"] == "2026-03-01T11:00:00+00:00"
    assert "hidden preview" not in entry["content_html"] and OWNER not in entry["content_html"]
    assert 'href="https://harbour.example.com/12"' in entry["content_html"]
    assert entry["content_text"].startswith("Tide tables")
    [marker] = feeds.rows("SELECT last_items_seen_at FROM feeds")
    assert entry["last_seen_at"] == entry["fetched_at"] == marker["last_items_seen_at"]


def test_a_logo_on_top_of_every_post_is_not_the_hero(feeds, mailbox):
    def add(n, *pictures):
        html = "".join(
            f'<img src="https://harbour.example.com/{p}.png"><p>words</p>' for p in pictures)
        mailbox.add(newsletter(subject=f"Issue {n}", html=html), at=1_772_362_800 + n)

    add(1, "logo", "one")
    add(2, "logo", "two", "a", "b", "three")
    # The picture was in the post before, but far down.
    add(3, "logo", "three")
    add(4, "logo")
    feeds.poll()
    entries = {e["title"]: e for e in feeds.entries()}
    heroes = {
        title: [url.rsplit("/", 1)[1] for url in json.loads(e["image_urls"] or "[]")]
        for title, e in entries.items()
    }
    assert heroes == {
        "Issue 1": ["logo.png"], "Issue 2": ["two.png"], "Issue 3": ["three.png"], "Issue 4": [],
    }
    assert "logo.png" not in entries["Issue 2"]["content_html"]
    assert "a.png" in entries["Issue 2"]["content_html"]


def test_the_web_version_is_the_address(feeds, mailbox):
    mailbox.add(newsletter(headers=[*LEDGER, ("List-Post", "<https://ledger.example.com/p/12>")]))
    mailbox.add(newsletter(html="", plain="Only words."))
    feeds.poll()
    first, second = feeds.entries()
    assert first["url"] == "https://ledger.example.com/p/12"
    assert second["content_html"] == "<p>Only words.</p>"


def test_mail_that_is_no_issue_is_counted_and_not_stored(feeds, mailbox):
    mailbox.add(newsletter(subject="Your login link"))
    mailbox.add(newsletter(subject="Your receipt from Harbour Notes"))
    mailbox.add(newsletter(subject="Your receipt from Harbour Notes", headers=LEDGER))
    [result] = feeds.poll()
    assert result.new_entries == 1
    assert feeds.rows("SELECT title FROM feeds") == [{"title": "The Weekly Ledger"}]
    source = feeds.source()
    assert (source["skipped_auth"], source["skipped_transactional"]) == (1, 1)
    assert source["last_error"] is None and feeds.queue() == []


def test_sign_in_mail_of_others_is_kept_when_the_label_says_so(feeds, mailbox):
    feeds.change(skip_auth=False)
    mailbox.add(newsletter(subject="Password reset does not work"))
    mailbox.add(newsletter(subject="Your receipt from Harbour Notes"))
    feeds.poll()
    assert feeds.titles() == ["Password reset does not work"]
    assert (feeds.source()["skipped_auth"], feeds.source()["skipped_transactional"]) == (0, 1)


def test_a_label_can_be_one_feed(feeds, mailbox):
    feeds.change(group_by="label")
    mailbox.add(newsletter(subject="Crash on start", sender="Max Renn <max@example.com>"))
    mailbox.add(newsletter(subject="Blank page", sender="nicki@example.com"))
    mailbox.add(newsletter(subject="Weekly digest", headers=LEDGER))
    feeds.poll()
    assert [(e["feed"], e["title"], e["author"]) for e in feeds.entries()] == [
        ("Newsletters", "Crash on start", "Max Renn"),
        ("Newsletters", "Blank page", "nicki@example.com"),
        ("Newsletters", "Weekly digest", "Harbour Notes")]
    assert len(feeds.rows("SELECT id FROM feeds")) == 1

    with feeds_db.connect(feeds.path) as conn:
        [whole] = sources.list_mail_feeds(conn)
        sources.split_mail_feed(conn, whole.id, match_text="crash", title="Crashes")
        conn.commit()
    mailbox.add(newsletter(subject="Another crash", html="<p>It did crash again.</p>"))
    mailbox.add(newsletter(subject="A wish"))
    feeds.poll()
    assert [(e["feed"], e["title"]) for e in feeds.entries()][3:] == [
        ("Crashes", "Another crash"), ("Newsletters", "A wish")]


def test_a_new_grouping_is_for_later_mail(feeds, mailbox):
    _issues(mailbox, 1)
    feeds.poll()
    feeds.change(group_by="label")
    _issues(mailbox, 1, start=2)
    feeds.poll()
    feeds.change(group_by="sender")
    _issues(mailbox, 1, start=3)
    feeds.poll()
    assert [(e["feed"], e["title"]) for e in feeds.entries()] == [
        ("Harbour Notes", "Issue 1"), ("Newsletters", "Issue 2"), ("Harbour Notes", "Issue 3")]


def test_a_removed_mail_feed_stays_away(feeds, mailbox):
    _issues(mailbox, 1)
    feeds.poll()
    with feeds_db.connect(feeds.path) as conn:
        [listed] = sources.list_mail_feeds(conn)
        sources.remove_mail_feed(conn, listed.id, now=feeds.now)
        conn.commit()
    _issues(mailbox, 1, start=2)
    [result] = feeds.poll()
    assert result.new_entries == 0 and feeds.queue() == [] and feeds.rows("SELECT * FROM feeds") == []


@pytest.mark.parametrize("change", ["deleted", "unlabelled", "trashed"])
def test_a_message_gone_from_the_label_is_dropped(feeds, mailbox, change):
    feeds.poll()
    mid, _ = _issues(mailbox, 2)
    if change == "deleted":
        del mailbox.messages[mid]
    elif change == "unlabelled":
        mailbox.unlabel(mid)
    else:
        mailbox.messages[mid]["labelIds"].append("TRASH")
    [result] = feeds.poll()
    assert feeds.titles() == ["Issue 2"] and feeds.queue() == [] and result.reason is None
    assert feeds.source()["skipped_unreadable"] == 0


def test_a_message_nobody_can_read_is_given_up_after_three_runs(feeds, mailbox, monkeypatch):
    real = mail_items.clean_mail

    def clean(html, *args, **kwargs):
        if "broken" in html:
            raise RuntimeError("Issue 1 at https://harbour.example.com/broken")
        return real(html, *args, **kwargs)

    monkeypatch.setattr(mail_items, "clean_mail", clean)
    [broken] = _issues(mailbox, 1, html="<p>broken</p>")
    _issues(mailbox, 1, start=2)
    [result] = feeds.poll()
    assert feeds.titles() == ["Issue 2"] and result.reason is None
    assert not result.more and feeds.due() == []  # tried again at the next interval
    assert [(q["message_id"], q["attempts"]) for q in feeds.queue()] == [(broken, 1)]
    feeds.poll()
    _issues(mailbox, 1, start=3)
    with monkeypatch.context() as short:
        # Behind the others: with room for one message, the new one is read.
        short.setattr(gmail, "MAX_MESSAGES_PER_RUN", 1)
        feeds.poll()
    assert feeds.titles() == ["Issue 2", "Issue 3"]
    assert feeds.source()["skipped_unreadable"] == 0
    [result] = feeds.poll()
    assert feeds.queue() == [] and feeds.source()["skipped_unreadable"] == 1
    assert not result.more and feeds.due() == []


def test_a_message_text_sqlite_refuses_does_not_stop_the_rest(feeds, mailbox):
    bad = mailbox.add(newsletter(subject="Issue 1"))
    for header in mailbox.messages[bad]["payload"]["headers"]:
        if header["name"] == "Subject":
            header["value"] = "Issue \ud800"
    _issues(mailbox, 1, start=2)
    [result] = feeds.poll()
    assert feeds.titles() == ["Issue 2"] and result.reason is None
    assert [q["attempts"] for q in feeds.queue()] == [1]


def test_a_message_over_the_size_limit_is_unreadable(feeds, mailbox):
    [mid] = _issues(mailbox, 1)
    mailbox.messages[mid]["sizeEstimate"] = gmail_api.MAX_MESSAGE_BYTES + 1
    feeds.poll()
    assert [q["attempts"] for q in feeds.queue()] == [1] and feeds.entries() == []


# ---------------------------------------------------------------------------
# Istota's own sign-in mail
# ---------------------------------------------------------------------------


CARRIED = {
    "as sent": lambda m: m,
    "with the header dropped": _without_header,
    "attached to another mail": lambda m: _wrapped(MIMEMessage(_without_header(m))),
    "attached as a file": lambda m: _wrapped(_as_file(_without_header(m))),
}


@pytest.mark.parametrize("shape", CARRIED)
@pytest.mark.parametrize("kind", ["code", "reset"])
@pytest.mark.parametrize("skip_auth", [True, False])
def test_a_sign_in_mail_is_never_stored(
    feeds, mailbox, store, shape, kind, skip_auth,  # noqa: F811
):
    feeds.change(skip_auth=skip_auth)
    message = CARRIED[shape](_auth_message(store["config"], kind))
    message["List-Id"] = "Harbour <harbour.example.com>"
    mailbox.add(message)
    _issues(mailbox, 1)
    feeds.poll()
    assert feeds.titles() == ["Issue 1"]
    assert feeds.source()["skipped_auth"] == 1 and feeds.queue() == []
    stored = feeds.path.read_bytes()
    assert CODE.encode() not in stored and LINK.encode() not in stored


class TestTheCheckCannotBeMade:
    @pytest.fixture(params=["no connection", "closed", "no table"])
    def framework(self, request, feeds, tmp_path):
        if request.param == "no connection":
            return None
        conn = sqlite3.connect(tmp_path / "empty.db")
        if request.param == "closed":
            conn.close()
        return conn

    def test_nothing_is_stored_and_the_queue_is_kept(self, feeds, mailbox, framework):
        _issues(mailbox, 3, headers=[("Message-ID", "<m1@harbour.example.com>")])
        [result] = feeds.poll(framework_conn=framework)
        assert result.reason == "mail_check_unavailable" and feeds.entries() == []
        assert [q["attempts"] for q in feeds.queue()] == [0, 0, 0]
        source = feeds.source()
        assert source["last_error"] == (
            "Could not check mail for sign-in codes, so nothing was stored.")
        assert source["error_count"] == 1 and feeds.due() == []
        assert len(mailbox.asked("message")) <= 1
        [result] = feeds.poll()
        assert result.new_entries == 3 and feeds.source()["last_error"] is None


def test_an_attached_mail_that_cannot_be_fetched_is_not_stored(feeds, mailbox, store):  # noqa: F811
    mailbox.add(_wrapped(_as_file(_auth_message(store["config"]))))
    mailbox.failures["attachments/att0"] = 503
    [result] = feeds.poll()
    assert result.reason == "gmail_unavailable" and feeds.entries() == []
    assert [q["attempts"] for q in feeds.queue()] == [0]
    mailbox.failures["attachments/att0"] = 404
    feeds.poll()
    assert [q["attempts"] for q in feeds.queue()] == [1] and feeds.entries() == []


# ---------------------------------------------------------------------------
# Schedule, claims and errors
# ---------------------------------------------------------------------------


def _next(feeds, source_id=None):
    """Minutes from the last poll to the source's next one."""
    at = datetime.fromisoformat(feeds.source(source_id)["next_poll_at"])
    return (at - feeds.now).total_seconds() / 60


def test_a_good_poll_is_repeated_at_the_sources_interval(feeds, mailbox):
    feeds.poll()
    assert 13 < _next(feeds) < 17


@pytest.mark.parametrize("status,reason,text", [
    (500, "gmail_unavailable", "Gmail could not be read. Istota will try again."),
    (403, "gmail_refused", "Gmail could not be read. Istota will try again."),
])
def test_a_failure_backs_off(feeds, mailbox, status, reason, text):
    feeds.poll()
    mailbox.failures["history"] = status
    waits = []
    for count in (1, 2, 3):
        [result] = feeds.poll(after=timedelta(hours=3))
        assert result.reason == reason
        source = feeds.source()
        assert (source["last_error"], source["last_error_reason"], source["error_count"]) == (
            text, reason, count)
        waits.append(_next(feeds))
    assert waits[0] < 20 and 25 < waits[1] < 35 and 50 < waits[2] < 70
    mailbox.failures.clear()
    feeds.poll(after=timedelta(hours=3))
    assert feeds.source()["error_count"] == 0 and feeds.source()["last_error"] is None


def test_a_failure_halfway_keeps_what_was_stored_and_the_rest_waits(feeds, mailbox):
    ids = _issues(mailbox, 4)
    for mid in ids[1:]:
        mailbox.failures[f"messages/{mid}"] = 503
    [result] = feeds.poll()
    assert result.reason == "gmail_unavailable" and result.new_entries == 1
    assert [q["message_id"] for q in feeds.queue()] == ids[1:]
    assert len(mailbox.asked("message")) == 3 and feeds.due() == []
    mailbox.failures.clear()
    feeds.poll()
    assert sorted(feeds.titles()) == ["Issue 1", "Issue 2", "Issue 3", "Issue 4"]


def test_an_outage_uses_up_no_attempts(feeds, mailbox):
    _issues(mailbox, 3)
    for mid in mailbox.messages:
        mailbox.failures[f"messages/{mid}"] = 503
    for _ in range(5):
        [result] = feeds.poll(after=timedelta(days=2))
        assert result.reason == "gmail_unavailable"
    assert [q["attempts"] for q in feeds.queue()] == [0, 0, 0]
    assert feeds.source()["error_count"] == 5 and feeds.source()["skipped_unreadable"] == 0
    mailbox.failures.clear()
    feeds.poll(after=timedelta(days=2))
    assert sorted(feeds.titles()) == ["Issue 1", "Issue 2", "Issue 3"]


@pytest.mark.parametrize("bad", [1, 2, 3])
@pytest.mark.parametrize("failure", [503, "timeout"])
def test_messages_gmail_always_fails_on_do_not_block_the_rest(feeds, mailbox, bad, failure):
    def answer(request):
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return failure

    ids = _issues(mailbox, bad + 2)
    for mid in ids[:bad]:
        mailbox.failures[f"messages/{mid}"] = answer
    for _ in range(3):
        feeds.poll(after=timedelta(days=2))
    assert sorted(feeds.titles()) == [f"Issue {n}" for n in (bad + 1, bad + 2)]
    for n in range(8):
        _issues(mailbox, 1, start=20 + n)
        feeds.poll(after=timedelta(days=2))
    assert len(feeds.titles()) == 10 and feeds.queue() == []
    assert feeds.source()["skipped_unreadable"] == bad
    assert feeds.source()["last_error"] is None


@pytest.mark.parametrize("where", ["history", "message"])
def test_a_429_is_no_error(feeds, mailbox, where):
    feeds.poll()
    [mid] = _issues(mailbox, 1)
    mailbox.failures["history" if where == "history" else mid] = 429
    with feeds_db.connect(feeds.path) as conn:
        conn.execute("UPDATE feed_sources SET error_count = 2, last_error = 'Earlier.'")
        conn.commit()
    [result] = feeds.poll()
    assert result.rate_limited and result.reason is None
    source = feeds.source()
    assert source["last_throttled_at"] and source["poll_claimed_until"] is None
    assert (source["error_count"], source["last_error"]) == (2, "Earlier.")
    assert _next(feeds) > 50
    mailbox.failures.clear()
    feeds.poll(after=timedelta(hours=3))
    assert feeds.source()["last_throttled_at"] is None and feeds.titles() == ["Issue 1"]


@pytest.mark.parametrize("refused,text", [
    ("not_connected", "Google is not connected. Connect it in Settings."),
    ("access_not_granted", "Gmail access is not granted. Allow it in Settings."),
    ("reconnect_needed", "Google needs to be connected again."),
])
def test_missing_access_is_shown_and_is_no_error(feeds, mailbox, refused, text):
    for _ in range(3):
        [result] = feeds.poll(token=None, refused=refused)
        assert result.reason == refused and 13 < _next(feeds) < 17
    source = feeds.source()
    assert (source["last_error"], source["last_error_reason"], source["error_count"]) == (
        text, refused, 0)
    assert mailbox.calls == [] and source["last_fetched_at"] is None
    feeds.poll()
    assert feeds.source()["last_error"] is None


@pytest.mark.parametrize("refused", ["token_error", None, "anything"])
def test_no_token_for_another_reason_backs_off(feeds, mailbox, refused):
    [result] = feeds.poll(token=None, refused=refused)
    assert result.reason == "token_error" and feeds.source()["error_count"] == 1
    assert feeds.source()["last_error"] == "Gmail could not be read. Istota will try again."


def test_a_token_google_refuses_asks_for_a_new_connection(feeds, mailbox):
    mailbox.failures["profile"] = 401
    [result] = feeds.poll()
    assert result.reason == "reconnect_needed" and feeds.source()["error_count"] == 0


def test_one_source_failing_does_not_stop_another(feeds, mailbox, monkeypatch):
    other = feeds.add("Private")
    mailbox.add(newsletter(subject="Low tide"), labels=("Label_2",))
    mailbox.failures["messages"] = lambda r: (
        503 if r.url.params.get("labelIds") == "Label_1" else None)
    first, second = feeds.poll()
    assert first.reason == "gmail_unavailable" and (second.source_id, second.new_entries) == (other, 1)


def test_an_answer_of_an_odd_shape_is_a_failure_of_that_source(feeds, mailbox, monkeypatch):
    feeds.poll()
    monkeypatch.setattr(gmail_api, "history_list", lambda *a, **k: {"history": 7})
    [result] = feeds.poll()
    assert result.reason == "gmail_unavailable" and feeds.source()["poll_claimed_until"] is None


def test_a_claimed_source_is_left_alone(feeds, mailbox):
    with feeds_db.connect(feeds.path) as conn:
        assert sources.claim_source_for_poll(conn, feeds.source_id, now=NOW + timedelta(minutes=29))
        conn.commit()
    assert feeds.poll() == [] and mailbox.calls == []


def test_nothing_is_locked_while_gmail_is_asked_or_a_message_cleaned(feeds, mailbox, monkeypatch):
    seen = []

    def check(what):
        other = sqlite3.connect(feeds.path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            [(claimed,)] = other.execute(
                "SELECT poll_claimed_until FROM feed_sources WHERE id = ?", (feeds.source_id,))
            other.rollback()
        finally:
            other.close()
        assert claimed, "the claim is not visible to other processes"
        seen.append(what)

    answer, clean = mailbox.answer, mail_items.clean_mail
    monkeypatch.setattr(mailbox, "answer", lambda r: (check("request"), answer(r))[1])
    monkeypatch.setattr(mail_items, "clean_mail", lambda *a, **k: (check("clean"), clean(*a, **k))[1])
    _issues(mailbox, 2)
    feeds.poll()
    _issues(mailbox, 1, start=3)
    feeds.poll()
    assert len(feeds.titles()) == 3 and seen.count("clean") == 3 and seen.count("request") > 6


def test_an_issue_is_stored_whole_or_not_at_all(feeds, mailbox, monkeypatch):
    _issues(mailbox, 1)

    def died(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as broken:
        broken.setattr(sources, "store_message", died)
        with pytest.raises(KeyboardInterrupt):
            feeds.poll()
    assert feeds.rows("SELECT * FROM feeds") == [] and len(feeds.queue()) == 1


def test_a_source_removed_during_its_poll_stops_it(feeds, mailbox, monkeypatch):
    _issues(mailbox, 3)
    clean = mail_items.clean_mail

    def remove(*args, **kwargs):
        with feeds_db.connect(feeds.path) as conn:
            sources.delete_source(conn, feeds.source_id)
            conn.commit()
        return clean(*args, **kwargs)

    monkeypatch.setattr(mail_items, "clean_mail", remove)
    assert feeds.poll() == []
    assert len(mailbox.asked("message")) == 1
    assert feeds.rows("SELECT * FROM feeds") == [] and feeds.rows("SELECT * FROM feed_sources") == []


def test_past_the_deadline_nothing_is_started(feeds, mailbox):
    _issues(mailbox, 2)
    assert feeds.poll(deadline=time.monotonic() - 1) == [] and mailbox.calls == []
    assert feeds.due() == [feeds.source_id]


def test_a_deadline_reached_during_a_poll_leaves_the_rest_due(feeds, mailbox, monkeypatch):
    _issues(mailbox, 3)
    past = iter([False, False, True])
    monkeypatch.setattr(gmail, "_past", lambda deadline: next(past))
    [result] = feeds.poll(deadline=1.0)
    assert result.new_entries == 1 and result.more and result.reason is None
    assert len(feeds.queue()) == 2 and feeds.due() == [feeds.source_id]


def test_a_naive_clock_is_refused(feeds, mailbox):
    with pytest.raises(ValueError):
        feeds.poll(now=datetime(2026, 3, 1))


def test_nothing_about_the_mail_reaches_the_log_or_the_error(feeds, mailbox, caplog, monkeypatch):
    caplog.set_level("DEBUG", logger="istota")
    _issues(mailbox, 1)
    mailbox.add(newsletter(subject="Your login link"))
    feeds.poll()

    def clean(*args, **kwargs):
        raise ValueError("Issue 9 from notes@harbour.example.com https://harbour.example.com")

    monkeypatch.setattr(mail_items, "clean_mail", clean)
    _issues(mailbox, 1, start=9)
    feeds.poll()
    mailbox.failures["history"] = 500
    feeds.poll()
    said = caplog.text + str(feeds.source()["last_error"])
    assert "ValueError" in said and "gmail_unavailable" in said
    for private in ("Issue", "login link", "Harbour", "harbour", OWNER, "https://"):
        assert private not in said


# ---------------------------------------------------------------------------
# What the module may call
# ---------------------------------------------------------------------------

_READS = {
    "profile", "list_labels", "list_messages", "history_list", "get_message", "get_attachment",
    "new_client", "message_bodies", "b64url_bytes",
    "GmailError", "GMAIL_ID", "HISTORY_ID", "MAX_MESSAGE_BYTES",
}


@pytest.mark.parametrize("module", [gmail, gmail_access, gmail_message], ids=lambda m: m.__name__)
def test_only_the_reading_half_of_the_client_is_used(module):
    """The token may be one that can send: Google does not narrow a full grant."""
    tree = ast.parse(source_of(module))
    used = {
        node.attr for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "gmail_api"
    }
    assert used and used <= _READS
    imported = [
        alias for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        and node.module == "istota.mail.gmail_api" for alias in node.names
    ]
    assert imported == []


def test_the_framework_database_is_what_is_asked(feeds, mailbox, store):  # noqa: F811
    """A Message-ID on record is enough, with no header left to go by."""
    from istota.mail import marks

    with db.get_db(store["path"]) as conn:
        marks.record_auth_mail(conn, "<kept@bot.example>")
    mailbox.add(newsletter(subject="Hello", headers=[*LEDGER, ("In-Reply-To", "<kept@bot.example>")]))
    feeds.poll()
    assert feeds.entries() == [] and feeds.source()["skipped_auth"] == 1
