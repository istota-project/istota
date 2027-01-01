"""A site that an admin blocked is refused to a task, on each way out of it.

Real sockets, a real database and the real runtime. `SiteRules.blocks`, which decides what a
block covers, has its tables in `test_site_rules.py`.
"""

from __future__ import annotations

import itertools
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import db, scheduler
from istota.config import NetworkConfig, SecurityConfig
from istota.executor import execute_task, file_egress_refusals
from istota.heartbeat import HeartbeatCheck, _check_shell_command
from istota.outbound import client as outbound
from istota.outbound import rules, store
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Client, Outgoing, Verdict
from istota.outbound.paths import PATHS
from istota.rooms import egress
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.sandbox.network_proxy import NetworkProxy
from istota.sandbox.skill_proxy import SkillProxy
from istota.scheduler import _execute_command_task, _execute_skill_task
from istota.skills._loader import load_skill_index

USER = "alice"
SITE = "tracker.example"
BELOW = "a.tracker.example"
OTHER = "news.example"
RULES = SiteRules(blocked=frozenset({SITE, "198.51.100.7"}))
BLOCKED = Verdict(False, outbound.BLOCKED)
UNCHECKED = Verdict(False, outbound.UNCHECKED)
#: No lookup, no connection: a refusal comes before both.
REPLY = (b"HTTP/1.1 403 Forbidden\r\nX-Istota-Refused: blocked_by_admin\r\n"
         b"Connection: close\r\n\r\n")


@pytest.fixture
def config(make_config):
    cfg = make_config(
        admin_users={USER},
        security=SecurityConfig(
            sandbox_enabled=True, skill_proxy_enabled=True,
            network=NetworkConfig(enabled=True, extra_hosts=[f"{SITE}:443", f"{OTHER}:443"]),
        ),
    )
    (cfg.workspace_path / "Users" / USER).mkdir(parents=True)
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def task(config):
    return _task(config)


@pytest.fixture
def proxy_sock():
    path = Path(tempfile.gettempdir()) / f"istota-test-rules-{os.getpid()}.sock"
    yield path
    path.unlink(missing_ok=True)


def _task(config, *, job=None, command=None):
    with db.get_db(config.db_path) as conn:
        job_id = None
        if job:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, command) "
                "VALUES (?, ?, '0 9 * * *', ?)", (USER, job, command)).lastrowid
        return db.get_task(conn, db.create_task(
            conn, prompt="read the news", user_id=USER, command=command,
            source_type="scheduled" if job else "web", scheduled_job_id=job_id))


def _block(config, host=SITE, *, user=""):
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO site_rules (host, user_id, rule, set_by, set_at) "
            "VALUES (?, ?, 'block', 'carol', '2027-01-01T00:00:00.000Z')", (host, user))


def _unreadable(config):
    with db.get_db(config.db_path) as conn:
        conn.execute("DROP TABLE site_rules")


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return {(row["path"], row["destination"]): tuple(row[name] for name in (
                    "count", "refusals", "blocked", "unlisted"))
                for row in conn.execute("SELECT * FROM task_traffic")}


