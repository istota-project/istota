"""A CRON.md edit that asks for less takes the wider approval away (#1386)."""

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.cron_loader import (
    CronJob,
    parse_cron_document,
    render_jobs_block,
    sync_cron_jobs_to_db,
)
from istota.rooms import egress
from istota.rooms.scopes import reach_for_task
from istota.skills._types import SkillMeta

USER = "alice"
SUBJECT = "cron:probe"
INDEX = {"browse": SkillMeta(name="browse", description="x", egress="external")}
HOST = "example.com"
OTHER = "example.org"


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "istota.db"
    db.init_db(p)
    return p


@pytest.fixture
def conn(path):
    with db.get_db(path) as c:
        yield c


@pytest.fixture
def config(path, tmp_path):
    return Config(db_path=path, temp_dir=tmp_path / "temp", users={USER: UserConfig()})


def _job(**fields) -> CronJob:
    return CronJob(name="probe", cron="0 9 * * *", prompt=fields.pop("prompt", "check"), **fields)


def _sync(conn, job, ceiling="limited"):
    asked = sync_cron_jobs_to_db(conn, USER, [job], ceiling=ceiling)
    conn.commit()
    return asked


def _parsed(config, *lines) -> CronJob:
    body = "\n".join(lines)
    return parse_cron_document(
        f'```toml\n[[jobs]]\nname = "probe"\ncron = "0 9 * * *"\nprompt = "check"\n{body}\n```\n',
        config, USER,
    ).jobs[0]


def _row(conn):
    return egress.job_row_by_subject(conn, USER, SUBJECT)


def _grant(conn, entry):
    egress.add_grant(conn, USER, SUBJECT, entry, decided_via="web", skill_index=INDEX)
    egress.clear_refused(conn, USER, SUBJECT, entry)
    conn.commit()


def _stamp(conn, task):
    return conn.execute(
        "SELECT egress_unapproved FROM tasks WHERE id = ?", (task.id,),
    ).fetchone()[0]


def _approve(conn, entry):
    egress.approve_job(conn, USER, SUBJECT, entry, egress.job_digest(_row(conn)), decided_via="web")
    conn.commit()


def _kinds(conn) -> set[str]:
    return {e.split(":")[0] for e in egress.grants_for(conn, USER, SUBJECT)}


def _asked(conn) -> set[str]:
    return {row["entry"] for row in egress.list_refused(conn, USER, SUBJECT)}


def _task(conn, stamp=None):
    task_id = db.create_task(
        conn, prompt="check", user_id=USER, source_type="scheduled",
        scheduled_job_id=_row(conn)["id"],
    )
    conn.execute("UPDATE tasks SET egress_unapproved = ? WHERE id = ?", (stamp, task_id))
    return db.get_task(conn, task_id)


def _reach(conn, task=None):
    return reach_for_task(conn, task or _task(conn), skill_index=INDEX)


class TestReachNarrowed:
    @pytest.mark.parametrize("before,kind,after", [
        ("full", "open", "limited"), ("full", "open", "public"), ("full", "open", ""),
        ("public", "public", "limited"), ("public", "public", ""),
    ])
    def test_the_wider_approval_goes(self, conn, before, kind, after):
        _sync(conn, _job(reach=before))
        _approve(conn, kind)
        assert _reach(conn).egress_hosts is None
        _sync(conn, _job(reach=after))
        reach = _reach(conn)
        assert reach.egress_hosts == frozenset() and not reach.public
        assert kind not in _kinds(conn)

    @pytest.mark.parametrize("before,kind", [("full", "open"), ("public", "public")])
    def test_restoring_the_old_value_asks_again(self, conn, before, kind):
        _sync(conn, _job(reach=before))
        _approve(conn, kind)
        _sync(conn, _job(reach="limited"))
        assert _asked(conn) == set()
        _sync(conn, _job(reach=before))
        assert _asked(conn) == {kind}
        assert _reach(conn).egress_hosts == frozenset()

    def test_an_edit_to_the_prompt_in_the_same_save_still_narrows(self, conn):
        _sync(conn, _job(reach="full"))
        _approve(conn, "open")
        _sync(conn, _job(reach="public", prompt="another"))
        assert _asked(conn) == {"public"}
        assert _kinds(conn) == set()

    def test_full_to_public_runs_public_where_that_needs_no_approval(self, conn):
        _sync(conn, _job(reach="full"), ceiling="public")
        _approve(conn, "open")
        _sync(conn, _job(reach="public"), ceiling="public")
        assert _reach(conn, _task(conn, "public")).public

    def test_a_narrower_approval_than_the_file_stays(self, conn):
        _sync(conn, _job(reach="public"))
        _approve(conn, "public")
        _sync(conn, _job(reach="full"))
        assert "public" in _kinds(conn)

    def test_a_job_whose_file_never_stated_a_reach_keeps_its_seeded_approval(self, conn):
        _sync(conn, _job())
        _approve(conn, "open")
        _sync(conn, _job())
        _sync(conn, _job(egress=(HOST,)))
        assert _reach(conn).egress_hosts is None

    def test_an_approval_left_from_before_goes_on_the_next_sync(self, conn):
        _sync(conn, _job(reach="full"))
        _approve(conn, "open")
        conn.execute("UPDATE scheduled_jobs SET reach = 'limited'")
        assert _reach(conn).egress_hosts == frozenset()
        _sync(conn, _job(reach="limited"))
        assert _kinds(conn) == set()

    def test_open_cannot_be_approved_against_the_file(self, conn):
        _sync(conn, _job(reach="limited"))
        with pytest.raises(egress.EntryRefused):
            _approve(conn, "open")


