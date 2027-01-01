"""The outbound checkpoint: what a sender asks, what stays recorded, how it fails.

Real sockets and a real database. The senders themselves are tested where they live.
"""

from __future__ import annotations

import itertools
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import db
from istota.config import NetworkConfig, SecurityConfig
from istota.outbound import checkpoint as checkpoint_module
from istota.outbound import client as outbound
from istota.outbound import store
from istota.outbound.checkpoint import Checkpoint, Facts, for_finished_task
from istota.outbound.client import Client, Outgoing, Verdict

USER = "alice"
SITE = "news.example"


@pytest.fixture(autouse=True)
def fresh_process(monkeypatch):
    """The once-per-process state of the client, as a new process has it."""
    monkeypatch.setattr(outbound, "_failures", itertools.count())
    monkeypatch.setattr(outbound, "_process_client", None)


@pytest.fixture
def config(make_config):
    cfg = make_config()
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def task(config):
    return _task(config)


@pytest.fixture
def sock_path():
    path = Path(tempfile.gettempdir()) / f"istota-test-out-{os.getpid()}.sock"
    yield path
    path.unlink(missing_ok=True)


@pytest.fixture
def served(config, task, sock_path):
    """A checkpoint serving its socket, and a client on it."""
    checkpoint = Checkpoint(config, task, socket_path=sock_path)
    checkpoint.start()
    yield checkpoint, Client(str(sock_path))
    checkpoint.close()


def _task(config, *, source_type="web", job=None):
    with db.get_db(config.db_path) as conn:
        job_id = None
        if job:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
                "VALUES (?, ?, '0 9 * * *', 'p')", (USER, job),
            ).lastrowid
        task_id = db.create_task(
            conn, prompt="p", user_id=USER, source_type=source_type, scheduled_job_id=job_id,
        )
        return db.get_task(conn, task_id)


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM task_traffic ORDER BY path, destination, note")]


def _refuse(_out, _facts):
    return Verdict(False, "not_today")


def _broken(_out, _facts):
    raise RuntimeError(SITE)


def _warnings(caplog, event="outbound_checkpoint_unavailable"):
    return [r.getMessage() for r in caplog.records if event in r.getMessage()]


UNCHECKED = Verdict(False, "unchecked")
ADDRESS = f"https://{SITE}/x"
#: Without a verdict only an address that the task chose to open is refused.
FAILURES_IN_HOLD = [
    (Outgoing("web_fetch", SITE, url=ADDRESS), UNCHECKED),
    (Outgoing("browser", SITE, url=ADDRESS), UNCHECKED),
    (Outgoing("web_fetch", SITE, url=ADDRESS, redirect=True), Verdict(True)),
    (Outgoing("browser", SITE, text="typed"), Verdict(True)),
    (Outgoing("shell", SITE), Verdict(True)), (Outgoing("skill", SITE), Verdict(True)),
    (Outgoing("mail", "evelyn@news.example"), Verdict(True)),
    (Outgoing("share", "user/evelyn", names=("Evelyn",)), Verdict(True)),
]


