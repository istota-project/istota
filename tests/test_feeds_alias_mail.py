"""Addresses whose mail is read as feeds, over both databases.

The address is a row of the framework database and its source one of the user's
``feeds.db``, joined by a token (``feeds/alias_mail.py``). Here: making, replacing
and removing them, in an order that a failure at any point leaves harmless, and
what becomes of a mail when it arrives. What reads the queue is in
``test_feeds_alias_poll.py``, and what the mail poll may not do with such a mail
in ``test_email_alias_routing.py``.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import EmailConfig, UserConfig
from istota.feeds import alias_mail, sources
from istota.feeds import db as feeds_db
from istota.feeds._loader import UserNotFoundError, resolve_for_user
from istota.feeds.alias_mail import AliasMail, pack, unpack
from istota.feeds.providers import alias as alias_provider
from istota.mail import aliases
from istota.mail.marks import AUTH_HEADER, MessageMarks
from istota.skills.email import Email
from istota.transport.email import inbound
from tests import test_email_alias_routing
from tests.test_feeds_alias_poll import MAIL, NOW

DOMAIN = "bot.example.com"

box = test_email_alias_routing.box  # the bot's mailbox, a fixture


class Install:
    """Alice and Bob, with an address domain."""

    def __init__(self, config):
        self.config = config

    def create(self, name="Projects", user="alice", **over):
        return alias_mail.create_source(self.config, user, **{
            "name": name, "category_id": None, "group_by": "sender",
            "skip_auth": True, "skip_transactional": True, **over,
        })

    def framework(self, sql, *args):
        with db.get_db(self.config.db_path) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def path(self, user="alice"):
        return self.config.module_db_path(user, "feeds")

    def feeds(self, sql, *args, user="alice"):
        with feeds_db.connect(self.path(user)) as conn:
            rows = [dict(r) for r in conn.execute(sql, args)]
            conn.commit()
        return rows

    def addresses(self, user="alice"):
        """Each address's id with its status."""
        return {r["id"]: r["status"] for r in self.framework(
            "SELECT id, status FROM email_aliases WHERE user_id = ? ORDER BY id", user)}

    def sources(self, user="alice"):
        return [r["label_name"] for r in self.feeds(
            "SELECT label_name FROM feed_sources ORDER BY id", user=user)]

    def fill(self, source_id):
        """One of Alice's feeds with one post, and one message still queued."""
        ctx = resolve_for_user("alice", self.config)
        for n in (1, 2):
            with feeds_db.connect(ctx.db_path) as conn:
                sources.queue_mail(conn, source_id, f"{n:032x}", pack(MAIL), now=NOW)
                conn.commit()
            if n == 1:
                [polled] = alias_provider.poll_due_alias_sources(ctx, now=NOW + timedelta(minutes=5))
                assert polled.new_entries == 1

    def counts(self):
        return {t: self.feeds(f"SELECT COUNT(*) AS n FROM {t}")[0]["n"]
                for t in ("feed_entries", "feed_source_queue")}


@pytest.fixture
def install(make_config):
    config = make_config(
        users={"alice": UserConfig(), "bob": UserConfig()},
        email=EmailConfig(enabled=True, bot_email=f"istota@{DOMAIN}", catchall_domain=True),
    )
    db.init_db(config.db_path)
    return Install(config)


class Crash(BaseException):
    """The process ends here."""


def _crash(*args, **kwargs):
    raise Crash


# ---------------------------------------------------------------------------
# Making
# ---------------------------------------------------------------------------


def test_a_source_and_its_address_are_joined_by_a_token(install):
    source, alias = install.create(
        name=" Projects ", group_by="label", skip_auth=False, skip_transactional=False)

    assert (source.provider, source.label_name, source.url) == ("alias", "Projects", "alias:Projects")
    assert (source.group_by, source.skip_auth, source.skip_transactional) == ("label", False, False)
    assert alias.alias.endswith(f"@{DOMAIN}") and alias.status == "live"
    assert (alias.user_id, alias.purpose, alias.service, alias.label) == (
        "alice", "feed", "feed", "Projects")
    assert alias.feed_ref == source.label_id and len(alias.feed_ref) == 16
    assert install.create("Other")[1].feed_ref != alias.feed_ref


