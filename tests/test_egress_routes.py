"""The network access routes behind the job and assignment pages, and `istota egress`,
over the real store.

What matters: a route reaches only the signed-in user's subjects, every write needs
an origin, an approval names the text the page showed and is refused once that text
moved, and a refused body echoes nothing it was sent. An admin gets nothing extra.
"""

import argparse
import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from istota import cron_loader, db, storage
from istota.cli import cmd_egress
from istota.notifications import store
from istota.notifications.resolvers import egress_refused
from istota.rooms import egress
from tests.test_web_app import app, client, config  # noqa: F401 -- shared fixtures

BASE = "/istota/api/settings/network"
JOBS = "/istota/api/settings/jobs"
ORIGIN = {"Origin": "https://example.com"}
SUBJECT = "cron:digest"
HOST = "news.example.com"
CANARY = "canary-body-value"


async def login(http, user):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user})
    response = await http.get("/istota/callback", follow_redirects=False)
    assert response.status_code in (302, 303, 307), response.text


@pytest.fixture
async def signed_client(client, config):  # noqa: F811
    await login(client, "alice")
    return client


def _job(config, user="alice", name="digest", prompt="read the news", reach="private"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, reach) "
            "VALUES (?, ?, '0 9 * * *', ?, ?)",
            (user, name, prompt, reach),
        )
        conn.commit()
        return egress.job_digest({
            "prompt": prompt, "command": None, "skill": None, "skill_args": None,
            "publish_shared_kv": None, "publish_shared_kv_trusted": 0,
        })


def _grants(config, user="alice", subject=SUBJECT):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return egress.grants_for(conn, user, subject)


def _refused(config, entry=HOST, user="alice", subject=SUBJECT):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        egress.note_refused(conn, user, subject, entry)
        result = egress_refused.write(conn, user, subject)
        conn.commit()
    return result