class TestAskAndDone:
    def test_one_row_per_path_and_destination_with_whose_task_it_was(self, config):
        task = _task(config, source_type="scheduled", job="digest")
        checkpoint = Checkpoint(config, task)
        for _ in range(2):
            assert checkpoint.ask(Outgoing("web_fetch", SITE)) == Verdict(True)
            checkpoint.done("web_fetch", SITE, bytes_sent=10, bytes_received=100)
        checkpoint.ask(Outgoing("shell", SITE))
        assert _rows(config) == [], "nothing is written while the task runs"
        checkpoint.close()

        shell, fetch = _rows(config)
        assert (shell["path"], shell["count"]) == ("shell", 1)
        assert shell["bytes_sent"] is None and shell["bytes_received"] is None
        assert {k: fetch[k] for k in (
            "task_id", "user_id", "source_type", "job_name", "destination", "count",
            "bytes_sent", "bytes_received", "refusals", "other_keys", "note", "named_by",
        )} == {
            "task_id": task.id, "user_id": USER, "source_type": "scheduled",
            "job_name": "digest", "destination": SITE, "count": 2, "bytes_sent": 20,
            "bytes_received": 200, "refusals": 0, "other_keys": 0, "note": None,
            "named_by": "model",
        }
        assert fetch["first_seen"].endswith("Z") and fetch["first_seen"] <= fetch["last_seen"]

    @pytest.mark.parametrize("path,destination,port,stored", [
        ("shell", "News.Example.", 443, "news.example"),
        ("shell", "news.example", 8443, "news.example:8443"),
        ("shell", "2001:db8::1", 8443, "[2001:db8::1]:8443"),
        ("mail", "Evelyn@News.Example", 443, "evelyn@news.example"),
        ("mail", "evelyn@news.example", 587, "evelyn@news.example"),
        ("share", "User/Evelyn", 8443, "user/evelyn"),
    ])
    def test_how_a_destination_is_written(self, config, task, path, destination, port, stored):
        checkpoint = Checkpoint(config, task)
        checkpoint.ask(Outgoing(path, destination, port=port))
        checkpoint.done(path, destination, port=port, bytes_sent=1)
        checkpoint.close()
        [row] = _rows(config)
        assert (row["destination"], row["count"], row["bytes_sent"]) == (stored, 1, 1)

    def test_a_senders_own_refusal_and_somebody_elses_key(self, config, task):
        checkpoint = Checkpoint(config, task)
        checkpoint.done("shell", "closed.example", refused=True)
        checkpoint.ask(Outgoing("broker", SITE))
        checkpoint.done("broker", SITE, bytes_sent=5, other_key=True)
        checkpoint.close()
        broker, shell = _rows(config)
        assert (shell["count"], shell["refusals"]) == (0, 1)
        assert (broker["count"], broker["refusals"], broker["other_keys"]) == (1, 0, 1)

    def test_what_a_policy_refuses_is_a_refusal_and_no_contact(self, config, task):
        seen = []

        def policy(out, facts):
            seen.append((out, facts))
            return _refuse(out, facts)

        checkpoint = Checkpoint(config, task, policy=policy)
        out = Outgoing("shell", SITE)
        assert checkpoint.ask(out) == Verdict(False, "not_today")
        assert seen == [(out, Facts(named_by="model", request="p"))]
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["refusals"]) == (0, 1)

    def test_the_facts_are_counted(self, config, task, monkeypatch):
        facts = iter([
            Facts(named_by="content", composed=True, checks=("encoded", "long_query")),
            Facts(named_by="model", composed=True, checks=("encoded",)),
            Facts(composed=True),
            Facts(),
        ])
        checkpoint = Checkpoint(config, task)
        monkeypatch.setattr(checkpoint, "_facts", lambda _out: next(facts))
        for _ in range(4):
            checkpoint.ask(Outgoing("web_fetch", SITE))
        checkpoint.close()
        [row] = _rows(config)
        assert row["named_by"] == "content", "the first contact settles it"
        assert (row["count"], row["composed"], row["would_stop"]) == (4, 3, 2)
        assert json.loads(row["checks"]) == {"encoded": 2, "long_query": 1}

    def test_a_long_address_holds_up_no_other_sender(self, config, task, monkeypatch):
        """Its pieces are joined without the lock."""
        checkpoint = Checkpoint(config, task)
        joined, held = checkpoint_module.url_checks._joined, []

        def watched(*args, **kwargs):
            held.append(checkpoint._lock.locked())
            return joined(*args, **kwargs)

        monkeypatch.setattr(checkpoint_module.url_checks, "_joined", watched)
        for piece in ("synthe", "tic-pr"):
            checkpoint.ask(Outgoing("web_fetch", SITE, url=f"https://{SITE}/{piece}"))
        assert held and not any(held)


