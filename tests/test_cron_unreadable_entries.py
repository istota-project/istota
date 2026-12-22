"""A CRON.md entry with a mistake in it keeps its job, and its owner is told (#1387)."""

from unittest.mock import patch

import pytest

from istota import cron_loader, db, scheduler
from istota.config import Config, UserConfig
from istota.notifications import store
from istota.notifications.resolvers import cron_entry
from istota.rooms import egress
from istota.webui import job_routes

USER = "alice"
GOOD = '[[jobs]]\nname = "good"\ncron = "0 9 * * *"\nprompt = "p"\n'
OTHER = '[[jobs]]\nname = "other"\ncron = "0 8 * * *"\nprompt = "q"\n'
FINE = '[[jobs]]\nname = "watch"\ncron = "* * * * *"\nprompt = "check"\nreach = "full"\n'
BROKEN = {
    "cron": FINE.replace("* * * * *", "61 * * *"),
    "timezone": FINE + 'timezone = "Mars/Olympus"\n',
    "both": FINE + 'command = "ls"\n',
    "no prompt": FINE.replace('prompt = "check"\n', ""),
}


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    mount = tmp_path / "mount"
    (mount / "Users" / USER / "istota" / "config").mkdir(parents=True)
    return Config(
        db_path=path, temp_dir=tmp_path / "temp", workspace_path=mount,
        users={USER: UserConfig()},
    )


@pytest.fixture
def sent():
    out = []
    with patch(
        "istota.notifications.delivery.send_notification",
        side_effect=lambda _config, _user, text, **_kw: (
            out.append(text) if text.startswith(cron_entry.TITLE) else None) or True,
    ):
        yield out


def _write(config, *entries):
    path = config.workspace_path / "Users" / USER / "istota" / "config" / "CRON.md"
    path.write_text("```toml\n" + "\n".join(entries) + "```\n")


def _tick(config, *entries):
    _write(config, *entries)
    with db.get_db(config.db_path) as conn:
        scheduler._sync_cron_files(conn, config)


def _row(config, name="watch"):
    with db.get_db(config.db_path) as conn:
        return db.get_scheduled_job_by_name(conn, USER, name)


def _names(config):
    with db.get_db(config.db_path) as conn:
        return {job.name for job in db.get_user_scheduled_jobs(conn, USER)}


def _notices(config, state="open"):
    with db.get_db(config.db_path) as conn:
        return [row[0] for row in conn.execute(
            "SELECT body FROM notifications WHERE source = ? AND state = ? ORDER BY id",
            (cron_entry.SOURCE, state),
        )]


def _seed(config):
    """A job with an approval, a run and a failure behind it."""
    _tick(config, GOOD, FINE)
    with db.get_db(config.db_path) as conn:
        row = egress.job_row_by_subject(conn, USER, "cron:watch")
        egress.approve_job(
            conn, USER, "cron:watch", "open", egress.job_digest(row), decided_via="web",
        )
        conn.execute(
            "UPDATE scheduled_jobs SET last_run_at = '2026-01-01 00:00:00', "
            "consecutive_failures = 2, last_error = 'boom', auto_disabled_at = NULL "
            "WHERE name = 'watch'"
        )
    return _row(config)