@pytest.mark.parametrize("reason", ["limit", "catchall_off"])
def test_a_refused_address_leaves_no_source(install, reason):
    install.create("First")
    if reason == "limit":
        install.config.email.alias.max_aliases_per_user = 1
    else:
        install.config.email.catchall_domain = False

    with pytest.raises(aliases.AliasRefused) as refused:
        install.create("Second")

    assert refused.value.reason == reason
    assert install.sources() == ["First"] and len(install.addresses()) == 1


@pytest.mark.parametrize("name", ["projects", "", "notes@example.com"])
def test_a_refused_name_makes_no_address(install, name):
    install.create("Projects")

    with pytest.raises(ValueError):
        install.create(name)

    assert install.sources() == ["Projects"] and len(install.addresses()) == 1


def test_a_crash_before_the_mint_leaves_a_source_without_an_address(install, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(aliases, "mint_alias", _crash)
        with pytest.raises(Crash):
            install.create()

    assert install.sources() == ["Projects"] and install.addresses() == {}
    [source] = install.feeds("SELECT id, label_id FROM feed_sources")
    alias = alias_mail.add_address(install.config, "alice", source["id"])
    assert alias.feed_ref == source["label_id"]


def test_a_second_address_is_the_same_sources(install):
    source, first = install.create()

    second = alias_mail.add_address(install.config, "alice", source.id)

    assert second.alias != first.alias and second.feed_ref == first.feed_ref
    assert (second.purpose, second.label) == ("feed", "Projects")
    assert install.addresses() == {first.id: "live", second.id: "live"}


def test_a_source_removed_during_the_mint_gets_no_address(install, monkeypatch):
    source, first = install.create()
    mint = aliases.mint_alias

    def remove_then_mint(*args, **kwargs):
        install.feeds("DELETE FROM feed_sources WHERE id = ? RETURNING id", source.id)
        return mint(*args, **kwargs)

    monkeypatch.setattr(aliases, "mint_alias", remove_then_mint)
    with pytest.raises(LookupError):
        alias_mail.add_address(install.config, "alice", source.id)

    assert list(install.addresses()) == [first.id]


# ---------------------------------------------------------------------------
# Turning off and removing
# ---------------------------------------------------------------------------


def test_an_address_is_replaced_and_the_posts_stay(install):
    source, old = install.create()
    install.fill(source.id)
    new = alias_mail.add_address(install.config, "alice", source.id)

    for _ in range(2):
        alias_mail.revoke_address(install.config, "alice", source.id, old.id)

    assert install.addresses() == {old.id: "revoked", new.id: "live"}
    assert install.sources() == ["Projects"]
    assert install.counts() == {"feed_entries": 1, "feed_source_queue": 1}


def test_removing_a_source_takes_its_addresses_feeds_posts_and_queue(install):
    source, first = install.create()
    second = alias_mail.add_address(install.config, "alice", source.id)
    install.fill(source.id)
    other, kept = install.create("Other")
    _, bobs = install.create(user="bob")
    with db.get_db(install.config.db_path) as conn:
        shop = aliases.mint_alias(conn, install.config, "alice", "shop")

    alias_mail.delete_source(install.config, "alice", source.id)

    assert install.addresses() == {
        first.id: "revoked", second.id: "revoked", kept.id: "live", shop.id: "live"}
    assert install.addresses("bob") == {bobs.id: "live"}
    assert install.sources() == ["Other"] and install.sources("bob") == ["Projects"]
    assert install.feeds("SELECT id FROM feeds WHERE source_id IS NOT NULL") == []
    assert install.counts() == {"feed_entries": 0, "feed_source_queue": 0}


def test_a_crash_while_removing_leaves_a_source_without_a_live_address(install, monkeypatch):
    source, alias = install.create()
    install.fill(source.id)
    with monkeypatch.context() as patch:
        patch.setattr(sources, "delete_source", _crash)
        with pytest.raises(Crash):
            alias_mail.delete_source(install.config, "alice", source.id)

    assert install.addresses() == {alias.id: "revoked"}
    assert install.sources() == ["Projects"] and install.counts()["feed_entries"] == 1

    alias_mail.delete_source(install.config, "alice", source.id)
    assert install.sources() == []


def test_an_address_made_while_its_source_goes_is_turned_off_too(install, monkeypatch):
    source, first = install.create()
    delete = sources.delete_source

    def add_then_delete(conn, source_id):
        alias_mail.add_address(install.config, "alice", source_id)
        return delete(conn, source_id)

    monkeypatch.setattr(sources, "delete_source", add_then_delete)
    alias_mail.delete_source(install.config, "alice", source.id)

    assert list(install.addresses().values()) == ["revoked", "revoked"]


# ---------------------------------------------------------------------------
# Whose
# ---------------------------------------------------------------------------


def test_an_address_of_somebody_or_something_else_is_not_found(install):
    source, mine = install.create()
    other, others = install.create("Other")
    _, bobs = install.create(user="bob")
    with db.get_db(install.config.db_path) as conn:
        shop = aliases.mint_alias(conn, install.config, "alice", "shop")

    for alias_id in (others.id, bobs.id, shop.id, 999):
        with pytest.raises(LookupError):
            alias_mail.revoke_address(install.config, "alice", source.id, alias_id)

    assert set(install.addresses().values()) == {"live"}
    assert set(install.addresses("bob").values()) == {"live"}


def test_the_same_token_in_bobs_feeds_gives_him_nothing(install):
    source, alias = install.create()
    install.create(user="bob")
    install.feeds("UPDATE feed_sources SET label_id = ? RETURNING id", source.label_id, user="bob")
    [bobs] = install.feeds("SELECT id FROM feed_sources", user="bob")

    with pytest.raises(LookupError):
        alias_mail.revoke_address(install.config, "bob", bobs["id"], alias.id)
    alias_mail.delete_source(install.config, "bob", bobs["id"])

    assert install.addresses() == {alias.id: "live"}


def test_a_gmail_label_is_no_address(install):
    _, alias = install.create()
    with feeds_db.connect(install.path()) as conn:
        label = sources.add_source(conn, "gmail:News", label_id="Label_7")
        conn.commit()

    for refused in (
        lambda: alias_mail.add_address(install.config, "alice", label.id),
        lambda: alias_mail.revoke_address(install.config, "alice", label.id, alias.id),
        lambda: alias_mail.delete_source(install.config, "alice", label.id),
        lambda: alias_mail.delete_source(install.config, "alice", 999),
    ):
        with pytest.raises(LookupError):
            refused()

    assert install.sources() == ["Projects", "News"]
    assert install.addresses() == {alias.id: "live"}


def test_no_feeds_database_is_made_to_look_for_a_source(install):
    with pytest.raises(LookupError):
        alias_mail.add_address(install.config, "alice", 1)

    assert not install.path().exists() and install.addresses() == {}


def test_nothing_is_made_with_feeds_off(install):
    install.config.users["alice"].disabled_modules = ["feeds"]

    with pytest.raises(UserNotFoundError):
        install.create()

    assert not install.path().exists() and install.addresses() == {}


# ---------------------------------------------------------------------------
# Turning one on again, from the alias surfaces
# ---------------------------------------------------------------------------


def _restore(install, alias):
    with db.get_db(install.config.db_path) as conn:
        return aliases.restore_alias(conn, install.config, "alice", alias.id)


def test_an_address_is_turned_on_again_while_its_source_is_there(install):
    source, alias = install.create()
    alias_mail.revoke_address(install.config, "alice", source.id, alias.id)

    assert _restore(install, alias) is True
    assert _restore(install, alias) is False
    assert install.addresses() == {alias.id: "live"}


@pytest.mark.parametrize("gone", ["removed", "no database", "an older database"])
def test_an_address_without_its_source_stays_off(install, gone):
    source, alias = install.create()
    alias_mail.delete_source(install.config, "alice", source.id)
    install.create("Other")
    [before] = install.framework("SELECT * FROM email_aliases WHERE id = ?", alias.id)
    if gone != "removed":
        for part in install.path().parent.iterdir():
            part.unlink()
    if gone == "an older database":
        with sqlite3.connect(install.path()) as conn:
            conn.execute("CREATE TABLE feeds (id INTEGER PRIMARY KEY)")

    with db.get_db(install.config.db_path) as conn:
        # Whoever catches the refusal and commits has still turned nothing on.
        with pytest.raises(aliases.AliasRefused) as refused:
            aliases.restore_alias(conn, install.config, "alice", alias.id)

    assert refused.value.reason == "feed_gone"
    assert install.framework("SELECT * FROM email_aliases WHERE id = ?", alias.id) == [before]


# ---------------------------------------------------------------------------
# What is said
# ---------------------------------------------------------------------------


def test_no_log_line_or_refusal_holds_an_address_or_a_token(install, caplog):
    caplog.set_level(logging.DEBUG)
    source, alias = install.create()
    other = alias_mail.add_address(install.config, "alice", source.id)
    said = []
    for work in (
        lambda: install.create(),
        lambda: alias_mail.revoke_address(install.config, "alice", source.id, 999),
        lambda: alias_mail.revoke_address(install.config, "alice", source.id, alias.id),
        lambda: alias_mail.delete_source(install.config, "alice", source.id),
        lambda: alias_mail.delete_source(install.config, "alice", source.id),
        lambda: _restore(install, alias),
    ):
        try:
            work()
        except (ValueError, LookupError) as e:
            said.append(str(e))

    assert len(said) == 4
    for secret in (alias.alias, other.alias, alias.feed_ref):
        assert secret not in caplog.text and secret not in " ".join(said)
    assert alias.feed_ref not in repr(alias)


# ---------------------------------------------------------------------------
# Arrival
# ---------------------------------------------------------------------------

LINK = "https://click.example.net/track?to=https%3A%2F%2Fnews.example.com%2Fconfirm%3Ft%3DAb_9&n=1"


def _email(**over):
    return Email(**{
        "id": "7", "subject": "Low tide", "sender": "notes@harbour.example.com",
        "date": "Mon, 01 Mar 2026 11:57:00 +0000", "body": "The tide tables are out.",
        "attachments": [], "message_id": "<m1@harbour.example.com>",
        "body_text": "The tide tables are out.",
        "display_names": {"notes@harbour.example.com": "Harbour Notes"}, **over,
    })


@pytest.fixture
def receive(install):
    def take(alias, email=None, **over):
        with db.get_db(install.config.db_path) as conn:
            return alias_mail.receive(
                install.config, conn, alias, email or _email(**over), now=NOW)
    return take


def _queued(install):
    return [unpack(r["payload"]) for r in install.feeds(
        "SELECT payload FROM feed_source_queue ORDER BY queued_at, message_id")]


def test_what_is_queued_of_a_message_is_what_a_post_needs(install, receive):
    source, alias = install.create()

    received = receive(
        alias, subject="Low\udcff tide", body_html="<p>The tide tables are out.</p>",
        list_id="Harbour <harbour.example.com>", list_post="<https://harbour.example.com/1>",
        to=("other@example.com",), attachments=["tides.pdf"], in_reply_to="<m0@example.com>",
    )

    assert (received.outcome, received.reason) == ("queued", None)
    assert _queued(install) == [AliasMail(
        address=alias.alias, received_at="2026-03-01T12:00:00+00:00", from_name="Harbour Notes",
        from_address="notes@harbour.example.com", subject="Low? tide",
        list_id="Harbour <harbour.example.com>", list_post="<https://harbour.example.com/1>",
        html="<p>The tide tables are out.</p>", text="The tide tables are out.",
    )]


@pytest.mark.parametrize("over,outcome,reason", [
    ({"subject": "Confirm your subscription"}, "held", "confirmation"),
    ({"subject": "Confirm your subscription", "list_id": "<harbour.example.com>"},
     "held", "confirmation"),
    ({"subject": "123456 is your Example code"}, "held", "auth"),
    ({"subject": "Your receipt from Example"}, "held", "transactional"),
    ({"subject": "Your receipt from Example", "list_id": "<harbour.example.com>"}, "queued", None),
    # Istota's own, whatever else it looks like.
    ({"subject": "Confirm your subscription", "marks": MessageMarks(auth_mail=True)},
     "dropped", "own_auth"),
])
def test_what_becomes_of_a_message(install, receive, over, outcome, reason):
    _, alias = install.create()

    received = receive(alias, **over)

    assert (received.outcome, received.reason) == (outcome, reason)
    assert len(_queued(install)) == (outcome == "queued")


def test_the_sources_filters_decide_what_else_is_held(install, receive):
    _, alias = install.create(skip_auth=False, skip_transactional=False)

    found = [receive(alias, subject=subject, message_id=f"<{subject[:4]}@example.com>").outcome
             for subject in ("123456 is your Example code", "Your receipt from Example",
                             "Confirm your subscription")]

    assert found == ["queued", "queued", "held"]
    receive(alias, subject="Sign in to Istota", marks=MessageMarks(auth_mail=True))
    assert len(_queued(install)) == 2


def test_nothing_is_stored_when_it_cannot_be_asked_whose_sign_in_mail_it_is(install, receive):
    _, alias = install.create()
    install.framework("DROP TABLE auth_mail_ids")

    with pytest.raises(sqlite3.Error):
        receive(alias)

    assert _queued(install) == []


@pytest.mark.parametrize("gone", ["no module", "no database", "no source", "another's source"])
def test_mail_whose_source_is_not_there(install, receive, gone):
    source, alias = install.create()
    install.create("Other")
    if gone == "no module":
        install.config.users["alice"].disabled_modules = ["feeds"]
    elif gone == "no database":
        for part in install.path().parent.iterdir():
            part.unlink()
    else:
        install.feeds("DELETE FROM feed_sources WHERE id = ? RETURNING id", source.id)
    if gone == "another's source":
        install.create(user="bob")
        install.feeds(
            "UPDATE feed_sources SET label_id = ? RETURNING id", source.label_id, user="bob")

    assert receive(alias).outcome == "unavailable"

    assert install.path().exists() == (gone != "no database")
    if install.path().exists():
        assert _queued(install) == []


def test_a_database_from_an_older_release_is_brought_up_to_date(install, receive):
    _, alias = install.create()
    install.feeds("ALTER TABLE feed_source_queue DROP COLUMN payload")
    install.feeds("UPDATE schema_meta SET value = '14' WHERE key = 'version' RETURNING key")

    assert receive(alias).outcome == "queued"


def test_a_full_queue_takes_no_more_but_knows_what_it_has(install, receive, monkeypatch):
    monkeypatch.setattr(alias_mail, "MAX_QUEUED_PER_ALIAS", 2)
    _, alias = install.create()
    _, other = install.create("Other")

    outcomes = [receive(alias, message_id=f"<{n}@example.com>").outcome for n in (1, 2, 3, 2)]

    assert outcomes == ["queued", "queued", "full", "queued"]
    assert len(_queued(install)) == 2
    assert receive(other).outcome == "queued"


def test_a_message_is_known_by_more_than_its_id(install, receive):
    _, alias = install.create()

    for subject in ("Low tide", "Low tide", "High tide"):
        receive(alias, subject=subject)

    assert sorted(mail.subject for mail in _queued(install)) == ["High tide", "Low tide"]


def test_a_source_removed_meanwhile_gets_nothing(install, receive, monkeypatch):
    source, alias = install.create()

    def remove(*args):
        alias_mail.delete_source(install.config, "alice", source.id)
        return False

    monkeypatch.setattr(alias_mail, "is_auth_mail", remove)

    assert receive(alias).outcome == "unavailable"


@pytest.mark.parametrize("text,html,held", [
    (f"Click {LINK}", "<p>Click</p>", f"Click {LINK}"),
    ("Click below.", f'<p>Click <a href="{LINK.replace("&", "&amp;")}">Confirm</a></p>',
     f"Click [Confirm]({LINK})"),
    ("", f'<a href="{LINK}">Confirm</a><a href="{LINK}">Confirm</a>',
     f"[Confirm]({LINK})[Confirm]({LINK})"),
    ("Answer this mail.", "", "Answer this mail."),
    ("", "", ""),
])
def test_what_is_held_keeps_the_link_as_it_was_sent(text, html, held):
    email = _email(body=text or html, body_text=text, body_html=html)
    assert alias_mail.held_text(email).strip() == held


def test_a_page_too_big_to_convert_here_is_held_as_it_came():
    """The converter takes minutes over some pages, and the poller waits for it."""
    styled = f'<style>{"x" * alias_mail.MAX_HELD_HTML_CHARS}</style><a href="{LINK}">Confirm</a>'
    assert alias_mail.held_text(_email(body=styled, body_text="", body_html=styled)).strip() == (
        f"[Confirm]({LINK})")
    deep = "<div>" * alias_mail.MAX_HELD_HTML_CHARS
    assert alias_mail.held_text(_email(body=deep, body_text="", body_html=deep)) == deep


# ---------------------------------------------------------------------------
# Arrival through the mail poll: two databases and no common transaction
# ---------------------------------------------------------------------------


@pytest.fixture
def polled(install, box):
    """Poll the mailbox, then read the queue as the scheduled job does."""
    inbound._reset_message_failures()
    times = iter(range(1, 50))

    def poll(read=True):
        assert inbound.poll_emails(install.config) == []
        if read:
            alias_provider.poll_due_alias_sources(
                resolve_for_user("alice", install.config),
                now=datetime.now(timezone.utc) + timedelta(minutes=5 * next(times)))
        return [r["title"] for r in install.feeds("SELECT title FROM feed_entries ORDER BY id")]

    return poll


def _routes(install):
    return [r["routing_method"] for r in install.framework(
        "SELECT routing_method FROM processed_emails ORDER BY id")]


def _received_count(install):
    return [r["received_count"] for r in install.framework(
        "SELECT received_count FROM email_aliases ORDER BY id")]


@pytest.mark.parametrize("meanwhile", ["still queued", "read", "read, and then regrouped"])
def test_a_poll_that_fails_after_the_queue_commit_makes_one_post(
    install, box, polled, monkeypatch, meanwhile, caplog,
):
    """Regrouped mail goes to another feed, where no unique guid stops a second post."""
    _, alias = install.create()
    box.put(("To", alias.alias), sender="notes@harbour.example.com", subject="Low tide")
    mark = db.mark_email_processed
    read = meanwhile != "still queued"

    def write_then_fail(*args, **kwargs):
        mark(*args, **kwargs)
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(db, "mark_email_processed", write_then_fail)
        assert polled(read) == ["Low tide"] * read
    assert _routes(install) == [] and _received_count(install) == [0]
    assert "a sender of feeds" in caplog.text and "harbour" not in caplog.text
    if meanwhile == "read, and then regrouped":
        install.feeds("UPDATE feed_sources SET group_by = 'label' RETURNING id")

    polled(read=False)
    assert _routes(install) == ["alias"] and _received_count(install) == [1]
    assert install.counts() == {"feed_entries": int(read), "feed_source_queue": int(not read)}

    assert polled() == ["Low tide"]
    assert install.counts()["feed_source_queue"] == 0


def test_a_poll_that_fails_before_the_queue_commit_loses_nothing(
    install, box, polled, monkeypatch, caplog,
):
    _, alias = install.create()
    box.put(("To", alias.alias), sender="notes@harbour.example.com", subject="Low tide")
    monkeypatch.setattr(alias_mail, "BUSY_TIMEOUT_MS", 1)
    with feeds_db.connect(install.path()) as other:
        other.execute("BEGIN IMMEDIATE")
        assert polled(read=False) == []
        other.rollback()
    assert _routes(install) == [] and _received_count(install) == [0]
    assert "OperationalError" in caplog.text
    for secret in (alias.alias, alias.feed_ref, "harbour", "Low tide"):
        assert secret not in caplog.text

    assert polled() == ["Low tide"]
    assert _routes(install) == ["alias"]


def test_feed_mail_that_cannot_be_read_is_logged_without_its_sender(
    install, box, polled, monkeypatch, caplog,
):
    _, alias = install.create()
    box.put(("To", alias.alias), sender="notes@harbour.example.com", subject="Low tide")

    def refuse(*args, **kwargs):
        raise ValueError("no body from notes@harbour.example.com")

    monkeypatch.setattr(inbound, "read_email", refuse)
    for _ in range(inbound._MAX_MESSAGE_ATTEMPTS):
        polled(read=False)
    assert _routes(install) == ["read_error"]
    assert "a sender of feeds" in caplog.text and "harbour" not in caplog.text


def test_the_poll_waits_five_seconds_for_the_feeds_and_not_thirty():
    assert alias_mail.BUSY_TIMEOUT_MS == 5_000


def test_what_was_held_is_counted_once_it_is_filed(install, box, polled, monkeypatch):
    _, alias = install.create()
    for subject in ("123456 is your Example code", "Your receipt from Example",
                    "Confirm your subscription"):
        box.put(("To", alias.alias), subject=subject)
    box.put(("To", alias.alias), (AUTH_HEADER, "1"), subject="Sign in")
    file_message = aliases.file_message

    def write_then_fail(*args, **kwargs):
        file_message(*args, **kwargs)
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(aliases, "file_message", write_then_fail)
        polled()
    polled()

    [counts] = install.feeds(
        "SELECT skipped_auth, skipped_transactional, skipped_unreadable FROM feed_sources")
    assert list(counts.values()) == [2, 1, 0]
    assert _routes(install) == ["alias"] * 4 and _received_count(install) == [4]
    assert len(install.framework("SELECT id FROM alias_messages")) == 3


def test_a_count_that_cannot_be_written_costs_nothing(install, box, polled, monkeypatch, caplog):
    _, alias = install.create()
    box.put(("To", alias.alias), subject="Your receipt from Example")
    monkeypatch.setattr(alias_mail, "BUSY_TIMEOUT_MS", 1)
    with feeds_db.connect(install.path()) as other:
        other.execute("BEGIN IMMEDIATE")
        polled(read=False)
        other.rollback()

    assert _routes(install) == ["alias"]
    assert len(install.framework("SELECT id FROM alias_messages")) == 1
    assert alias.feed_ref not in caplog.text and "receipt" not in caplog.text


def test_two_addresses_of_the_user(install, box, polled):
    """Of one source the mail is one post, of two it is one in each."""
    source, first = install.create()
    second = alias_mail.add_address(install.config, "alice", source.id)
    _, other = install.create("Other")
    for address in (first, second, other):
        box.put(("Delivered-To", address.alias), ("To", "list@example.com"),
                subject="Low tide", mid="<one@example.com>", date="Mon, 01 Mar 2026 11:57:00 +0000")

    assert polled() == ["Low tide", "Low tide"]
    assert len(install.feeds("SELECT DISTINCT source_id FROM feeds WHERE source_id IS NOT NULL")) == 2
