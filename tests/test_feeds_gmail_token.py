"""The Gmail token a scheduled feeds poll reads labels with.

The daemon mints it in ``scheduler._execute_skill_task`` and hands it to one
child process. What is held here: who gets it, what it may do, what the child
does with it, and, through the real process, that mail ends as entries.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from istota import db
from istota.config import load_config
from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.cli import cli
from istota.feeds.models import FeedsContext, FetchResult, GmailAccess, SourcePollResult
from istota.scheduler import _execute_skill_task, _sync_feeds_module_jobs
from istota.skills import feeds as feeds_skill
from tests.support.fake_gmail import FakeGmail, newsletter

TOKEN = "placeholder-narrowed-token"
WIDE = "placeholder-wide-token"
READ = "https://www.googleapis.com/auth/gmail.readonly"
FULL = "https://www.googleapis.com/auth/gmail.modify"
DRIVE = "https://www.googleapis.com/auth/drive.readonly"
TOKEN_VAR, REFUSED_VAR = "FEEDS_GMAIL_TOKEN", "FEEDS_GMAIL_REFUSED"
DEAD = {"error": "invalid_grant", "error_description": "Token has been revoked."}


class Google:
    """Google's token endpoint."""

    def __init__(self):
        self.asked: list[list[str]] = []
        self.answer = lambda scopes: httpx.Response(
            200, json={"access_token": TOKEN, "expires_in": 3600, "scope": " ".join(scopes)})

    def post(self, url, *, data, timeout):
        assert url == "https://oauth2.googleapis.com/token"
        self.asked.append(data["scope"].split())
        return self.answer(self.asked[-1])


class Install:
    """Two users with feeds, the scheduler's jobs, and a child that is not run."""

    def __init__(self, root, monkeypatch):
        for name in ("workspace", "tmp"):
            (root / name).mkdir()
        path = root / "config.toml"
        path.write_text(
            f'db_path = "{root / "istota.db"}"\n'
            f'workspace_path = "{root / "workspace"}"\n'
            f'temp_dir = "{root / "tmp"}"\n'
            '[google_workspace]\nenabled = true\nclient_id = "id"\nclient_secret = "placeholder"\n'
            f'scopes = ["{READ}", "{FULL}", "{DRIVE}"]\n'
            '[users.alice]\n[users.bob]\n'
        )
        db.init_db(root / "istota.db")
        self.config = load_config(path)
        self.google = Google()
        self.env: dict[str, str] | None = None
        monkeypatch.setattr(httpx, "post", self.google.post)
        with self.framework() as conn:
            _sync_feeds_module_jobs(conn, self.config)

    def framework(self):
        return db.get_db(self.config.db_path)

    def job(self, name="_module.feeds.run_scheduled", user="alice"):
        with self.framework() as conn:
            [row] = conn.execute(
                "SELECT id FROM scheduled_jobs WHERE user_id = ? AND name = ?", (user, name))
        return row["id"]

    def feeds(self, user="alice"):
        path = self.config.module_db_path(user, "feeds")
        path.parent.mkdir(parents=True, exist_ok=True)
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            # Or the child adds the bundled feeds, and fetches them.
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) "
                "VALUES ('feeds_default_opml_seeded_at', 'test')")
            conn.commit()
        return feeds_db.connect(path)

    def add_source(self, user="alice", *, next_poll_at=None, claimed_until=None):
        with self.feeds(user) as conn:
            source = sources.add_source(conn, "gmail:Newsletters")
            conn.execute(
                "UPDATE feed_sources SET next_poll_at = ?, poll_claimed_until = ?",
                (next_poll_at, claimed_until))
            conn.commit()
        return source.id

    def grant(self, *scopes, user="alice"):
        with self.framework() as conn:
            db.upsert_google_token(
                conn, user, WIDE, "placeholder-refresh", "2099-01-01T00:00:00+00:00",
                json.dumps(scopes))

    def task(self, **over):
        return db.Task(**{
            "id": 7, "status": "running", "source_type": "scheduled", "user_id": "alice",
            "prompt": "", "skill": "feeds", "skill_args": '["run-scheduled"]',
            "scheduled_job_id": self.job(), **over,
        })

    def run(self, monkeypatch, **over):
        """What the child would be given: (token, refused)."""
        def capture(cmd, **kwargs):
            self.env = kwargs["env"]
            return SimpleNamespace(returncode=0, stdout='{"status": "ok"}', stderr="")

        with monkeypatch.context() as patched:
            patched.setattr("istota.scheduler._run_capture", capture)
            patched.setattr("istota.scheduler.discover_calendars_for_task", lambda *a: [])
            ran = _execute_skill_task(self.task(**over), self.config)
        assert ran.ok, ran.output
        return self.env.get(TOKEN_VAR), self.env.get(REFUSED_VAR)


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    for name in (TOKEN_VAR, REFUSED_VAR, "ISTOTA_CONFIG_PATH"):
        monkeypatch.delenv(name, raising=False)
    return Install(tmp_path, monkeypatch)