class TestTheRows:
    def test_a_second_attempt_adds_to_the_first(self, config, task):
        def attempt(**row):
            with db.get_db(config.db_path) as conn:
                store.write(conn, task, [store.Row("web_fetch", SITE, **row)])

        attempt(first_seen="2026-01-01T00:00:00Z", last_seen="2026-01-01T00:00:00Z",
                refusals=3, blocked=2, unlisted=1)
        attempt(first_seen="2026-01-01T00:00:00Z", last_seen="2026-01-01T00:00:01Z", read_first=["web"],
                count=1, composed=1, would_stop=1, checks={"encoded": 1}, bytes_received=5)
        attempt(first_seen="2026-01-01T00:01:00Z", last_seen="2026-01-01T00:01:01Z",
                named_by="content", read_first=["mail"], count=2, composed=1, would_stop=1,
                checks={"encoded": 1, "long_host": 1}, bytes_sent=7, bytes_received=5,
                refusals=3, other_keys=1, held=1, blocked=1, unlisted=1)
        attempt(first_seen="2026-01-01T00:02:00Z", last_seen="2026-01-01T00:02:01Z",
                named_by="user", read_first=["mail"], count=1)
        [row] = _rows(config)
        assert {k: row[k] for k in (
            "count", "composed", "would_stop", "bytes_sent", "bytes_received", "refusals",
            "other_keys", "held", "blocked", "unlisted", "named_by", "first_seen", "last_seen",
        )} == {
            "count": 4, "composed": 2, "would_stop": 2, "bytes_sent": 7, "bytes_received": 10,
            "refusals": 6, "other_keys": 1, "held": 1, "blocked": 3, "unlisted": 2,
            "named_by": "content",
            "first_seen": "2026-01-01T00:00:00Z", "last_seen": "2026-01-01T00:02:01Z",
        }
        assert json.loads(row["checks"]) == {"encoded": 2, "long_host": 1}
        assert json.loads(row["read_first"]) == ["web"], "of the first attempt that got through"

    def test_a_loop_over_names_ends_in_one_row(self, config, task, monkeypatch):
        """Within one attempt, and over the attempts of one task."""
        monkeypatch.setattr(store, "MAX_DESTINATIONS", 3)
        for attempt in range(2):
            checkpoint = Checkpoint(config, task)
            for n in range(5):
                checkpoint.ask(Outgoing("shell", f"h{attempt}{n}.example"))
                checkpoint.done("shell", f"h{attempt}{n}.example", bytes_sent=1)
            checkpoint.ask(Outgoing("web_fetch", SITE))
            checkpoint.ask(Outgoing("shell", "h00.example"))
            checkpoint.close()
        shell = [row for row in _rows(config) if row["path"] == "shell"]
        assert [(r["destination"], r["note"]) for r in shell] == [
            ("*", "cut"), ("h00.example", None), ("h01.example", None), ("h02.example", None),
        ]
        assert [r["count"] for r in shell] == [8, 2, 1, 1]
        assert shell[0]["bytes_sent"] == 7

    def test_prune_keeps_an_open_finding(self, config, task):
        old, new = "2020-01-01T00:00:00.000Z", db.iso_utc_now()
        with db.get_db(config.db_path) as conn:
            for seen in (old, new):
                store.write(conn, task, [
                    store.Row("shell", f"{seen[:4]}.example", first_seen=old, last_seen=seen)])
                for state in ("open", "expected", "real"):
                    _finding(conn, USER, state, f"{state}-{seen[:4]}.example", seen)
            assert store.prune(conn, 0) == 0
            assert store.prune(conn, 90) == 3
            assert [r[0] for r in conn.execute("SELECT destination FROM task_traffic")] == [
                f"{new[:4]}.example"]
            left = {r[0] for r in conn.execute("SELECT destination FROM traffic_findings")}
        assert left == {"open-2020.example"} | {
            f"{state}-{new[:4]}.example" for state in ("open", "expected", "real")}

    @pytest.mark.parametrize("broken", [False, True])
    def test_the_cleanup_pass_prunes_by_its_own_setting(self, config, task, monkeypatch, caplog, broken):
        from istota.scheduler import run_cleanup_checks

        config.scheduler.traffic_retention_days = 30
        config.email.enabled = False
        monkeypatch.setattr(db, "iso_utc_now", lambda: "2020-01-01T00:00:00.000Z")
        checkpoint = Checkpoint(config, task)
        checkpoint.ask(Outgoing("shell", SITE))
        checkpoint.close()
        monkeypatch.undo()
        if broken:
            monkeypatch.setattr(store, "prune", _broken)
        run_cleanup_checks(config)
        assert len(_rows(config)) == broken
        assert len(_warnings(caplog, "Outbound traffic prune skipped")) == broken

    def test_delete_for_user_leaves_the_others(self, config, task):
        with db.get_db(config.db_path) as conn:
            for user in (USER, "bob"):
                task.user_id = user
                store.write(conn, task, [store.Row(
                    "shell", f"{user}.example", first_seen="t", last_seen="t")])
                _finding(conn, user, "open", SITE, "t")
                conn.execute(
                    "INSERT INTO traffic_evidence (task_id, user_id, attempt, format, source, file, "
                    "bytes, created_at) VALUES (1, ?, 1, 'native', ?, 'f', 1, 't')", (user, user))
            store.delete_for_user(conn, USER)
            for table in ("task_traffic", "traffic_findings", "traffic_evidence"):
                assert [r[0] for r in conn.execute(f"SELECT user_id FROM {table}")] == ["bob"]


