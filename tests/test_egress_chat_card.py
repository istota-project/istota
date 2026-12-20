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

from istota import cron_loader, db
from istota.config import Config, UserConfig
from istota.cron_loader import CronJob, content_digest, sync_cron_jobs_to_db
from istota.rooms import egress, private_replies
from istota.scheduler import _sync_cron_files
from istota.storage import get_user_cron_path
from istota.transport.sms import sms_conversation_token
from istota.transport.whatsapp import whatsapp_conversation_token

from .support.rooms import plain_talk_room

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

    def test_a_reopened_request_takes_the_new_digest(self, conn):
        """An edit re-asks a raised reach with `reopen`: a new filing from new text,
        so the card follows the edit that asked again (review of #1336)."""
        _sync(conn, _job(reach="full"), file_digest=D1)
        egress.dismiss_refused(conn, USER, SUBJECT, "open")
        _sync(conn, _job(reach="full", prompt="check the news twice"), file_digest=D2)
        assert _digests(conn) == {"open": D2}

    def test_a_runtime_refusal_carries_none(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        assert _digests(conn) == {PAGE_HOST: None}

    def test_a_name_a_page_chose_gets_none_once_the_file_declares_it(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _sync(conn, _job(egress=(PAGE_HOST,)), file_digest=D2)
        assert _digests(conn) == {PAGE_HOST: None}

    def test_note_refused_keeps_the_first_digest_on_a_plain_repeat(self, conn):
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D1)
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D2)
        assert _digests(conn) == {HOST: D1}

    def test_note_refused_takes_the_digest_of_a_reopen(self, conn):
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D1)
        egress.note_refused(conn, USER, SUBJECT, HOST, origin=egress.ORIGIN_DECLARED,
                            file_digest=D2, reopen=True)
        assert _digests(conn) == {HOST: D2}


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


def _private_room(conn, user=USER):
    return db.create_web_chat_room(conn, user, "general").token


def _shared_room(conn):
    token = db.create_web_chat_room(conn, USER, "Family").token
    db.add_web_room_member(conn, token, "bob")
    return token


def _incognito_room(conn):
    return db.create_web_chat_room(conn, USER, "Secret", incognito=True).token


def _task(conn, digest, *, room=None, source_type="web", user=USER):
    token = room if room is not None else _private_room(conn, user)
    task_id = db.create_task(
        conn, "add a weekly job", user, source_type=source_type, conversation_token=token,
    )
    db.record_task_cron_md_digest(conn, task_id, digest)
    return task_id


def _cards(conn, **kwargs):
    kwargs.setdefault("ceiling", "limited")
    kwargs.setdefault("user_tz", "UTC")
    return egress.declared_requests_by_task(conn, USER, **kwargs)


def _declared(item) -> list[str]:
    return sorted(
        entry["entry"] for entry in item["network"]["refused"]
        if entry["origin"] == egress.ORIGIN_DECLARED
    )


