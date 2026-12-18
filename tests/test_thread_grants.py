"""The per-thread outbound grant store (#1325 phase 2, `mail/thread_grants.py`).

A grant says Istota may mail one address on one thread without asking. These
tests hold the store's own rules: the upsert that renews a revoked grant, the
lapse clock, the touch that never revives, the thread listing, and the guard
that only the three human acts call `grant`.
"""

import ast
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from istota import db
from istota.config import load_config
from istota.config_mapper import collect_problems
from istota.mail import thread_grants

NOW = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
THREAD = "rm_thread_one"
OTHER_THREAD = "rm_thread_two"
VENDOR = "vendor@supplier.example"


@pytest.fixture
def config(make_config):
    cfg = make_config()
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as connection:
        yield connection


def _grant(conn, address=VENDOR, *, thread=THREAD, user="alice", source="own_send",
           task_id=7, at=NOW):
    thread_grants.grant(conn, user_id=user, thread_key=thread, address=address,
                        source=source, task_id=task_id, now=at)


def _row(conn, address=VENDOR, thread=THREAD, user="alice"):
    return conn.execute(
        "SELECT * FROM email_thread_grants WHERE user_id = ? AND thread_key = ? AND address = ?",
        (user, thread, address),
    ).fetchone()


class TestGrant:
    def test_a_grant_stores_the_folded_address_and_who_wrote_it(self, conn):
        _grant(conn, "Vendor Name <Vendor@Supplier.EXAMPLE>")
        row = _row(conn)
        assert row is not None
        assert (row["source"], row["task_id"], row["granted_at"]) == (
            "own_send", 7, "2026-12-18T12:00:00Z")
        assert row["last_used_at"] is None and row["revoked_at"] is None

    def test_a_fresh_act_renews_a_revoked_grant(self, config, conn):
        _grant(conn, at=NOW - timedelta(days=5))
        thread_grants.touch(conn, config, user_id="alice", thread_key=THREAD,
                            addresses=[VENDOR], now=NOW - timedelta(days=4))
        assert thread_grants.revoke(conn, user_id="alice", thread_key=THREAD, address=VENDOR)
        assert not thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                         address=VENDOR, now=NOW)

        _grant(conn, source="draft_release", task_id=9)

        rows = conn.execute("SELECT COUNT(*) FROM email_thread_grants").fetchone()[0]
        row = _row(conn)
        assert rows == 1
        assert (row["source"], row["task_id"], row["granted_at"]) == (
            "draft_release", 9, "2026-12-18T12:00:00Z")
        assert row["last_used_at"] is None and row["revoked_at"] is None
        assert thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                     address=VENDOR, now=NOW)

    def test_a_grant_renews_a_lapsed_one(self, config, conn):
        _grant(conn, at=NOW - timedelta(days=90))
        _grant(conn, source="inbound_admit")
        assert thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                     address=VENDOR, now=NOW)

    def test_an_unknown_source_is_refused_by_the_function_and_the_table(self, conn):
        with pytest.raises(ValueError):
            _grant(conn, source="mail_arrived")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO email_thread_grants (user_id, thread_key, address, source, granted_at) "
                "VALUES ('alice', ?, ?, 'mail_arrived', '2026-12-18T12:00:00Z')",
                (THREAD, VENDOR))

    @pytest.mark.parametrize("address", ["", "not an address", "Name Only <>"])
    def test_something_that_is_not_an_address_is_refused(self, conn, address):
        with pytest.raises(ValueError):
            _grant(conn, address)
        assert conn.execute("SELECT COUNT(*) FROM email_thread_grants").fetchone()[0] == 0

    def test_an_empty_thread_is_refused(self, conn):
        with pytest.raises(ValueError):
            _grant(conn, thread="")


class TestIsLive:
    @pytest.mark.parametrize("age_days, live", [(29, True), (30, True), (31, False)])
    def test_a_grant_lapses_after_the_idle_days(self, config, conn, age_days, live):
        assert config.email.thread_grant_idle_days == 30
        _grant(conn, at=NOW - timedelta(days=age_days))
        assert thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                     address=VENDOR, now=NOW) is live

    def test_zero_idle_days_never_lapses(self, config, conn):
        config.email.thread_grant_idle_days = 0
        _grant(conn, at=NOW - timedelta(days=3650))
        assert thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                     address=VENDOR, now=NOW)

    def test_a_send_moves_the_clock(self, config, conn):
        _grant(conn, at=NOW - timedelta(days=40))
        # Live when touched: 20 days after the grant, inside 30.
        thread_grants.touch(conn, config, user_id="alice", thread_key=THREAD,
                            addresses=[VENDOR], now=NOW - timedelta(days=20))
        assert thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                     address=VENDOR, now=NOW)

    def test_a_revoked_grant_is_not_live(self, config, conn):
        _grant(conn)
        thread_grants.revoke(conn, user_id="alice", thread_key=THREAD, address=VENDOR)
        assert not thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                         address=VENDOR, now=NOW)

    def test_a_grant_holds_for_its_own_thread_user_and_address_only(self, config, conn):
        _grant(conn)
        live = [
            thread_grants.is_live(conn, config, user_id=user, thread_key=thread,
                                  address=address, now=NOW)
            for user, thread, address in [
                ("alice", THREAD, "VENDOR@supplier.example"),
                ("alice", OTHER_THREAD, VENDOR),
                ("bob", THREAD, VENDOR),
                ("alice", THREAD, "colleague@supplier.example"),
                ("alice", THREAD, "not an address"),
            ]
        ]
        assert live == [True, False, False, False, False]