@pytest.fixture
def ready(install):
    """Every condition holds."""
    install.add_source()
    install.grant(READ, DRIVE)
    return install


def _later(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def _in_four_minutes():
    return _later(minutes=4)


# ---------------------------------------------------------------------------
# Who gets one
# ---------------------------------------------------------------------------


def test_the_module_job_with_a_source_due_gets_a_token_for_reading_gmail_alone(ready, monkeypatch):
    assert ready.run(monkeypatch) == (TOKEN, None)
    assert ready.google.asked == [[READ]]


def test_a_full_grant_is_narrowed_as_far_as_google_goes(install, monkeypatch):
    install.add_source()
    install.grant(FULL, DRIVE)
    assert install.run(monkeypatch) == (TOKEN, None)
    assert install.google.asked == [[FULL]]


@pytest.mark.parametrize("skill,args", [
    ("kv", ["run-scheduled"]),
    ("feeds", ["poll"]),
    ("feeds", ["list"]),
    ("feeds", ["prune"]),
    ("feeds", []),
    ("feeds", ["run-scheduled", "--limit", "5"]),
    ("feeds", ["add", "run-scheduled"]),
])
def test_no_other_skill_or_verb_gets_one(ready, monkeypatch, skill, args):
    assert ready.run(monkeypatch, skill=skill, skill_args=json.dumps(args)) == (None, None)
    assert ready.google.asked == []


@pytest.mark.parametrize("args", [["run-scheduled"], ["poll"], ["list"]])
def test_no_feeds_process_holds_the_whole_google_connection(ready, monkeypatch, args):
    """A skill process is given every skill's variables, this one among them,
    and the feeds' reads what strangers wrote."""
    ready.run(monkeypatch, skill="kv", skill_args='["list"]')
    assert WIDE in ready.env.values()
    ready.run(monkeypatch, skill_args=json.dumps(args))
    assert WIDE not in ready.env.values()


def _cron_job(install):
    with install.framework() as conn:
        return conn.execute(
            "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, skill, "
            "skill_args, enabled) VALUES ('alice', 'my-feeds', '* * * * *', '', 'feeds', "
            "'[\"run-scheduled\"]', 1)").lastrowid


@pytest.mark.parametrize("job", [
    pytest.param(lambda install: None, id="no job"),
    pytest.param(lambda install: 9999, id="a job that is gone"),
    pytest.param(_cron_job, id="a CRON.md job"),
    pytest.param(lambda install: install.job("_module.feeds.prune"), id="the prune job"),
    pytest.param(lambda install: install.job(user="bob"), id="another user's poll"),
])
def test_only_the_users_own_module_job_gets_one(ready, monkeypatch, job):
    assert ready.run(monkeypatch, scheduled_job_id=job(ready)) == (None, None)
    assert ready.google.asked == []


@pytest.mark.parametrize("source", [
    pytest.param(None, id="no source"),
    pytest.param({"next_poll_at": _later(hours=1)}, id="not due"),
    pytest.param({"claimed_until": _in_four_minutes}, id="being polled"),
    pytest.param({"user": "bob"}, id="another user's source"),
])
def test_nothing_is_minted_without_a_source_due(install, monkeypatch, source):
    install.grant(READ)
    with install.feeds() as conn:
        feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title=None, site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30)
        conn.commit()
    if source is not None:
        # A claim ends sooner than a full run can take to get here from collection.
        install.add_source(**{k: v() if callable(v) else v for k, v in source.items()})
    assert install.run(monkeypatch) == (None, None)
    assert install.google.asked == []