class TestTheJobIsKept:
    @pytest.mark.parametrize("entry", BROKEN.values(), ids=BROKEN)
    def test_with_everything_it_had_and_it_does_not_run(self, config, sent, entry):
        before = _seed(config)
        _tick(config, GOOD, entry)
        held = _row(config)
        assert held.id == before.id and held.file_error
        with db.get_db(config.db_path) as conn:
            assert egress.grants_for(conn, USER, "cron:watch")
            assert [j.name for j in db.get_enabled_scheduled_jobs(conn)] == ["good"]
            task_id, refusal = scheduler.run_scheduled_job_now(conn, config, held)
        assert task_id is None and "CRON.md" in refusal

        _tick(config, GOOD, FINE)
        after = _row(config)
        assert after == before
        with db.get_db(config.db_path) as conn:
            assert egress.job_state(
                egress.grants_for(conn, USER, "cron:watch"),
                egress.job_row_by_subject(conn, USER, "cron:watch"),
            ) == "open"

    def test_also_when_it_is_the_only_entry(self, config, sent):
        _tick(config, FINE)
        _tick(config, BROKEN["cron"])
        assert _row(config).file_error
        assert len(_notices(config)) == 1

    def test_an_entry_taken_out_still_goes(self, config, sent):
        _tick(config, GOOD, FINE, OTHER)
        _tick(config, GOOD, BROKEN["cron"])
        assert _names(config) == {"good", "watch"}
        _tick(config, BROKEN["cron"])
        assert _names(config) == {"watch"}
        _tick(config, GOOD)
        assert _names(config) == {"good"}

    def test_narrowing_in_the_corrected_entry_counts(self, config, sent):
        _seed(config)
        _tick(config, GOOD, BROKEN["cron"].replace('"full"', '"limited"'))
        _tick(config, GOOD, FINE.replace('"full"', '"limited"'))
        with db.get_db(config.db_path) as conn:
            assert egress.grants_for(conn, USER, "cron:watch") == frozenset()

    def test_a_precheck_that_ends_meanwhile_queues_nothing(self, config, sent):
        _seed(config)
        _tick(config, GOOD, BROKEN["cron"])
        with db.get_db(config.db_path) as conn:
            said = scheduler._queue_prompt_after_precheck(
                conn, config, None, _row(config), None)
        assert "nothing queued" in said

    def test_the_page_says_it_does_not_run_and_why(self, config, sent):
        _seed(config)
        _tick(config, GOOD, BROKEN["cron"])
        with patch.object(job_routes, "_options", return_value={}):
            jobs = {job["name"]: job for job in job_routes._listing(config, USER)["jobs"]}
        assert jobs["watch"]["state"] == "unreadable"
        assert "not a cron schedule" in jobs["watch"]["file_error"]
        assert jobs["watch"]["next_run_at"] is None
        assert jobs["watch"]["network"]["approvals"]
        assert "file_error" not in jobs["good"]


class TestTheOwnerIsTold:
    def test_once_for_a_mistake_however_many_syncs(self, config, sent):
        _seed(config)
        for _ in range(3):
            _tick(config, GOOD, BROKEN["cron"])
        assert len(_notices(config)) == len(sent) == 1
        assert "watch" in _notices(config)[0]

    def test_not_again_after_a_dismissal(self, config, sent):
        _tick(config, GOOD, BROKEN["cron"])
        with db.get_db(config.db_path) as conn:
            row_id = conn.execute(
                "SELECT id FROM notifications WHERE source = ?", (cron_entry.SOURCE,),
            ).fetchone()[0]
            store.dismiss(conn, row_id, USER)
        _tick(config, GOOD, BROKEN["cron"])
        assert len(sent) == 1 and _notices(config) == []

    def test_again_when_the_mistake_is_corrected_and_made_anew(self, config, sent):
        _tick(config, GOOD, BROKEN["cron"])
        _tick(config, GOOD, FINE)
        assert _notices(config) == []
        _tick(config, GOOD, BROKEN["cron"])
        assert len(sent) == 2

    def test_a_second_mistake_is_a_second_notice(self, config, sent):
        _tick(config, GOOD, BROKEN["cron"])
        _tick(config, GOOD, BROKEN["cron"], GOOD.replace('"good"', '"late"').replace("9", "99"))
        assert len(sent) == 2

    @pytest.mark.parametrize("entry", [
        '[[jobs]]\ncron = "0 9 * * *"\nprompt = "p"\n', '[[jobs]]\nname = 5\nprompt = "p"\n',
    ])
    def test_of_an_entry_without_a_name(self, config, sent, entry):
        _tick(config, GOOD, entry)
        assert len(sent) == 1
        assert _names(config) == {"good"}

    def test_of_a_file_that_does_not_load_at_all(self, config, sent):
        _seed(config)
        path = config.workspace_path / "Users" / USER / "istota" / "config" / "CRON.md"
        for text in ("```toml\n[[jobs]\n```\n", "```toml\n[[jobs]]\n"):
            path.write_text(text)
            with db.get_db(config.db_path) as conn:
                for _ in range(2):
                    scheduler._sync_cron_files(conn, config)
            assert len(_notices(config)) == 1
            assert _row(config).file_error is None
        assert len(sent) == 2
        _tick(config, GOOD, FINE)
        assert _notices(config) == []

    def test_of_a_mistyped_reach(self, config, sent):
        _tick(config, FINE.replace('"full"', '"ful"'))
        assert len(sent) == 1 and "reach" in _notices(config)[0]

    def test_of_a_room_the_owner_is_not_in(self, config, sent):
        _tick(config, GOOD, OTHER + 'room = "web-alice-000000000000"\n')
        assert _names(config) == {"good"}
        assert len(sent) == 1

    def test_not_of_a_prompt_file_the_sync_will_try_again(self, config, sent):
        _tick(config, GOOD, '[[jobs]]\nname = "f"\ncron = "0 9 * * *"\n'
              f'prompt_file = "/Users/{USER}/gone.txt"\n')
        assert sent == []

    def test_the_push_carries_nothing_from_the_file(self, config, sent):
        _tick(config, GOOD, BROKEN["cron"].replace("watch", "SECRET-NAME"))
        assert "SECRET-NAME" in _notices(config)[0]
        assert "SECRET-NAME" not in sent[0] and "61 *" not in sent[0]

    def test_a_file_full_of_mistakes_is_bounded(self, config, sent):
        broken = [BROKEN["cron"].replace("watch", f"j{i}") for i in range(40)]
        _tick(config, GOOD, *broken)
        assert len(sent) == cron_entry.MAX_NOTICES
        assert len(_names(config)) == 1

    def test_every_job_is_judged_by_its_own_parser_run(self, config):
        doc = cron_loader.parse_cron_document(
            f"```toml\n{GOOD}{BROKEN['cron']}{FINE}```\n", config, USER)
        assert doc.held == {}


