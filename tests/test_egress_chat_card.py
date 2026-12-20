"""A job's declared requests decided from a card under the web-chat reply that
filed them (#1336, step 2).

The card belongs under the task whose CRON.md text the sync parsed, and the link is a
content digest held on both sides: `egress_refused.file_digest` is the digest of the
text the sync read when it first filed a declared row, and `tasks.cron_md_digest` is
the digest of the text a task left behind. First writer wins on a row, as `origin`
does, and a runtime refusal carries no digest at all, so a name a page chose never
joins a task.
"""

import hashlib

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.cron_loader import CronJob, content_digest, sync_cron_jobs_to_db
from istota.rooms import egress
from istota.scheduler import _sync_cron_files
from istota.storage import get_user_cron_path

USER = "alice"
SUBJECT = "cron:probe"
HOST = "news.example.com"
OTHER = "api.example.com"
PAGE_HOST = "page-chose.example.net"
D1 = content_digest("first text")
D2 = content_digest("second text")


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "istota.db"
    db.init_db(p)
    return p


@pytest.fixture
def conn(path):
    with db.get_db(path) as c:
        yield c


def _job(**fields) -> CronJob:
    fields.setdefault("name", "probe")
    fields.setdefault("cron", "0 0 1 1 *")
    fields.setdefault("prompt", "check the news")
    return CronJob(**fields)


def _sync(conn, *jobs, **kwargs):
    return sync_cron_jobs_to_db(conn, USER, list(jobs), **kwargs)


def _digests(conn, subject=SUBJECT) -> dict[str, str | None]:
    rows = conn.execute(
        "SELECT entry, file_digest FROM egress_refused WHERE user_id = ? AND subject = ?",
        (USER, subject),
    ).fetchall()
    return {row["entry"]: row["file_digest"] for row in rows}


class TestContentDigest:
    def test_it_is_the_sha256_hex_of_the_utf8_text(self):
        text = "# Jobs\n\nrelease watch — café\n"
        assert content_digest(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()

    def test_different_text_differs(self):
        assert content_digest("a") != content_digest("a\n")


class TestSyncRecordsTheDigest:
    def test_a_declared_host_carries_the_digest(self, conn):
        _sync(conn, _job(egress=(HOST, OTHER)), file_digest=D1)
        assert _digests(conn) == {HOST: D1, OTHER: D1}

    def test_a_raised_reach_carries_the_digest(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)), file_digest=D1)
        assert _digests(conn) == {"open": D1, HOST: D1}

    def test_a_sync_without_one_records_none(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)))
        assert _digests(conn) == {"open": None, HOST: None}

    def test_a_later_sync_leaves_the_first_digest(self, conn):
        """First writer wins: a tick reading other text does not move the row."""
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _sync(conn, _job(egress=(HOST, OTHER)), file_digest=D2)
        assert _digests(conn) == {HOST: D1, OTHER: D2}

    def test_a_reopened_request_keeps_its_first_digest(self, conn):
        """An edit re-asks a raised reach with `reopen`, on the conflict path."""
        _sync(conn, _job(reach="full"), file_digest=D1)
        _sync(conn, _job(reach="full", prompt="check the news twice"), file_digest=D2)
        assert _digests(conn) == {"open": D1}

    def test_a_runtime_refusal_carries_none(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        assert _digests(conn) == {PAGE_HOST: None}

    def test_a_name_a_page_chose_gets_none_once_the_file_declares_it(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _sync(conn, _job(egress=(PAGE_HOST,)), file_digest=D2)
        assert _digests(conn) == {PAGE_HOST: None}

    def test_note_refused_writes_it_on_insert_only(self, conn):
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D1)
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D2, reopen=True)
        assert _digests(conn) == {HOST: D1}


class TestTheSchedulerPassesTheTextItRead:
    def test_the_rows_carry_the_digest_of_the_parsed_file(self, tmp_path, path):
        mount = tmp_path / "mount"
        text = (
            "# Scheduled Jobs\n\n```toml\n[[jobs]]\nname = \"probe\"\n"
            "cron = \"0 9 * * *\"\nprompt = \"p\"\nreach = \"full\"\n"
            f"egress = [\"{HOST}\"]\n```\n"
        )
        cron_path = mount / get_user_cron_path(USER, "istota").lstrip("/")
        cron_path.parent.mkdir(parents=True)
        cron_path.write_text(text)
        config = Config(
            db_path=path, workspace_path=mount, temp_dir=tmp_path / "temp",
            users={USER: UserConfig()},
        )
        with db.get_db(path) as c:
            _sync_cron_files(c, config)
            assert _digests(c) == {"open": content_digest(text), HOST: content_digest(text)}


class TestTaskDigest:
    def test_it_records_the_digest_on_the_task(self, conn):
        task_id = db.create_task(conn, "make a job", USER, source_type="web")
        db.record_task_cron_md_digest(conn, task_id, D1)
        row = conn.execute("SELECT cron_md_digest FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row["cron_md_digest"] == D1

    def test_a_new_task_has_none(self, conn):
        task_id = db.create_task(conn, "hello", USER, source_type="web")
        row = conn.execute("SELECT cron_md_digest FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assert row["cron_md_digest"] is None


class TestMigration:
    def test_an_old_database_gets_both_columns_and_the_index(self, tmp_path):
        p = tmp_path / "old.db"
        db.init_db(p)
        with db.get_db(p) as c:
            c.execute("DROP INDEX idx_tasks_cron_md_digest")
            c.execute("ALTER TABLE tasks DROP COLUMN cron_md_digest")
            c.execute("ALTER TABLE egress_refused DROP COLUMN file_digest")
            c.commit()
            assert "file_digest" not in {
                r["name"] for r in c.execute("PRAGMA table_info(egress_refused)")
            }
        db.init_db(p)
        with db.get_db(p) as c:
            assert "cron_md_digest" in {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}
            assert "file_digest" in {
                r["name"] for r in c.execute("PRAGMA table_info(egress_refused)")
            }
            index = c.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_tasks_cron_md_digest'"
            ).fetchone()
        assert index is not None
        assert "WHERE cron_md_digest IS NOT NULL" in index["sql"]

    def test_existing_rows_have_no_digest(self, tmp_path):
        p = tmp_path / "old.db"
        db.init_db(p)
        with db.get_db(p) as c:
            c.execute("DROP INDEX idx_tasks_cron_md_digest")
            c.execute("ALTER TABLE tasks DROP COLUMN cron_md_digest")
            c.execute("ALTER TABLE egress_refused DROP COLUMN file_digest")
            task_id = db.create_task(c, "before", USER, source_type="web")
            c.execute(
                "INSERT INTO egress_refused (user_id, subject, entry, origin) "
                "VALUES (?, ?, ?, 'declared')",
                (USER, SUBJECT, HOST),
            )
            c.commit()
        db.init_db(p)
        with db.get_db(p) as c:
            task = c.execute("SELECT cron_md_digest FROM tasks WHERE id = ?", (task_id,)).fetchone()
            assert task["cron_md_digest"] is None
            assert _digests(c) == {HOST: None}
