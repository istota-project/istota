"""A user's request that their own chats may reach a host: what may be filed, what
counts as the person's yes to it, how long it is kept, and what it leaves alone."""

from __future__ import annotations

import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from istota import confirmations, db, user_profiles
from istota.config import Config, NetworkConfig, SecurityConfig, SiteConfig, WebConfig
from istota.rooms import egress, network_requests
from istota.rooms.network_requests import RequestRefused

USER = "alice"
HOST = "api.example.com"


@pytest.fixture
def config(tmp_path):
    cfg = Config(
        db_path=tmp_path / "istota.db",
        admin_users={"Root", "carol", "never-signed-in"},
        site=SiteConfig(hostname="istota.example.org"),
        security=SecurityConfig(network=NetworkConfig(
            extra_hosts=["Open.example.com:443", "alt.example.com:8443"],
        )),
    )
    db.init_db(cfg.db_path)
    for user in (USER, "bob", "carol", "root"):
        user_profiles.ensure_profile(cfg.db_path, user)
    return cfg


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


@pytest.fixture
def notified(monkeypatch):
    """The calls the notifications hang on."""
    calls: list[tuple] = []
    monkeypatch.setattr(
        network_requests, "_tell_admins",
        lambda _conn, _config, request: calls.append(("tell", request["id"])),
    )
    monkeypatch.setattr(
        network_requests, "_close_for_admins",
        lambda _conn, request_id, *, by: calls.append(("close", request_id, by)),
    )
    return calls


def _create(conn, config, host=HOST, *, user=USER, reason="", via="web", task_id=None):
    return network_requests.create(conn, config, user, host, reason, via=via, task_id=task_id)


def _refused(conn, config, host=HOST, **kwargs) -> RequestRefused:
    with pytest.raises(RequestRefused) as caught:
        _create(conn, config, host, **kwargs)
    return caught.value


def _count(conn):
    return conn.execute("SELECT count(*) FROM network_requests").fetchone()[0]


def _settle(conn, request_id, status, *, decided="datetime('now')"):
    conn.execute(
        f"UPDATE network_requests SET status = ?, decided_by = 'carol', decided_at = {decided} "
        "WHERE id = ?", (status, request_id),
    )


