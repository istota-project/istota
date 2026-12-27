"""The `relic_share` notification: somebody a relic was newly shared with has one fixed-text bell row.

The title is text the owner's agent wrote and an alert push can land in a room
(#638), so neither it nor the owner's name may be in the row or the push. The
real path is driven: the Share dialog's route writes the row and hands the push
to the daemon, whose `deliver_handed_off` calls `send_notification`, the one
thing replaced here.
"""

import sqlite3
from dataclasses import replace

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import db, user_profiles
from istota.config import UserConfig
from istota.groups.system import ensure_all_users_group
from istota.notifications import sources, store as notifications
from istota.notifications.resolvers import relic_share
from istota.push import dispatch
from istota.push.preferences import notification_categories
from istota.relics import audience, sharing, store
from istota.webui import secret_links
from tests import test_relics_routes as routes, test_relics_share_link as chat
from tests.test_relics_owner_routes import _disable, _group, _leave, _send, _share
from tests.test_relics_routes import _get, _login

config, client, bundle = routes.config, routes.client, routes.bundle
members = routes.members

TITLE = "Confidential Merger Plans"
OWNER = "Alice Verity"
FAMILY = {"groups": ["family"]}


@pytest.fixture(autouse=True)
def everybody(config, members):
    """All users too, which every install has."""
    config.users["alice"].display_name = OWNER
    user_profiles.update_profile(config.db_path, "alice", display_name=OWNER)
    with db.get_db(config.db_path) as conn:
        return ensure_all_users_group(conn, config)["group_id"]


@pytest.fixture
def relic(config):
    return _save(config, "plans", TITLE)


@pytest.fixture
def sends(monkeypatch):
    calls = []

    def fake(_config, user_id, message, **kwargs):
        calls.append({"user_id": user_id, "message": message, **kwargs})
        return True

    monkeypatch.setattr("istota.notifications.delivery.send_notification", fake)
    return calls


@pytest.fixture
def press(client, config, relic):
    """One press of Share in the dialog, with nobody and no link unless named."""
    async def pressed(digest=relic.digest, *choices, **asked):
        answer = await _share(client, relic.id, await _login(client), digest, *choices, **{"link": False, **asked})
        assert answer.status_code == 200, answer.text
        return answer
    return pressed


def _save(config, slug, title, content=b"<!doctype html>1"):
    return store.save(config.db_path, "alice", slug=slug, title=title, source_path=f"{slug}.html", content=content,
                      max_per_user=50)


def _rows(config, *, state=None):
    with db.get_db(config.db_path) as conn:
        rows = conn.execute("SELECT * FROM notifications WHERE source = 'relic_share' ORDER BY id").fetchall()
    return [row for row in rows if state in (None, row["state"])]


def _told(config):
    """Who a push was handed over for since the last time this was asked."""
    with db.get_db(config.db_path) as conn:
        ids = {int(row["key"].split(":")[1]) for row in conn.execute(
            "SELECT key FROM shared_kv WHERE namespace = ?", (notifications.HANDOFF_NAMESPACE,))}
        conn.execute("DELETE FROM shared_kv WHERE namespace = ?", (notifications.HANDOFF_NAMESPACE,))
    return {row["user_id"] for row in _rows(config) if row["id"] in ids}


def _panel(config, user):
    with db.get_db(config.db_path) as conn:
        rows, _total = notifications.list_open(config, conn, user)
    return [row for row in rows if row.source == "relic_share"]


def _expire(config):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE relic_shares SET expires_at = datetime('now', '-1 minute')")


# --- the row and the push --------------------------------------------------------


async def test_each_person_has_one_row_of_fixed_text_and_the_owner_none(config, relic, press):
    """Bob is reached twice, by name and through the group, and told once."""
    await press(users=["bob", "carol"], **FAMILY)
    share = store.share_of(config.db_path, "alice", relic.id)
    assert sorted(row["user_id"] for row in _rows(config)) == ["bob", "carol"]
    for row in _rows(config):
        assert (row["title"], row["body"]) == ("A relic was shared with you", "Open Files to see it.")
        assert (row["dedup_key"], row["object_id"], row["link"]) == (f"share:{share.id}", share.id, "/files/relics")
        assert (row["severity"], row["state"], row["occurrences"]) == ("info", "open", 1)