def test_a_feeds_database_that_is_not_there_is_not_made(install, monkeypatch):
    install.grant(READ)
    assert install.run(monkeypatch) == (None, None)
    assert not install.config.module_db_path("alice", "feeds").exists()


def test_a_feeds_database_that_cannot_be_read_gets_none_and_the_poll_still_runs(
    ready, monkeypatch, caplog,
):
    ready.config.module_db_path("alice", "feeds").write_bytes(b"not a database" * 400)
    assert ready.run(monkeypatch) == (None, None)
    assert "DatabaseError" in caplog.text and ready.google.asked == []


def test_a_value_the_daemon_was_started_with_is_not_passed_on(ready, monkeypatch):
    for name in (TOKEN_VAR, REFUSED_VAR):
        monkeypatch.setenv(name, "inherited")
    ready.config.security.passthrough_env_vars = [TOKEN_VAR, REFUSED_VAR]
    assert ready.run(monkeypatch) == (TOKEN, None)
    assert ready.run(monkeypatch, skill_args='["list"]') == (None, None)


# ---------------------------------------------------------------------------
# When there is none
# ---------------------------------------------------------------------------


def test_the_access_the_user_has_to_put_right_is_named(install, monkeypatch):
    install.add_source()
    assert install.run(monkeypatch) == (None, "not_connected")
    install.grant(DRIVE)
    assert install.run(monkeypatch) == (None, "access_not_granted")
    install.grant(READ)
    install.config.google_workspace.scopes = [DRIVE]
    assert install.run(monkeypatch) == (None, "access_not_granted")
    install.config.google_workspace.enabled = False
    assert install.run(monkeypatch) == (None, "not_connected")
    assert install.google.asked == []


def test_a_dead_connection_asks_for_a_new_one_and_google_is_not_asked_again(ready, monkeypatch):
    ready.google.answer = lambda scopes: httpx.Response(400, json=DEAD)
    assert ready.run(monkeypatch) == (None, "reconnect_needed")
    assert ready.run(monkeypatch) == (None, "reconnect_needed")
    assert len(ready.google.asked) == 1


def _raise(scopes):
    raise RuntimeError(f"{TOKEN} {WIDE}")


@pytest.mark.parametrize("answer", [
    pytest.param(lambda scopes: httpx.Response(503, text="unavailable"), id="unavailable"),
    pytest.param(lambda scopes: httpx.Response(400, json={"error": "invalid_scope"}),
                 id="narrowing refused"),
    pytest.param(lambda scopes: httpx.Response(
        200, json={"access_token": TOKEN, "scope": f"{READ} {DRIVE}"}), id="wider than asked"),
    pytest.param(lambda scopes: httpx.Response(200, json={"access_token": 5}), id="not text"),
])
def test_google_not_giving_a_narrow_token_never_gets_the_wide_one(ready, monkeypatch, answer):
    ready.google.answer = answer
    assert ready.run(monkeypatch) == (None, "token_error")
    # Every skill job is given gws's own variable, which this poll does not read.
    held = {name for name, value in ready.env.items() if WIDE in value or TOKEN in value}
    assert held <= {"GOOGLE_WORKSPACE_CLI_TOKEN"}
    # Not the end of the connection: the next poll asks again.
    assert ready.run(monkeypatch) == (None, "token_error")
    assert len(ready.google.asked) == 2