class TestCreate:
    def test_a_request_is_stored_and_the_admins_are_told(self, conn, config, notified):
        row, new = _create(
            conn, config, " API.Example.com:443 ", reason="Read [your]\n`tasks`", via="chat", task_id=7)

        assert new is True
        assert row == network_requests.get(conn, row["id"])
        assert row["user_id"] == USER and row["host"] == HOST
        assert row["reason"] == "Read your tasks"
        assert (row["created_via"], row["task_id"], row["status"]) == ("chat", 7, "pending")
        assert row["created_at"].endswith("Z")
        assert (row["decided_by"], row["decided_at"], row["note"]) == (None, None, "")
        assert notified == [("tell", row["id"])]
        assert egress.grants_for(conn, USER, egress.CHAT_SUBJECT) == frozenset()

    def test_a_long_reason_is_cut_after_it_is_flattened(self, conn, config):
        row, _ = _create(conn, config, reason="**" * 50 + "x" * 400)
        assert row["reason"] == "x" * network_requests.MAX_REASON_CHARS

    def test_a_repeat_returns_the_waiting_one_and_tells_nobody(self, conn, config, notified):
        first, _ = _create(conn, config, reason="the first")
        again, new = _create(conn, config, HOST.upper(), reason="the second")
        assert new is False
        assert again == first
        assert notified == [("tell", first["id"])]

    def test_another_user_and_a_denied_host_get_a_request_of_their_own(self, conn, config):
        first, _ = _create(conn, config)
        assert _create(conn, config, user="bob")[1] is True
        _settle(conn, first["id"], "denied")
        again, new = _create(conn, config)
        assert new is True and again["id"] != first["id"]

    @pytest.mark.parametrize("host,reason", [
        ("", "invalid_host"),
        ("https://api.example.com", "invalid_host"),
        ("api.example.com/v1", "invalid_host"),
        ("*.example.com", "invalid_host"),
        ("192.0.2.4", "invalid_host"),
        ("api.example.com:8443", "not_a_public_host"),
        ("192.0.2.4:443", "not_a_public_host"),
        ("skill:browse", "not_a_public_host"),
        ("istota.example.org", "own_host"),
        ("open.example.com", "already_allowed"),
    ])
    def test_a_host_nobody_can_ask_for(self, conn, config, notified, host, reason):
        refusal = _refused(conn, config, host)
        assert refusal.reason == reason
        assert refusal.reason in network_requests.REASONS
        assert str(refusal)
        assert _count(conn) == 0 and notified == []

    def test_an_unreadable_host_is_refused_in_the_parsers_words(self, conn, config):
        with pytest.raises(egress.EntryRefused) as parser:
            egress.parse_entry("*.example.com")
        assert str(_refused(conn, config, "*.example.com")) == str(parser.value)

    def test_a_host_the_operator_opened_on_another_port_can_be_asked_for(self, conn, config):
        assert _create(conn, config, "alt.example.com")[1] is True

    def test_an_approved_host_is_already_allowed_for_its_own_user_alone(self, conn, config):
        egress.approve_chat_host(conn, USER, HOST)
        assert _refused(conn, config).reason == "already_allowed"
        assert _create(conn, config, user="bob")[1] is True

    @pytest.mark.parametrize("user,reason", [("", "blocked_site"), (USER, "blocked_site"), ("bob", None)])
    def test_a_site_an_admin_blocked(self, conn, config, notified, user, reason):
        """The block wins over the operator's own list too."""
        conn.execute(
            "INSERT INTO site_rules (host, user_id, rule, set_by, set_at) "
            "VALUES ('example.com', ?, 'block', 'carol', '2027-01-01T00:00:00Z')", (user,))
        if reason is None:
            assert _create(conn, config)[1] is True
            return
        for host in (HOST, "open.example.com"):
            refusal = _refused(conn, config, host)
            assert refusal.reason == reason and refusal.reason in network_requests.REASONS
            assert str(refusal) == "An administrator blocked that site."
        assert _count(conn) == 0 and notified == []

    def test_a_site_allowed_for_everyone_needs_no_request(self, conn, config, notified):
        conn.execute(
            "INSERT INTO site_rules (host, rule, set_by, set_at) "
            "VALUES (?, 'allow', 'carol', '2027-01-01T00:00:00Z')", (HOST,))
        assert _refused(conn, config).reason == "already_allowed"
        assert _count(conn) == 0 and notified == []
        assert _create(conn, config, f"v2.{HOST}")[1] is True

    def test_a_job_that_reaches_the_host_does_not_answer_for_the_chats(self, conn, config):
        conn.execute(
            "INSERT INTO egress_grants (user_id, subject, entry, decided_via) "
            "VALUES (?, 'cron:digest', ?, 'web')", (USER, HOST),
        )
        assert _create(conn, config)[1] is True

    def test_nobody_to_ask(self, conn, config, notified):
        config.admin_users = set()
        assert _refused(conn, config).reason == "no_admin"
        assert _count(conn) == 0 and notified == []

    def test_only_so_many_wait_at_once(self, conn, config):
        rows = [
            _create(conn, config, f"h{n}.example.com")[0]
            for n in range(network_requests.MAX_PENDING_PER_USER)
        ]
        assert _refused(conn, config).reason == "too_many"
        # A repeat is not one more, another user has their own five, and a settled
        # request makes room.
        assert _create(conn, config, "h0.example.com") == (rows[0], False)
        assert _create(conn, config, user="bob")[1] is True
        _settle(conn, rows[0]["id"], "denied")
        assert _create(conn, config)[1] is True

    def test_two_connections_file_one_request(self, config):
        def connect():
            other = sqlite3.connect(config.db_path, timeout=0)
            other.row_factory = sqlite3.Row
            return other

        one, two = connect(), connect()
        try:
            row, new = _create(one, config)
            assert new is True
            with pytest.raises(sqlite3.OperationalError):
                _create(two, config)
            one.commit()
            assert _create(two, config) == (row, False)
            # The index holds for a writer that did not look first.
            insert = (
                "INSERT INTO network_requests (user_id, host, created_via, status, created_at) "
                "VALUES (?, ?, 'web', ?, '2026-01-01T00:00:00Z')"
            )
            with pytest.raises(sqlite3.IntegrityError):
                two.execute(insert, (USER, HOST, "pending"))
            two.execute(insert, (USER, HOST, "denied"))
        finally:
            one.close()
            two.close()


