"""Who a relic shared with members and groups opens for, asked of the store as each request does."""

import sqlite3

import pytest

from istota import db, user_profiles
from istota.config import UserConfig
from istota.maintenance import removal_archive
from istota.relics import store
from istota.webui import auth

PAGE = b"<!doctype html><h1>Chores</h1>"
BOB = store.Reader("user", "bob")
FAMILY = store.Reader("group", "family")


@pytest.fixture(autouse=True)
def master_key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db", workspace_mount_path=None,
        users={user: UserConfig() for user in ("alice", "bob", "carol", "root")}, admin_users={"root"},
    )
    db.init_db(cfg.db_path)
    for user in cfg.users:
        user_profiles.ensure_profile(cfg.db_path, user)
    with db.get_db(cfg.db_path) as conn:
        db.create_group(conn, "family", kind="group", display_name="Family", created_by="alice")
        for user in ("alice", "bob"):
            db.add_group_member(conn, "family", user, added_by="alice")
    return cfg


@pytest.fixture
def path(config):
    return config.db_path


@pytest.fixture
def relic(path):
    return save(path)


def save(path, user="alice", slug="chores"):
    return store.save(path, user, slug=slug, title=slug.title(), source_path=f"{slug}.html", content=PAGE,
                      max_per_user=50)


def share(path, relic, *readers, by_link=False, days=30, together=False):
    with db.get_db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        made, _token = store.share(conn, path, relic.user_id, relic.id, digest=relic.digest, follows=False, days=days,
                                   via="web", readers=readers, by_link=by_link, together=together)
    return made


def opens(config, relic, user):
    """Whether the relic opens for ``user``. The list of what is shared with them has to say the same."""
    found = store.share_for_reader(config.db_path, relic.id, user)
    with db.get_db(config.db_path) as conn:
        listed = [held for held in store.shared_with(conn, config, user) if held.relic_id == relic.id]
    assert listed == ([] if found is None else [found])
    return found is not None


def disable(path, user):
    auth.upsert_identity(path, user, f"{user}@example.com")
    auth.set_disabled(path, user, True)


def leave(path, user):
    with db.get_db(path) as conn:
        assert db.end_group_membership(conn, "family", user, ended_by="alice")


# --- the rule ------------------------------------------------------------------


@pytest.mark.parametrize("readers, reached", [
    ((BOB,), {"bob"}),
    ((FAMILY,), {"bob"}),
    ((BOB, FAMILY), {"bob"}),
    ((store.Reader("user", "carol"), FAMILY), {"bob", "carol"}),
    # A user's name is not a group's, and an id is matched whole.
    ((store.Reader("user", "family"), store.Reader("group", "bob"), store.Reader("user", "BOB")), set()),
])
def test_who_it_opens_for(config, path, relic, readers, reached):
    """Never for an administrator as such, and not for the owner, who opens it by another right."""
    share(path, relic, *readers)
    assert {user for user in config.users if opens(config, relic, user)} == reached
    assert not opens(config, relic, "") and not opens(config, relic, "nobody")


def test_the_link_alone_lets_no_member_in(config, path, relic):
    share(path, relic, by_link=True)
    assert not opens(config, relic, "bob")


def test_it_opens_with_what_the_share_serves(path, relic):
    made = share(path, relic, BOB)
    assert store.share_for_reader(path, relic.id, "bob") == made
    assert store.shared_document(path, made) == PAGE
    assert store.share_for_reader(path, "0123456789abcdef", "bob") is None
    assert store.share_for_reader(path, save(path, slug="other").id, "bob") is None


@pytest.mark.parametrize("gone", ["bob", "alice"])
def test_a_group_opens_it_while_both_are_members(config, path, relic, gone):
    share(path, relic, FAMILY)
    leave(path, gone)
    assert not opens(config, relic, "bob")
    with db.get_db(path) as conn:
        db.add_group_member(conn, "family", gone, added_by="alice")
    assert opens(config, relic, "bob")