def test_an_error_while_minting_leaves_the_ordinary_poll_alone(ready, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    monkeypatch.setattr(
        "istota.credentials.google_tokens.narrowed_token_for", lambda *a, **k: _raise(a))
    assert ready.run(monkeypatch) == (None, "token_error")
    assert "RuntimeError" in caplog.text
    assert TOKEN not in caplog.text and WIDE not in caplog.text


def test_a_token_that_is_given_is_not_logged(ready, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    ready.run(monkeypatch)
    assert TOKEN not in caplog.text and WIDE not in caplog.text


def test_the_database_is_free_while_google_is_asked(ready, monkeypatch):
    given = ready.google.answer

    def answer(scopes):
        with sqlite3.connect(ready.config.db_path, timeout=0) as other:
            other.execute("UPDATE scheduled_jobs SET last_error = 'written meanwhile'")
            other.commit()
            # A reader still in its snapshot would hold this back.
            assert other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        return given(scopes)

    ready.google.answer = answer
    assert ready.run(monkeypatch) == (TOKEN, None)


# ---------------------------------------------------------------------------
# What the child does with it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("argv,given", [
    (["run-scheduled"], GmailAccess(token=TOKEN, refused="token_error")),
    (["poll"], None),
    (["list"], None),
    (["add", "--url", "https://example.com/feed.xml"], None),
])
def test_the_variables_are_gone_before_any_verb_runs(monkeypatch, capsys, argv, given):
    monkeypatch.setenv(TOKEN_VAR, TOKEN)
    monkeypatch.setenv(REFUSED_VAR, "token_error")
    seen = []

    def run(args, *, gmail=None):
        seen.append((TOKEN_VAR in os.environ or REFUSED_VAR in os.environ, gmail))
        return {"status": "ok"}

    monkeypatch.setattr(feeds_skill, "_run", run)
    feeds_skill.main(argv)
    assert seen == [(False, given)]
    assert TOKEN not in capsys.readouterr().out


def test_the_variables_are_gone_when_the_arguments_are_refused(monkeypatch, capsys):
    monkeypatch.setenv(TOKEN_VAR, TOKEN)
    with pytest.raises(SystemExit):
        feeds_skill.main(["no-such-verb"])
    assert TOKEN_VAR not in os.environ


def test_the_token_is_in_no_repr(tmp_path):
    ctx = FeedsContext(
        user_id="alice", data_dir=tmp_path, db_path=tmp_path / "feeds.db",
        gmail=GmailAccess(token=TOKEN))
    assert TOKEN not in repr(ctx) and TOKEN not in str(ctx.gmail)


class Run:
    """``feeds run-scheduled`` with both halves replaced."""

    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_FEEDS_SKIP_DEFAULT_SEED", "1")
        self.ctx = FeedsContext(
            user_id="alice", data_dir=tmp_path, db_path=tmp_path / "feeds.db",
            gmail=GmailAccess(token=TOKEN))
        self.framework = tmp_path / "istota.db"
        db.init_db(self.framework)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(self.framework))
        self.feeds: list = []
        self.sources: list = []
        self.asked: dict[str, dict] = {}
        monkeypatch.setattr("istota.feeds.poller.poll_due_feeds", self._feeds)
        monkeypatch.setattr("istota.feeds.providers.gmail.poll_due_sources", self._sources)

    def _feeds(self, conn, **kwargs):
        self.asked["feeds"] = kwargs
        if isinstance(self.feeds, Exception):
            raise self.feeds
        return [
            (SimpleNamespace(id=n, url=result.feed_url), result, 0)
            for n, result in enumerate(self.feeds)
        ]

    def _sources(self, ctx, **kwargs):
        conn = kwargs["framework_conn"]
        if conn is not None:
            kwargs["found"] = conn.execute("SELECT COUNT(*) FROM auth_mail_ids").fetchone()[0]
            with pytest.raises(sqlite3.OperationalError):
                conn.execute("DELETE FROM auth_mail_ids")
        self.asked["sources"] = kwargs
        if isinstance(self.sources, Exception):
            raise self.sources
        return self.sources

    def __call__(self, *argv):
        from click.testing import CliRunner

        ran = CliRunner().invoke(
            cli, argv or ["run-scheduled"], obj=self.ctx, standalone_mode=False)
        return ran, json.loads(ran.stdout) if ran.stdout else None


