"""The secret-link token store: digests only, a read-only peek, one spend."""

from __future__ import annotations

import hashlib
import sqlite3
import textwrap
from concurrent.futures import ThreadPoolExecutor

import pytest

from istota import db
from istota.config import Config, load_config
from istota.config_mapper import collect_problems
from istota.webui import auth
from istota.webui import secret_links
from istota.webui.secret_links import SecretLinkError


def _issue(conn, *, user="alice", name="acme-login", intent="credential", params=None, ttl=900):
    if params is None:
        params = {"name": name, "url": "https://acme.com", "username": False}
    return secret_links.issue(
        conn, user_id=user, intent=intent, params=params,
        task_id=7, room_token="room-abc", ttl_seconds=ttl,
    )


def _issued(db_path, **kwargs):
    with db.get_db(db_path) as conn:
        return _issue(conn, **kwargs)


def _row(db_path, link_id):
    with db.get_db(db_path) as conn:
        return tuple(conn.execute("SELECT * FROM secret_links WHERE id=?", (link_id,)).fetchone())


def _age(db_path, link_id, *, column="expires_at", seconds):
    with db.get_db(db_path) as conn:
        conn.execute(
            f"UPDATE secret_links SET {column}=? WHERE id=?",
            (auth._timestamp(-seconds), link_id),
        )