class TestAdminIds:
    def test_every_named_admin_with_an_account(self, conn, config):
        assert network_requests.admin_ids(conn, config) == ["carol", "root"]

    def test_no_admins_file_names_nobody(self, conn, config):
        config.admin_users = set()
        assert network_requests.admin_ids(conn, config) == []

    def test_without_sign_in_the_local_user_is_the_admin(self, conn):
        local = Config(web=WebConfig(auth=["none"]))
        assert network_requests.admin_ids(conn, local) == [local.local_user_id]


class TestReading:
    def test_each_list_holds_its_own_rows(self, conn, config):
        ids = {
            name: _create(conn, config, f"{name}.example.com")[0]["id"]
            for name in ("approved", "denied", "revoked", "withdrawn")
        }
        for age, (status, request_id) in enumerate(ids.items()):
            _settle(conn, request_id, status, decided=f"datetime('now', '-{age} days')")
        waiting = [_create(conn, config, host)[0]["id"] for host in ("a.example.com", "b.example.com")]
        theirs = _create(conn, config, user="bob")[0]["id"]

        def listed(rows):
            return [row["id"] for row in rows]

        assert listed(network_requests.list_for_user(conn, USER)) == sorted(
            [*ids.values(), *waiting], reverse=True)
        assert listed(network_requests.list_pending(conn)) == [*waiting, theirs]
        # What an admin decided or undid. A withdrawn one was never decided.
        assert listed(network_requests.list_decided(conn)) == [
            ids["approved"], ids["denied"], ids["revoked"]]
        assert listed(network_requests.list_decided(conn, limit=1)) == [ids["approved"]]
        assert network_requests.get(conn, 9999) is None


class TestWithdraw:
    def test_the_user_takes_a_waiting_one_back_once(self, conn, config, notified):
        request_id = _create(conn, config)[0]["id"]
        assert network_requests.withdraw(conn, "bob", request_id) is False
        assert network_requests.withdraw(conn, USER, request_id) is True
        assert network_requests.withdraw(conn, USER, request_id) is False

        row = network_requests.get(conn, request_id)
        assert row["status"] == "withdrawn" and row["decided_at"]
        assert notified == [("tell", request_id), ("close", request_id, "web")]
        assert _create(conn, config)[1] is True

    def test_a_decided_one_stays_decided(self, conn, config, notified):
        request_id = _create(conn, config)[0]["id"]
        _settle(conn, request_id, "approved")
        assert network_requests.withdraw(conn, USER, request_id) is False
        assert network_requests.get(conn, request_id)["status"] == "approved"
        assert notified == [("tell", request_id)]