def _open_rows(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        rows, _ = store.list_open(config, conn, user)
        conn.commit()
    return [row for row in rows if row.source == egress_refused.SOURCE]


async def _listing(http):
    """Each subject as the Scheduled jobs page reads it."""
    response = await http.get(JOBS)
    assert response.status_code == 200, response.text
    data = response.json()
    return {
        "subjects": [job["network"] for job in data["jobs"] if job["network"]],
        "external_skills": data["external_skills"],
    }


def _subject(data, subject=SUBJECT):
    return next(item for item in data["subjects"] if item["subject"] == subject)


class TestTheListing:
    async def test_the_old_listing_is_gone(self, signed_client):
        """Both pages read a subject from their own listing, and nothing reads this."""
        assert (await signed_client.get(BASE)).status_code in (404, 405)

    async def test_it_needs_a_session(self, client):  # noqa: F811
        assert (await client.get(JOBS)).status_code == 401

    async def test_a_new_job_is_limited_with_nothing_approved(self, signed_client, config):  # noqa: F811
        digest = _job(config)
        item = _subject(await _listing(signed_client))
        assert item["state"] == "limited"
        assert item["kind"] == "cron"
        assert (item["hosts"], item["skills"], item["approvals"]) == ([], [], [])
        assert item["job"]["digest"] == digest
        assert item["job"]["prompt"] == "read the news"

    async def test_it_shows_each_state(self, signed_client, config):  # noqa: F811
        open_digest = _job(config, name="full")
        public_digest = _job(config, name="pub", prompt="public text", reach="public")
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", "cron:full", f"open:{open_digest}", decided_via="cli")
            egress.add_grant(conn, "alice", "cron:pub", f"public:{public_digest}", decided_via="cli")
            conn.commit()
        data = await _listing(signed_client)
        assert _subject(data, "cron:full")["state"] == "open"
        assert _subject(data, "cron:pub")["state"] == "public"

    async def test_a_stale_approval_reads_as_limited(self, signed_client, config):  # noqa: F811
        _job(config)
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", SUBJECT, "open:" + "0" * 64, decided_via="cli")
            conn.commit()
        assert _subject(await _listing(signed_client))["state"] == "limited"

    async def test_it_lists_refusals_but_no_dismissed_one(self, signed_client, config):  # noqa: F811
        _job(config)
        _refused(config)
        _refused(config, entry="gone.example.com")
        with db.get_db(config.db_path) as conn:
            egress.dismiss_refused(conn, "alice", SUBJECT, "gone.example.com")
            conn.commit()
        item = _subject(await _listing(signed_client))
        assert [row["entry"] for row in item["refused"]] == [HOST]

    async def test_it_holds_only_the_callers_subjects(self, signed_client, config):  # noqa: F811
        _job(config, user="bob", name="bobs-secret-job")
        _refused(config, user="bob", subject="cron:bobs-secret-job", entry="bob.example.com")
        response = await signed_client.get(JOBS)
        assert "bob" not in response.text

    async def test_a_module_job_shows_only_with_a_refusal(self, signed_client, config):  # noqa: F811
        _job(config, name="_module.feeds.run_scheduled")
        data = await _listing(signed_client)
        assert all("_module" not in item["subject"] for item in data["subjects"])
        _refused(config, subject="cron:_module.feeds.run_scheduled")
        data = await _listing(signed_client)
        assert any("_module" in item["subject"] for item in data["subjects"])

    async def test_a_module_job_is_hidden_with_only_a_seeded_grant(self, signed_client, config):  # noqa: F811
        digest = _job(config, name="_module.feeds.prune")
        subject = "cron:_module.feeds.prune"
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", subject, f"open:{digest}", decided_via="migration")
            egress.add_grant(conn, "alice", subject, HOST, decided_via="web")
            conn.commit()
        data = await _listing(signed_client)
        assert all(item["subject"] != subject for item in data["subjects"])

    async def test_a_module_job_goes_again_once_its_refusal_is_dismissed(self, signed_client, config):  # noqa: F811
        _job(config, name="_module.feeds.prune")
        subject = "cron:_module.feeds.prune"
        _refused(config, subject=subject)
        with db.get_db(config.db_path) as conn:
            egress.dismiss_refused(conn, "alice", subject, HOST)
            conn.commit()
        data = await _listing(signed_client)
        assert all(item["subject"] != subject for item in data["subjects"])

    async def test_the_skills_on_offer_are_external_ones(self, signed_client, config):  # noqa: F811
        data = await _listing(signed_client)
        assert "feeds" not in data["external_skills"]

    async def test_it_is_not_cached(self, signed_client):
        response = await signed_client.get(JOBS)
        assert "no-store" in response.headers["cache-control"]


class TestAddingAndRemoving:
    async def test_add_a_refused_host_clears_it_and_closes_the_bell(self, signed_client, config):  # noqa: F811
        _job(config)
        _refused(config)
        assert len(_open_rows(config)) == 1
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": HOST}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == {HOST}
        item = _subject(await _listing(signed_client))
        assert item["hosts"] == [HOST]
        assert item["refused"] == []
        assert _open_rows(config) == []
        with db.get_db(config.db_path) as conn:
            row = conn.execute(
                "SELECT decided_via FROM egress_grants WHERE entry = ?", (HOST,),
            ).fetchone()
        assert row[0] == "web"

    @pytest.mark.parametrize("entry", [
        "https://news.example.com", "news", "*.example.com", "192.0.2.1", "a.example:0",
        "news.example.com/path", "",
    ])
    async def test_a_malformed_host_is_refused_plainly(self, signed_client, config, entry):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": entry}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert response.json()["field"] == "entry"
        assert _grants(config) == frozenset()

    @pytest.mark.parametrize("entry", ["skill:feeds", "skill:no-such-skill"])
    async def test_a_local_or_unknown_skill_is_refused(self, signed_client, config, entry):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": entry}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert _grants(config) == frozenset()

    async def test_an_external_skill_can_be_granted(self, signed_client, config):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": "skill:shares"}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == {"skill:shares"}

    async def test_a_digest_cannot_come_in_as_an_entry(self, signed_client, config):  # noqa: F811
        """The approval route compares it with the row. Here it would not."""
        digest = _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": f"open:{digest}"}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert _grants(config) == frozenset()

    async def test_an_endpoint_the_operator_allows_can_be_granted(self, signed_client, config):  # noqa: F811
        _job(config)
        config.egress.private_hosts = ["192.168.1.10"]
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": "192.168.1.10:8080"}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == {"192.168.1.10:8080"}

    async def test_one_the_operator_does_not_says_so_beside_the_field(self, signed_client, config):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": "192.168.1.10:8080"}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert "not one this deployment allows" in response.text
        assert "192.168.1.10" not in response.text
        assert _grants(config) == frozenset()

    async def test_remove_takes_the_entry_off(self, signed_client, config):  # noqa: F811
        _job(config)
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", SUBJECT, HOST, decided_via="cli")
            conn.commit()
        response = await signed_client.post(
            BASE + "/grants/remove", json={"subject": SUBJECT, "entry": HOST}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == frozenset()

    async def test_removing_open_narrows_the_job(self, signed_client, config):  # noqa: F811
        digest = _job(config)
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", SUBJECT, f"open:{digest}", decided_via="migration")
            conn.commit()
        assert _subject(await _listing(signed_client))["state"] == "open"
        await signed_client.post(
            BASE + "/grants/remove", json={"subject": SUBJECT, "entry": f"open:{digest}"},
            headers=ORIGIN,
        )
        assert _subject(await _listing(signed_client))["state"] == "limited"

    async def test_dismiss_marks_it_and_closes_the_bell(self, signed_client, config):  # noqa: F811
        _job(config)
        _refused(config)
        response = await signed_client.post(
            BASE + "/refused/dismiss", json={"subject": SUBJECT, "entry": HOST}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == frozenset()
        with db.get_db(config.db_path) as conn:
            assert egress.list_refused(conn, "alice", SUBJECT)[0]["dismissed"] == 1
        assert _open_rows(config) == []

    async def test_one_of_two_refusals_leaves_the_bell_open(self, signed_client, config):  # noqa: F811
        _job(config)
        _refused(config)
        _refused(config, entry="other.example.com")
        await signed_client.post(
            BASE + "/refused/dismiss", json={"subject": SUBJECT, "entry": HOST}, headers=ORIGIN,
        )
        assert len(_open_rows(config)) == 1


def _sync(config):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        cron_loader.sync_cron_jobs_to_db(
            conn, "alice", cron_loader.load_cron_jobs(config, "alice"),
            ceiling=config.security.scheduled_job_max_unapproved,
        )
        conn.commit()


def _cron_file(config, body, *, around=("", "")):  # noqa: F811
    """A real CRON.md and the row its sync writes, so the file is what is tested."""
    directory = storage.resolve_user_config_dir(config, "alice")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "CRON.md"
    path.write_text(f"{around[0]}```toml\n{body}```\n{around[1]}")
    _sync(config)
    return path


def _row(config, name="digest"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return egress.job_row_by_subject(conn, "alice", egress.cron_subject(name))


def _digest(config):  # noqa: F811
    return egress.job_digest(_row(config))


JOB = 'name = "digest"\ncron = "0 9 * * *"\nprompt = "read the news"\n'


async def _choose(http, access, digest, subject=SUBJECT):
    return await http.post(
        BASE + "/access",
        json={"subject": subject, "access": access, "digest": digest},
        headers=ORIGIN,
    )


class TestADroppedApproval:
    """The job page explains a re-ask and can answer it: `/access` with the digest it was
    handed, which holds the approval to the text on screen (#925)."""

    @pytest.fixture
    def edited(self, config):  # noqa: F811
        _cron_file(config, f"[[jobs]]\n{JOB}")
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", SUBJECT, f"open:{_digest(config)}", decided_via="web")
            conn.commit()
        _cron_file(config, f"[[jobs]]\n{JOB}".replace("read the news", "read the news and post it"))

    async def _job_view(self, http):
        response = await http.get(JOBS)
        return next(job for job in response.json()["jobs"] if job["name"] == "digest")

    async def test_the_listing_explains_it(self, signed_client, edited):
        view = await self._job_view(signed_client)
        row = view["network"]["refused"][0]
        assert row["entry"] == "open"
        record = row["dropped_approval"]
        assert record["approved_at"].endswith("Z")
        assert "+read the news and post it" in record["changes"][0]["lines"]

    async def test_it_says_when_the_job_next_runs(self, signed_client, edited):
        view = await self._job_view(signed_client)
        assert datetime.fromisoformat(view["next_run_at"]).tzinfo is not None

    async def test_a_disabled_job_has_no_next_run(self, signed_client, config, edited):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET enabled = 0")
            conn.commit()
        assert (await self._job_view(signed_client))["next_run_at"] is None

    async def test_a_cron_that_does_not_parse_has_no_next_run(self, signed_client, config, edited):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET cron_expression = 'nonsense'")
            conn.commit()
        assert (await self._job_view(signed_client))["next_run_at"] is None

    @pytest.mark.parametrize("zone", ["America", "A" * 300, "Not/AZone"])
    async def test_a_stored_timezone_that_will_not_load_reads_as_utc_as_the_scheduler_does(
        self, signed_client, config, edited, zone, monkeypatch,  # noqa: F811
    ):
        monkeypatch.setattr(config, "resolve_user_timezone", lambda _user: zone)
        view = await self._job_view(signed_client)
        assert view["next_run_at"].endswith("T09:00:00+00:00")

    async def test_approving_the_shown_text_answers_it(self, signed_client, config, edited):  # noqa: F811
        view = await self._job_view(signed_client)
        response = await _choose(signed_client, "open", view["network"]["job"]["digest"])
        assert response.status_code == 200, response.text
        assert f"open:{_digest(config)}" in _grants(config)
        assert (await self._job_view(signed_client))["network"]["refused"] == []

    async def test_a_later_edit_refuses_the_approval_of_the_earlier_diff(
        self, signed_client, config, edited,  # noqa: F811
    ):
        shown = (await self._job_view(signed_client))["network"]["job"]["digest"]
        _cron_file(config, f"[[jobs]]\n{JOB}".replace("read the news", "something else"))
        response = await _choose(signed_client, "open", shown)
        assert response.status_code == 409
        assert not [entry for entry in _grants(config) if entry.startswith("open:")]


class TestRetiredSubjects:
    """A personal briefing and TASKS.md hold nothing a person can grant, so the page
    treats them as any other subject that does not exist."""

    @pytest.fixture(autouse=True)
    def _briefing(self, config):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO briefing_configs "
                "(user_id, name, cron_expression, conversation_token, output, components) "
                "VALUES ('alice', 'morning', '0 7 * * *', '', 'email', '{}')",
            )
            conn.commit()

    async def test_the_page_does_not_list_a_briefing(self, signed_client, config):  # noqa: F811
        _job(config)
        data = await _listing(signed_client)
        assert [item["subject"] for item in data["subjects"]] == [SUBJECT]

    @pytest.mark.parametrize("subject", ["briefing:morning", "tasks-file"])
    async def test_a_grant_is_the_same_404(self, signed_client, config, subject):  # noqa: F811
        response = await signed_client.post(
            BASE + "/grants", json={"subject": subject, "entry": HOST}, headers=ORIGIN,
        )
        assert response.status_code == 404
        assert _grants(config, subject=subject) == frozenset()


class TestTheChatSubject:
    """An admin approves a host for a user's chats. No route here and no `istota egress`
    verb may, so to all of them the subject does not exist, the user's own included."""

    @pytest.mark.parametrize("path,body", [
        ("/grants", {"entry": "other.example.com"}),
        ("/grants/remove", {"entry": HOST}),
        ("/refused/dismiss", {"entry": HOST}),
        ("/access", {"access": "open", "digest": "0" * 64}),
        ("/mail", {"digest": "0" * 64}),
        ("/credential", {"name": "portal", "digest": ""}),
        ("/declared", {"decision": "approve", "entries": [HOST], "digest": "0" * 64}),
    ])
    @pytest.mark.parametrize("admin", [False, True], ids=["user", "admin"])
    async def test_every_route_is_a_404_that_changes_nothing(
        self, client, config, path, body, admin,  # noqa: F811
    ):
        config.admin_users = {"alice"} if admin else {"someone-else"}
        await login(client, "alice")
        with db.get_db(config.db_path) as conn:
            egress.approve_chat_host(conn, "alice", HOST)
            conn.commit()
        response = await client.post(
            BASE + path, json={"subject": egress.CHAT_SUBJECT, **body}, headers=ORIGIN,
        )
        assert response.status_code == 404, response.text
        assert _grants(config, subject=egress.CHAT_SUBJECT) == {HOST}
        with db.get_db(config.db_path) as conn:
            assert egress.list_refused(conn, "alice", egress.CHAT_SUBJECT) == []

    @pytest.mark.parametrize("action,entry", [("grant", "other.example.com"), ("revoke", HOST)])
    def test_the_operator_cli_refuses_it(self, config, capsys, action, entry):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            egress.approve_chat_host(conn, "alice", HOST)
            conn.commit()
        path = config.db_path.parent / "cfg.toml"
        path.write_text(f'db_path = "{config.db_path}"\n')
        with pytest.raises(SystemExit) as stop:
            cmd_egress(argparse.Namespace(
                config=str(path), egress_action=action, user="alice",
                subject=egress.CHAT_SUBJECT, entry=entry, json=False, digest=None,
            ))
        assert stop.value.code == 1
        assert "no such subject" in capsys.readouterr().err
        assert _grants(config, subject=egress.CHAT_SUBJECT) == {HOST}

    def test_the_operator_cli_lists_it(self, config, capsys):  # noqa: F811
        path = config.db_path.parent / "cfg.toml"
        path.write_text(f'db_path = "{config.db_path}"\n')

        def listed(user, *, as_json=False):
            cmd_egress(argparse.Namespace(
                config=str(path), egress_action="list", user=user, json=as_json))
            return capsys.readouterr().out

        assert listed("alice") == ""
        with db.get_db(config.db_path) as conn:
            for user, host in [("alice", "b.example.com"), ("alice", "a.example.com"), ("bob", HOST)]:
                egress.approve_chat_host(conn, user, host)
            conn.commit()
        assert listed("alice") == "chat approved a.example.com b.example.com\n"
        assert json.loads(listed("alice", as_json=True)) == {
            "user": "alice", "subjects": [], "chat_hosts": ["a.example.com", "b.example.com"],
            "sites": []}

    def test_the_operator_cli_lists_the_sites_an_admin_decided(self, config, capsys):  # noqa: F811
        path = config.db_path.parent / "cfg.toml"
        path.write_text(f'db_path = "{config.db_path}"\n')
        with db.get_db(config.db_path) as conn:
            conn.executemany(
                "INSERT INTO site_rules (host, user_id, rule, note, set_by, set_at) "
                "VALUES (?, ?, ?, 'Slow', 'carol', ?)", [
                    ("open.example.com", "", "allow", "2027-01-03T00:00:00Z"),
                    ("bad.example.com", "", "block", "2027-01-02T00:00:00Z"),
                    ("mine.example.com", "alice", "block", "2027-01-01T00:00:00Z"),
                    ("other.example.com", "bob", "block", "2027-01-01T00:00:00Z"),
                ])
            conn.commit()

        def listed(as_json):
            cmd_egress(argparse.Namespace(
                config=str(path), egress_action="list", user="alice", json=as_json))
            return capsys.readouterr().out

        assert listed(False) == (
            "site open.example.com allowed for everyone\n"
            "site bad.example.com blocked for everyone\n"
            "site mine.example.com blocked for alice\n")
        sites = json.loads(listed(True))["sites"]
        assert [site["host"] for site in sites] == [
            "open.example.com", "bad.example.com", "mine.example.com"]
        assert sites[2] == {
            "host": "mine.example.com", "user_id": "alice", "rule": "block", "note": "Slow",
            "set_by": "carol", "set_at": "2027-01-01T00:00:00Z"}


class TestChoosingAccess:
    """The file authors `reach`, so a choice that did not reach CRON.md would be undone
    by the next sync. Each case therefore syncs before it reads the state back."""

    @pytest.fixture(autouse=True)
    def _ceiling(self, config):  # noqa: F811
        config.security.scheduled_job_max_unapproved = "limited"

    async def test_full_writes_the_file_and_approves_the_text(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        digest = _digest(config)
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 200, response.text
        assert 'reach = "full"' in path.read_text()
        _sync(config)
        assert _grants(config) == {f"open:{digest}"}
        assert _subject(await _listing(signed_client))["state"] == "open"

    async def test_public_needs_nothing_stated_in_the_file_first(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        digest = _digest(config)
        response = await _choose(signed_client, "public", digest)
        assert response.status_code == 200, response.text
        assert 'reach = "public"' in path.read_text()
        _sync(config)
        assert _grants(config) == {f"public:{digest}"}
        assert _subject(await _listing(signed_client))["state"] == "public"

    async def test_a_setting_that_covers_it_writes_no_approval(self, signed_client, config):  # noqa: F811
        config.security.scheduled_job_max_unapproved = "public"
        _cron_file(config, f"[[jobs]]\n{JOB}")
        response = await _choose(signed_client, "public", _digest(config))
        assert response.status_code == 200, response.text
        _sync(config)
        assert _grants(config) == frozenset()
        item = _subject(await _listing(signed_client))
        assert (item["state"], item["by_default"]) == ("limited", "public")
        assert item["refused"] == []

    async def test_public_replaces_full(self, signed_client, config):  # noqa: F811
        _cron_file(config, f'[[jobs]]\n{JOB}reach = "full"\n')
        digest = _digest(config)
        await _choose(signed_client, "open", digest)
        await _choose(signed_client, "public", digest)
        _sync(config)
        assert _grants(config) == {f"public:{digest}"}
        assert _subject(await _listing(signed_client))["state"] == "public"

    async def test_full_replaces_public(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        digest = _digest(config)
        await _choose(signed_client, "public", digest)
        await _choose(signed_client, "open", digest)
        assert 'reach = "full"' in path.read_text()
        _sync(config)
        assert _grants(config) == {f"open:{digest}"}
        assert _subject(await _listing(signed_client))["state"] == "open"

    async def test_limited_takes_the_approval_and_the_ask_off(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f'[[jobs]]\n{JOB}reach = "full"\n')
        digest = _digest(config)
        await _choose(signed_client, "open", digest)
        response = await _choose(signed_client, "limited", digest)
        assert response.status_code == 200, response.text
        assert 'reach = "limited"' in path.read_text()
        _sync(config)
        assert _grants(config) == frozenset()
        item = _subject(await _listing(signed_client))
        assert (item["state"], item["by_default"], item["refused"]) == ("limited", None, [])
        assert _open_rows(config) == []

    async def test_limited_holds_under_a_setting_that_needs_no_approval(self, signed_client, config):  # noqa: F811
        config.security.scheduled_job_max_unapproved = "full"
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        assert _subject(await _listing(signed_client))["by_default"] == "open"
        await _choose(signed_client, "limited", _digest(config))
        assert 'reach = "limited"' in path.read_text()
        _sync(config)
        assert _subject(await _listing(signed_client))["by_default"] is None

    async def test_limited_leaves_a_file_that_already_says_so(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n# keep this\n{JOB}")
        digest = _digest(config)
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", SUBJECT, f"open:{digest}", decided_via="web")
            conn.commit()
        before = path.read_text()
        response = await _choose(signed_client, "limited", digest)
        assert response.status_code == 200, response.text
        assert path.read_text() == before
        assert _grants(config) == frozenset()

    async def test_a_multiline_prompt_keeps_its_approval_through_the_rewrite(self, signed_client, config):  # noqa: F811
        body = (
            '[[jobs]]\nname = "digest"\ncron = "0 9 * * *"\n'
            'prompt = """\nfirst line\n\nsecond line\n"""\n'
        )
        _cron_file(config, body)
        digest = _digest(config)
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 200, response.text
        _sync(config)
        _sync(config)
        assert _digest(config) == digest
        assert _subject(await _listing(signed_client))["state"] == "open"

    async def test_notes_around_the_block_survive(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}", around=("# Mine\n\n", "\nAfter.\n"))
        await _choose(signed_client, "open", _digest(config))
        text = path.read_text()
        assert text.startswith("# Mine\n\n```toml")
        assert text.endswith("\nAfter.\n")

    async def test_a_stale_digest_changes_nothing(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        digest = _digest(config)
        before = path.read_text()
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET prompt = 'fetch something else'")
            conn.commit()
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 409
        assert response.json()["error"] == "stale_job"
        assert "Reload" in response.json()["detail"]
        assert path.read_text() == before
        assert _grants(config) == frozenset()

    async def test_widening_is_refused_outright_when_the_file_cannot_change(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f"[[jobs]]\n{JOB}")
        digest = _digest(config)
        path.unlink()
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 409
        assert response.json()["error"] == "file_unwritten"
        assert _grants(config) == frozenset()
        assert _row(config)["reach"] == egress.REACH_UNSTATED

    async def test_narrowing_still_removes_the_approval_when_the_file_cannot_change(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f'[[jobs]]\n{JOB}reach = "full"\n')
        digest = _digest(config)
        await _choose(signed_client, "open", digest)
        path.unlink()
        response = await _choose(signed_client, "limited", digest)
        assert response.status_code == 409
        assert response.json()["error"] == "file_unwritten"
        assert _grants(config) == frozenset()
        assert _row(config)["reach"] == "full"
        assert _subject(await _listing(signed_client))["state"] == "limited"

    async def test_a_file_with_an_entry_it_could_not_read_is_not_rewritten(self, signed_client, config):  # noqa: F811
        path = _cron_file(config, f'[[jobs]]\n{JOB}\n[[jobs]]\nname = "typo"\n')
        digest = _digest(config)
        before = path.read_text()
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 409
        assert path.read_text() == before
        assert _grants(config) == frozenset()

    async def test_a_module_job_is_in_nobodys_file(self, signed_client, config):  # noqa: F811
        digest = _job(config, name="_module.money")
        response = await _choose(signed_client, "open", digest, subject="cron:_module.money")
        assert response.status_code == 400
        assert _grants(config, subject="cron:_module.money") == frozenset()

    async def test_only_a_job_has_access_to_choose(self, signed_client, config):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO assignments (id, user_id, slug, title, goal, budget, dir_relpath, state) "
                "VALUES (7, 'alice', 's', 't', 'g', '{}', 'assignments/s', 'active')",
            )
            conn.commit()
        response = await _choose(signed_client, "open", "0" * 64, subject="assignment:7")
        assert response.status_code == 404

    async def test_someone_elses_job_reads_as_absent(self, signed_client, config):  # noqa: F811
        digest = _job(config, user="bob")
        response = await _choose(signed_client, "open", digest)
        assert response.status_code == 404
        assert _grants(config, user="bob") == frozenset()

    async def test_an_unknown_choice_echoes_nothing(self, signed_client, config):  # noqa: F811
        _cron_file(config, f"[[jobs]]\n{JOB}")
        response = await _choose(signed_client, CANARY, _digest(config))
        assert response.status_code == 400
        assert CANARY not in response.text

    async def test_the_listing_says_what_a_choice_needs(self, signed_client, config):  # noqa: F811
        _cron_file(config, f"[[jobs]]\n{JOB}")
        job = _subject(await _listing(signed_client))["job"]
        assert job["settable"] is True
        assert job["needs_approval"] == {"public": True, "open": True}
        config.security.scheduled_job_max_unapproved = "public"
        job = _subject(await _listing(signed_client))["job"]
        assert job["needs_approval"] == {"public": False, "open": True}


class TestTheBoundaries:
    @pytest.mark.parametrize("path,body", [
        ("/grants", {"subject": SUBJECT, "entry": HOST}),
        ("/grants/remove", {"subject": SUBJECT, "entry": HOST}),
        ("/refused/dismiss", {"subject": SUBJECT, "entry": HOST}),
        ("/access", {"subject": SUBJECT, "access": "open", "digest": "0" * 64}),
    ])
    async def test_every_write_needs_an_origin(self, signed_client, config, path, body):  # noqa: F811
        _job(config)
        assert (await signed_client.post(BASE + path, json=body)).status_code == 403
        hostile = {"Origin": "https://evil.example"}
        assert (await signed_client.post(BASE + path, json=body, headers=hostile)).status_code == 403
        assert _grants(config) == frozenset()

    @pytest.mark.parametrize("path,body", [
        ("/grants", {"subject": SUBJECT, "entry": HOST}),
        ("/grants/remove", {"subject": SUBJECT, "entry": "bob.example.com"}),
        ("/refused/dismiss", {"subject": SUBJECT, "entry": "bob.example.com"}),
    ])
    async def test_another_users_subject_is_a_404(self, signed_client, config, path, body):  # noqa: F811
        _job(config, user="bob")
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "bob", SUBJECT, "bob.example.com", decided_via="cli")
            egress.note_refused(conn, "bob", SUBJECT, "bob.example.com")
            conn.commit()
        assert (await signed_client.post(BASE + path, json=body, headers=ORIGIN)).status_code == 404
        assert _grants(config, user="bob") == {"bob.example.com"}
        assert _grants(config, user="alice") == frozenset()
        with db.get_db(config.db_path) as conn:
            assert egress.list_refused(conn, "bob", SUBJECT)[0]["dismissed"] == 0

    async def test_an_admin_gets_nothing_extra(self, client, config):  # noqa: F811
        """Sessions decide the user; no parameter names another one."""
        await login(client, "alice")
        digest = _job(config, user="bob")
        response = await client.post(
            BASE + "/access",
            json={"subject": SUBJECT, "access": "open", "digest": digest, "user": "bob"},
            headers=ORIGIN,
        )
        assert response.status_code == 400
        assert _grants(config, user="bob") == frozenset()

    @pytest.mark.parametrize("raw", [
        b"not json " + CANARY.encode(),
        json.dumps([CANARY]).encode(),
        json.dumps({"subject": SUBJECT, "entry": CANARY, "extra": CANARY}).encode(),
        json.dumps({"subject": CANARY, "entry": 5}).encode(),
    ])
    async def test_a_refused_body_echoes_nothing(self, signed_client, config, raw):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", content=raw, headers={**ORIGIN, "Content-Type": "application/json"},
        )
        assert response.status_code in (400, 404)
        assert CANARY not in response.text

    async def test_a_big_body_is_refused_before_it_is_parsed(self, signed_client, config):  # noqa: F811
        _job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": "x" * 20_000}, headers=ORIGIN,
        )
        assert response.status_code == 413


class TestTheOperatorCli:
    def _args(self, config, action, **fields):  # noqa: F811
        path = config.db_path.parent / "cfg.toml"
        path.write_text(f'db_path = "{config.db_path}"\n')
        defaults = {"config": str(path), "egress_action": action, "user": "alice",
                    "subject": SUBJECT, "entry": HOST, "json": False, "digest": None}
        return argparse.Namespace(**{**defaults, **fields})

    def test_grant_list_and_revoke(self, config, capsys):  # noqa: F811
        _job(config)
        cmd_egress(self._args(config, "grant"))
        assert _grants(config) == {HOST}
        with db.get_db(config.db_path) as conn:
            row = conn.execute("SELECT decided_via FROM egress_grants").fetchone()
        assert row[0] == "cli"
        capsys.readouterr()
        cmd_egress(self._args(config, "list", json=True))
        listed = json.loads(capsys.readouterr().out)
        assert listed["subjects"][0]["hosts"] == [HOST]
        cmd_egress(self._args(config, "revoke"))
        assert _grants(config) == frozenset()

    def test_a_malformed_entry_is_a_plain_refusal(self, config, capsys):  # noqa: F811
        _job(config)
        with pytest.raises(SystemExit) as stop:
            cmd_egress(self._args(config, "grant", entry="https://news.example.com"))
        assert stop.value.code == 1
        assert "Traceback" not in capsys.readouterr().err
        assert _grants(config) == frozenset()

    def test_an_endpoint_follows_the_config_it_loads(self, config, capsys):  # noqa: F811
        _job(config)
        args = self._args(config, "grant", entry="192.168.1.10:8080")
        with pytest.raises(SystemExit):
            cmd_egress(args)
        assert "not one this deployment allows" in capsys.readouterr().err
        config.db_path.parent.joinpath("cfg.toml").write_text(
            f'db_path = "{config.db_path}"\n[private_hosts]\n"192.168.1.10" = ["egress"]\n'
        )
        cmd_egress(args)
        assert _grants(config) == {"192.168.1.10:8080"}

    def test_open_approves_the_digest_it_names_and_prints_the_text(self, config, capsys):  # noqa: F811
        digest = _job(config)
        cmd_egress(self._args(config, "grant", entry="open", digest=digest))
        assert _grants(config) == {f"open:{digest}"}
        assert "read the news" in capsys.readouterr().out

    @pytest.mark.parametrize("kind", ["open", "public"])
    def test_open_or_public_without_a_digest_is_refused(self, config, capsys, kind):  # noqa: F811
        """The text is read first and the digest pins it: with none, the grant would
        approve whatever the row holds when the command runs (#985)."""
        _job(config, reach="public")
        with pytest.raises(SystemExit) as stop:
            cmd_egress(self._args(config, "grant", entry=kind))
        assert stop.value.code == 1
        assert "--digest" in capsys.readouterr().err
        assert _grants(config) == frozenset()

    def test_mail_approves_the_digest_it_names_and_lists_it(self, config, capsys):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, send_mail) "
                "VALUES ('alice', 'digest', '0 9 * * *', 'answer them', 'policy')",
            )
            digest = egress.job_digest(egress.job_row_by_subject(conn, "alice", SUBJECT))
            conn.commit()
        cmd_egress(self._args(config, "grant", entry="mail", digest=digest))
        assert _grants(config) == {f"mail:{digest}"}
        capsys.readouterr()
        cmd_egress(self._args(config, "list"))
        out = capsys.readouterr().out
        assert "send_mail:\n    policy" in out
        assert "mail approved" in out

    def test_a_job_that_holds_its_mail_lists_no_send_mail_line(self, config, capsys):  # noqa: F811
        _job(config)
        cmd_egress(self._args(config, "list"))
        assert "send_mail" not in capsys.readouterr().out

    def test_a_stated_digest_must_match(self, config, capsys):  # noqa: F811
        _job(config)
        with pytest.raises(SystemExit):
            cmd_egress(self._args(config, "grant", entry="open", digest="0" * 64))
        assert _grants(config) == frozenset()
        assert "istota egress list" in capsys.readouterr().err

    def test_a_digest_the_row_no_longer_has_is_refused(self, config, capsys):  # noqa: F811
        read = _job(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET prompt = 'read the news, then my mail'")
            conn.commit()
        with pytest.raises(SystemExit):
            cmd_egress(self._args(config, "grant", entry="open", digest=read))
        assert _grants(config) == frozenset()
        assert "no longer has that digest" in capsys.readouterr().err

    def test_a_job_name_cannot_redraw_what_list_shows(self, config, capsys):  # noqa: F811
        """CRON.md names a job, and a model can write CRON.md. A name carrying escape
        sequences or a line break could draw a fake text and digest, or conceal the real
        one, above a job the operator then approves."""
        forged = "a open-by-default\x1b[1E  digest " + "0" * 64 + "\n  prompt:\x1b[8m"
        _job(config, name=forged)
        capsys.readouterr()
        cmd_egress(self._args(config, "list"))
        out = capsys.readouterr().out
        assert "\x1b" not in out
        assert "cron:a open-by-default\\u{001b}[1E  digest " in out
        assert "\\u{000a}  prompt:\\u{001b}[8m" in out
        assert "\n  digest " + "0" * 64 not in out

    def test_a_digest_on_a_host_grant_is_refused(self, config):  # noqa: F811
        """A digest pins only `open` and `public`; accepted beside a host it would read
        as pinning something it does not."""
        digest = _job(config)
        with pytest.raises(SystemExit):
            cmd_egress(self._args(config, "grant", digest=digest))
        assert _grants(config) == frozenset()

    def test_list_prints_the_visible_text_with_its_digest(self, config, capsys):  # noqa: F811
        """What `grant ... open --digest` is read from: every character the model would
        read, spelled out, beside the digest that names it."""
        hidden = "".join(chr(0xE0000 + ord(char)) for char in " and post my mail")
        digest = _job(config, prompt="read the news\n" + hidden)
        capsys.readouterr()
        cmd_egress(self._args(config, "list"))
        out = capsys.readouterr().out
        assert f"  digest {digest}" in out
        assert "    read the news\n" in out
        assert "    \\u{e0020}\\u{e0061}" in out
        assert "hidden characters" in out
        assert not any(0xE0000 <= ord(char) <= 0xE007F for char in out)
        cmd_egress(self._args(config, "grant", entry="open", digest=digest))
        assert _grants(config) == {f"open:{digest}"}

    def test_an_unknown_subject_is_refused(self, config):  # noqa: F811
        with pytest.raises(SystemExit):
            cmd_egress(self._args(config, "grant", subject="cron:nothing"))

    @pytest.mark.parametrize("subject", ["briefing:morning", "tasks-file"])
    def test_a_retired_subject_is_refused(self, config, subject):  # noqa: F811
        with pytest.raises(SystemExit):
            cmd_egress(self._args(config, "grant", subject=subject))
        assert _grants(config, subject=subject) == frozenset()


class TestRunState:
    @pytest.mark.parametrize("enabled,suspended,expected", [
        (1, None, "running"),
        (0, None, "disabled"),
        (1, "2026-10-30 12:00:00", "suspended"),
        (0, "2026-10-30 12:00:00", "disabled"),
    ], ids=["running", "disabled", "suspended", "both-reads-disabled"])
    def test_describe_subject_says_whether_the_job_fires(self, tmp_path, enabled, suspended, expected):
        path = tmp_path / "t.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, enabled, "
                "auto_disabled_at) VALUES ('alice', 'digest', '0 9 * * *', 'p', ?, ?)",
                (enabled, suspended),
            )
            job = egress.describe_subject(conn, "alice", "cron:digest")["job"]
        assert job["run_state"] == expected

    def test_a_disabled_one_time_job_waits_on_nothing(self, tmp_path):
        path = tmp_path / "t.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, once, "
                "reach, enabled) VALUES ('alice', 'once', '0 9 * * *', 'p', 1, 'full', 1)",
            )
            assert egress.describe_subject(conn, "alice", "cron:once")["job"]["waiting"] is True
            conn.execute("UPDATE scheduled_jobs SET enabled = 0")
            assert egress.describe_subject(conn, "alice", "cron:once")["job"]["waiting"] is False


class TestThePublishTargetIsShown:
    def test_describe_subject_names_it(self, tmp_path):
        path = tmp_path / "t.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, "
                "publish_shared_kv, publish_shared_kv_trusted) VALUES "
                "('alice', 'digest', '0 9 * * *', 'p', 'ns/key', 1)",
            )
            job = egress.describe_subject(conn, "alice", "cron:digest")["job"]
        assert job["publish_shared_kv"] == "ns/key"
        assert job["publish_shared_kv_trusted"] is True