@pytest.fixture
def run(tmp_path, monkeypatch):
    return Run(tmp_path, monkeypatch)


def test_the_two_halves_share_one_budget(run, monkeypatch):
    monkeypatch.setattr("istota.feeds.cli.monotonic", lambda: 1000.0)
    run()
    assert run.asked["feeds"]["max_run_seconds"] == 120
    assert run.asked["sources"]["deadline"] == 1180
    assert run.asked["sources"]["token"] == TOKEN and run.asked["sources"]["refused"] is None
    assert run.asked["sources"]["now"].tzinfo is not None
    assert run.asked["sources"]["found"] == 0


@pytest.mark.parametrize("argv", [["run-scheduled"], ["poll"]])
def test_a_run_the_daemon_gave_nothing_leaves_the_sources_alone(run, argv):
    """A CRON.md job may run the same verb. It must not mark a source failed."""
    run.ctx.gmail = None
    _, out = run(*argv)
    assert run.asked["feeds"]["max_run_seconds"] == 180
    assert "sources" not in run.asked and out["status"] == "ok"


def test_only_the_scheduled_run_reads_sources(run):
    run("poll")
    assert "sources" not in run.asked


def test_a_refusal_reaches_the_sources(run):
    run.ctx.gmail = GmailAccess(refused="not_connected")
    run()
    assert run.asked["sources"]["token"] is None
    assert run.asked["sources"]["refused"] == "not_connected"


@pytest.mark.parametrize("path", [None, "missing.db", "."])
def test_a_framework_database_that_cannot_be_opened_is_none(run, monkeypatch, tmp_path, path):
    if path is None:
        monkeypatch.delenv("ISTOTA_DB_PATH")
    else:
        monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / path))
    _, out = run()
    assert run.asked["sources"]["framework_conn"] is None
    assert not (tmp_path / "missing.db").exists() and out["status"] == "ok"


@pytest.mark.parametrize("results,status,errors,throttled", [
    ([], "ok", 0, 0),
    ([SourcePollResult(1, new_entries=3, more=True)], "ok", 0, 0),
    ([SourcePollResult(1, reason="not_connected")], "ok", 0, 0),
    ([SourcePollResult(1, reason="access_not_granted")], "ok", 0, 0),
    ([SourcePollResult(1, reason="reconnect_needed")], "ok", 0, 0),
    ([SourcePollResult(1), SourcePollResult(2, reason="label_not_found")], "partial_error", 1, 0),
    ([SourcePollResult(1, reason="token_error")], "partial_error", 1, 0),
    ([SourcePollResult(1, rate_limited=True)], "partial_error", 0, 1),
    ([SourcePollResult(1), SourcePollResult(2, rate_limited=True)], "ok", 0, 1),
])
def test_what_the_run_reports(run, results, status, errors, throttled):
    run.sources = results
    ran, out = run()
    assert ran.exit_code == 0
    assert (out["status"], out["errors"], out["throttled"]) == (status, errors, throttled)
    assert out["new_entries"] == sum(r.new_entries for r in results)
    assert [(s["source_id"], s["reason"]) for s in out["sources"]] == [
        (r.source_id, r.reason) for r in results]