class TestPrune:
    def test_old_decisions_go_and_a_standing_approval_and_a_waiting_request_stay(
        self, conn, config,
    ):
        old = f"datetime('now', '-{network_requests.RETENTION_DAYS + 1} days')"
        recent = f"datetime('now', '-{network_requests.RETENTION_DAYS - 1} days')"
        rows = {}
        for name, status, decided in (
            ("denied", "denied", old),
            ("standing", "approved", old),
            ("lapsed", "approved", old),
            ("new", "denied", recent),
        ):
            rows[name] = _create(conn, config, f"{name}.example.com")[0]["id"]
            _settle(conn, rows[name], status, decided=decided)
        rows["waiting"] = _create(conn, config)[0]["id"]
        conn.execute("UPDATE network_requests SET created_at = '2020-01-01T00:00:00Z'")
        egress.approve_chat_host(conn, USER, "standing.example.com")
        # Neither a job's approval nor another user's keeps one.
        egress.approve_chat_host(conn, "bob", "lapsed.example.com")
        conn.execute(
            "INSERT INTO egress_grants (user_id, subject, entry, decided_via) "
            "VALUES (?, 'cron:digest', 'lapsed.example.com', 'web')", (USER,),
        )

        assert network_requests.prune(conn) == 2
        left = {row["id"] for row in network_requests.list_for_user(conn, USER)}
        assert left == {rows["standing"], rows["new"], rows["waiting"]}
        with pytest.raises(ValueError):
            network_requests.prune(conn, older_than_days=0)


class TestConfirmedHost:
    def _task(self, conn, *actions, confirmed=True, answered=True, trace=None):
        """A task that parked once for each of `actions`, None for one asked in prose."""
        for action in actions:
            trace = confirmations.trace_with_gate(trace, "[]", prompt="May I?", action=action)
        task_id = db.create_task(conn, prompt="p", user_id=USER, source_type="web")
        conn.execute(
            "UPDATE tasks SET execution_trace = ?, confirmed_at = ? WHERE id = ?",
            (trace, "2026-01-01 00:00:00" if confirmed else None, task_id),
        )
        if confirmed and answered:
            confirmations.stamp_outcome(conn, task_id, "approved")
        return db.get_task(conn, task_id)

    @pytest.mark.parametrize("action", [
        f"Ask an administrator to allow {HOST} for your chats",
        f"Ask an administrator to allow `{HOST}`.",
        f'Allow "{HOST.upper()}"?',
        f"({HOST}), for your chats",
    ])
    def test_a_yes_to_this_exact_host(self, conn, action):
        task = self._task(conn, action)
        assert network_requests.confirmed_host(task, HOST) is True
        assert network_requests.confirmed_host(task, f" {HOST.upper()}:443") is True

    @pytest.mark.parametrize("action", [
        f"Allow {HOST}.example.net",
        f"Allow other-{HOST}",
        f"Allow www.{HOST}",
        f"Allow https://{HOST}/",
        f"Allow {HOST.replace('a', 'а', 1)}",  # a Cyrillic letter
        "Allow api.example.co",
        "Allow the site for your chats",
    ])
    def test_a_yes_to_something_else(self, conn, action):
        assert network_requests.confirmed_host(self._task(conn, action), HOST) is False

    def test_a_letter_that_lowercases_to_ascii_is_still_another_letter(self, conn):
        task = self._task(conn, "Allow api.trac\N{KELVIN SIGN}.example")
        assert network_requests.confirmed_host(task, "api.track.example") is False

    def test_no_yes_yet(self, conn):
        task = self._task(conn, f"Allow {HOST}", confirmed=False)
        assert network_requests.confirmed_host(task, HOST) is False

    def test_the_yes_is_to_the_last_question(self, conn):
        for later in (None, "Send the mail"):
            task = self._task(conn, f"Allow {HOST}", later)
            assert network_requests.confirmed_host(task, HOST) is False
        assert network_requests.confirmed_host(
            self._task(conn, "Send the mail", f"Allow {HOST}"), HOST) is True

    def test_an_earlier_yes_does_not_answer_the_open_question(self, conn):
        task = self._task(conn, "Send the mail", f"Allow {HOST}", answered=False)
        assert network_requests.confirmed_host(task, HOST) is False

    def test_a_confirmed_task_that_declared_nothing(self, conn):
        assert network_requests.confirmed_host(self._task(conn), HOST) is False

    def test_a_host_a_phone_prompt_cut_off_was_not_read(self, conn):
        action = "Look at " + "your tasks and " * 15 + f"allow {HOST}"
        assert HOST not in confirmations.phone_action(action)
        assert network_requests.confirmed_host(self._task(conn, action), HOST) is False

    def test_what_is_not_a_public_host_was_never_confirmed(self, conn):
        for host in ("", "*.example.com", f"{HOST}:8443", "skill:browse"):
            task = self._task(conn, f"Allow {host} now")
            assert network_requests.confirmed_host(task, host) is False