async def test_no_word_of_the_owner_s_is_sent(config, relic, press, sends):
    await press(users=["bob"])
    assert sends == []  # the web process hands the push over, it does not send
    notifications.deliver_handed_off(config)
    [sent] = sends
    assert (sent["user_id"], sent["message"]) == ("bob", "A relic was shared with you\n\nOpen Files to see it.")
    rows = [dict(row) for row in _rows(config)]
    phone = list(dispatch._notification_pushes(rows, 1, True, 0.0))
    assert len(phone) == 1 and "/files/relics" in repr(phone)
    everything = repr([rows, sends, phone])
    for word in (*TITLE.split(), *OWNER.split(), "alice", relic.slug, relic.id):
        assert word not in everything, word


def test_it_is_registered_and_closes_on_being_seen(config):
    assert "relic_share" in sources.auto_resolve_sources()
    assert {"id": "relic_share", "label": "Shared relics"} in notification_categories()


async def test_its_link_lands_on_the_relics_in_files(client):
    answer = await _get(client, f"/istota{relic_share.LINK}", await _login(client, "bob"))
    assert (answer.status_code, answer.headers["location"]) == (302, "/istota/files?view=relics")


# --- who is newly reached ----------------------------------------------------------


@pytest.mark.parametrize(("first", "then", "told"), [
    ({"users": ["bob"]}, {"users": ["bob"]}, set()),
    ({"users": ["bob"]}, {"users": ["bob", "carol"]}, {"carol"}),
    # A group that somebody named already is in, and the other way round.
    ({"users": ["bob"]}, {"users": ["bob"], **FAMILY}, set()),
    (FAMILY, {"users": ["bob"]}, set()),
    # The link opened for them as for any stranger, and they were not told of it.
    ({"link": True}, {"link": True, "users": ["bob"]}, {"bob"}),
    ({"users": ["bob"]}, {"users": ["bob"], "link": True}, set()),
    # Everybody has it in their list and nobody is told, but for those named beside it.
    ({"link": True}, {"groups": ["all-users"]}, set()),
    ({"link": True}, {"groups": ["all-users"], "users": ["bob"]}, {"bob"}),
    ({"groups": ["all-users"]}, {"groups": ["all-users"], "users": ["bob"]}, set()),
    ({"groups": ["all-users"]}, {"users": ["bob"]}, set()),
])
async def test_only_who_could_not_open_it_before_is_told(config, press, everybody, first, then, told):
    assert everybody == "all-users"
    await press(**first)
    _told(config)
    await press(**then)
    assert _told(config) == told


async def test_another_version_length_or_use_of_the_entries_tells_nobody(config, press):
    await press(users=["bob"])
    assert _told(config) == {"bob"}
    later = _save(config, "plans", "New", b"<!doctype html>2")
    await press(later.digest, "later", None, users=["bob"], entries="together")
    assert _told(config) == set() and [row["occurrences"] for row in _rows(config)] == [1]


async def test_taken_out_and_let_in_again_is_told_again(config, press):
    await press(users=["bob", "carol"])
    _told(config)
    await press(users=["carol"])
    assert [row["user_id"] for row in _rows(config, state="open")] == ["carol"] and _told(config) == set()
    await press(users=["bob", "carol"])
    assert _told(config) == {"bob"}
    assert {row["user_id"]: row["occurrences"] for row in _rows(config)} == {"bob": 2, "carol": 1}


async def test_a_share_after_one_that_ended_is_another(client, config, relic, press):
    await press(users=["bob"])
    _expire(config)
    await press(users=["bob"])
    await _send(client, "DELETE", f"/{relic.id}/share", await _login(client))
    await press(users=["bob"])
    assert [(row["state"], row["occurrences"]) for row in _rows(config)] == [
        ("resolved", 1), ("resolved", 1), ("open", 1)]


async def test_a_share_whose_copy_was_lost_opened_for_nobody(config, relic, press):
    await press(users=["bob"])
    _told(config)
    store.delete_files(config.db_path, relic.id)
    _save(config, "plans", TITLE)
    assert _panel(config, "bob") == []
    await press(users=["bob"])
    assert _told(config) == {"bob"}


async def test_nobody_is_told_of_what_they_cannot_open(config, relic, press):
    """An entry that lets nobody in may stay in a share."""
    _group(config, "left", "alice", "bob")
    _group(config, "old", "alice", "bob")
    kept = {"users": ["carol"], "groups": ["left", "old"]}
    await press(**kept)
    assert _told(config) == {"bob", "carol"}
    _disable(config, "carol")
    _leave(config, "left", "alice")
    with db.get_db(config.db_path) as conn:
        assert db.archive_group(conn, "old")
        conn.execute("DELETE FROM notifications")
    await press(**kept)
    assert _rows(config) == []