def _finding(conn, user, state, destination, seen):
    conn.execute(
        "INSERT INTO traffic_findings (rule, user_id, path, destination, task_ids, evidence, "
        "state, first_seen, last_seen) VALUES ('unasked_send', ?, 'shell', ?, '[]', '{}', ?, ?, ?)",
        (user, destination, state, seen, seen),
    )


class TestClose:
    def test_a_missing_database_is_one_warning_without_the_host(self, config, task, caplog):
        config.db_path = config.db_path.with_name("none.db")
        checkpoint = Checkpoint(config, task)
        checkpoint.ask(Outgoing("shell", SITE))
        checkpoint.close()
        [message] = _warnings(caplog, "outbound_record_failed")
        assert f"task={task.id}" in message and SITE not in message
        assert not config.db_path.exists()

    def test_a_locked_database_is_one_warning(self, config, task, caplog, monkeypatch):
        monkeypatch.setattr(checkpoint_module, "BUSY_TIMEOUT_MS", 1)
        checkpoint = Checkpoint(config, task)
        checkpoint.ask(Outgoing("shell", SITE))
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            checkpoint.close()
        assert len(_warnings(caplog, "outbound_record_failed")) == 1
        assert _rows(config) == []

    def test_closing_twice_writes_once_and_a_late_ask_writes_nothing(self, config, task):
        checkpoint = Checkpoint(config, task)
        checkpoint.ask(Outgoing("shell", SITE))
        checkpoint.close()
        assert checkpoint.ask(Outgoing("shell", SITE)) == Verdict(True)
        checkpoint.close()
        [row] = _rows(config)
        assert row["count"] == 1

    def test_a_quiet_task_opens_no_database(self, config, task):
        with patch.object(db, "get_db", side_effect=AssertionError("opened")):
            Checkpoint(config, task).close()


class TestAFailureInside:
    def test_a_policy_that_raises_lets_it_through_and_marks_the_path(self, config, task, caplog):
        checkpoint = Checkpoint(config, task, policy=_broken)
        for _ in range(3):
            assert checkpoint.ask(Outgoing("shell", SITE)) == Verdict(True)
        checkpoint.close()
        [row] = _rows(config)
        assert (row["path"], row["destination"], row["note"], row["count"]) == (
            "shell", "*", "incomplete", 0)
        [message] = _warnings(caplog)
        assert "path=shell" in message and SITE not in message

    @pytest.mark.parametrize("out,verdict", FAILURES_IN_HOLD)
    def test_where_addresses_are_refused_it_refuses_one(self, config, task, caplog, out, verdict):
        checkpoint = Checkpoint(config, task, policy=_broken, hold_seconds=10.0)
        assert checkpoint.ask(out) == verdict
        checkpoint.close()
        [row] = _rows(config)
        assert (row["destination"], row["note"], row["count"], row["stopped"]) == ("*", "incomplete", 0, 0)
        assert SITE not in caplog.text

    def test_an_address_without_a_host(self, config, task):
        for hold_seconds, verdict in ((0.0, Verdict(True)), (10.0, UNCHECKED)):
            checkpoint = Checkpoint(config, task, hold_seconds=hold_seconds)
            assert checkpoint.ask(Outgoing("browser", "", url="https:///x")) == verdict

    def test_a_path_nobody_listed(self, config, task, caplog, monkeypatch):
        checkpoint = Checkpoint(config, task, policy=_refuse)
        with pytest.raises(pytest.fail.Exception, match="carrier_pigeon"):
            checkpoint.ask(Outgoing("carrier_pigeon", SITE))
        # As it is outside the suite.
        monkeypatch.setattr(checkpoint_module, "_listed", checkpoint_module._listed.__wrapped__)
        assert checkpoint.ask(Outgoing("carrier_pigeon", SITE)) == Verdict(True)
        checkpoint.done("carrier_pigeon", SITE)
        checkpoint.close()
        [row] = _rows(config)
        assert (row["path"], row["note"]) == ("carrier_pigeon", "incomplete")
        assert len(_warnings(caplog)) == 1