def test_a_removed_users_requests_go_and_the_admins_are_no_longer_asked(config, notified):
    with db.get_db(config.db_path) as conn:
        waiting = _create(conn, config)[0]["id"]
        settled = _create(conn, config, "old.example.com")[0]["id"]
        _settle(conn, settled, "denied")
        theirs = _create(conn, config, user="bob")[0]["id"]
        notified.clear()

    assert user_profiles.delete_profile(config.db_path, USER) is True

    user_profiles.ensure_profile(config.db_path, USER)  # a new person, same id
    with db.get_db(config.db_path) as conn:
        assert network_requests.list_for_user(conn, USER) == []
        assert [row["id"] for row in network_requests.list_pending(conn)] == [theirs]
    assert notified == [("close", waiting, "system")]


# The table as it stood before an admin could allow a site nobody had asked for.
_OLDER_DDL = """
CREATE TABLE network_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    host TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_via TEXT NOT NULL CHECK (created_via IN ('chat', 'web')),
    task_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'withdrawn', 'revoked')),
    note TEXT NOT NULL DEFAULT '',    -- the admin's, for the user
    decided_by TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE UNIQUE INDEX idx_network_requests_pending
    ON network_requests(user_id, host) WHERE status = 'pending';
CREATE INDEX idx_network_requests_status ON network_requests(status, created_at);
INSERT INTO network_requests VALUES
    (3, 'alice', 'api.example.com', 'For a list', 'chat', 7, 'approved', 'Fine', 'carol',
     '2026-12-01T00:00:00.000Z', '2026-12-02T00:00:00.000Z'),
    (5, 'alice', 'b.example.com', '', 'web', NULL, 'pending', '', NULL, '2026-12-03T00:00:00.000Z', NULL);
UPDATE sqlite_sequence SET seq = 9 WHERE name = 'network_requests';
"""


def _rows(conn):
    return [tuple(row) for row in conn.execute("SELECT * FROM network_requests ORDER BY id")]


def _shape(conn, table):
    """What the table and its indexes are declared as, comments and spacing aside."""
    shape = []
    for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name = ? AND sql IS NOT NULL ORDER BY name", (table,),
    ):
        sql = re.sub(r"--[^\n]*", "", sql).replace('"', "").replace(" IF NOT EXISTS", "")
        shape.append((name, re.sub(r"\s+", "", sql)))
    return shape