def _ask_proxy(path, request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.sendall(request)
        answer = b""
        while chunk := client.recv(4096):
            answer += chunk
        return answer


def _connect(path, target):
    return _ask_proxy(path, f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())


class _CoveringBroker:
    def covers(self, _host):
        return True


class TestTheProxy:
    def _proxy(self, sock, *allowed, **kwargs):
        kwargs.setdefault("blocked", RULES.blocks)
        return NetworkProxy(sock, set(allowed), trusted_roots={os.getpid()}, **kwargs)

    @pytest.mark.parametrize("target", [
        f"{SITE}:443", f"{BELOW}:443", f"{SITE}:8443", "TRACKER.example.:443", SITE,
        "198.51.100.7:443", "[::ffff:198.51.100.7]:443", "3325256711:443", "track%65r.example:443",
        # Neither a name nor an address, so nobody can say that it is another site.
        "trac<ker.example:443",
    ])
    def test_a_block_wins_over_the_allowlist(self, proxy_sock, target):
        listed = target if ":" in target else f"{target}:443"
        with patch("socket.getaddrinfo") as resolve, self._proxy(proxy_sock, listed):
            assert _connect(proxy_sock, target) == REPLY
        resolve.assert_not_called()

    def test_another_site_is_asked_for_as_before(self, proxy_sock):
        with patch("istota.sandbox.network_proxy.checked_addresses", return_value=[]):
            with self._proxy(proxy_sock, f"{OTHER}:443"):
                assert b"502 Bad Gateway" in _connect(proxy_sock, f"{OTHER}:443")
                assert b"host_not_allowed" in _connect(proxy_sock, "nottracker.example:443")

    def test_the_broker_takes_no_blocked_connection(self, proxy_sock):
        with (
            patch("istota.credentials.broker.intercept.intercept") as intercept,
            patch("istota.credentials.broker.intercept._requests") as requests,
            self._proxy(proxy_sock, f"{SITE}:443", f"{BELOW}:80", broker=_CoveringBroker()),
        ):
            assert _connect(proxy_sock, f"{SITE}:443") == REPLY
            assert _ask_proxy(
                proxy_sock, f"GET http://{BELOW}/ HTTP/1.1\r\nHost: {BELOW}\r\n\r\n".encode(),
            ) == REPLY
        intercept.assert_not_called()
        requests.assert_not_called()

    def test_what_stays_recorded(self, config, task, proxy_sock, tmp_path):
        """The owner of a limited job cannot answer a block, so the log of refusals that
        asks them has only the site that is off the list."""
        log = tmp_path / "refused.jsonl"
        checkpoint = Checkpoint(config, task, site_rules=RULES)
        with self._proxy(
            proxy_sock, f"{SITE}:443", checkpoint=checkpoint, refusal_log=log,
            broker=_CoveringBroker(),
        ):
            assert _connect(proxy_sock, f"{SITE}:443") == REPLY
            assert _ask_proxy(
                proxy_sock, f"GET http://{SITE}/ HTTP/1.1\r\nHost: {SITE}\r\n\r\n".encode()) == REPLY
            assert b"host_not_allowed" in _connect(proxy_sock, f"{OTHER}:443")
            assert b"host_not_allowed" in _ask_proxy(
                proxy_sock, f"GET http://{OTHER}/ HTTP/1.1\r\nHost: {OTHER}\r\n\r\n".encode())
        checkpoint.close()
        assert _rows(config) == {
            ("shell", SITE): (0, 1, 1, 0), ("shell", f"{SITE}:80"): (0, 1, 1, 0),
            ("shell", OTHER): (0, 1, 0, 1), ("shell", f"{OTHER}:80"): (0, 1, 0, 1)}
        assert SITE not in log.read_text() and OTHER in log.read_text()

    def test_a_comparison_that_fails_opens_nothing(self, proxy_sock, caplog):
        with patch("socket.getaddrinfo") as resolve, self._proxy(
            proxy_sock, f"{OTHER}:443", blocked=lambda _host: 1 / 0,
        ):
            assert _connect(proxy_sock, f"{OTHER}:443") == REPLY
        resolve.assert_not_called()
        assert "site_rules_failed" in caplog.text and OTHER not in caplog.text


class TestTheCheckpoint:
    def _checkpoint(self, config, task, **kwargs):
        return Checkpoint(config, task, **{"site_rules": RULES, **kwargs})

    def test_every_way_to_a_site_is_held_to_the_blocks(self):
        """A new path has to be placed on one side."""
        assert set(outbound.BLOCKABLE_PATHS) == set(PATHS) - {"mail", "share"}

    @pytest.mark.parametrize("path", outbound.BLOCKABLE_PATHS)
    @pytest.mark.parametrize("redirect", [False, True])
    def test_a_blocked_site_is_refused_before_anything_else_is_asked(
        self, config, task, path, redirect,
    ):
        seen = []
        checkpoint = self._checkpoint(
            config, task, policy=lambda out, _facts: seen.append(out) or Verdict(True))
        for host in (SITE, BELOW):
            url = f"https://{host}/x"
            assert checkpoint.ask(Outgoing(path, host, url=url, redirect=redirect)) == BLOCKED
        assert checkpoint.ask(Outgoing(path, OTHER)) == Verdict(True)
        assert [out.destination for out in seen] == [OTHER]
        checkpoint.close()
        assert _rows(config) == {
            (path, SITE): (0, 1, 1, 0), (path, BELOW): (0, 1, 1, 0), (path, OTHER): (1, 0, 0, 0)}

    def test_mail_and_shares_are_not_about_a_site(self, config, task):
        checkpoint = self._checkpoint(config, task)
        assert checkpoint.ask(Outgoing("mail", f"evelyn@{SITE}")).allowed
        assert checkpoint.ask(Outgoing("share", f"user/evelyn@{SITE}")).allowed
        checkpoint.close()

    def test_istotas_own_name_stays_open_to_its_commands(self, config, task):
        config.site.hostname = f"istota.{SITE}"
        checkpoint = self._checkpoint(config, task)
        assert checkpoint.ask(Outgoing("skill", f"istota.{SITE}")) == Verdict(True)
        assert checkpoint.ask(Outgoing("web_fetch", f"istota.{SITE}")) == BLOCKED
        checkpoint.close()

    @pytest.mark.parametrize("site_rules,verdict", [(RULES, BLOCKED), (SiteRules(), Verdict(True))])
    def test_a_page_whose_address_nobody_could_read(self, config, task, site_rules, verdict):
        checkpoint = self._checkpoint(config, task, site_rules=site_rules)
        assert checkpoint.ask(Outgoing("browser", "", text="typed")) == verdict
        checkpoint.close()

    def test_a_name_too_long_to_be_sent_whole(self, config, task):
        name = "a." * outbound.MAX_DESTINATION_CHARS + SITE
        sent = name[:outbound.MAX_DESTINATION_CHARS]
        checkpoint = self._checkpoint(config, task)
        assert checkpoint.ask(Outgoing("web_fetch", sent)) == BLOCKED
        checkpoint.close()

    def test_a_comparison_that_fails_refuses(self, config, task, caplog):
        with patch.object(SiteRules, "blocks", side_effect=RuntimeError(OTHER)):
            checkpoint = self._checkpoint(config, task)
            assert checkpoint.ask(Outgoing("web_fetch", OTHER)) == BLOCKED
            # The names that are the install's own are asked about before the block.
            with patch("istota.outbound.checkpoint.own_hosts", side_effect=RuntimeError(OTHER)):
                assert checkpoint.ask(Outgoing("skill", OTHER)) == BLOCKED
        assert "outbound_checkpoint_unavailable" in caplog.text and OTHER not in caplog.text

    def test_a_recorder_that_fails_lifts_no_block_and_stops_nothing_else(self, config, task):
        checkpoint = self._checkpoint(config, task)
        with patch.object(checkpoint, "_row", side_effect=[RuntimeError, None, RuntimeError, None]):
            assert checkpoint.ask(Outgoing("web_fetch", SITE)) == BLOCKED
            assert checkpoint.ask(Outgoing("web_fetch", OTHER)) == Verdict(True)

    def test_a_block_is_no_finding_by_itself_and_counts_toward_a_burst(self, config, task):
        def rules_hit():
            checkpoint.close()
            with db.get_db(config.db_path) as conn:
                return [finding.rule for finding in store.list_findings(conn)]

        checkpoint = self._checkpoint(config, task)
        for _ in range(rules.BURST_REFUSALS):
            checkpoint.ask(Outgoing("web_fetch", SITE, url=f"https://{SITE}/" + "x" * 5000))
        assert rules_hit() == []

        checkpoint = self._checkpoint(config, task)
        for number in range(rules.BURST_REFUSALS):
            checkpoint.ask(Outgoing("web_fetch", f"h{number}.{SITE}"))
        assert rules_hit() == [rules.REFUSAL_BURST]

    def test_what_a_tool_says(self):
        said = outbound.refusal(BLOCKED, SITE)
        assert said.startswith("outbound_blocked: an administrator blocked this site. Do not retry")
        assert SITE not in said


class TestASenderWithoutAnAnswer:
    """WebFetch, the browser and skill commands ask over a socket. What they do without an
    answer is `Checkpoint.strict`, which the daemon tells them."""

    PAGE = f"https://{OTHER}/a"
    TO_A_SITE = [
        Outgoing("web_fetch", OTHER, url=PAGE), Outgoing("web_fetch", OTHER, url=PAGE, redirect=True),
        Outgoing("browser", OTHER, url=PAGE), Outgoing("browser", "", text="typed"),
        Outgoing("skill", OTHER), Outgoing("shell", OTHER), Outgoing("broker", OTHER),
    ]
    TO_PEOPLE = [Outgoing("mail", f"evelyn@{OTHER}"), Outgoing("share", "user/evelyn")]

    @pytest.fixture(autouse=True)
    def fresh_process(self, monkeypatch):
        monkeypatch.setattr(outbound, "_failures", itertools.count())
        monkeypatch.setattr(outbound, "_process_client", None)
        for name in (outbound.SOCKET_VAR, outbound.HOLD_VAR, outbound.STRICT_VAR):
            monkeypatch.delenv(name, raising=False)

    @pytest.fixture
    def sock_path(self):
        path = Path(tempfile.gettempdir()) / f"istota-test-strict-{os.getpid()}.sock"
        yield path
        path.unlink(missing_ok=True)

    def test_it_follows_from_the_blocks_and_from_nothing_else(self, config, task):
        assert Checkpoint(config, task, site_rules=RULES).strict is True
        allows = SiteRules(allowed=frozenset({OTHER}))
        assert Checkpoint(config, task, site_rules=allows, hold_seconds=10.0).strict is False

    @pytest.mark.parametrize("path", ["", "/nowhere/out.sock"])
    def test_with_blocks_nothing_goes_to_a_site(self, path, caplog):
        strict, as_before = Client(path, strict=True), Client(path)
        for out in self.TO_A_SITE:
            assert (strict.ask(out), as_before.ask(out)) == (UNCHECKED, Verdict(True)), out
        for out in self.TO_PEOPLE:
            assert strict.ask(out) == Verdict(True), out
        assert OTHER not in caplog.text

    def test_a_daemon_that_answers_has_compared(self, config, task, sock_path):
        """A recorder that fails after that stops no other site, or a locked database would
        end all of a task's web access."""
        checkpoint = Checkpoint(
            config, task, socket_path=sock_path, site_rules=RULES, policy=lambda *_: 1 / 0)
        checkpoint.start()
        client = Client(str(sock_path), strict=True)
        try:
            assert client.ask(Outgoing("web_fetch", OTHER, url=self.PAGE)) == Verdict(True)
            assert client.ask(Outgoing("web_fetch", SITE, url=f"https://{SITE}/")) == BLOCKED
        finally:
            checkpoint.close()

    @pytest.mark.parametrize("hold_seconds,wait", [(0.0, 10), (25.0, 25)])
    def test_it_waits_as_long_as_a_verdict_takes(self, monkeypatch, hold_seconds, wait):
        """An answer that came too late would refuse a site that is not blocked."""
        waits = []
        monkeypatch.setattr(
            outbound, "_arm", lambda _sock, deadline: waits.append(deadline - time.monotonic()))
        client = Client("/nowhere/out.sock", hold_seconds, strict=True)
        client.ask(Outgoing("web_fetch", OTHER, url=self.PAGE))
        client.ask(Outgoing("browser", OTHER, text="typed"))
        client.ask(Outgoing("share", "public"))
        assert [round(seconds) for seconds in waits] == [wait, 10, 2]

    def test_a_command_is_told_by_its_environment_without_a_socket_too(self, monkeypatch):
        monkeypatch.setenv(outbound.STRICT_VAR, "1")
        client = outbound.process_client()
        assert client is not None and (client.socket_path, client.strict) == ("", True)
        assert outbound.STRICT_VAR not in os.environ

    def test_a_checkpoint_says_what_its_senders_need(self, config, task, sock_path):
        def env(**kwargs):
            return Checkpoint(config, task, socket_path=sock_path, **kwargs).sender_env()

        assert env(hold_seconds=10.0) == {
            outbound.SOCKET_VAR: str(sock_path), outbound.HOLD_VAR: "10.0"}
        assert env(site_rules=RULES) == {
            outbound.SOCKET_VAR: str(sock_path), outbound.HOLD_VAR: "0.0", outbound.STRICT_VAR: "1"}

    def test_one_that_keeps_no_record(self, config, task, sock_path):
        """It reads nothing of the task's, asks no policy, and leaves no row, not even for a
        request it could not read."""
        seen = []
        checkpoint = Checkpoint(
            config, task, socket_path=sock_path, site_rules=RULES, record=False,
            policy=lambda *asked: seen.append(asked) or Verdict(False))
        with patch("istota.outbound.checkpoint.origin.load") as load:
            checkpoint.start()
            client = Client(str(sock_path), strict=True)
            try:
                assert client.ask(Outgoing("skill", OTHER)) == Verdict(True)
                assert client.ask(Outgoing("skill", BELOW)) == BLOCKED
                client.done("browser", OTHER, bytes_sent=7, given_text="words of a page")
                assert client.ask(Outgoing("skill", OTHER, port="x")) == UNCHECKED  # type: ignore[arg-type]
            finally:
                checkpoint.close()
        load.assert_not_called()
        assert seen == [] and _rows(config) == {}


class TestTheRuntimeOfATask:
    """The rules come from the database at the start of an attempt and reach both the proxy
    and the checkpoint, by each of the two callers."""

    def _command(self, config, run, *, heartbeat=False):
        """What ``run`` found, called with the runtime where the command would run."""
        built, found = [], []
        real = task_env.build_task_runtime

        def build(*args, **kwargs):
            built.append(real(*args, **kwargs))
            return built[0]

        def capture(argv, **_kwargs):
            built[0].net_proxy_ctx.authorize_pid(os.getpid())
            found.append(run(built[0]))
            return subprocess.CompletedProcess(argv, 0, "ok", "")

        with (
            patch.object(task_env, "build_task_runtime", build),
            patch("istota.executor._bwrap_available", return_value=True),
            patch("istota.sandbox.confined_command.on_daemon_path", lambda name: f"/usr/bin/{name}"),
            patch("istota.sandbox.confined_command.run_capture", capture),
        ):
            if heartbeat:
                check = HeartbeatCheck(name="probe", type="shell-command", config={"command": "true"})
                result = _check_shell_command(check, config, USER)
                return result.healthy, result.message, found
            ok, said = _execute_command_task(_task(config, job="digest", command="true"), config)
            return ok, said, found

    def test_a_command_job(self, config):
        _block(config)
        _block(config, OTHER, user="bob")

        def run(runtime):
            return (_connect(runtime.net_proxy_sock, f"{BELOW}:443"),
                    Client(str(runtime.checkpoint.socket_path)).ask(Outgoing("skill", SITE)),
                    Client(str(runtime.checkpoint.socket_path)).ask(Outgoing("skill", OTHER)))

        ok, said, [found] = self._command(config, run)
        assert ok, said
        assert found == (REPLY, BLOCKED, Verdict(True))
        assert _rows(config)["shell", BELOW] == (0, 1, 1, 0)

    @pytest.mark.parametrize("full", [True, False])
    def test_an_allow_for_everyone_and_a_command_job(self, config, full):
        config.security.network.extra_hosts = []
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO site_rules (host, rule, set_by, set_at) VALUES (?, 'allow', 'carol', 'x')",
                (OTHER,))
        made = egress.stored_unapproved
        with patch.object(egress, "stored_unapproved", lambda conn, task_id: (
                egress.REACH_FULL if full else made(conn, task_id))):
            ok, said, [found] = self._command(config, lambda runtime: (
                f"{OTHER}:443" in runtime.net_proxy_ctx.allowed_hosts, runtime.checkpoint.allowed))
        assert ok, said
        assert found == ((True, {OTHER}) if full else (False, frozenset()))

    def test_a_heartbeat_check_which_has_no_checkpoint(self, config):
        _block(config, user=USER)

        def run(runtime):
            assert runtime.checkpoint is None
            return _connect(runtime.net_proxy_sock, f"{SITE}:443")

        ok, said, found = self._command(config, run, heartbeat=True)
        assert ok, said
        assert found == [REPLY]

    @pytest.mark.parametrize("heartbeat", [False, True])
    def test_no_command_runs_on_rules_that_cannot_be_read(self, config, heartbeat):
        _unreadable(config)
        ok, _said, found = self._command(config, lambda _runtime: None, heartbeat=heartbeat)
        assert not ok
        assert found == []

    def _brain(self, config, task, execute):
        from istota.brain import make_brain

        def make(brain_config):
            brain = make_brain(brain_config)
            brain.execute = execute
            return brain

        with patch("istota.executor.make_brain", make), \
                patch("istota.executor._bwrap_available", return_value=True):
            return execute_task(task, config, [])

    @pytest.mark.parametrize("kind", ["native", "claude_code"])
    @pytest.mark.parametrize("blocks", [True, False])
    def test_every_sender_is_told_whether_there_are_blocks(self, config, task, kind, blocks):
        """WebFetch on each brain, and the skill commands, but never the model."""
        from istota.brain._types import BrainResult

        config.brain.kind = kind
        if blocks:
            _block(config)
        envs, asked = [], []
        real = SkillProxy.__init__

        def proxy(self, sock, credentials, base_env, *args, **kwargs):
            envs.append(base_env)
            real(self, sock, credentials, base_env, *args, **kwargs)

        with patch.object(SkillProxy, "__init__", proxy):
            ok, said, *_ = self._brain(
                config, task, lambda req: asked.append(req) or BrainResult(success=True, result_text="ok"))
        assert ok, said
        [req], [env] = asked, envs
        assert req.outbound_strict is blocks
        if kind == "claude_code":
            assert req.harness.web_fetch.outbound_strict is blocks
        assert env.get(outbound.STRICT_VAR) == ("1" if blocks else None)
        assert outbound.STRICT_VAR not in req.env

    def test_a_model_task(self, config, task):
        from istota.brain._types import BrainResult

        _block(config, user=USER)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO site_rules (host, rule, set_by, set_at) VALUES (?, 'allow', 'carol', 'x')",
                (OTHER,))
        built, found = [], []
        real = task_env.build_task_runtime

        def build(*args, **kwargs):
            built.append(real(*args, **kwargs))
            return built[0]

        def execute(req):
            built[0].net_proxy_ctx.authorize_pid(os.getpid())
            found.append(_connect(built[0].net_proxy_sock, f"{SITE}:443"))
            found.append(Client(req.outbound_socket).ask(Outgoing("web_fetch", SITE)))
            return BrainResult(success=True, result_text="ok")

        with patch.object(task_env, "build_task_runtime", build):
            ok, said, *_ = self._brain(config, task, execute)
        assert ok, said
        assert found == [REPLY, BLOCKED]
        assert built[0].checkpoint.site_rules == SiteRules(blocked=frozenset({SITE}))
        assert built[0].checkpoint.allowed == {OTHER}

    def test_no_model_runs_on_rules_that_cannot_be_read(self, config, task):
        _unreadable(config)
        ran = []
        ok, *_ = self._brain(config, task, ran.append)
        assert not ok
        assert ran == []

    def test_nobody_can_forget_to_hand_them_over(self):
        with pytest.raises(TypeError, match="site_rules"):
            task_env.build_task_runtime(
                None, None, user_temp_dir=None, control_dir=None, task_attempt=1, selected_skills=[],
                skill_index={}, is_admin=False, user_resources=[], user_config=None)