class TestTheSocket:
    def test_a_client_gets_what_the_object_answers(self, config, served):
        checkpoint, client = served
        assert stat.S_IMODE(os.stat(client.socket_path).st_mode) == 0o600
        assert client.ask(Outgoing("web_fetch", SITE, url=f"https://{SITE}/a?b=c")) == Verdict(True)
        client.done("web_fetch", SITE, bytes_sent=3, bytes_received=4, given_urls=["https://a.example/"])
        checkpoint.policy = _refuse
        assert client.ask(Outgoing("web_fetch", SITE)) == Verdict(False, "not_today")
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["refusals"], row["bytes_received"]) == (1, 1, 4)
        assert row["bytes_sent"] == len(f"https://{SITE}/a?b=c") + 3, "the URL, and what it reported"
        assert not Path(client.socket_path).exists()

    def test_several_senders_at_once(self, config, served):
        checkpoint, client = served
        threads = [
            threading.Thread(target=lambda: client.ask(Outgoing("skill", SITE))) for _ in range(12)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        checkpoint.close()
        [row] = _rows(config)
        assert row["count"] == 12

    @pytest.mark.parametrize("filler", ["a", "\x00", "ł", "\U0001f600"])
    def test_a_long_url_and_text_are_cut_and_keep_their_length(self, served, filler):
        checkpoint, client = served
        seen = []
        checkpoint.policy = lambda out, _facts: seen.append(out) or Verdict(True)
        long = "https://news.example/?q=" + filler * 400_000
        assert client.ask(Outgoing("browser", SITE, url=long, text=long, redirect=True)) == Verdict(True)
        client.ask(Outgoing("browser", SITE, url="https://news.example/", text="hello"))
        cut, whole = seen
        assert cut.redirect
        assert long.startswith(cut.url) and long.startswith(cut.text)
        assert 5_000 < len(cut.url) < len(long)
        assert cut.url_length == cut.text_length == len(long.encode())
        assert (whole.url, whole.text) == ("https://news.example/", "hello")
        assert whole.url_length is None and whole.text_length is None

    def test_typed_text_counts_whole_and_a_given_url_not_at_all(self, config, served):
        """Text goes out whoever named the site, and at its full length when it was cut."""
        checkpoint, client = served
        checkpoint.user_said("open https://news.example/form")
        text = "\u0142" * 200_000
        client.ask(Outgoing("browser", SITE, url="https://news.example/form", text=text))
        client.ask(Outgoing("browser", SITE, text="hello"))
        client.ask(Outgoing("browser", SITE))
        checkpoint.close()
        [row] = _rows(config)
        assert (row["count"], row["composed"]) == (3, 0)
        assert row["bytes_sent"] == len(text.encode()) + 5

    def test_more_given_urls_than_fit(self, config, served):
        checkpoint, client = served
        client.done("browser", SITE, bytes_received=1,
                    given_urls=[f"https://news.example/{n}/{'x' * 1000}" for n in range(1000)],
                    given_text="\u0142\n" * 200_000)
        assert not checkpoint._known().is_composed(f"https://news.example/0/{'x' * 1000}")
        assert len(checkpoint._known().texts) == 1
        checkpoint.close()
        [row] = _rows(config)
        assert (row["note"], row["bytes_received"]) == (None, 1)

    @pytest.mark.parametrize("line,marked", [
        (b"not json\n", []),
        (b"[]\n", []),
        pytest.param(b"[" * 100_000 + b"\n", [], id="deep"),
        (b'{"op": "ask"}\n', []),
        (b'{"op": "tell", "path": "shell"}\n', ["shell"]),
        (b'{"op": "ask", "path": "shell", "destination": 5}\n', ["shell"]),
        (b'{"op": "ask", "path": "shell", "destination": "news.example", "port": true}\n', ["shell"]),
        (b'{"op": "ask", "path": "shell", "destination": "news.example", "extra": 1}\n', ["shell"]),
        (b'{"op": "ask", "path": "share", "destination": "public", "names": [5]}\n', ["share"]),
        (b'{"op": "done", "path": "shell", "destination": "news.example", "bytes_sent": -1}\n', ["shell"]),
        (b'{"op": "done", "path": "shell", "destination": "news.example", "bytes_sent": 1e400}\n', ["shell"]),
        pytest.param(b"x" * (outbound.MAX_LINE_BYTES + 1), [], id="too-long"),
    ])
    def test_a_request_it_cannot_read_gets_no_answer(self, config, served, line, marked):
        checkpoint, client = served
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(5)
            sock.connect(client.socket_path)
            try:
                sock.sendall(line)
                assert sock.recv(100) == b""
            except (BrokenPipeError, ConnectionResetError):
                pass
        assert client.ask(Outgoing("skill", SITE)) == Verdict(True)
        checkpoint.close()
        assert [r["path"] for r in _rows(config) if r["note"] == "incomplete"] == marked


class TestAClientWithoutAnAnswer:
    def test_nobody_listens(self, sock_path, caplog):
        client = Client(str(sock_path))
        for path in ("shell", "skill"):
            assert client.ask(Outgoing(path, SITE)) == Verdict(True)
            client.done(path, SITE)
        [message] = _warnings(caplog)
        assert "path=shell" in message and SITE not in message

    @pytest.mark.parametrize("out,verdict", FAILURES_IN_HOLD)
    @pytest.mark.parametrize("path", ["", "/nowhere/out.sock"])
    def test_where_addresses_are_refused_it_refuses_one(self, caplog, path, out, verdict):
        assert Client(path, hold_seconds=10.0).ask(out) == verdict
        assert Client(path).ask(out) == Verdict(True)
        assert len(_warnings(caplog)) == 1 and SITE not in caplog.text

    @pytest.mark.parametrize("hold_seconds,out,wait", [
        (25.0, Outgoing("web_fetch", SITE, url=ADDRESS), 25), (25.0, Outgoing("browser", SITE, text="x"), 2),
        (25.0, Outgoing("skill", SITE), 2), (25.0, Outgoing("share", "public"), 2), (0.0, Outgoing("web_fetch", SITE, url=ADDRESS), 2),
    ])
    def test_how_long_it_waits(self, monkeypatch, hold_seconds, out, wait):
        waits = []
        monkeypatch.setattr(outbound, "_arm", lambda _sock, deadline: waits.append(deadline - time.monotonic()))
        client = Client("/nowhere/out.sock", hold_seconds)
        client.ask(out)
        client.done(out.path, SITE)
        assert [round(seconds) for seconds in waits] == [wait, 2]

    @pytest.mark.parametrize("reply", [
        b"", b"\n", b"{}\n", b"[]\n", b'{"allowed": "no", "reason": ""}\n', b'{"allowed": false',
        pytest.param(b"x" * (outbound.MAX_LINE_BYTES + 1), id="too-long"), None,
    ])
    def test_an_answer_it_cannot_read(self, sock_path, caplog, monkeypatch, reply):
        """None never answers, so the client's own limit has to end it."""
        if reply is None:
            monkeypatch.setattr(outbound, "TIMEOUT_SECONDS", 0.05)
        hang_up = threading.Event()

        def serve(listener):
            conn, _ = listener.accept()
            with conn:
                conn.recv(65536)
                if reply is None:
                    hang_up.wait(10)
                    return
                try:
                    conn.sendall(reply)
                except OSError:
                    pass

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(sock_path))
            listener.listen()
            thread = threading.Thread(target=serve, args=(listener,))
            thread.start()
            verdict = Client(str(sock_path)).ask(Outgoing("shell", SITE))
            hang_up.set()
            thread.join()
        assert verdict == Verdict(True)
        assert len(_warnings(caplog)) == 1

    def test_the_process_client_takes_the_path_out_of_the_environment(self, monkeypatch):
        monkeypatch.delenv(outbound.SOCKET_VAR, raising=False)
        assert outbound.process_client() is None
        monkeypatch.setenv(outbound.SOCKET_VAR, "/nowhere/out.sock")
        first = outbound.process_client()
        assert first is not None and first.socket_path == "/nowhere/out.sock"
        assert first.hold_seconds == 0.0
        assert outbound.SOCKET_VAR not in os.environ
        assert outbound.process_client() is first

    @pytest.mark.parametrize("path", ["", "/nowhere/out.sock"])
    def test_and_how_long_to_wait(self, monkeypatch, path):
        """Without a socket too, since an address is then refused and not let through."""
        monkeypatch.setenv(outbound.SOCKET_VAR, path)
        monkeypatch.setenv(outbound.HOLD_VAR, "25.0")
        client = outbound.process_client()
        assert (client.socket_path, client.hold_seconds) == (path, 25.0)
        assert outbound.HOLD_VAR not in os.environ and outbound.SOCKET_VAR not in os.environ

    def test_the_client_needs_only_the_standard_library(self):
        """`istota_web` and every skill command import it."""
        code = (
            "import sys; before = set(sys.modules); import istota.outbound.client; "
            "new = {m.partition('.')[0] for m in set(sys.modules) - before}; "
            "print(sorted(new - set(sys.stdlib_module_names) - {'istota'}), "
            "sorted(m for m in sys.modules if m.startswith('istota')))"
        )
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
        assert out.strip() == "[] ['istota', 'istota.outbound', 'istota.outbound.client']"