class TestTouch:
    def test_only_live_grants_are_refreshed(self, config, conn):
        _grant(conn, "live@x.example", at=NOW - timedelta(days=10))
        _grant(conn, "lapsed@x.example", at=NOW - timedelta(days=45))
        _grant(conn, "revoked@x.example", at=NOW - timedelta(days=10))
        thread_grants.revoke(conn, user_id="alice", thread_key=THREAD, address="revoked@x.example")

        thread_grants.touch(conn, config, user_id="alice", thread_key=THREAD, now=NOW,
                            addresses=["Live <LIVE@x.example>", "lapsed@x.example",
                                       "revoked@x.example", "nobody@x.example"])

        assert _row(conn, "live@x.example")["last_used_at"] == "2026-12-18T12:00:00Z"
        assert _row(conn, "lapsed@x.example")["last_used_at"] is None
        assert _row(conn, "revoked@x.example")["last_used_at"] is None
        assert not thread_grants.is_live(conn, config, user_id="alice", thread_key=THREAD,
                                         address="lapsed@x.example", now=NOW)
        assert _row(conn, "nobody@x.example") is None

    def test_a_touch_on_another_thread_changes_nothing(self, config, conn):
        _grant(conn)
        thread_grants.touch(conn, config, user_id="alice", thread_key=OTHER_THREAD,
                            addresses=[VENDOR], now=NOW)
        assert _row(conn)["last_used_at"] is None


class TestRevoke:
    def test_revoke_answers_whether_there_was_a_grant(self, conn):
        _grant(conn)
        assert thread_grants.revoke(conn, user_id="alice", thread_key=THREAD,
                                    address="Vendor@Supplier.example") is True
        assert _row(conn)["revoked_at"] is not None
        assert thread_grants.revoke(conn, user_id="alice", thread_key=THREAD,
                                    address=VENDOR) is False
        assert thread_grants.revoke(conn, user_id="alice", thread_key=THREAD,
                                    address="nobody@x.example") is False


class TestForThread:
    def test_the_thread_listing_says_which_grants_are_live(self, config, conn):
        _grant(conn, "a@x.example", at=NOW - timedelta(days=2))
        _grant(conn, "b@x.example", at=NOW - timedelta(days=40), source="draft_release")
        _grant(conn, "c@x.example", at=NOW - timedelta(days=1), source="inbound_admit")
        thread_grants.revoke(conn, user_id="alice", thread_key=THREAD, address="c@x.example")
        _grant(conn, "other@x.example", thread=OTHER_THREAD)
        _grant(conn, "bobs@x.example", user="bob")

        views = thread_grants.for_thread(conn, config, user_id="alice", thread_key=THREAD, now=NOW)

        assert [(v.address, v.source, v.live, v.revoked_at is not None) for v in views] == [
            ("b@x.example", "draft_release", False, False),
            ("a@x.example", "own_send", True, False),
            ("c@x.example", "inbound_admit", False, True),
        ]
        assert views[1].granted_at == "2026-12-16T12:00:00Z"
        assert views[1].last_used_at is None


class TestTheTable:
    def test_an_existing_database_gains_the_table(self, config):
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE email_thread_grants")
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            _grant(conn)
            assert _row(conn) is not None