def test_a_feed_that_failed_is_still_counted_beside_the_sources(run):
    run.feeds = [FetchResult(feed_url="https://example.com/feed.xml", error="HTTP 500")]
    run.sources = [SourcePollResult(1, new_entries=2)]
    _, out = run()
    assert (out["status"], out["errors"], out["polled"], out["new_entries"]) == (
        "partial_error", 1, 1, 2)


def test_the_sources_failing_leaves_what_the_feeds_did(run, caplog):
    run.feeds = [FetchResult(feed_url="https://example.com/feed.xml")]
    run.sources = sqlite3.OperationalError(f"locked {TOKEN}")
    ran, out = run()
    assert ran.exit_code == 0
    assert (out["status"], out["errors"], out["polled"]) == ("partial_error", 1, 1)
    assert "OperationalError" in caplog.text
    assert TOKEN not in ran.stdout + ran.stderr + caplog.text


def test_the_feeds_failing_does_not_stop_the_sources(run):
    run.feeds = sqlite3.OperationalError("locked")
    ran, _ = run()
    assert "sources" in run.asked
    # The run still fails, as it did before there were sources.
    assert isinstance(ran.exception, sqlite3.OperationalError)


# ---------------------------------------------------------------------------
# Through the real process
# ---------------------------------------------------------------------------

_CHILD = """\
import runpy, sys
from istota.mail import gmail_api
gmail_api.API_BASE = {base!r}
module, sys.argv[1:] = sys.argv[1], sys.argv[2:]
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


def test_mail_under_the_label_ends_as_entries(ready, monkeypatch, tmp_path):
    """The module job's own child, with only Gmail's address changed."""
    monkeypatch.setattr("istota.scheduler.discover_calendars_for_task", lambda *a: [])
    mailbox = FakeGmail()
    mailbox.add(newsletter(
        subject="Issue 12", html="<p>The tide tables are out.</p>",
        headers=[("List-Id", "The Weekly Ledger <weekly-ledger.example.com>")]))
    mailbox.add(newsletter(subject="Low tide"))
    mailbox.add(newsletter(subject="Elsewhere"), labels=("INBOX", "Label_2"))
    with mailbox.served() as base:
        shim = tmp_path / "child.py"
        shim.write_text(_CHILD.format(base=base))
        monkeypatch.setattr(
            "istota.lib.skill_module.skill_argv",
            lambda module, args: [sys.executable, "-P", str(shim), module, *args])
        ran = _execute_skill_task(ready.task(), ready.config)

    assert ran.ok, ran.output + ran.stderr
    report = json.loads(ran.output)
    assert (report["status"], report["new_entries"]) == ("ok", 2), report
    with ready.feeds() as conn:
        entries = conn.execute(
            "SELECT f.title AS feed, e.title, e.content_text FROM feed_entries e "
            "JOIN feeds f ON f.id = e.feed_id ORDER BY e.id").fetchall()
        [source] = sources.list_sources(conn)
    assert [(e["feed"], e["title"]) for e in entries] == [
        ("The Weekly Ledger", "Issue 12"), ("Harbour Notes", "Low tide")]
    assert entries[0]["content_text"] == "The tide tables are out."
    assert source.last_error is None and source.last_fetched_at
    assert {c.headers["authorization"] for c in mailbox.calls} == {f"Bearer {TOKEN}"}
    assert TOKEN not in ran.stdout + ran.stderr


def test_a_refusal_ends_on_the_source(install, monkeypatch):
    """The same process, for a user who never connected Google."""
    monkeypatch.setattr("istota.scheduler.discover_calendars_for_task", lambda *a: [])
    install.add_source()
    ran = _execute_skill_task(install.task(), install.config)
    assert ran.ok and json.loads(ran.output)["status"] == "ok", ran.output
    with install.feeds() as conn:
        [source] = sources.list_sources(conn)
    assert source.last_error == "Google is not connected. Connect it in Settings."
    assert source.last_error_reason == "not_connected" and source.error_count == 0
    assert source.next_poll_at > datetime.now(timezone.utc).isoformat()