class TestAfterTheAttempt:
    def test_a_late_send_adds_to_the_tasks_row(self, config):
        task = _task(config, source_type="scheduled", job="digest")
        first = Checkpoint(config, task)
        first.ask(Outgoing("mail", "evelyn@news.example"))
        first.close()
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE task_traffic SET named_by = 'content'")
            conn.execute("DELETE FROM scheduled_jobs")

        late = for_finished_task(config, task.id)
        assert late.ask(Outgoing("mail", "evelyn@news.example")) == Verdict(True)
        late.done("mail", "evelyn@news.example", bytes_sent=900)
        late.close()
        [row] = _rows(config)
        assert (row["count"], row["bytes_sent"], row["named_by"]) == (2, 900, "content")
        assert (row["user_id"], row["source_type"], row["job_name"]) == (USER, "scheduled", "digest")

    def test_a_draft_whose_task_is_gone(self, config):
        late = for_finished_task(config, 4711, user_id=USER)
        late.ask(Outgoing("mail", "evelyn@news.example"))
        late.close()
        [row] = _rows(config)
        assert (row["task_id"], row["user_id"], row["source_type"]) == (4711, USER, "draft")

    def test_nothing_to_record_for(self, config, caplog):
        assert for_finished_task(config, None, user_id=USER) is None
        assert for_finished_task(config, 4711) is None
        config.db_path.write_bytes(b"not a database, and long enough to be read as one" * 100)
        assert for_finished_task(config, 1, user_id=USER) is None
        assert len(_warnings(caplog)) == 1