class TestQueuedOccurrences:
    def test_a_queued_one_narrows(self, conn):
        _sync(conn, _job(reach="full"))
        _approve(conn, "open")
        task = _task(conn)
        _sync(conn, _job(reach="limited"))
        assert _reach(conn, task).egress_hosts == frozenset()

    @pytest.mark.parametrize("stamp,after,expected", [
        ("full", "limited", None), ("full", "public", "public"), ("public", "limited", None),
        (None, "public", None),
    ])
    def test_what_it_would_get_unapproved_narrows_too(self, conn, stamp, after, expected):
        _sync(conn, _job(reach="full"), ceiling="full")
        task = _task(conn, stamp)
        _sync(conn, _job(reach=after), ceiling="full")
        assert _stamp(conn, task) == expected

    def test_a_running_one_is_left(self, conn):
        _sync(conn, _job(reach="full"), ceiling="full")
        task = _task(conn, "full")
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task.id,))
        _sync(conn, _job(reach="limited"), ceiling="full")
        assert _stamp(conn, task) == "full"


class TestHostsNarrowed:
    def test_a_host_taken_out_loses_its_approval(self, conn):
        _sync(conn, _job(egress=(HOST, OTHER)))
        _grant(conn, HOST)
        _grant(conn, OTHER)
        _sync(conn, _job(egress=(OTHER,)))
        assert egress.grants_for(conn, USER, SUBJECT) == {OTHER}
        assert not any(HOST in entry for entry in _reach(conn).egress_hosts)
        _sync(conn, _job(egress=(HOST, OTHER)))
        assert _asked(conn) == {HOST}

    def test_a_skill_taken_out_loses_its_approval(self, conn):
        _sync(conn, _job(egress=("skill:browse",)))
        _grant(conn, "skill:browse")
        _sync(conn, _job())
        assert egress.grants_for(conn, USER, SUBJECT) == set()

    def test_a_host_the_file_never_named_stays(self, conn):
        _sync(conn, _job(egress=(OTHER,)))
        _grant(conn, HOST)
        _sync(conn, _job())
        assert egress.grants_for(conn, USER, SUBJECT) == {HOST}


class TestATypoIsNotANarrowing:
    def test_a_mistyped_reach_runs_limited_and_keeps_the_approval(self, conn, config):
        _sync(conn, _parsed(config, 'reach = "full"'))
        _approve(conn, "open")
        _sync(conn, _parsed(config, 'reach = "ful"'))
        assert _reach(conn).egress_hosts == frozenset()
        _sync(conn, _parsed(config, 'reach = "full"'))
        assert _reach(conn).egress_hosts is None

    def test_a_typo_on_the_way_to_removal_still_narrows(self, conn, config):
        _sync(conn, _parsed(config, 'reach = "full"'))
        _approve(conn, "open")
        _sync(conn, _parsed(config, 'reach = "ful"'))
        _sync(conn, _parsed(config))
        assert _kinds(conn) == set()

    def test_a_rewrite_for_another_field_keeps_the_typo(self, config):
        job = _parsed(config, 'reach = "ful"')
        assert 'reach = "ful"' in render_jobs_block([job])

    @pytest.mark.parametrize("line", [
        'egress = ["exa mple.com"]', 'egress = "example.com"',
    ])
    def test_a_mistyped_host_keeps_the_approval_until_the_list_reads(self, conn, config, line):
        _sync(conn, _parsed(config, f'egress = ["{HOST}"]'))
        _grant(conn, HOST)
        _sync(conn, _parsed(config, line))
        assert HOST in egress.grants_for(conn, USER, SUBJECT)
        _sync(conn, _parsed(config, f'egress = ["{OTHER}"]'))
        assert HOST not in egress.grants_for(conn, USER, SUBJECT)
