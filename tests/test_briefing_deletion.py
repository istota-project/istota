"""Deleting a personal briefing takes its content blocks with it (#1414).

Through the host app, so the real DELETE routes, both databases and the real
listing: the schedule is in the framework database, the blocks in the user's
own module database, and no transaction spans the two.
"""

import sqlite3

import pytest

from istota import db, user_briefings
from istota.briefings import _migrate, deletion
from istota.briefings import db as bdb
from istota.briefings import resolve_for_user
from istota.config import refresh_user_profiles_if_changed
from tests.test_group_routes import BASE, configured as _configured, client as _client, session

configured = _configured
client = _client

SCHEDULE = BASE + "/settings/briefings"
CONTENT = BASE + "/briefings"


def _blocks(config, user_id, name):
    with bdb.connect(config.module_db_path(user_id, "briefings")) as conn:
        return [b.title for b in bdb.list_blocks(conn, name)]


def _seed(config, user_id, name, *, schedule=True):
    row = None
    if config.workspace_path is None:
        config.workspace_path = config.db_path.parent / "workspace"
    if schedule:
        row, _ = user_briefings.ensure_briefing(
            config.db_path, user_id=user_id, name=name, cron="0 7 * * *", output="web")
    refresh_user_profiles_if_changed(config)
    ctx = resolve_for_user(user_id, config)
    _migrate.ensure_initialised(ctx, app_config=config)
    with bdb.connect(ctx.db_path) as conn:
        block = bdb.add_block(conn, briefing_name=name, title=f"{user_id} {name}")
        bdb.add_source(conn, block_id=block, kind="shared_block", config={"name": "world"})
        bdb.insert_archive(conn, briefing_name=name, subject="Past edition", body_md="news")
        conn.commit()
    return row


def _digest(config, user_id, name, text=None):
    with db.get_db(config.db_path) as conn:
        if text:
            db.kv_set(conn, user_id, user_briefings.DIGEST_NAMESPACE, name, text)
        return db.kv_get(conn, user_id, user_briefings.DIGEST_NAMESPACE, name)


@pytest.fixture
def config(configured, tmp_path):
    configured._config.workspace_path = tmp_path / "workspace"
    return configured._config


@pytest.fixture
def alice(client, configured):
    session(client, configured, "alice")
    return client


async def _names(client):
    listed = (await client.get(SCHEDULE)).json()["briefings"]
    content = (await client.get(CONTENT + "/config")).json()
    return ({b["name"] for b in listed} | set(content["schedule_names"])
            | {b["name"] for b in content["briefings"]})