def test_a_name_reserved_for_modules_is_reported(config):
    entry = FINE.replace("watch", "_module.mine")
    problem, = cron_loader.cron_document_errors(
        "```toml\n" + GOOD + entry + "```\n", config, USER,
    )
    assert "_module.mine" in problem and "reserved" in problem
    _tick(config, GOOD, entry)
    notice, = _notices(config)
    assert "module.mine" in notice and "reserved" in notice
    assert _names(config) == {"good"}


class TestAnEntryWhoseNameIsMistyped:
    def test_the_job_it_may_be_is_held_with_its_approvals(self, config, sent):
        before = _seed(config)
        _tick(config, GOOD, FINE.replace("name =", "nmae ="))
        assert _names(config) == {"good", "watch"}
        assert "no name" in _row(config).file_error
        with db.get_db(config.db_path) as conn:
            assert [j.name for j in db.get_enabled_scheduled_jobs(conn)] == ["good"]
        _tick(config, GOOD, FINE)
        assert _row(config) == before

    def test_and_goes_once_no_entry_can_be_it(self, config, sent):
        _seed(config)
        _tick(config, GOOD, FINE.replace("name =", "nmae ="))
        _tick(config, GOOD)
        assert _names(config) == {"good"}


@pytest.mark.parametrize("written", [
    'egress = ["https://news.example.com/feed", "b.example.com"]', "egress = 5",
    'egress = [["news.example.com"]]', "reach = 5", 'reach = "ful"',
])
def test_a_rewrite_for_another_job_keeps_an_access_field_that_does_not_read(config, sent, written):
    _tick(config, OTHER, GOOD + 'egress = ["news.example.com"]\n')
    with db.get_db(config.db_path) as conn:
        egress.add_grant(conn, USER, "cron:good", "news.example.com", decided_via="web")
    keep = "" if written.startswith("egress") else 'egress = ["news.example.com"]\n'
    _write(config, OTHER, GOOD + keep + written + "\n")
    assert cron_loader.update_job_enabled_in_cron_md(config, USER, "other", False)
    path = config.workspace_path / "Users" / USER / "istota" / "config" / "CRON.md"
    assert written in path.read_text()
    with db.get_db(config.db_path) as conn:
        scheduler._sync_cron_files(conn, config)
        assert egress.grants_for(conn, USER, "cron:good") == {"news.example.com"}


class TestAPromptFileThatDoesNotRead:
    GONE = (
        '[[jobs]]\nname = "watch"\ncron = "* * * * *"\n'
        f'prompt_file = "/Users/{USER}/gone.txt"\n'
    )

    @pytest.mark.parametrize("reach", ['reach = "limited"\n', 'reach = "public"\n', ""])
    def test_less_access_still_takes_effect(self, config, sent, reach):
        _seed(config)
        _tick(config, GOOD, self.GONE + reach)
        assert _row(config).prompt == "check"
        with db.get_db(config.db_path) as conn:
            assert egress.grants_for(conn, USER, "cron:watch") == frozenset()

    def test_a_host_taken_out_goes_and_more_waits(self, config, sent):
        two = 'reach = "limited"\negress = ["a.example.com", "b.example.com"]\n'
        _tick(config, GOOD, FINE.replace('reach = "full"\n', two))
        with db.get_db(config.db_path) as conn:
            for host in ("a.example.com", "b.example.com"):
                egress.add_grant(conn, USER, "cron:watch", host, decided_via="web")
        _tick(config, GOOD, self.GONE + 'reach = "full"\negress = ["b.example.com", "c.example.com"]\n')
        assert _row(config).reach == "limited"
        with db.get_db(config.db_path) as conn:
            assert egress.grants_for(conn, USER, "cron:watch") == {"b.example.com"}