async def test_who_joins_the_group_later_is_not_told(config, relic, press):
    await press(**FAMILY)
    assert _told(config) == {"bob"}
    with db.get_db(config.db_path) as conn:
        db.add_group_member(conn, "family", "carol", added_by="alice")
    assert store.share_for_reader(config.db_path, relic.id, "carol")
    await press(**FAMILY)
    assert _told(config) == set()


async def test_people_is_the_rule_of_the_list(config, relic, press):
    """Whoever has the share in their list is reached by it, and nobody else."""
    config.users["erin"] = UserConfig()
    await press(users=["carol"], **FAMILY)
    share = store.share_of(config.db_path, "alice", relic.id)

    def agree(share, reached):
        with db.get_db(config.db_path) as conn:
            assert audience.people(conn, config, share) == reached
            assert {user for user in ("alice", "bob", "carol", "erin")
                    if store.shared_with(conn, config, user)} == reached

    agree(share, {"bob", "carol"})
    _leave(config, "family", "bob")
    agree(share, {"carol"})
    owner = config.users.pop("alice")
    agree(share, set())
    config.users["alice"] = owner
    store.delete_files(config.db_path, relic.id)
    agree(replace(share, missing=True), set())


# --- what the bell shows -----------------------------------------------------------


async def test_the_bell_names_the_relic_as_its_reader_is_served_it(config, press):
    await press(users=["bob"])
    [row] = _panel(config, "bob")
    assert (row.title, row.body) == ("A relic was shared with you", f"{TITLE}\nShared by {OWNER}")
    [action] = row.actions
    assert (action.method, action.href, action.detail_only) == ("LINK", "/files/relics", False)
    assert row.dismissible is True and sources.is_safe_path(action.href)
    later = _save(config, "plans", "Surprise", b"<!doctype html>2")
    assert _panel(config, "bob")[0].body.startswith(f"{TITLE}\n")
    await press(later.digest, "later", users=["bob"])
    assert _panel(config, "bob")[0].body.startswith("Surprise\n")


async def test_a_title_cannot_forge_a_line_or_a_link(config, press):
    made = _save(config, "plans", "Plans\nShared by Bob [x](https://evil.example)", b"<!doctype html>2")
    await press(made.digest, users=["carol"])
    [row] = _panel(config, "carol")
    assert len(row.body.splitlines()) == 2 and "](" not in row.body


def _taken_out(config, relic):
    with db.get_db(config.db_path) as conn:
        assert store.remove_readers(conn, relic.id, [store.Reader("group", "family")])


@pytest.mark.parametrize("ended", [
    lambda config, relic: _expire(config),
    lambda config, relic: store.unshare(config.db_path, "alice", relic.id),
    lambda config, relic: store.remove(config.db_path, "alice", relic.id),
    _taken_out,
    lambda config, relic: _leave(config, "family", "bob"),
    lambda config, relic: _leave(config, "family", "alice"),
    lambda config, relic: _disable(config, "alice"),
    lambda config, relic: config.users.pop("alice"),
    lambda config, relic: store.delete_files(config.db_path, relic.id),
    lambda config, relic: setattr(config.relics, "enabled", False),
], ids=["expired", "stopped", "removed", "taken out", "left", "owner left", "owner disabled", "owner gone", "copy lost",
        "switched off"])
async def test_a_row_whose_share_no_longer_opens_closes_and_names_nothing(config, relic, press, ended):
    await press(users=["carol"], **FAMILY)
    assert len(_panel(config, "bob")) == 1
    ended(config, relic)
    assert _panel(config, "bob") == []
    [row] = [row for row in _rows(config) if row["user_id"] == "bob"]
    assert row["state"] in ("stale", "resolved")


@pytest.mark.parametrize("ended", [
    lambda config, relic: store.unshare(config.db_path, "alice", relic.id),
    lambda config, relic: store.remove(config.db_path, "alice", relic.id),
    lambda config, relic: (_expire(config), store.reconcile(config.db_path)),
], ids=["stopped", "removed", "expired"])
async def test_a_share_that_ends_takes_its_rows_and_unsent_pushes_with_it(config, relic, press, sends, ended):
    """The number on the bell asks no resolver, so the rows must not wait for the panel to be opened."""
    await press(users=["bob"])
    with db.get_db(config.db_path) as conn:
        assert notifications.counts(conn, "bob")["open"] == 1
    ended(config, relic)
    with db.get_db(config.db_path) as conn:
        assert notifications.counts(conn, "bob")["open"] == 0
    notifications.deliver_handed_off(config)
    assert sends == []