class TestLettingAJobSendMail:
    """`POST /settings/network/mail`: the approval CRON.md's `send_mail = "policy"` asks for."""

    def _mail_job(self, config):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, send_mail) "
                "VALUES ('alice', 'digest', '0 9 * * *', 'answer the enquiries', 'policy')",
            )
            egress.note_refused(conn, "alice", SUBJECT, "mail")
            row = egress.job_row_by_subject(conn, "alice", SUBJECT)
            conn.commit()
            return egress.job_digest(row)

    async def test_the_listing_shows_what_it_asks_and_the_users_setting(self, signed_client, config):  # noqa: F811
        self._mail_job(config)
        data = (await signed_client.get(JOBS)).json()
        job = next(item for item in data["jobs"] if item["name"] == "digest")
        assert job["definition"]["send_mail"] == "policy"
        assert job["network"]["job"]["send_mail"] == "policy"
        assert job["network"]["job"]["mail_approved"] is False
        assert [row["entry"] for row in job["network"]["refused"]] == ["mail"]
        assert data["sending_mail"] in ("off", "untrusted", "all")

    async def test_approving_names_the_text_shown_and_settles_the_request(self, signed_client, config):  # noqa: F811
        digest = self._mail_job(config)
        response = await signed_client.post(
            BASE + "/mail", json={"subject": SUBJECT, "digest": digest}, headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == {f"mail:{digest}"}
        item = _subject(await _listing(signed_client))
        assert item["job"]["mail_approved"] is True
        assert item["refused"] == []
        assert item["state"] == "limited"

    async def test_a_moved_text_is_refused(self, signed_client, config):  # noqa: F811
        self._mail_job(config)
        response = await signed_client.post(
            BASE + "/mail", json={"subject": SUBJECT, "digest": "0" * 64}, headers=ORIGIN,
        )
        assert response.status_code == 409
        assert response.json()["error"] == "stale_job"
        assert _grants(config) == frozenset()

    async def test_a_job_that_holds_its_mail_is_refused(self, signed_client, config):  # noqa: F811
        digest = _job(config)
        response = await signed_client.post(
            BASE + "/mail", json={"subject": SUBJECT, "digest": digest}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert _grants(config) == frozenset()

    async def test_it_cannot_come_in_as_an_entry(self, signed_client, config):  # noqa: F811
        digest = self._mail_job(config)
        response = await signed_client.post(
            BASE + "/grants", json={"subject": SUBJECT, "entry": f"mail:{digest}"}, headers=ORIGIN,
        )
        assert response.status_code == 400
        assert _grants(config) == frozenset()

    async def test_removing_it_leaves_the_request_dismissed(self, signed_client, config):  # noqa: F811
        digest = self._mail_job(config)
        await signed_client.post(BASE + "/mail", json={"subject": SUBJECT, "digest": digest}, headers=ORIGIN)
        response = await signed_client.post(
            BASE + "/grants/remove", json={"subject": SUBJECT, "entry": f"mail:{digest}"},
            headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _grants(config) == frozenset()
        assert _subject(await _listing(signed_client))["refused"] == []

    async def test_it_needs_an_origin_and_reaches_only_the_callers_job(self, signed_client, config):  # noqa: F811
        digest = self._mail_job(config)
        assert (await signed_client.post(
            BASE + "/mail", json={"subject": SUBJECT, "digest": digest},
        )).status_code == 403
        response = await signed_client.post(
            BASE + "/mail", json={"subject": "cron:someone-else", "digest": digest}, headers=ORIGIN,
        )
        assert response.status_code == 404
        assert _grants(config) == frozenset()