class TestOwnSendRecords:
    def test_old_records_are_pruned_and_recent_ones_kept(self, conn):
        now = datetime.now(timezone.utc)
        thread_grants.record_own_send(conn, user_id="alice", task_id=1, message_id="<old@x>",
                                      address="v@x.example", now=now - timedelta(days=8))
        thread_grants.record_own_send(conn, user_id="alice", task_id=2, message_id="<new@x>",
                                      address="v@x.example", now=now)
        assert thread_grants.prune_own_sends(conn, now=now) == 1
        rows = conn.execute("SELECT message_id FROM email_own_sends").fetchall()
        assert [r["message_id"] for r in rows] == ["<new@x>"]

    def test_an_existing_table_gains_the_thread_column(self, config):
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE email_own_sends")
            conn.execute(
                "CREATE TABLE email_own_sends (id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, "
                "task_id INTEGER NOT NULL, message_id TEXT NOT NULL, address TEXT NOT NULL, "
                "sent_at TEXT NOT NULL, UNIQUE (task_id, message_id))")
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            thread_grants.record_own_send(conn, user_id="alice", task_id=1, message_id="<m@x>",
                                          address="v@x.example", thread_key="gmail:gmail:abc1")
            row = conn.execute("SELECT thread_key FROM email_own_sends").fetchone()
        assert row["thread_key"] == "gmail:gmail:abc1"


class TestTheConfigKey:
    def test_the_default_is_thirty_days(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text("[email]\n")
        assert load_config(path).email.thread_grant_idle_days == 30

    def test_zero_loads_as_never(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text("[email]\nthread_grant_idle_days = 0\n")
        assert load_config(path).email.thread_grant_idle_days == 0

    def test_a_negative_value_fails_the_load_naming_the_key(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text("[email]\nthread_grant_idle_days = -5\n")
        with pytest.raises(ValueError, match=r"\[email\] thread_grant_idle_days"):
            load_config(path)

    def test_a_value_that_is_not_a_number_keeps_the_default_and_says_so(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text('[email]\nthread_grant_idle_days = "soon"\n')
        with collect_problems() as problems:
            days = load_config(path).email.thread_grant_idle_days
        assert days == 30
        assert [(p["kind"], p["path"]) for p in problems] == [
            ("discarded", ("email", "thread_grant_idle_days"))]


# The guard below reads `src/istota` off disk, so testmon never selects it
# (AGENTS.md, "Still uncovered"). Name this file in any run that writes a grant.

SRC = Path(__file__).resolve().parents[1] / "src" / "istota"

#: The three human acts that grant, by module and enclosing function. `own_send`
#: has three: the bot box's deferred replay, its direct write when there is no
#: deferred directory, and the Gmail account's deferred replay. `draft_release`
#: has one function both release arms (bot box and Gmail) call. A new writer is
#: a deliberate edit here and in the spec.
GRANT_WRITERS = {
    ("mail/drafts.py", "_grant_released_draft"),
    ("transport/email/threads.py", "_admit_approved_mail"),
    ("scheduler_deferred.py", "_process_deferred_sent_emails"),
    ("scheduler_deferred.py", "_process_deferred_mail_grants"),
    ("skills/email/__init__.py", "_record_sent_email_direct"),
}


def grant_calls(source: str) -> list[tuple[int, str | None]]:
    """Each call to `thread_grants.grant`, or import of it, with its enclosing function.

    `thread_grants.grant(...)` by attribute, and `grant(...)` under whatever
    name a `from ...thread_grants import grant` bound it to. The import itself
    is reported too, so an alias cannot hide the call.
    """
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("thread_grants"):
            for alias in node.names:
                if alias.name == "grant":
                    names.add(alias.asname or alias.name)
    found: list[tuple[int, str | None]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "grant"
                    and isinstance(func.value, ast.Name) and func.value.id == "thread_grants"):
                found.append((node.lineno, function))
            elif isinstance(func, ast.Name) and func.id in names:
                found.append((node.lineno, function))
        elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("thread_grants"):
            if any(alias.name == "grant" for alias in node.names):
                found.append((node.lineno, function))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


class TestTheWriters:
    def test_only_the_three_writers_grant(self):
        offences, seen = [], set()
        for path in sorted(SRC.rglob("*.py")):
            rel = path.relative_to(SRC).as_posix()
            if rel == "mail/thread_grants.py":
                continue
            for line, function in grant_calls(path.read_text(encoding="utf-8")):
                if (rel, function) in GRANT_WRITERS:
                    seen.add((rel, function))
                else:
                    offences.append(f"{rel}:{line} in {function}")
        assert offences == [], (
            "a grant is written only by a human act on the thread (own_send, "
            "draft_release, inbound_admit):\n" + "\n".join(offences)
        )
        # Each listed writer still writes, so the list cannot go stale.
        assert seen == GRANT_WRITERS

    def test_the_walker_sees_each_spelling(self):
        """The control: a walker that finds nothing would pass the guard above."""
        source = (
            "from istota.mail import thread_grants\n"
            "from istota.mail.thread_grants import grant as g\n"
            "def mirror(conn):\n"
            "    thread_grants.grant(conn)\n"
            "    g(conn)\n"
            "def other(conn):\n"
            "    broker.grant(conn)\n"
            "    thread_grants.grantable(conn)\n"
        )
        assert grant_calls(source) == [(2, None), (4, "mirror"), (5, "mirror")]
