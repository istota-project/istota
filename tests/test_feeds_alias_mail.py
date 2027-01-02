"""Addresses whose mail is read as feeds, over both databases.

The address is a row of the framework database and its source one of the user's
``feeds.db``, joined by a token (``feeds/alias_mail.py``). Here: making, replacing
and removing them, in an order that a failure at any point leaves harmless. What
reads the queue is in ``test_feeds_alias_poll.py``.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta

import pytest

from istota import db
from istota.config import EmailConfig, UserConfig
from istota.feeds import alias_mail, sources
from istota.feeds import db as feeds_db
from istota.feeds._loader import UserNotFoundError, resolve_for_user
from istota.feeds.alias_mail import pack
from istota.feeds.providers import alias as alias_provider
from istota.mail import aliases
from tests.test_feeds_alias_poll import MAIL, NOW

DOMAIN = "bot.example.com"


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