@pytest.mark.asyncio
class TestOwnerDelete:
    async def test_the_briefing_is_gone_and_its_name_starts_empty(self, alice, config):
        row = _seed(config, "alice", "morning")
        _seed(config, "alice", "evening")
        _seed(config, "bob", "morning")
        assert await _names(alice) == {"morning", "evening"}

        response = await alice.delete(f"{SCHEDULE}/{row.id}")
        assert response.status_code == 200, response.text
        assert await _names(alice) == {"evening"}
        # Another briefing of hers, and the same name of somebody else's.
        assert _blocks(config, "alice", "evening") == ["alice evening"]
        assert _blocks(config, "bob", "morning") == ["bob morning"]
        archive = (await alice.get(CONTENT + "/archive")).json()
        assert archive["total"] == 2
        assert archive["briefing_names"] == ["evening", "morning"]

        again = await alice.post(SCHEDULE, json={"name": "morning", "cron": "0 8 * * *", "output": "web"})
        assert again.status_code == 200, again.text
        _migrate.ensure_initialised(resolve_for_user("alice", config), app_config=config)
        assert _blocks(config, "alice", "morning") == []

    async def test_somebody_elses_id_deletes_nothing(self, alice, config):
        row = _seed(config, "bob", "morning")
        assert (await alice.delete(f"{SCHEDULE}/{row.id}")).status_code == 404
        assert _blocks(config, "bob", "morning") == ["bob morning"]
        assert user_briefings.get_briefing(config.db_path, "bob", "morning") is not None

    async def test_a_briefing_whose_blocks_were_never_stored(self, alice, config):
        row, _ = user_briefings.ensure_briefing(
            config.db_path, user_id="alice", name="bare", cron="0 7 * * *", output="web")
        assert (await alice.delete(f"{SCHEDULE}/{row.id}")).status_code == 200
        assert not config.module_db_path("alice", "briefings").exists()

    async def test_a_store_that_cannot_be_written_deletes_nothing(self, alice, config, monkeypatch):
        row = _seed(config, "alice", "morning")
        monkeypatch.setattr(deletion, "BLOCKS_BUSY_TIMEOUT_MS", 50)
        with bdb.connect(config.module_db_path("alice", "briefings")) as holder:
            holder.execute("BEGIN IMMEDIATE")
            response = await alice.delete(f"{SCHEDULE}/{row.id}")
            holder.rollback()
        assert response.status_code == 503
        assert "Nothing was deleted" in response.json()["detail"]
        assert user_briefings.get_briefing(config.db_path, "alice", "morning") is not None
        assert _blocks(config, "alice", "morning") == ["alice morning"]
        assert (await alice.delete(f"{SCHEDULE}/{row.id}")).status_code == 200

    async def test_a_failure_between_the_two_leaves_blocks_to_delete_again(self, alice, config, monkeypatch):
        """Never a schedule running without its blocks, never a success."""
        row = _seed(config, "alice", "morning")

        def fails(conn):
            raise sqlite3.OperationalError("disk I/O error")

        with monkeypatch.context() as patch:
            patch.setattr(deletion, "_commit_blocks", fails)
            response = await alice.delete(f"{SCHEDULE}/{row.id}")
        assert response.status_code == 503
        assert "content blocks" in response.json()["detail"]
        assert user_briefings.get_briefing(config.db_path, "alice", "morning") is None
        assert _blocks(config, "alice", "morning") == ["alice morning"]
        assert await _names(alice) == {"morning"}

        response = await alice.delete(CONTENT + "/blocks", params={"briefing_name": "morning"})
        assert response.status_code == 200, response.text
        assert await _names(alice) == set()

    async def test_a_queued_run_is_not_cancelled(self, alice, config):
        row = _seed(config, "alice", "morning")
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt="p", user_id="alice", source_type="briefing",
                                     briefing_name="morning")
        assert (await alice.delete(f"{SCHEDULE}/{row.id}")).status_code == 200
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, task_id).status == "pending"

    async def test_its_last_edition_is_not_quoted_to_a_new_one(self, alice, config):
        """The digest is keyed by name, so a new briefing would inherit it (#1416)."""
        row = _seed(config, "alice", "morning")
        for owner, name in (("alice", "morning"), ("alice", "evening"), ("bob", "morning")):
            _digest(config, owner, name, "old news")
        assert (await alice.delete(f"{SCHEDULE}/{row.id}")).status_code == 200
        assert _digest(config, "alice", "morning") is None
        assert _digest(config, "alice", "evening") and _digest(config, "bob", "morning")


@pytest.mark.asyncio
class TestContentOnlyDelete:
    async def test_the_last_edition_goes_with_the_blocks(self, alice, config):
        _seed(config, "alice", "old", schedule=False)
        _digest(config, "alice", "old", "old news")
        response = await alice.delete(CONTENT + "/blocks", params={"briefing_name": "old"})
        assert response.status_code == 200, response.text
        assert _digest(config, "alice", "old") is None

    async def test_a_leftover_is_listed_until_the_user_deletes_it(self, alice, config):
        _seed(config, "alice", "old", schedule=False)
        _seed(config, "bob", "old", schedule=False)
        assert await _names(alice) == {"old"}
        response = await alice.delete(CONTENT + "/blocks", params={"briefing_name": "old"})
        assert response.status_code == 200, response.text
        assert await _names(alice) == set()
        assert _blocks(config, "bob", "old") == ["bob old"]
        assert (await alice.get(CONTENT + "/archive")).json()["total"] == 1

    async def test_a_scheduled_briefing_is_refused(self, alice, config):
        _seed(config, "alice", "morning")
        response = await alice.delete(CONTENT + "/blocks", params={"briefing_name": "morning"})
        assert response.status_code == 409
        assert _blocks(config, "alice", "morning") == ["alice morning"]

    async def test_an_unknown_name_is_404(self, alice, config):
        _seed(config, "alice", "old", schedule=False)
        response = await alice.delete(CONTENT + "/blocks", params={"briefing_name": "gone"})
        assert response.status_code == 404