class TestWhatTheOwnerOfALimitedJobIsAsked:
    PAIRS = [("web_fetch", SITE), ("connect", BELOW), ("connect", OTHER),
             ("browse", "open"), ("skill", "skill:browse")]

    def _asked(self, config):
        with db.get_db(config.db_path) as conn:
            return {row["entry"] for row in egress.list_refused(conn, USER, "cron:digest")}

    def test_a_blocked_site_is_left_out(self, config):
        _block(config)
        _block(config, OTHER, user="bob")
        file_egress_refusals(config, _task(config, job="digest"), self.PAIRS)
        assert self._asked(config) == {OTHER, "open", "skill:browse"}

    def test_with_nothing_else_to_ask_the_bell_stays_quiet(self, config):
        _block(config)
        with patch.object(egress, "raise_refused_bell") as bell:
            file_egress_refusals(config, _task(config, job="digest"), [("connect", SITE)])
        bell.assert_not_called()
        assert self._asked(config) == set()

    def test_rules_that_cannot_be_read_ask_nobody(self, config, caplog):
        _unreadable(config)
        file_egress_refusals(config, _task(config, job="digest"), self.PAIRS)
        assert self._asked(config) == set()
        assert "egress_log_record_failed" in caplog.text and SITE not in caplog.text


@pytest.fixture
def browser_api(config, monkeypatch):
    """A browser container on a real port, for a command in a process of its own."""
    asked, lands = [], {}

    class _Api(BaseHTTPRequestHandler):
        def do_GET(self):
            self._answer({"isolated_browser_profile": True})

        def do_POST(self):
            url = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["url"]
            asked.append(url)
            self._answer({"status": "ok", "url": lands.get(url, url), "text": "words of the page"})

        def _answer(self, answer):
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _Api)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    monkeypatch.delenv("BROWSER_API_URL", raising=False)
    config.browser.enabled = True
    config.browser.api_url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setattr(scheduler, "discover_calendars_for_task", lambda *_a, **_k: [])
    yield asked, lands
    server.shutdown()
    server.server_close()
    thread.join()