class TestTheJoin:
    def test_a_private_web_task_with_the_digest_gets_the_card(self, conn):
        _sync(conn, _job(cron="0 9 * * 1", reach="full", egress=(HOST, "skill:browse")),
              file_digest=D1)
        token = _private_room(conn)
        task_id = _task(conn, D1, room=token)
        job_id = conn.execute(
            "SELECT id FROM scheduled_jobs WHERE user_id = ? AND name = 'probe'", (USER,),
        ).fetchone()["id"]

        [item] = _cards(conn)

        assert item["task_id"] == task_id
        assert item["room_token"] == token
        assert item["subject"] == SUBJECT
        assert item["name"] == "probe"
        assert item["job_id"] == job_id
        assert item["cron"] == "0 9 * * 1"
        assert item["next_run_at"] == cron_loader.next_fire("0 9 * * 1", "UTC")
        assert item["network"]["subject"] == SUBJECT
        assert item["network"]["job"]["digest"]
        assert _declared(item) == [HOST, "open", "skill:browse"]

    def test_the_next_run_follows_the_users_zone(self, conn):
        _sync(conn, _job(cron="0 9 * * 1", egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        [item] = _cards(conn, user_tz="Pacific/Auckland")
        assert item["next_run_at"] == cron_loader.next_fire("0 9 * * 1", "Pacific/Auckland")
        assert item["next_run_at"] != cron_loader.next_fire("0 9 * * 1", "UTC")

    def test_a_disabled_job_has_no_next_run(self, conn):
        _sync(conn, _job(enabled=False, egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        [item] = _cards(conn)
        assert item["next_run_at"] is None

    def test_a_different_digest_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D2)
        assert _cards(conn) == []

    def test_a_shared_room_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, room=_shared_room(conn))
        assert _cards(conn) == []

    def test_a_room_that_became_shared_loses_the_card(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        token = _private_room(conn)
        _task(conn, D1, room=token)
        assert len(_cards(conn)) == 1
        db.add_web_room_member(conn, token, "bob")
        assert _cards(conn) == []

    def test_an_archived_room_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        token = _private_room(conn)
        _task(conn, D1, room=token)
        db.set_room_archived(conn, token, True)
        assert _cards(conn) == []

    def test_an_incognito_room_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, room=_incognito_room(conn))
        assert _cards(conn) == []

    def test_a_non_web_task_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, source_type="talk")
        assert _cards(conn) == []

    def test_another_users_task_with_the_same_digest_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, user="bob")
        assert _cards(conn) == []

    def test_a_runtime_refusal_joins_nothing(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _task(conn, D1)
        assert _cards(conn) == []

    def test_the_latest_of_two_tasks_with_the_same_digest_gets_it(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        later = _task(conn, D1)
        assert [item["task_id"] for item in _cards(conn)] == [later]

    def test_two_jobs_from_one_text_give_two_items_under_one_task(self, conn):
        _sync(
            conn, _job(egress=(HOST,)), _job(name="other", egress=(OTHER,)),
            file_digest=D1,
        )
        task_id = _task(conn, D1)
        assert [(item["task_id"], item["subject"]) for item in _cards(conn)] == [
            (task_id, "cron:other"), (task_id, SUBJECT),
        ]


def _private_talk(conn):
    return plain_talk_room(conn, USER).canonical


def _phone_room(conn, surface):
    ref = (whatsapp_conversation_token if surface == "whatsapp" else sms_conversation_token)(USER)
    token = db.register_room(conn, None, USER, origin=surface, name=surface).token
    db.add_room_binding(conn, token, surface, ref)
    return token


def _whatsapp_group(conn):
    token = db.register_room(conn, None, USER, origin="whatsapp", name="Family").token
    db.add_room_binding(conn, token, "whatsapp", "120363000000000001@g.us")
    db.add_room_member(conn, token, "bob")
    return token


LINK = ("talk", "whatsapp")


class TestTheLinkSurfaces:
    """`surfaces=("talk", "whatsapp")` is the one-use link's join (#1336): the same
    digests, gated by `private_replies.draft_review_destination` rather than the card's
    private web room, so a task gets the card or the link and never both."""

    def test_the_link_surfaces_are_the_held_mail_notice_surfaces(self):
        assert LINK == private_replies.DRAFT_REVIEW_SURFACES

    def test_a_private_talk_task_gets_the_link_and_no_card(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        token = _private_talk(conn)
        task_id = _task(conn, D1, room=token, source_type="talk")

        [item] = _cards(conn, surfaces=LINK)

        assert (item["task_id"], item["room_token"], item["subject"]) == (task_id, token, SUBJECT)
        assert _declared(item) == [HOST]
        assert _cards(conn) == []

    def test_the_owners_whatsapp_chat_gets_the_link(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        token = _phone_room(conn, "whatsapp")
        task_id = _task(conn, D1, room=token, source_type="whatsapp")
        assert [(i["task_id"], i["room_token"]) for i in _cards(conn, surfaces=LINK)] == [
            (task_id, token),
        ]
        assert _cards(conn, surfaces=("whatsapp",))[0]["task_id"] == task_id
        assert _cards(conn, surfaces=("talk",)) == []

    def test_a_web_task_gets_the_card_and_no_link(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        assert len(_cards(conn)) == 1
        assert _cards(conn, surfaces=LINK) == []

    def test_an_sms_task_gets_neither(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, room=_phone_room(conn, "sms"), source_type="sms")
        assert _cards(conn, surfaces=LINK) == []
        assert _cards(conn) == []

    def test_a_shared_talk_room_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        token = _private_talk(conn)
        _task(conn, D1, room=token, source_type="talk")
        assert len(_cards(conn, surfaces=LINK)) == 1
        db.add_room_member(conn, token, "bob")
        assert _cards(conn, surfaces=LINK) == []

    def test_a_whatsapp_group_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, room=_whatsapp_group(conn), source_type="whatsapp")
        assert _cards(conn, surfaces=LINK) == []

    def test_a_talk_task_in_a_web_room_gets_nothing(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1, source_type="talk")
        assert _cards(conn, surfaces=LINK) == []

    def test_a_runtime_refusal_joins_nothing(self, conn):
        _sync(conn, _job(), file_digest=D1)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _task(conn, D1, room=_private_talk(conn), source_type="talk")
        assert _cards(conn, surfaces=LINK) == []

    def test_each_surface_reads_its_own_latest_task(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        talk_task = _task(conn, D1, room=_private_talk(conn), source_type="talk")
        web_task = _task(conn, D1)
        assert [i["task_id"] for i in _cards(conn, surfaces=LINK)] == [talk_task]
        assert [i["task_id"] for i in _cards(conn)] == [web_task]

    @pytest.mark.parametrize("surfaces", [
        (), ("web", "talk"), ("sms",), ("talk", "sms"), ("email",),
    ])
    def test_any_other_surface_set_is_refused(self, conn, surfaces):
        with pytest.raises(ValueError):
            _cards(conn, surfaces=surfaces)


class TestTheEmptySetDrops:
    def test_all_approved(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        row = egress.job_row_by_subject(conn, USER, SUBJECT)
        egress.decide_declared(
            conn, USER, SUBJECT, True, ["open", HOST], egress.job_digest(row),
            ceiling="limited", decided_via="web",
        )
        assert _cards(conn) == []

    def test_all_denied(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        egress.decide_declared(
            conn, USER, SUBJECT, False, ["open", HOST], "", ceiling="limited",
            decided_via="web",
        )
        assert _cards(conn) == []

    def test_covered_by_the_ceiling(self, conn):
        _sync(conn, _job(reach="public", egress=(HOST,)), ceiling="public", file_digest=D1)
        _task(conn, D1)
        assert _cards(conn, ceiling="public") == []

    def test_a_deleted_job(self, conn):
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        _task(conn, D1)
        _sync(conn, file_digest=D2)
        assert _cards(conn) == []

    def test_a_row_that_is_no_longer_an_open_request_pulls_in_no_task(self, conn):
        """A row the file does not declare reads runtime, so its digest's task gets no
        card even while the subject has other open requests."""
        _sync(conn, _job(egress=(HOST,)), file_digest=D1)
        first = _task(conn, D1)
        egress.note_refused(conn, USER, SUBJECT, OTHER, origin=egress.ORIGIN_DECLARED,
                            file_digest=D2)
        _task(conn, D2)
        assert [item["task_id"] for item in _cards(conn)] == [first]


class TestMailIsLeftOut:
    def test_a_mail_request_alone_gets_no_card(self, conn):
        _sync(conn, _job(send_mail="policy"), file_digest=D1)
        assert _digests(conn) == {"mail": D1}
        _task(conn, D1)
        assert _cards(conn) == []

    def test_a_mail_row_does_not_pull_its_task_under_a_later_host(self, conn):
        _sync(conn, _job(send_mail="policy"), file_digest=D1)
        _task(conn, D1)
        _sync(conn, _job(send_mail="policy", egress=(HOST,)), file_digest=D2)
        second = _task(conn, D2)
        assert _digests(conn)[HOST] == D2
        assert [item["task_id"] for item in _cards(conn)] == [second]


class TestOrderIndependence:
    def _shape(self, items):
        return [(item["task_id"], item["subject"], _declared(item)) for item in items]

    def test_rows_filed_first_then_the_digest_recorded(self, conn):
        _sync(conn, _job(egress=(HOST, OTHER)), file_digest=D1)
        assert _cards(conn) == []
        task_id = _task(conn, D1)
        assert self._shape(_cards(conn)) == [(task_id, SUBJECT, [OTHER, HOST])]

    def test_the_digest_recorded_first_then_rows_filed(self, conn):
        task_id = _task(conn, D1)
        assert _cards(conn) == []
        _sync(conn, _job(egress=(HOST, OTHER)), file_digest=D1)
        assert self._shape(_cards(conn)) == [(task_id, SUBJECT, [OTHER, HOST])]