def test_who_joins_later_gets_in(config, path, relic):
    share(path, relic, FAMILY)
    assert not opens(config, relic, "carol")
    with db.get_db(path) as conn:
        db.add_group_member(conn, "family", "carol", added_by="alice")
    assert opens(config, relic, "carol")


def test_somebody_named_stays_in_when_the_group_does_not(config, path, relic):
    share(path, relic, BOB, FAMILY)
    leave(path, "bob")
    assert opens(config, relic, "bob")


def test_an_archived_group_lets_nobody_in(config, path, relic):
    share(path, relic, FAMILY)
    with db.get_db(path) as conn:
        assert db.archive_group(conn, "family")
    assert not opens(config, relic, "bob")
    store.reconcile(path)
    # The share stays, for its owner to see why.
    assert store.share_of(path, "alice", relic.id).readers == (FAMILY,)


@pytest.mark.parametrize("reader", [BOB, FAMILY])
@pytest.mark.parametrize("disabled", ["bob", "alice"])
def test_a_disabled_account_neither_reads_nor_shares(config, path, relic, reader, disabled):
    share(path, relic, reader)
    disable(path, disabled)
    assert not opens(config, relic, "bob")
    auth.set_disabled(path, disabled, False)
    assert opens(config, relic, "bob")


@pytest.mark.parametrize("user", ["alice", "bob"])
def test_signing_out_everywhere_ends_no_share(config, path, relic, user):
    share(path, relic, BOB)
    auth.sign_out_everywhere(path, user)
    assert opens(config, relic, "bob")


@pytest.mark.parametrize("reader", [BOB, FAMILY])
def test_an_ended_share_lets_nobody_in(config, path, relic, reader):
    share(path, relic, reader)
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 second')")
    assert not opens(config, relic, "bob")
    share(path, relic, reader)
    assert opens(config, relic, "bob")
    store.unshare(path, "alice", relic.id)
    assert not opens(config, relic, "bob")


def test_only_who_shares_the_entries_changes_them(path, relic):
    def change(user):
        return store.merge_data(path, "alice", relic.id, store.DataChange(set={user: "1"}), reader=user)

    assert change("bob") is None
    share(path, relic, BOB)
    with pytest.raises(store.RelicError) as refused:
        change("bob")
    assert refused.value.reason == "apart"
    share(path, relic, BOB, together=True)
    assert change("bob") == store.Merged(0, 1)
    # Not in the share. The owner needs none, and is no reader.
    assert change("carol") is None and change("alice") is None
    share(path, relic, by_link=True, together=True)
    assert change("bob") is None
    assert store.read_data(path, "alice", relic.id) == {"bob": "1"}


def test_a_database_that_cannot_answer_is_an_error(path, relic):
    share(path, relic, BOB)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE relic_share_readers RENAME TO away")
    with pytest.raises(sqlite3.OperationalError):
        store.share_for_reader(path, relic.id, "bob")


# --- the list --------------------------------------------------------------------


def test_the_list_has_each_share_once_the_newest_first(config, path, relic):
    lists, notes = save(path, slug="lists"), save(path, user="carol", slug="notes")
    share(path, relic, BOB, FAMILY)
    share(path, lists, FAMILY)
    share(path, notes, BOB)
    share(path, save(path, slug="mine"), store.Reader("user", "carol"))
    with db.get_db(path) as conn:
        for minutes, held in enumerate((notes, relic, lists)):
            conn.execute("UPDATE relic_shares SET created_at = datetime('now', ?) WHERE relic_id = ?",
                         (f"-{minutes} minutes", held.id))
        assert [held.title for held in store.shared_with(conn, config, "bob")] == ["Notes", "Chores", "Lists"]


def test_the_list_leaves_out_an_owner_the_config_no_longer_has(config, path, relic):
    share(path, relic, BOB)
    config.users.pop("alice")
    with db.get_db(path) as conn:
        assert store.shared_with(conn, config, "bob") == []