class TestAnOlderDatabase:
    @pytest.fixture
    def older(self, tmp_path):
        path = tmp_path / "older.db"
        db.init_db(path)
        conn = sqlite3.connect(path)
        conn.executescript("DROP TABLE network_requests; DROP TABLE site_rules;" + _OLDER_DDL)
        conn.close()
        return path

    def test_it_gets_the_new_tables_and_keeps_every_request(self, config, older):
        with db.get_db(older) as conn:
            before = _rows(conn)
        for _ in range(2):
            db.init_db(older)
            with db.get_db(config.db_path) as fresh, db.get_db(older) as upgraded:
                for table in ("network_requests", "site_rules"):
                    assert _shape(upgraded, table) == _shape(fresh, table) != []
                assert _rows(upgraded) == before
        with db.get_db(older) as conn:
            conn.execute("INSERT INTO network_requests (user_id, host, created_via, status, created_at) "
                         "VALUES ('bob', 'c.example.com', 'admin', 'approved', 't')")
            # A notification names a request by its id, so a deleted one's is not given out again.
            assert conn.execute("SELECT max(id) FROM network_requests").fetchone()[0] == 10
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute("UPDATE network_requests SET created_via = 'cli'")
            with pytest.raises(sqlite3.IntegrityError):  # one waiting for a user and host
                conn.execute("INSERT INTO network_requests (user_id, host, created_via, created_at) "
                             "VALUES ('alice', 'b.example.com', 'web', 't')")

    def test_ids_go_on_where_every_request_is_gone(self, older):
        with db.get_db(older) as conn:
            conn.execute("DELETE FROM network_requests")
        db.init_db(older)
        with db.get_db(older) as conn:
            conn.execute("INSERT INTO network_requests (user_id, host, created_via, created_at) "
                         "VALUES ('bob', 'c.example.com', 'web', 't')")
            assert [row[0] for row in _rows(conn)] == [10]

    def test_a_rebuild_that_fails_leaves_the_table_whole(self, older, monkeypatch, caplog):
        with db.get_db(older) as conn:
            before = _shape(conn, "network_requests"), _rows(conn)
        broken = db._NETWORK_REQUESTS_DDL.replace("decided_by TEXT", "spare TEXT")
        assert broken != db._NETWORK_REQUESTS_DDL
        monkeypatch.setattr(db, "_NETWORK_REQUESTS_DDL", broken)
        db.init_db(older)
        with db.get_db(older) as conn:
            assert (_shape(conn, "network_requests"), _rows(conn)) == before
            assert _shape(conn, "network_requests_rebuild") == []
        assert "network_requests rebuild failed" in caplog.text

    def test_it_commits_what_it_inherited_first(self, older):
        conn = sqlite3.connect(older)
        try:
            conn.execute("UPDATE network_requests SET note = 'Later' WHERE id = 3")
            assert conn.in_transaction
            db._migrate_network_requests_admin(conn)
            assert not conn.in_transaction
            assert conn.execute("SELECT note FROM network_requests WHERE id = 3").fetchone()[0] == "Later"
            assert "'admin'" in _shape(conn, "network_requests")[-1][1]
        finally:
            conn.close()

    def test_a_process_that_waited_for_the_rebuild_does_not_do_it_again(self, older):
        ran = []

        class Overtaken:
            """A connection whose write lock comes only after a rival's whole rebuild."""

            def __init__(self, conn):
                self._conn = conn

            def execute(self, sql, *args):
                if sql == "BEGIN IMMEDIATE":
                    with sqlite3.connect(older) as rival:
                        db._migrate_network_requests_admin(rival)
                ran.append(sql)
                return self._conn.execute(sql, *args)

            def __getattr__(self, name):
                return getattr(self._conn, name)

        conn = sqlite3.connect(older)
        try:
            db._migrate_network_requests_admin(Overtaken(conn))
            assert not conn.in_transaction
        finally:
            conn.close()
        assert "BEGIN IMMEDIATE" in ran
        assert not [sql for sql in ran if sql.startswith(("CREATE", "DROP", "ALTER"))]

    def test_processes_started_together_lose_nothing(self, older):
        with ThreadPoolExecutor(4) as pool:
            for done in [pool.submit(db.init_db, older) for _ in range(4)]:
                done.result()
        with db.get_db(older) as conn:
            assert [row[0] for row in _rows(conn)] == [3, 5]
            assert "'admin'" in _shape(conn, "network_requests")[-1][1]

    def test_a_database_without_the_table_is_left_to_the_schema(self):
        conn = sqlite3.connect(":memory:")
        db._migrate_network_requests_admin(conn)
        assert _shape(conn, "network_requests") == []