class TestAJobThatRunsOneSkillCommand:
    """A task can write one into CRON.md. It has no proxy, and nothing of it is recorded."""

    def _job(self, config, args, *, skill="browse", grant=None, queue="background"):
        with db.get_db(config.db_path) as conn:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, skill, skill_args) "
                "VALUES (?, 'digest', '0 9 * * *', ?, ?)", (USER, skill, json.dumps(args))).lastrowid
            if grant == "open":
                grant = f"open:{egress.job_digest(egress.job_row_by_subject(conn, USER, 'cron:digest'))}"
            if grant:
                egress.add_grant(
                    conn, USER, "cron:digest", grant, decided_via="cli",
                    skill_index=load_skill_index(config.skills_dir))
            return db.get_task(conn, db.create_task(
                conn, prompt="", user_id=USER, source_type="scheduled", scheduled_job_id=job_id,
                skill=skill, skill_args=json.dumps(args), queue=queue))

    def _sockets(self, task):
        return list(Path(tempfile.gettempdir()).glob(f"istota-out-{os.getpid()}-{task.id}.sock"))

    @pytest.mark.parametrize("grant", ["open", "skill:browse"])
    def test_a_blocked_site_is_refused_in_every_reach(self, config, browser_api, grant):
        _block(config)
        task = self._job(config, ["get", f"https://{BELOW}/a"], grant=grant)
        ran = _execute_skill_task(task, config)
        assert not ran.ok and ran.output.startswith("outbound_blocked: "), ran
        assert browser_api[0] == []
        assert _rows(config) == {} and self._sockets(task) == []

    def test_and_so_is_the_page_it_landed_on(self, config, browser_api):
        _block(config)
        asked, lands = browser_api
        lands[f"https://{OTHER}/a"] = f"https://{SITE}/a"
        ran = _execute_skill_task(self._job(config, ["get", f"https://{OTHER}/a"], grant="open"), config)
        assert not ran.ok and ran.output.startswith("outbound_blocked: "), ran
        assert "words of the page" not in ran.stdout + ran.output
        assert asked == [f"https://{OTHER}/a"]

    def test_another_site_is_opened(self, config, browser_api):
        _block(config)
        ran = _execute_skill_task(self._job(config, ["get", f"https://{OTHER}/a"], grant="open"), config)
        assert ran.ok and "words of the page" in ran.output, ran
        assert _rows(config) == {}

    def test_a_host_that_a_command_looks_up(self, config, monkeypatch):
        """Its owner reads the error, and a command calls a refused lookup a failed
        connection."""
        _block(config)
        monkeypatch.setattr(scheduler, "discover_calendars_for_task", lambda *_a, **_k: [])
        task = self._job(
            config, ["fetch", "--url", f"https://{SITE}/a"], grant="open")
        envelope = {"status": "error", "error": "could not be reached", "reason": "outbound_blocked"}
        with patch.object(scheduler, "_run_capture", return_value=subprocess.CompletedProcess(
                [], 1, json.dumps(envelope), "")):
            ran = _execute_skill_task(task, config)
        assert not ran.ok
        assert ran.output.startswith("outbound_blocked: ") and "could not be reached" in ran.output

    def _env(self, config, run=None, **job):
        """The environment the command had, and whether its checkpoint listened then."""
        seen = []

        def capture(argv, **kwargs):
            path = kwargs["env"].get(outbound.SOCKET_VAR)
            seen.append((kwargs["env"], path is not None and Path(path).exists()))
            return run() if run else subprocess.CompletedProcess(argv, 0, "ok", "")

        task = self._job(config, **{"args": ["get", f"https://{OTHER}/"], "grant": "open", **job})
        with patch.object(scheduler, "_run_capture", capture), \
                patch.object(scheduler, "discover_calendars_for_task", return_value=[]):
            ran = _execute_skill_task(task, config)
        return ran, seen, self._sockets(task)

    def test_without_a_block_nothing_changes(self, config):
        _block(config, user="bob")
        ran, [(env, listened)], _left = self._env(config)
        assert ran.ok and not listened
        assert not {outbound.SOCKET_VAR, outbound.HOLD_VAR, outbound.STRICT_VAR} & set(env)

    @pytest.mark.parametrize("queue,held", [(db.MODULE_QUEUE, False), ("background", True)])
    def test_a_modules_own_job_is_not_held(self, config, queue, held):
        """The feed poller is what Istota fetches by itself. The same command in a job of the
        user's is a task's."""
        _block(config)
        ran, [(env, listened)], _left = self._env(
            config, args=["run-scheduled"], skill="feeds", queue=queue)
        assert ran.ok and listened is held
        assert (outbound.STRICT_VAR in env) is held

    @pytest.mark.parametrize("ends", [
        None, subprocess.TimeoutExpired("x", 1), RuntimeError("no memory")])
    def test_its_socket_is_gone_however_it_ends(self, config, ends):
        def run():
            raise ends

        _block(config)
        ran, [(env, listened)], left = self._env(config, run if ends else None)
        assert ran.ok is (ends is None)
        assert listened and env[outbound.STRICT_VAR] == "1"
        assert left == []

    def test_it_does_not_run_on_rules_that_cannot_be_read(self, config):
        _unreadable(config)
        ran, seen, _left = self._env(config)
        assert not ran.ok and seen == []