def test_the_list_leaves_out_what_has_nothing_to_serve(config, path, relic):
    """The rule finds the share, and its page still refuses it."""
    share(path, relic, BOB, FAMILY)
    [copy] = store.relics_dir(path).glob("*.shared.html")
    copy.unlink()
    assert store.share_for_reader(path, relic.id, "bob").missing
    with db.get_db(path) as conn:
        assert store.shared_with(conn, config, "bob") == []
        assert store.shared_with_group(conn, config, "family", "bob") == []


# --- a group's list ----------------------------------------------------------------


def of_group(config, user="bob", group="family"):
    with db.get_db(config.db_path) as conn:
        return [held.relic_id for held in store.shared_with_group(conn, config, group, user)]


def test_a_group_s_list_is_the_same_for_each_member(config, path, relic):
    """Its owner sees their relic in it as the others do, and nobody outside the group sees any."""
    share(path, relic, FAMILY, store.Reader("user", "carol"))
    assert of_group(config) == of_group(config, "alice") == [relic.id]
    assert of_group(config, "carol") == of_group(config, "root") == of_group(config, "") == []
    assert of_group(config, group="nobody") == []


def test_a_group_s_list_has_nothing_that_only_reaches_a_member_by_name(config, path, relic):
    share(path, relic, BOB, by_link=True)
    assert opens(config, relic, "bob")
    assert of_group(config) == of_group(config, "alice") == []


@pytest.mark.parametrize("disabled", [False, True])
def test_a_group_s_list_needs_its_owner_in_the_group(config, path, relic, disabled):
    share(path, relic, BOB, FAMILY)
    disable(path, "alice") if disabled else leave(path, "alice")
    # By name it still opens for bob, unless the account is disabled.
    assert opens(config, relic, "bob") is not disabled
    assert of_group(config) == []


def test_a_group_s_list_ends_with_the_share_the_group_and_the_owner(config, path, relic):
    share(path, relic, FAMILY)
    with db.get_db(path) as conn:
        conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 second')")
    assert of_group(config) == []
    share(path, relic, FAMILY)
    alice = config.users.pop("alice")
    assert of_group(config) == []
    config.users["alice"] = alice
    assert of_group(config) == [relic.id]
    with db.get_db(path) as conn:
        assert db.archive_group(conn, "family")
    assert of_group(config) == []


# --- a removed account -------------------------------------------------------------


def test_a_removed_reader_s_id_inherits_nothing(config, path, relic):
    alone, shared, linked = relic, save(path, slug="shared"), save(path, slug="linked")
    share(path, alone, BOB)
    share(path, shared, BOB, store.Reader("user", "carol"))
    share(path, linked, BOB, by_link=True)
    # A group of the same name is not the user.
    named = save(path, slug="named")
    share(path, named, store.Reader("group", "bob"))

    report = removal_archive.remove_user(config, "bob")
    assert report.complete, report.problems

    held = {relic_id: store.share_of(path, "alice", relic_id) for relic_id in (alone.id, shared.id, linked.id, named.id)}
    assert held[alone.id] is None
    assert held[shared.id].readers == (store.Reader("user", "carol"),)
    assert held[linked.id].readers == () and held[linked.id].by_link
    assert held[named.id].readers == (store.Reader("group", "bob"),)
    # The copy goes with the share, and the page itself stays its owner's.
    files = [entry.name for entry in store.relics_dir(path).iterdir()]
    assert [name for name in files if name.startswith(alone.id)] == [f"{alone.id}.html"]
    assert sum("shared" in name for name in files) == 3

    user_profiles.ensure_profile(path, "bob")
    config.users["bob"] = UserConfig()
    assert not any(opens(config, held, "bob") for held in (alone, shared, linked, named))


def test_a_removed_owner_s_shares_go_with_them(config, path, relic):
    share(path, relic, BOB, FAMILY)
    report = removal_archive.remove_user(config, "alice")
    assert report.complete, report.problems
    assert not opens(config, relic, "bob")
    with db.get_db(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relic_share_readers").fetchone()[0] == 0