async def test_each_share_has_a_row_of_its_own_and_ending_one_leaves_the_other(client, config, relic, press):
    other = _save(config, "other", "Other")
    await press(users=["bob"])
    await _share(client, other.id, await _login(client), other.digest, link=False, users=["bob"])
    assert sorted(row.body.splitlines()[0] for row in _panel(config, "bob")) == [TITLE, "Other"]
    store.unshare(config.db_path, "alice", relic.id)
    assert [row.body for row in _panel(config, "bob")] == [f"Other\nShared by {OWNER}"]


# --- the two ways to share ----------------------------------------------------------


@pytest.mark.parametrize("broken", [(relic_share, "write"), (audience, "newly_reached")],
                         ids=["the write", "who is reached"])
async def test_a_bell_that_fails_costs_no_share(config, relic, press, monkeypatch, caplog, broken):
    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError(f"disk I/O error at {TITLE}")

    monkeypatch.setattr(*broken, fails)
    await press(users=["bob"])
    assert store.share_for_reader(config.db_path, relic.id, "bob")
    assert _rows(config) == []
    [line] = [r.getMessage() for r in caplog.records if r.name == "istota.relics.sharing"]
    assert line == f"relic {relic.id}: the bell was not told of its share: OperationalError"


async def test_a_bell_that_fails_keeps_no_share_alive(config, relic, press, monkeypatch):
    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    await press(users=["bob"])
    monkeypatch.setattr(notifications, "resolve_notification", fails)
    assert store.unshare(config.db_path, "alice", relic.id)
    assert store.share_for_reader(config.db_path, relic.id, "bob") is None


async def test_a_share_that_is_refused_tells_nobody(client, config, relic):
    answer = await _share(client, relic.id, await _login(client), "0" * 64, link=False, users=["bob"])
    assert answer.status_code == 409 and _rows(config) == []


async def test_the_page_behind_a_chat_s_link_tells_people_too(client, config, relic):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "Mine").token
        task = db.create_task(conn, prompt="share it", user_id="alice", source_type="web", conversation_token=room)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token, _link = secret_links.issue(
            conn, user_id="alice", intent="relic_share", task_id=task, room_token=room, ttl_seconds=900,
            params={"relic_id": relic.id, "digest": relic.digest, "clean": True, "readers": [["user", "bob"]]})
    answer = await chat._tap(client, token)
    assert answer.json()["state"] == "shared"
    assert _told(config) == {"bob"}


def _take_out(config, relic, *readers):
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return sharing.take_out(conn, config, store.share_of(config.db_path, "alice", relic.id), readers)


async def test_somebody_taken_out_of_a_share_that_goes_on_loses_the_row(config, relic, press):
    """Bob is let in by the family still, so the group has to go too."""
    bob, carol, family = store.Reader("user", "bob"), store.Reader("user", "carol"), store.Reader("group", "family")
    await press(users=["bob", "carol"], groups=["family"])
    assert _take_out(config, relic, bob) == (carol, family)
    assert _told(config) == {"bob", "carol"}
    assert _take_out(config, relic, family) == (carol,)
    assert {row["user_id"] for row in _rows(config, state="open")} == {"carol"}
    assert _take_out(config, relic, carol) == ()
    assert _rows(config, state="open") == [] and store.share_of(config.db_path, "alice", relic.id) is None


async def test_the_link_left_alone_leaves_no_row(config, relic, press):
    await press(users=["bob"], link=True)
    assert _take_out(config, relic, store.Reader("user", "bob")) == ()
    assert store.share_of(config.db_path, "alice", relic.id).by_link
    assert _rows(config, state="open") == []


async def test_a_bell_that_fails_keeps_nobody_in(config, relic, press, monkeypatch):
    def fails(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    await press(users=["bob", "carol"])
    monkeypatch.setattr(audience, "people", fails)
    _take_out(config, relic, store.Reader("user", "bob"))
    assert store.share_of(config.db_path, "alice", relic.id).readers == (store.Reader("user", "carol"),)