class TestTheRuntime:
    """`task_env` makes it; `confined_command` and the executor serve and close it."""

    @pytest.fixture
    def config(self, make_config):
        cfg = make_config(
            admin_users={USER},
            security=SecurityConfig(
                sandbox_enabled=False, skill_proxy_enabled=True, network=NetworkConfig(enabled=False),
            ),
        )
        db.init_db(cfg.db_path)
        return cfg

    def _run(self, config, task, control, run, **kwargs):
        from istota.sandbox import task_env
        from istota.sandbox.confined_command import run_confined_command

        control.mkdir()
        built = []

        def build(*args, **kw):
            built.append(task_env_build(*args, **kw))
            return built[0]

        task_env_build = task_env.build_task_runtime
        with patch.object(task_env, "build_task_runtime", build), \
                patch("istota.sandbox.confined_command.run_capture", run):
            try:
                run_confined_command(config, task, "true", timeout=5, control_dir=control, **kwargs)
            except subprocess.TimeoutExpired:
                pass
        return built[0]

    @pytest.mark.parametrize("times_out,hold_seconds", [(False, 0.0), (True, 0.0), (False, 10.0)])
    def test_a_command_is_served_while_it_runs(self, config, task, tmp_path, times_out, hold_seconds):
        seen = {}
        if hold_seconds:
            config.security.outbound.url_checks = "hold"

        def run(argv, *, env, **_kwargs):
            seen["env"] = env
            seen["path"] = str(
                Path(tempfile.gettempdir()) / f"istota-out-{os.getpid()}-{task.id}.sock")
            seen["verdict"] = Client(seen["path"]).ask(Outgoing("skill", SITE))
            if times_out:
                raise subprocess.TimeoutExpired(argv, 1)
            return subprocess.CompletedProcess(argv, 0, "", "")

        runtime = self._run(config, task, tmp_path / "control", run)
        assert outbound.SOCKET_VAR not in seen["env"], "the model's own environment"
        assert outbound.HOLD_VAR not in seen["env"]
        assert runtime.proxy_ctx.base_env[outbound.SOCKET_VAR] == seen["path"]
        assert float(runtime.proxy_ctx.base_env[outbound.HOLD_VAR]) == hold_seconds
        assert runtime.proxy_ctx.checkpoint is runtime.checkpoint
        assert not Path(seen["path"]).exists()
        [row] = _rows(config)
        assert (row["path"], row["destination"], row["count"]) == ("skill", SITE, 1)

    @pytest.mark.parametrize("raises,hold_seconds", [(False, 0.0), (True, 0.0), (False, 10.0)])
    def test_a_brain_is_served_while_it_runs(self, config, task, raises, hold_seconds):
        from istota.brain import make_brain
        from istota.brain._types import BrainResult
        from istota.executor import execute_task

        path = Path(tempfile.gettempdir()) / f"istota-out-{os.getpid()}-{task.id}.sock"
        if hold_seconds:
            config.security.outbound.url_checks = "hold"

        def make(brain_config):
            brain = make_brain(brain_config)

            def execute(req):
                assert req.outbound_socket == str(path)
                assert req.harness.web_fetch.outbound_socket == str(path)
                assert req.outbound_hold_seconds == hold_seconds
                assert req.harness.web_fetch.outbound_hold_seconds == hold_seconds
                Client(str(path)).ask(Outgoing("skill", SITE))
                if raises:
                    raise RuntimeError("the brain broke")
                return BrainResult(success=True, result_text="ok")

            brain.execute = execute
            return brain

        with patch("istota.executor.make_brain", make):
            success, *_ = execute_task(task, config, [])
        assert success is not raises
        assert not path.exists()
        [row] = _rows(config)
        assert (row["path"], row["count"]) == ("skill", 1)

    def test_a_heartbeat_check_has_none(self, config, tmp_path):
        probe = db.Task(id=-1, status="running", source_type="heartbeat", user_id=USER, prompt="")
        runtime = self._run(
            config, probe, tmp_path / "control",
            lambda argv, **_k: subprocess.CompletedProcess(argv, 0, "", ""),
            egress_hosts=frozenset(),
        )
        assert runtime.checkpoint is None and runtime.proxy_ctx.checkpoint is None
        assert outbound.SOCKET_VAR not in runtime.proxy_ctx.base_env
        assert outbound.HOLD_VAR not in runtime.proxy_ctx.base_env

    def test_a_socket_that_cannot_be_made_stops_nothing(self, config, task, tmp_path, caplog):
        with patch.object(
            checkpoint_module.UnixSocketServer, "start", side_effect=OSError("no room"),
        ):
            checkpoint = Checkpoint(config, task, socket_path=tmp_path / "x.sock")
            checkpoint.start()
        assert len(_warnings(caplog)) == 1
        assert checkpoint.ask(Outgoing("shell", SITE)) == Verdict(True)
        checkpoint.close()
        assert len(_rows(config)) == 1


@pytest.mark.parametrize("broken", ["istota.outbound.evidence.keep", "istota.outbound.evidence.root"])
def test_evidence_that_cannot_be_kept_costs_nothing_else(config, task, monkeypatch, caplog, broken):
    from istota.session.session_log import (
        SessionLogIdentity, SessionLogPolicy, SessionLogWriter, resolve_session_log_dir,
    )

    log = SessionLogWriter(
        resolve_session_log_dir(config.db_path), SessionLogIdentity(task.id, 1, USER), SessionLogPolicy())
    log.open()
    log.close()
    monkeypatch.setattr(broken, _broken)
    checkpoint = Checkpoint(config, task)
    checkpoint.ask(Outgoing("shell", SITE))
    checkpoint.done("shell", SITE, bytes_sent=9000)
    checkpoint.close()
    assert len(_rows(config)) == 1
    with db.get_db(config.db_path) as conn:
        assert [finding.destination for finding in store.list_findings(conn)] == [SITE]
        assert conn.execute("SELECT COUNT(*) FROM traffic_evidence").fetchone()[0] == 0
    [message] = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert f"task={task.id}" in message and SITE not in message