class TestIssue:
    def test_only_the_digest_is_stored(self, db_path):
        token, link = _issued(db_path)
        with db.get_db(db_path) as conn:
            row = conn.execute("SELECT * FROM secret_links WHERE id=?", (link.id,)).fetchone()
        assert row["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
        assert all(token not in str(value) for value in tuple(row))
        assert len(token) >= 40

    def test_the_link_describes_the_row(self, db_path):
        _token, link = _issued(db_path)
        assert (link.user_id, link.intent, link.task_id, link.room_token) == (
            "alice", "credential", 7, "room-abc")
        assert link.params == {"name": "acme-login", "url": "https://acme.com", "username": False}
        assert link.expires_at > auth._timestamp()

    def test_tokens_differ(self, db_path):
        first, _ = _issued(db_path, name="one")
        second, _ = _issued(db_path, name="two")
        assert first != second

    @pytest.mark.parametrize("kwargs", [
        {"intent": "settings"},
        {"params": ["not", "a", "dict"]},
        {"params": {"url": "https://acme.com"}},
        {"user": ""},
        {"ttl": 0},
    ])
    def test_a_bad_request_is_invalid_and_writes_nothing(self, db_path, kwargs):
        with pytest.raises(SecretLinkError) as raised:
            _issued(db_path, **kwargs)
        assert raised.value.reason == "invalid"
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT count(*) FROM secret_links").fetchone()[0] == 0

    def test_the_table_refuses_an_unknown_intent_itself(self, db_path):
        with db.get_db(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO secret_links (token_hash,user_id,intent,task_id,room_token,expires_at) "
                "VALUES ('h','alice','settings',1,'r','2099-01-01')")

    def test_google_connect_takes_empty_params(self, db_path):
        token, link = _issued(db_path, intent="google_connect", params={})
        assert secret_links.peek(db_path, token) == link


class TestSupersede:
    def test_a_new_link_for_the_same_name_spends_the_old_one(self, db_path):
        old_token, old = _issued(db_path)
        new_token, new = _issued(db_path)
        assert secret_links.peek(db_path, old_token) is None
        assert secret_links.peek(db_path, new_token) == new
        with db.get_db(db_path) as conn:
            row = conn.execute("SELECT used_at, outcome FROM secret_links WHERE id=?", (old.id,)).fetchone()
        assert row["used_at"] is not None and row["outcome"] == "superseded"

    def test_another_name_or_user_is_left_alone(self, db_path):
        kept_token, _ = _issued(db_path, name="acme-login")
        bobs_token, _ = _issued(db_path, user="bob", name="acme-login")
        _issued(db_path, name="other-login")
        _issued(db_path, intent="google_connect", params={})
        assert secret_links.peek(db_path, kept_token) is not None
        assert secret_links.peek(db_path, bobs_token) is not None


class TestTheLiveCap:
    def test_a_sixth_live_link_is_refused(self, db_path):
        for n in range(secret_links.MAX_LIVE_PER_USER):
            _issued(db_path, name=f"name-{n}")
        with pytest.raises(SecretLinkError) as raised:
            _issued(db_path, name="one-too-many")
        assert raised.value.reason == "too_many_links"
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT count(*) FROM secret_links").fetchone()[0] == 5
        # Another user has a cap of their own.
        _issued(db_path, user="bob", name="one-too-many")

    def test_reissuing_a_live_name_at_the_cap_supersedes_rather_than_refuses(self, db_path):
        tokens = [_issued(db_path, name=f"name-{n}")[0] for n in range(5)]
        fresh, _ = _issued(db_path, name="name-0")
        assert secret_links.peek(db_path, tokens[0]) is None
        assert secret_links.peek(db_path, fresh) is not None

    def test_expired_and_spent_links_do_not_count(self, db_path):
        links = [_issued(db_path, name=f"name-{n}")[1] for n in range(5)]
        _age(db_path, links[0].id, seconds=1)
        with db.get_db(db_path) as conn:
            assert secret_links.spend(conn, links[1].id, "stored")
            _issue(conn, name="after-expiry")
            _issue(conn, name="after-spend")


class TestPeek:
    def test_peek_is_read_only(self, db_path):
        token, link = _issued(db_path)
        before = _row(db_path, link.id)
        with db.get_db(db_path) as conn:
            changes = conn.total_changes
        for _ in range(20):
            assert secret_links.peek(db_path, token) == link
        assert _row(db_path, link.id) == before
        with db.get_db(db_path) as conn:
            assert conn.total_changes == changes

    @pytest.mark.parametrize("token", ["", "nope", "x" * 300, "café", None, 5])
    def test_unknown_or_malformed_tokens_peek_as_none(self, db_path, token):
        _issued(db_path)
        assert secret_links.peek(db_path, token) is None

    def test_an_expired_link_does_not_peek(self, db_path):
        token, link = _issued(db_path)
        _age(db_path, link.id, seconds=1)
        assert secret_links.peek(db_path, token) is None
        with db.get_db(db_path) as conn:
            assert secret_links.live_for_update(conn, token) is None


class TestSpend:
    def test_spend_succeeds_once(self, db_path):
        token, link = _issued(db_path)
        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            assert secret_links.live_for_update(conn, token) == link
            assert secret_links.spend(conn, link.id, "stored") is True
            assert secret_links.spend(conn, link.id, "cancelled") is False
        with db.get_db(db_path) as conn:
            row = conn.execute("SELECT used_at, outcome FROM secret_links WHERE id=?", (link.id,)).fetchone()
            assert row["used_at"] is not None and row["outcome"] == "stored"
            assert secret_links.live_for_update(conn, token) is None
        assert secret_links.peek(db_path, token) is None

    def test_an_unknown_outcome_is_refused(self, db_path):
        token, link = _issued(db_path)
        with db.get_db(db_path) as conn, pytest.raises(ValueError):
            secret_links.spend(conn, link.id, "whatever")
        assert secret_links.peek(db_path, token) == link

    def test_two_connections_racing_store_once(self, db_path):
        token, link = _issued(db_path)
        results = []
        for _ in range(2):
            with db.get_db(db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                found = secret_links.live_for_update(conn, token)
                results.append(found is not None and secret_links.spend(conn, found.id, "stored"))
        assert results == [True, False]


class TestFinishConsent:
    """A Google link is spent `consent_started`, and only the callback that
    stored the token moves it to `connected` (#1000)."""

    def _started(self, db_path):
        _token, link = _issued(db_path, intent="google_connect", params={})
        with db.get_db(db_path) as conn:
            assert secret_links.spend(conn, link.id, "consent_started") is True
        return link

    def test_a_started_consent_finishes_once(self, db_path):
        link = self._started(db_path)
        with db.get_db(db_path) as conn:
            assert secret_links.finish_consent(conn, link.id) is True
            assert secret_links.finish_consent(conn, link.id) is False
            assert secret_links.spent_link(conn, link.id)[1] == "connected"

    @pytest.mark.parametrize("outcome", ["cancelled", "failed", "stored"])
    def test_any_other_spend_does_not_finish(self, db_path, outcome):
        _token, link = _issued(db_path, intent="google_connect", params={})
        with db.get_db(db_path) as conn:
            secret_links.spend(conn, link.id, outcome)
            assert secret_links.finish_consent(conn, link.id) is False
            assert secret_links.spent_link(conn, link.id)[1] == outcome

    def test_a_live_link_does_not_finish(self, db_path):
        _token, link = _issued(db_path, intent="google_connect", params={})
        with db.get_db(db_path) as conn:
            assert secret_links.finish_consent(conn, link.id) is False
            assert conn.execute("SELECT used_at FROM secret_links WHERE id=?",
                                (link.id,)).fetchone()[0] is None


# The table as it stood before #1000, with no `consent_started` outcome.
_PRE_CONSENT_STARTED = """CREATE TABLE secret_links (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    intent TEXT NOT NULL CHECK (intent IN ('credential', 'google_connect')),
    params TEXT NOT NULL DEFAULT '{}',
    task_id INTEGER NOT NULL,
    room_token TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT,
    outcome TEXT CHECK (outcome IN ('stored', 'cancelled', 'failed', 'superseded', 'connected')),
    failures INTEGER NOT NULL DEFAULT 0
)"""


def _table_shape(conn):
    import re

    out = []
    for kind, name, sql in conn.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name='secret_links' "
            "AND sql IS NOT NULL ORDER BY type, name"):
        sql = re.sub(r"--[^\n]*", "", sql).replace('"', "").replace(" IF NOT EXISTS", "")
        sql = sql.replace("secret_links_rebuild", "secret_links")
        out.append((kind, name, re.sub(r"\s+", " ", sql).replace("( ", "(").replace(" )", ")").strip()))
    return out


class TestTheConsentStartedMigration:
    def _old(self, tmp_path):
        old = tmp_path / "pre-1000.db"
        db.init_db(old)
        conn = sqlite3.connect(old)
        try:
            conn.execute("DROP TABLE secret_links")
            conn.execute(_PRE_CONSENT_STARTED)
            conn.execute("CREATE INDEX idx_secret_links_user ON secret_links(user_id, used_at, expires_at)")
            conn.execute(
                "INSERT INTO secret_links (id, token_hash, user_id, intent, task_id, room_token, "
                "expires_at, used_at, outcome) VALUES (3, 'digest', 'alice', 'google_connect', 7, "
                "'room-abc', '2026-11-28T00:15:00Z', '2026-11-28T00:01:00Z', 'connected')")
            conn.commit()
        finally:
            conn.close()
        return old

    def test_an_upgraded_table_matches_a_fresh_one_and_keeps_its_rows(self, tmp_path, db_path):
        old = self._old(tmp_path)
        db.init_db(old)
        db.init_db(old)
        with db.get_db(db_path) as fresh, db.get_db(old) as upgraded:
            assert _table_shape(upgraded) == _table_shape(fresh)
            row = upgraded.execute("SELECT * FROM secret_links WHERE id=3").fetchone()
            assert (row["token_hash"], row["room_token"], row["outcome"]) == (
                "digest", "room-abc", "connected")
            upgraded.execute("UPDATE secret_links SET outcome='consent_started' WHERE id=3")
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("UPDATE secret_links SET outcome='anything' WHERE id=3")


# The table as it stood before #1316, with no `draft_review` intent and no
# `sent` or `discarded` outcome.
_PRE_DRAFT_REVIEW = _PRE_CONSENT_STARTED.replace(
    "'superseded', 'connected'", "'superseded', 'consent_started', 'connected'")


class TestTheDraftReviewMigration:
    def _old(self, tmp_path):
        old = tmp_path / "pre-1316.db"
        db.init_db(old)
        conn = sqlite3.connect(old)
        try:
            conn.execute("DROP TABLE secret_links")
            conn.execute(_PRE_DRAFT_REVIEW)
            conn.execute("CREATE INDEX idx_secret_links_user ON secret_links(user_id, used_at, expires_at)")
            conn.executemany(
                "INSERT INTO secret_links (id, token_hash, user_id, intent, params, task_id, room_token, "
                "expires_at, used_at, outcome, failures) VALUES (?, ?, 'alice', ?, ?, 7, 'room-abc', "
                "'2026-12-18 00:15:00.000000', ?, ?, ?)",
                [(4, "credential-digest", "credential", '{"name": "acme"}', None, None, 2),
                 (5, "google-digest", "google_connect", "{}", "2026-12-18 00:01:00.000000",
                  "consent_started", 0)])
            conn.commit()
        finally:
            conn.close()
        return old

    def test_an_upgraded_table_matches_a_fresh_one_and_keeps_every_row(self, tmp_path, db_path):
        old = self._old(tmp_path)
        with db.get_db(old) as conn:
            before = [tuple(r) for r in conn.execute("SELECT * FROM secret_links ORDER BY id")]
        db.init_db(old)
        db.init_db(old)
        with db.get_db(db_path) as fresh, db.get_db(old) as upgraded:
            assert _table_shape(upgraded) == _table_shape(fresh)
            assert [tuple(r) for r in upgraded.execute("SELECT * FROM secret_links ORDER BY id")] == before
            upgraded.execute(
                "INSERT INTO secret_links (token_hash, user_id, intent, params, task_id, room_token, "
                "expires_at) VALUES ('draft-digest', 'alice', 'draft_review', '{\"draft_id\": 1}', 7, "
                "'room-abc', '2099-01-01 00:00:00.000000')")
            upgraded.execute("UPDATE secret_links SET outcome='sent' WHERE id=4")
            upgraded.execute("UPDATE secret_links SET outcome='discarded' WHERE id=5")
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("UPDATE secret_links SET outcome='anything' WHERE id=4")


# The table as it stood before #1336's link, with no `job_approval` intent and no
# `approved` or `denied` outcome.
_PRE_JOB_APPROVAL = _PRE_DRAFT_REVIEW.replace(
    "'google_connect')", "'google_connect', 'draft_review')").replace(
    "'connected')", "'connected', 'sent', 'discarded')")


def _older_table(tmp_path, ddl, name):
    old = tmp_path / f"{name}.db"
    db.init_db(old)
    conn = sqlite3.connect(old)
    try:
        conn.execute("DROP TABLE secret_links")
        conn.execute(ddl)
        conn.execute("CREATE INDEX idx_secret_links_user ON secret_links(user_id, used_at, expires_at)")
        conn.executemany(
            "INSERT INTO secret_links (id, token_hash, user_id, intent, params, task_id, room_token, "
            "expires_at, used_at, outcome, failures) VALUES (?, ?, 'alice', ?, ?, 7, 'room-abc', "
            "'2026-12-18 00:15:00.000000', ?, ?, ?)",
            [(4, "credential-digest", "credential", '{"name": "acme"}', None, None, 2),
             (5, "google-digest", "google_connect", "{}", "2026-12-18 00:01:00.000000",
              "connected", 0)])
        conn.commit()
    finally:
        conn.close()
    return old


class TestTheJobApprovalMigration:
    """One pass, from every shape the rebuild has handled, to the table that admits
    `job_approval` and its `approved` and `denied` outcomes."""

    @pytest.mark.parametrize("ddl", [_PRE_CONSENT_STARTED, _PRE_DRAFT_REVIEW, _PRE_JOB_APPROVAL],
                             ids=["pre-1000", "pre-1316", "pre-1336"])
    def test_every_older_shape_upgrades_to_a_fresh_table_and_keeps_its_rows(self, tmp_path, db_path, ddl):
        old = _older_table(tmp_path, ddl, "older")
        with db.get_db(old) as conn:
            before = [tuple(r) for r in conn.execute("SELECT * FROM secret_links ORDER BY id")]
        db.init_db(old)
        with db.get_db(old) as conn:
            first = conn.execute("SELECT sql FROM sqlite_master WHERE name='secret_links'").fetchone()[0]
        db.init_db(old)
        with db.get_db(db_path) as fresh, db.get_db(old) as upgraded:
            assert upgraded.execute(
                "SELECT sql FROM sqlite_master WHERE name='secret_links'").fetchone()[0] == first
            assert _table_shape(upgraded) == _table_shape(fresh)
            assert [tuple(r) for r in upgraded.execute("SELECT * FROM secret_links ORDER BY id")] == before
            upgraded.execute(
                "INSERT INTO secret_links (token_hash, user_id, intent, params, task_id, room_token, "
                "expires_at) VALUES ('job-digest', 'alice', 'job_approval', "
                "'{\"subject\": \"cron:probe\"}', 7, 'room-abc', '2099-01-01 00:00:00.000000')")
            upgraded.execute("UPDATE secret_links SET outcome='approved' WHERE id=4")
            upgraded.execute("UPDATE secret_links SET outcome='denied' WHERE id=5")
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("UPDATE secret_links SET outcome='anything' WHERE id=4")
            with pytest.raises(sqlite3.IntegrityError):
                upgraded.execute("UPDATE secret_links SET intent='anything' WHERE id=4")

    def test_a_failed_rebuild_leaves_the_old_table_whole(self, tmp_path, monkeypatch):
        old = _older_table(tmp_path, _PRE_JOB_APPROVAL, "pre-1336")
        with db.get_db(old) as conn:
            before_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='secret_links'").fetchone()[0]
            before = [tuple(r) for r in conn.execute("SELECT * FROM secret_links ORDER BY id")]
        # A rebuilt table missing a column the copy names fails after the create.
        broken = db._SECRET_LINKS_DDL.replace("failures INTEGER", "spare INTEGER")
        assert broken != db._SECRET_LINKS_DDL
        monkeypatch.setattr(db, "_SECRET_LINKS_DDL", broken)
        conn = sqlite3.connect(old)
        try:
            db._migrate_secret_links_checks(conn)
        finally:
            conn.close()
        with db.get_db(old) as conn:
            assert conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='secret_links'").fetchone()[0] == before_sql
            assert [tuple(r) for r in conn.execute("SELECT * FROM secret_links ORDER BY id")] == before
            assert conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE name='secret_links_rebuild'").fetchone()[0] == 0


# The table as it stood before relics, with no `relic_device` or `relic_share`
# intent and no `allowed` or `shared` outcome.
_PRE_RELICS = _PRE_JOB_APPROVAL.replace(
    "'draft_review')", "'draft_review', 'job_approval')").replace(
    "'discarded')", "'discarded', 'approved', 'denied')")


class TestTheRelicMigration:
    """One rebuild admits both relic intents, so a live link outlives the upgrade once."""

    def test_every_older_shape_admits_both_intents_and_keeps_its_rows(self, tmp_path, db_path):
        for index, ddl in enumerate((_PRE_CONSENT_STARTED, _PRE_DRAFT_REVIEW, _PRE_JOB_APPROVAL, _PRE_RELICS)):
            old = _older_table(tmp_path, ddl, f"older-{index}")
            with db.get_db(old) as conn:
                before = [tuple(r) for r in conn.execute("SELECT * FROM secret_links ORDER BY id")]
            db.init_db(old)
            with db.get_db(db_path) as fresh, db.get_db(old) as upgraded:
                assert _table_shape(upgraded) == _table_shape(fresh)
                assert [tuple(r) for r in upgraded.execute("SELECT * FROM secret_links ORDER BY id")] == before
                for number, intent in enumerate(("relic_device", "relic_share")):
                    upgraded.execute(
                        "INSERT INTO secret_links (token_hash, user_id, intent, task_id, room_token, expires_at) "
                        "VALUES (?, 'alice', ?, 7, 'room-abc', '2099-01-01 00:00:00.000000')",
                        (f"relic-{number}", intent))
                upgraded.execute("UPDATE secret_links SET outcome='allowed' WHERE token_hash='relic-0'")
                upgraded.execute("UPDATE secret_links SET outcome='shared' WHERE token_hash='relic-1'")
                with pytest.raises(sqlite3.IntegrityError):
                    upgraded.execute("UPDATE secret_links SET outcome='anything'")

    def test_a_link_sent_before_the_upgrade_still_opens(self, tmp_path):
        old = _older_table(tmp_path, _PRE_RELICS, "live-link")
        token, link = _issued(old)
        db.init_db(old)
        assert secret_links.peek(old, token) == link

    def test_a_process_that_waited_for_the_rebuild_does_not_do_it_again(self, tmp_path):
        """Another process may finish the rebuild between this one's look and its lock."""
        old = _older_table(tmp_path, _PRE_RELICS, "two-starters")
        ran = []

        class Overtaken:
            """A connection whose write lock comes only after a rival's whole rebuild."""

            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql == "BEGIN IMMEDIATE":
                    with sqlite3.connect(old) as rival:
                        db._migrate_secret_links_checks(rival)
                        rival.execute("INSERT INTO secret_links (token_hash, user_id, intent, task_id, room_token, "
                                      "expires_at) VALUES ('new', 'alice', 'relic_device', 7, 'r', '2099-01-01')")
                ran.append(sql)
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        conn = sqlite3.connect(old)
        try:
            db._migrate_secret_links_checks(Overtaken(conn))
            assert not conn.in_transaction
            assert conn.execute("SELECT count(*) FROM secret_links").fetchone()[0] == 3
        finally:
            conn.close()
        assert "BEGIN IMMEDIATE" in ran
        assert not [sql for sql in ran if sql.startswith(("CREATE", "DROP", "ALTER"))]

    def test_processes_started_together_lose_nothing(self, tmp_path):
        old = _older_table(tmp_path, _PRE_RELICS, "together")
        with ThreadPoolExecutor(4) as pool:
            for done in [pool.submit(db.init_db, old) for _ in range(4)]:
                done.result()
        with db.get_db(old) as conn:
            assert "'relic_share'" in conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='secret_links'").fetchone()[0]
            assert [r[0] for r in conn.execute("SELECT id FROM secret_links ORDER BY id")] == [4, 5]


class TestRelicDeviceLinks:
    RELIC = "0123456789abcdef"

    @pytest.mark.parametrize("params", [
        {}, {"relic_id": ""}, {"relic_id": 7}, {"relic_id": "../secret"}, {"relic_id": "0123456789ABCDEF"},
    ])
    def test_it_names_one_relic(self, db_path, params):
        with pytest.raises(SecretLinkError) as raised:
            _issued(db_path, intent="relic_device", params=params)
        assert raised.value.reason == "invalid"

    def test_a_new_link_to_the_same_relic_spends_the_old_one(self, db_path):
        old, link = _issued(db_path, intent="relic_device", params={"relic_id": self.RELIC})
        other, _ = _issued(db_path, intent="relic_device", params={"relic_id": "f" * 16})
        new, _ = _issued(db_path, intent="relic_device", params={"relic_id": self.RELIC})
        assert secret_links.peek(db_path, old) is None
        assert secret_links.peek(db_path, other) and secret_links.peek(db_path, new)
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT outcome FROM secret_links WHERE id=?", (link.id,)).fetchone()[0] == "superseded"

    def test_it_counts_toward_the_live_cap(self, db_path):
        for n in range(secret_links.MAX_LIVE_PER_USER):
            _issued(db_path, name=f"name-{n}")
        with pytest.raises(SecretLinkError) as raised:
            _issued(db_path, intent="relic_device", params={"relic_id": self.RELIC})
        assert raised.value.reason == "too_many_links"

    def test_it_is_spent_allowed_and_carries_a_caution(self, db_path):
        token, link = _issued(db_path, intent="relic_device", params={"relic_id": self.RELIC})
        assert "page" in secret_links.caution(link)
        with db.get_db(db_path) as conn:
            assert secret_links.spend(conn, link.id, "allowed")
            assert secret_links.spent_link(conn, link.id)[1] == "allowed"
        assert secret_links.peek(db_path, token) is None

    def test_a_link_to_share_names_one_version(self, db_path):
        with pytest.raises(SecretLinkError):
            _issued(db_path, intent="relic_share", params={"relic_id": self.RELIC})

    @pytest.mark.parametrize("readers", [
        None, [], {}, "bob", ["bob"], [["user"]], [["user", ""]], [["user", 7]], [["room", "x"]],
        [["user", "bob", "x"]], [["user", "bob"], None], [["user", f"u{n}"] for n in range(51)],
    ])
    def test_the_people_it_names_are_a_list_of_kind_and_name(self, db_path, readers):
        """An empty list would read as the public link does, which names nobody."""
        params = {"relic_id": self.RELIC, "digest": "0" * 64}
        with pytest.raises(SecretLinkError):
            _issued(db_path, intent="relic_share", params={**params, "readers": readers})
        token, _link = _issued(db_path, intent="relic_share",
                               params={**params, "readers": [["user", "bob"], ["group", "family"]]})
        assert secret_links.peek(db_path, token).params["readers"] == [["user", "bob"], ["group", "family"]]


class TestRecordFailure:
    def test_failures_count_and_the_fifth_spends(self, db_path):
        token, link = _issued(db_path)
        with db.get_db(db_path) as conn:
            counts = [secret_links.record_failure(conn, link.id) for _ in range(4)]
        assert counts == [1, 2, 3, 4]
        assert secret_links.peek(db_path, token) is not None
        with db.get_db(db_path) as conn:
            assert secret_links.record_failure(conn, link.id) == secret_links.MAX_FAILURES
            row = conn.execute("SELECT used_at, outcome FROM secret_links WHERE id=?", (link.id,)).fetchone()
        assert row["used_at"] is not None and row["outcome"] == "failed"
        assert secret_links.peek(db_path, token) is None

    def test_a_spent_link_counts_nothing(self, db_path):
        _token, link = _issued(db_path)
        with db.get_db(db_path) as conn:
            secret_links.spend(conn, link.id, "cancelled")
            assert secret_links.record_failure(conn, link.id) == 0
            assert conn.execute("SELECT failures FROM secret_links WHERE id=?", (link.id,)).fetchone()[0] == 0


class TestPrune:
    def test_only_rows_past_the_window_go(self, db_path):
        _live_token, live = _issued(db_path, name="live")
        _a, expired_recently = _issued(db_path, name="recent")
        _b, expired_long_ago = _issued(db_path, name="old")
        _c, spent_long_ago = _issued(db_path, name="spent")
        _age(db_path, expired_recently.id, seconds=86400)
        _age(db_path, expired_long_ago.id, seconds=8 * 86400)
        with db.get_db(db_path) as conn:
            secret_links.spend(conn, spent_long_ago.id, "stored")
        _age(db_path, spent_long_ago.id, seconds=8 * 86400)
        assert secret_links.prune(db_path) == 2
        with db.get_db(db_path) as conn:
            left = {r[0] for r in conn.execute("SELECT id FROM secret_links")}
        assert left == {live.id, expired_recently.id}

    def test_the_window_is_a_parameter(self, db_path):
        _token, link = _issued(db_path)
        _age(db_path, link.id, seconds=2 * 86400)
        assert secret_links.prune(db_path, older_than_days=7) == 0
        assert secret_links.prune(db_path, older_than_days=1) == 1


class TestTheTtlSetting:
    def _load(self, tmp_path, body):
        path = tmp_path / "config.toml"
        path.write_text(textwrap.dedent(body))
        with collect_problems() as problems:
            config = load_config(path)
        return config, problems

    def test_the_default_is_fifteen_minutes(self):
        assert Config().secret_links.ttl_seconds == 900

    def test_a_value_in_range_loads(self, tmp_path):
        config, problems = self._load(tmp_path, "[secret_links]\nttl_seconds = 1800\n")
        assert config.secret_links.ttl_seconds == 1800
        assert not [p for p in problems if p["path"][:1] == ("secret_links",)]

    @pytest.mark.parametrize("raw, expected", [(30, 60), (7200, 3600)])
    def test_a_value_out_of_range_is_clamped_with_a_problem(self, tmp_path, raw, expected):
        config, problems = self._load(tmp_path, f"[secret_links]\nttl_seconds = {raw}\n")
        assert config.secret_links.ttl_seconds == expected
        assert [p["kind"] for p in problems if p["path"] == ("secret_links", "ttl_seconds")] == ["discarded"]

    def test_a_job_link_lasts_a_day_by_default(self):
        assert Config().secret_links.job_link_ttl_seconds == 86400

    @pytest.mark.parametrize("raw, expected", [(30, 300), (900000, 172800)])
    def test_a_job_link_ttl_out_of_range_is_clamped(self, tmp_path, raw, expected):
        config, problems = self._load(tmp_path, f"[secret_links]\njob_link_ttl_seconds = {raw}\n")
        assert config.secret_links.job_link_ttl_seconds == expected
        assert [p["kind"] for p in problems
                if p["path"] == ("secret_links", "job_link_ttl_seconds")] == ["discarded"]


class TestTheCaution:
    def _link(self, intent, clean=False):
        return secret_links.SecretLink(id=1, user_id="alice", intent=intent, params={"clean": clean},
                                       task_id=7, room_token="room-abc", expires_at="")

    @pytest.mark.parametrize("intent, ask", [
        ("credential", "Only continue if you asked to give me a password."),
        ("google_connect", "Only continue if you want to connect your own Google account."),
    ])
    def test_english_with_no_renderer(self, intent, ask):
        assert secret_links.caution(self._link(intent)) == (
            f"This link was requested partway through other work. {ask}")

    def test_both_sentences_go_through_the_renderer(self):
        seen = []

        def r(template_id, **values):
            seen.append(template_id)
            return f"<{template_id}>"

        assert secret_links.caution(self._link("credential"), r=r) == (
            "<link.caution.lead> <link.caution.credential>")
        assert seen == ["link.caution.lead", "link.caution.credential"]

    def test_a_clean_link_and_a_daemon_link_have_none_in_any_language(self):
        r = lambda *a, **k: pytest.fail("rendered")  # noqa: E731
        assert secret_links.caution(self._link("credential", clean=True), r=r) is None
        assert secret_links.caution(self._link("draft_review"), r=r) is None
        assert secret_links.caution(self._link("job_approval"), r=r) is None


SET_DIGEST = "a" * 64


def _job_link(db_path, *, user="alice", subject="cron:release-watch", set_digest=SET_DIGEST):
    return _issued(db_path, user=user, intent="job_approval",
                   params={"subject": subject, "set_digest": set_digest})


class TestTheJobApprovalIntent:
    """A scheduled job's declared requests, approved once from a link (#1336). The
    daemon's own link, like `draft_review`: one live link per job, outside the cap."""

    def test_it_issues_and_peeks(self, db_path):
        token, link = _job_link(db_path)
        assert link.intent == "job_approval"
        assert link.params == {"subject": "cron:release-watch", "set_digest": SET_DIGEST}
        assert secret_links.peek(db_path, token) == link

    @pytest.mark.parametrize("params", [
        {"set_digest": SET_DIGEST},
        {"subject": "cron:release-watch"},
        {"subject": "assignment:4", "set_digest": SET_DIGEST},
        {"subject": "cron:", "set_digest": SET_DIGEST},
        {"subject": "release-watch", "set_digest": SET_DIGEST},
        {"subject": 5, "set_digest": SET_DIGEST},
        {"subject": "cron:release-watch", "set_digest": "a" * 63},
        {"subject": "cron:release-watch", "set_digest": "A" * 64},
        {"subject": "cron:release-watch", "set_digest": "g" * 64},
        {"subject": "cron:release-watch", "set_digest": None},
    ])
    def test_bad_params_are_invalid_and_write_nothing(self, db_path, params):
        with pytest.raises(SecretLinkError) as raised:
            _issued(db_path, intent="job_approval", params=params)
        assert raised.value.reason == "invalid"
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT count(*) FROM secret_links").fetchone()[0] == 0

    def test_a_new_link_for_the_same_job_supersedes_the_live_one(self, db_path):
        old_token, old = _job_link(db_path)
        new_token, new = _job_link(db_path, set_digest="b" * 64)
        assert secret_links.peek(db_path, old_token) is None
        assert secret_links.peek(db_path, new_token) == new
        with db.get_db(db_path) as conn:
            assert secret_links.spent_link(conn, old.id)[1] == "superseded"

    def test_another_job_user_or_intent_is_left_alone(self, db_path):
        kept, _ = _job_link(db_path)
        bobs, _ = _job_link(db_path, user="bob")
        credential, _ = _issued(db_path)
        draft, _ = _issued(db_path, intent="draft_review", params={"draft_id": 1})
        _job_link(db_path, subject="cron:other")
        for token in (kept, bobs, credential, draft):
            assert secret_links.peek(db_path, token) is not None

    def test_it_neither_counts_toward_nor_is_limited_by_the_cap(self, db_path):
        for n in range(secret_links.MAX_LIVE_PER_USER):
            _job_link(db_path, subject=f"cron:job-{n}")
        _issued(db_path, name="still-allowed")
        for n in range(secret_links.MAX_LIVE_PER_USER - 1):
            _issued(db_path, name=f"name-{n}")
        _job_link(db_path, subject="cron:past-the-cap")

    @pytest.mark.parametrize("outcome", ["approved", "denied"])
    def test_it_is_spent_approved_or_denied(self, db_path, outcome):
        token, link = _job_link(db_path)
        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            assert secret_links.live_for_update(conn, token) == link
            assert secret_links.spend(conn, link.id, outcome) is True
        with db.get_db(db_path) as conn:
            assert secret_links.spent_link(conn, link.id)[1] == outcome


class TestLiveJobApproval:
    def _live(self, db_path, *, user="alice", subject="cron:release-watch"):
        with db.get_db(db_path) as conn:
            return secret_links.live_job_approval(conn, user_id=user, subject=subject)

    def test_it_finds_the_live_link_for_the_job(self, db_path):
        _token, link = _job_link(db_path)
        assert self._live(db_path) == link

    def test_the_newest_after_a_supersede(self, db_path):
        _job_link(db_path)
        _token, newer = _job_link(db_path, set_digest="c" * 64)
        assert self._live(db_path) == newer

    def test_none_for_another_job_or_user(self, db_path):
        _job_link(db_path)
        assert self._live(db_path, subject="cron:other") is None
        assert self._live(db_path, user="bob") is None

    def test_none_once_spent_or_expired(self, db_path):
        _token, link = _job_link(db_path)
        with db.get_db(db_path) as conn:
            secret_links.spend(conn, link.id, "approved")
        assert self._live(db_path) is None
        _token, link = _job_link(db_path)
        _age(db_path, link.id, seconds=1)
        assert self._live(db_path) is None

    def test_a_like_named_draft_link_is_not_one(self, db_path):
        _issued(db_path, intent="draft_review", params={"draft_id": 1})
        assert self._live(db_path) is None
