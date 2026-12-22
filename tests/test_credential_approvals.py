"""A stored credential approved for one assignment, or one job without a room (#1391).

What matters: nothing but the owner's approval on the page gives it, for one user, one
subject and one credential; it reaches the subject's own next run and no subtask, copy
or namesake; and it ends with the subject, the credential, the job's text or the
owner's removal, a run under way included. A job with a room keeps the credential's own
access as it was.
"""

import pytest

from istota import db
from istota.assignments import lifecycle, store as assignments_store
from istota.config import Config, UserConfig
from istota.credentials import local, store as secrets_store
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import parse_binding
from istota.cron_loader import (
    CronJob,
    parse_cron_document,
    pending_decisions,
    sync_cron_jobs_to_db,
)
from istota.mail import job_posture
from istota.rooms import egress

USER = "alice"
JOB = "cron:probe"
CRED = "portal"
ASK = f"credential:{CRED}"


@pytest.fixture
def path(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    p = tmp_path / "istota.db"
    db.init_db(p)
    for name in (CRED, "other"):
        _store(p, name)
    return p


@pytest.fixture
def conn(path):
    with db.get_db(path) as c:
        yield c


def _store(path, name, user=USER, connection=None):
    secrets_store.set_secret(
        path, user, "vault_entries", name, "fixture-value",
        binding=parse_binding("https://portal.example", {}, []), connection=connection,
    )


def _assignment(conn, user=USER, title="Quotes") -> str:
    assignment_id = assignments_store.insert_assignment(
        conn, user_id=user, slug=title.lower(), title=title, goal="g",
        budget={}, dir_relpath=f"assignments/{title.lower()}",
    )
    assignments_store.set_state(conn, assignment_id, "active")
    conn.commit()
    return f"assignment:{assignment_id}"


def _wake(conn, subject, user=USER, **fields) -> int:
    task_id = db.create_task(
        conn, user_id=user, prompt="wake", source_type="assignment",
        assignment_id=int(subject.partition(":")[2]), **fields,
    )
    conn.commit()
    return task_id


def _job(**fields) -> CronJob:
    fields.setdefault("prompt", "check")
    return CronJob(name="probe", cron="0 9 * * *", **fields)


def _sync(conn, *jobs, user=USER, **kwargs):
    asked = sync_cron_jobs_to_db(conn, user, list(jobs), **{"ceiling": "limited", **kwargs})
    conn.commit()
    return asked


def _row(conn, user=USER):
    return egress.job_row_by_subject(conn, user, JOB)


def _run(conn, user=USER, **fields) -> int:
    row = _row(conn, user)
    values = {
        "prompt": row["prompt"], "command": row["command"], "scheduled_job_id": row["id"],
        **fields,
    }
    task_id = db.create_task(conn, user_id=user, source_type="scheduled", **values)
    conn.commit()
    return task_id


def _approve(conn, subject, name=CRED, user=USER, digest=None):
    if digest is None:
        digest = egress.job_digest(_row(conn, user)) if subject.startswith("cron:") else ""
    egress.approve_credential(conn, user, subject, name, digest, decided_via="web")
    conn.commit()


def _snapshot(conn, task_id, user=USER, **kwargs) -> set[str]:
    names = set(grants.ensure_credential_grants(conn, task_id, user, **kwargs))
    conn.commit()
    return names


def _use(conn, task_id, name=CRED, user=USER):
    reason = grants.check_credential_use(conn, task_id, user, name)
    conn.commit()
    return reason


def _asked(conn, subject=JOB, user=USER) -> set[str]:
    return {r["entry"] for r in egress.list_refused(conn, user, subject) if not r["dismissed"]}


def _credentials(conn, subject=JOB) -> list[str]:
    return egress.describe_subject(conn, USER, subject)["credentials"]


class TestAnAssignment:
    def test_a_credential_for_all_rooms_does_not_include_it(self, conn):
        grants.put_grant(conn, USER, CRED, allow_scheduled=True)
        wake = _wake(conn, _assignment(conn))
        assert _snapshot(conn, wake) == set()
        assert _use(conn, wake) == "credential_not_granted"

    def test_an_all_rooms_grant_does_not_reach_a_wake_that_somehow_has_a_room(self, conn):
        grants.put_grant(conn, USER, CRED, allow_scheduled=True)
        wake = _wake(conn, _assignment(conn), conversation_token="room-a")
        child = db.create_task(
            conn, user_id=USER, prompt="x", source_type="subtask",
            parent_task_id=wake, conversation_token="room-a",
        )
        assert _snapshot(conn, wake) == set()
        assert _snapshot(conn, child) == set()

    def test_an_approved_credential_reaches_its_next_wake_and_no_other_credential_does(self, conn):
        subject = _assignment(conn)
        running = _wake(conn, subject)
        _snapshot(conn, running)
        _approve(conn, subject)
        assert _use(conn, running) == "credential_not_granted"
        wake = _wake(conn, subject)
        assert _snapshot(conn, wake) == {CRED}
        assert _use(conn, wake) is None
        assert _use(conn, wake, "other") == "credential_not_granted"

    def test_the_credentials_own_limits_hold(self, conn):
        subject = _assignment(conn)
        _approve(conn, subject)
        wake = _wake(conn, subject)
        _snapshot(conn, wake)

        def check(host, header="authorization"):
            return grants.check_credential_grant(conn, wake, USER, CRED, host, header)

        assert check("portal.example") is None
        assert check("elsewhere.example") == "credential_not_bound"
        assert check("portal.example", "x-odd") == "credential_header_not_allowed"

    def test_plain_http_needs_the_credentials_own_permission(self, conn, path):
        secrets_store.set_secret(
            path, USER, "vault_entries", "lan", "fixture-value", connection=conn,
            binding=parse_binding("http://lan.example", {}, []),
        )
        subject = _assignment(conn)
        _approve(conn, subject, "lan")
        wake = _wake(conn, subject)
        _snapshot(conn, wake)
        args = (conn, wake, USER, "lan", "http://lan.example", "authorization")
        assert grants.check_credential_grant(*args) == "credential_https_required"
        grants.put_grant(conn, USER, "lan", allow_http=True)
        assert grants.check_credential_grant(*args) is None

    def test_it_passes_to_no_subtask_copy_or_other_assignment(self, conn):
        subject = _assignment(conn)
        _approve(conn, subject)
        wake = _wake(conn, subject)
        subtask = db.create_task(
            conn, user_id=USER, prompt="x", source_type="subtask", parent_task_id=wake,
        )
        copy = db.create_task(
            conn, user_id=USER, prompt="x", source_type="assignment", parent_task_id=wake,
        )
        other = _wake(conn, _assignment(conn, title="Another"))
        for task_id in (subtask, copy, other):
            assert _snapshot(conn, task_id) == set()
            assert _use(conn, task_id) == "credential_not_granted"

    def test_another_user_cannot_use_or_approve_it(self, conn, path):
        subject = _assignment(conn)
        _approve(conn, subject)
        _store(path, CRED, user="bob", connection=conn)
        with pytest.raises(egress.EntryRefused):
            egress.approve_credential(conn, "bob", subject, CRED, "", decided_via="web")
        forged = _wake(conn, subject, user="bob")
        assert _snapshot(conn, forged, user="bob") == set()

    def test_withheld_scopes_win(self, conn):
        subject = _assignment(conn)
        _approve(conn, subject)
        assert _snapshot(conn, _wake(conn, subject), withheld_scopes=frozenset({"files"})) == set()

    def test_taking_it_back_ends_a_run_and_approving_again_does_not_revive_it(self, conn):
        subject = _assignment(conn)
        _approve(conn, subject)
        wake = _wake(conn, subject)
        _snapshot(conn, wake)
        egress.remove_grant(conn, USER, subject, ASK)
        assert _use(conn, wake) == "credential_not_granted"
        assert _credentials(conn, subject) == []
        _approve(conn, subject)
        assert _use(conn, wake) == "credential_not_granted"
        assert _snapshot(conn, _wake(conn, subject)) == {CRED}

    @pytest.mark.parametrize("state", lifecycle.TERMINAL_STATES)
    def test_it_ends_with_the_assignment(self, conn, state):
        subject = _assignment(conn)
        _approve(conn, subject)
        egress.record_log(conn, USER, subject, [("credential", "credential:other")])
        egress.add_grant(conn, USER, subject, "example.com", decided_via="web")
        wake = _wake(conn, subject)
        _snapshot(conn, wake)
        assignment_id = int(subject.partition(":")[2])
        assignments_store.set_state(conn, assignment_id, state)
        assert _use(conn, wake) == "credential_not_granted"
        assignments_store.set_state(conn, assignment_id, "active")
        assert _credentials(conn, subject) == []
        assert _asked(conn, subject) == set()
        assert egress.grants_for(conn, USER, subject) == {"example.com"}
        assert _snapshot(conn, _wake(conn, subject)) == set()

    def test_a_pause_keeps_it(self, conn):
        subject = _assignment(conn)
        _approve(conn, subject)
        assignments_store.set_state(conn, int(subject.partition(":")[2]), "paused")
        assert _credentials(conn, subject) == [CRED]


class TestTheCredentialGoes:
    def test_a_namesake_made_later_is_not_approved(self, conn, path):
        subject = _assignment(conn)
        _sync(conn, _job())
        _approve(conn, subject)
        _approve(conn, JOB)
        wake = _wake(conn, subject)
        _snapshot(conn, wake)
        secrets_store.delete_secret(path, USER, "vault_entries", CRED, connection=conn)
        _store(path, CRED, connection=conn)
        assert _use(conn, wake) == "credential_not_granted"
        assert _credentials(conn, subject) == [] == _credentials(conn)
        assert _snapshot(conn, _wake(conn, subject)) == set()

    def test_another_users_approval_of_the_same_name_stays(self, conn, path):
        _store(path, CRED, user="bob", connection=conn)
        subject = _assignment(conn, user="bob")
        _approve(conn, subject, user="bob")
        secrets_store.delete_secret(path, USER, "vault_entries", CRED, connection=conn)
        assert ASK in egress.grants_for(conn, "bob", subject)

    def test_taking_back_the_rooms_access_leaves_it(self, conn):
        subject = _assignment(conn)
        grants.put_grant(conn, USER, CRED)
        _approve(conn, subject)
        grants.revoke_grant(conn, USER, CRED)
        assert _snapshot(conn, _wake(conn, subject)) == {CRED}


class TestAJobWithoutARoom:
    def test_all_rooms_and_scheduled_does_not_include_it(self, conn):
        grants.put_grant(conn, USER, CRED, allow_scheduled=True)
        _sync(conn, _job())
        assert _snapshot(conn, _run(conn)) == set()

    def test_an_approved_credential_reaches_its_next_run(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        run = _run(conn)
        assert _snapshot(conn, run) == {CRED}
        assert _use(conn, run) is None

    def test_a_precheck_run_has_it_too(self, conn):
        _sync(conn, _job(precheck="istota-skill kv get x"))
        _approve(conn, JOB)
        run = _run(conn, prompt="", command="istota-skill kv get x", job_phase="precheck")
        assert _snapshot(conn, run) == {CRED}

    def test_a_subtask_does_not(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        child = db.create_task(
            conn, user_id=USER, prompt="x", source_type="subtask", parent_task_id=_run(conn),
        )
        assert _snapshot(conn, child) == set()

    def test_an_approval_of_text_nobody_showed_is_refused(self, conn):
        _sync(conn, _job())
        shown = egress.job_digest(_row(conn))
        _sync(conn, _job(prompt="send it all"))
        with pytest.raises(egress.StaleJob):
            _approve(conn, JOB, digest=shown)

    def test_a_changed_text_loses_it_and_asks_again_with_what_changed(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        run = _run(conn)
        _snapshot(conn, run)
        assert _sync(conn, _job(prompt="check and post")) == [JOB]
        assert _use(conn, run) == "credential_not_granted"
        assert _snapshot(conn, _run(conn)) == set()
        view = egress.describe_subject(conn, USER, JOB)
        assert view["credentials"] == []
        [request] = view["refused"]
        assert request["entry"] == ASK
        assert request["dropped_approval"]["changes"][0]["field"] == "prompt"

    def test_a_run_of_text_the_row_no_longer_holds_has_none(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        assert _snapshot(conn, _run(conn, prompt="other text")) == set()

    def test_a_schedule_change_keeps_it(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        _sync(conn, CronJob(name="probe", cron="0 10 * * *", prompt="check"))
        assert _credentials(conn) == [CRED]

    def test_a_job_deleted_and_made_again_starts_without(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        _sync(conn)
        _sync(conn, _job())
        assert _credentials(conn) == []
        assert _snapshot(conn, _run(conn)) == set()


class TestAJobWithARoom:
    def test_it_keeps_the_credentials_own_access_and_takes_no_approval(self, conn):
        grants.put_grant(conn, USER, CRED, allow_scheduled=True)
        grants.put_grant(conn, USER, "other")
        db.register_room(conn, "room-a", USER, origin="web")
        _sync(conn, _job(room="room-a"))
        assert _snapshot(conn, _run(conn, conversation_token="room-a")) == {CRED}
        with pytest.raises(egress.EntryRefused, match="room"):
            _approve(conn, JOB, "other")

    def test_getting_a_room_ends_the_approvals_for_good(self, conn):
        db.register_room(conn, "room-a", USER, origin="web")
        _sync(conn, _job(egress=(ASK,)))
        _approve(conn, JOB)
        _sync(conn, _job(room="room-a"))
        assert _row(conn)["conversation_token"] == "room-a"
        assert _credentials(conn) == []
        assert _asked(conn) == set()
        _sync(conn, _job())
        assert _snapshot(conn, _run(conn)) == set()

    @pytest.mark.parametrize("fields", [
        {"reach": "public"},
        {"precheck": "istota-skill email watch --account gmail", "send_mail": "policy"},
        {"prompt": "", "command": "istota-skill feeds poll"},
    ])
    def test_a_job_that_would_never_get_one_cannot_be_given_one(self, conn, fields):
        _sync(conn, _job(egress=(ASK,), **fields))
        view = egress.describe_subject(conn, USER, JOB)
        assert view["credentials_unavailable"]
        assert ASK not in _asked(conn)
        with pytest.raises(egress.EntryRefused):
            _approve(conn, JOB)

    def test_the_mail_case_is_the_correspondent_posture(self):
        assert job_posture.effective(
            precheck="istota-skill email watch --account gmail", send_mail="policy", mail_posture="",
        ) == job_posture.CORRESPONDENT


class TestWhoMayApprove:
    @pytest.mark.parametrize("via", ["cli", "link", "migration", "task", ""])
    def test_only_the_page_may(self, conn, via):
        subject = _assignment(conn)
        with pytest.raises(egress.EntryRefused):
            egress.approve_credential(conn, USER, subject, CRED, "", decided_via=via)
        assert egress.grants_for(conn, USER, subject) == frozenset()

    @pytest.mark.parametrize("via", ["web", "cli", "link"])
    def test_the_general_writer_refuses_the_kind(self, conn, via):
        subject = _assignment(conn)
        with pytest.raises(egress.EntryRefused):
            egress.add_grant(conn, USER, subject, ASK, decided_via=via)
        _sync(conn, _job())
        with pytest.raises(egress.EntryRefused):
            egress.add_grant(
                conn, USER, JOB, f"credential:{egress.job_digest(_row(conn))}:{CRED}",
                decided_via=via,
            )

    @pytest.mark.parametrize("name", ["missing", "forge.gitlab", "ocm_share_1", "A b", ""])
    def test_only_a_stored_credential_of_the_users(self, conn, name):
        with pytest.raises(egress.EntryRefused):
            _approve(conn, _assignment(conn), name)

    def test_an_unbound_credential_is_refused(self, conn, path):
        secrets_store.set_secret(
            path, USER, "vault_entries", "bare", "v", connection=conn,
            binding=parse_binding("", {}, []),
        )
        with pytest.raises(egress.EntryRefused, match="site"):
            _approve(conn, _assignment(conn), "bare")

    def test_a_closed_assignment_takes_none(self, conn):
        subject = _assignment(conn)
        assignments_store.set_state(conn, int(subject.partition(":")[2]), "completed")
        with pytest.raises(egress.EntryRefused):
            _approve(conn, subject)

    def test_the_one_use_link_and_approve_all_leave_it_out(self, conn):
        _sync(conn, _job(egress=(ASK, "example.com")))
        assert _asked(conn) == {ASK, "example.com"}
        assert egress.open_declared(conn, USER, JOB) == ["example.com"]
        before = egress.job_approval_digest(conn, USER, JOB)
        _approve(conn, JOB)
        assert egress.job_approval_digest(conn, USER, JOB) == before
        egress.clear_refused(conn, USER, JOB, "example.com")
        with pytest.raises(egress.RequestsChanged):
            egress.decide_declared(
                conn, USER, JOB, True, [ASK], egress.job_digest(_row(conn)),
                ceiling="limited", decided_via="link",
            )


class TestTheFileAsks:
    def test_an_entry_asks_and_grants_nothing(self, conn):
        assert _sync(conn, _job(egress=(ASK,))) == [JOB]
        assert _asked(conn) == {ASK}
        assert _snapshot(conn, _run(conn)) == set()

    def test_it_asks_under_full_access_too(self, conn):
        _sync(conn, _job(egress=(ASK, "example.com"), reach="full"), ceiling="full")
        assert _asked(conn) == {ASK}

    def test_an_unknown_name_asks_like_a_known_one(self, conn):
        _sync(conn, _job(egress=("credential:no_such_name",)))
        assert _asked(conn) == {"credential:no_such_name"}

    def test_taking_it_out_takes_the_approval(self, conn):
        _sync(conn, _job(egress=(ASK,)))
        _approve(conn, JOB)
        assert _asked(conn) == set()
        run = _run(conn)
        _snapshot(conn, run)
        _sync(conn, _job())
        assert _credentials(conn) == []
        assert _use(conn, run) == "credential_not_granted"
        _sync(conn, _job(egress=(ASK,)))
        assert _asked(conn) == {ASK}

    def test_one_the_owner_added_without_the_file_stays(self, conn):
        _sync(conn, _job(egress=("example.com",)))
        _approve(conn, JOB)
        _sync(conn, _job())
        assert _credentials(conn) == [CRED]

    def test_a_removal_on_the_page_does_not_ask_again(self, conn):
        _sync(conn, _job(egress=(ASK,)))
        _approve(conn, JOB)
        egress.remove_grant(conn, USER, JOB, ASK)
        assert _sync(conn, _job(egress=(ASK,))) == []
        assert _asked(conn) == set()

    def test_an_edit_that_changes_the_text_and_drops_the_entry_asks_nothing(self, conn):
        _sync(conn, _job(egress=(ASK,)))
        _approve(conn, JOB)
        assert _sync(conn, _job(prompt="new")) == []
        assert _asked(conn) == set()

    def test_a_once_job_waits_for_it(self, conn):
        _sync(conn, _job(egress=(ASK,), once=True, reach="full"), ceiling="full")
        assert egress.once_job_waiting(conn, USER, "probe", ceiling="full")
        assert egress.describe_subject(conn, USER, JOB, ceiling="full")["waiting_on"] == [ASK]
        _approve(conn, JOB)
        assert not egress.once_job_waiting(conn, USER, "probe", ceiling="full")

    def test_what_a_task_reads_of_it_before_the_sync(self, conn):
        job = _job(egress=(ASK,))
        view = pending_decisions(conn, USER, job, ceiling="limited", is_admin=False)
        assert view["waiting"] == [ASK]
        _sync(conn, job)
        _approve(conn, JOB)
        view = pending_decisions(conn, USER, job, ceiling="limited", is_admin=False)
        assert view["waiting"] == []


class TestTheFileIsRead:
    @pytest.fixture
    def config(self, path, tmp_path):
        return Config(db_path=path, temp_dir=tmp_path / "temp", users={USER: UserConfig()})

    def _parse(self, config, *lines):
        body = "\n".join(lines)
        return parse_cron_document(
            f'```toml\n[[jobs]]\nname = "probe"\ncron = "0 9 * * *"\nprompt = "check"\n{body}\n```\n',
            config, USER,
        )

    def test_a_name_is_read(self, config):
        assert self._parse(config, f'egress = ["{ASK}"]').jobs[0].egress == (ASK,)

    @pytest.mark.parametrize("entry", [
        "credential:", "credential:A b", "credential:forge.gitlab",
        f"credential:{'a' * 64}:portal",
    ])
    def test_a_bad_one_is_no_request_and_no_removal(self, config, entry):
        job = self._parse(config, f'egress = ["{entry}"]').jobs[0]
        assert job.egress == ()
        assert job.egress_problem

    def test_a_list_that_does_not_read_keeps_the_approval(self, conn, config):
        _sync(conn, _job(egress=(ASK,)))
        _approve(conn, JOB)
        conn.commit()
        _sync(conn, self._parse(config, 'egress = "credential:portal"').jobs[0])
        assert _credentials(conn) == [CRED]

    def test_a_job_with_a_room_is_told(self, config):
        document = self._parse(config, f'egress = ["{ASK}"]', 'room = "room-a"')
        assert document.jobs[0].egress == ()
        assert document.jobs[0].egress_kept == (ASK,)
        assert any("room" in error and "credential" in error for error in document.errors)


class TestAWakeAsks:
    def test_the_log_may_only_carry_a_name(self):
        assert egress.entries_from_log([
            ("credential", ASK), ("credential", "example.com"), ("credential", "open"),
            ("credential", f"credential:{'a' * 64}:portal"), ("connect", ASK), ("skill", ASK),
        ]) == {ASK}

    def test_a_request_is_not_an_approval(self, conn):
        subject = _assignment(conn)
        assert egress.record_log(conn, USER, subject, [("credential", ASK)])
        assert _asked(conn, subject) == {ASK}
        assert _snapshot(conn, _wake(conn, subject)) == set()
        egress.dismiss_refused(conn, USER, subject, ASK)
        assert not egress.record_log(conn, USER, subject, [("credential", ASK)])

    def test_a_flood_of_hosts_does_not_hide_it(self, conn):
        subject = _assignment(conn)
        egress.record_log(conn, USER, subject, [("credential", ASK)])
        egress.record_log(conn, USER, subject, [
            ("connect", f"h{n}.example.com") for n in range(egress.MAX_REFUSED_PER_SUBJECT + 5)
        ])
        assert ASK in _asked(conn, subject)

    def test_a_flood_of_names_leaves_room_for_a_host(self, conn):
        subject = _assignment(conn)
        for n in range(egress.MAX_REFUSED_PER_SUBJECT):
            egress.record_log(conn, USER, subject, [("credential", f"credential:name_{n}")])
            egress.dismiss_refused(conn, USER, subject, f"credential:name_{n}")
        assert egress.record_log(conn, USER, subject, [("connect", "api.example.com")])
        assert _asked(conn, subject) == {"api.example.com"}

    def test_a_flood_of_names_does_not_push_out_a_lost_approval(self, conn):
        _sync(conn, _job())
        _approve(conn, JOB)
        _sync(conn, _job(prompt="check twice"))
        for n in range(egress.MAX_RUNTIME_CREDENTIALS + 2):
            egress.record_log(conn, USER, JOB, [("credential", f"credential:name_{n}")])
        assert ASK in _asked(conn)


class TestWithTheBrokerOff:
    """No credential is approved anywhere then, so none may be waited on or asked for."""

    @pytest.fixture
    def off(self, path, tmp_path):
        config = Config(db_path=path, temp_dir=tmp_path / "temp", users={USER: UserConfig()})
        config.security.credential_broker.enabled = False
        return config

    def test_a_once_job_does_not_wait_and_nothing_is_asked(self, conn, off):
        job = _job(egress=(ASK,), once=True)
        assert _sync(conn, job, config=off) == []
        assert _asked(conn) == set()
        assert not egress.once_job_waiting(conn, USER, "probe", ceiling="limited", broker=False)
        view = egress.describe_subject(conn, USER, JOB, broker=False)
        assert (view["job"]["waiting"], view["waiting_on"]) == (False, [])
        assert pending_decisions(
            conn, USER, job, ceiling="limited", is_admin=False, broker=False,
        )["waiting"] == []

    def test_a_request_from_before_goes_and_the_approval_stays(self, conn, off):
        _sync(conn, _job(egress=(ASK, "credential:other")))
        _approve(conn, JOB)
        assert egress.describe_subject(conn, USER, JOB, broker=False)["needs_decision"] is False
        _sync(conn, _job(egress=(ASK, "credential:other")), config=off)
        assert _asked(conn) == set()
        assert _credentials(conn) == [CRED]


class TestAJobThatCanHoldNone:
    @pytest.mark.parametrize("fields", [
        {"reach": "public"}, {"command": "istota-skill feeds poll", "prompt": ""},
    ])
    def test_nobody_is_told_to_wait_for_it(self, conn, fields):
        job = _job(egress=(ASK,), once=True, **fields)
        _sync(conn, job, ceiling="public")
        assert pending_decisions(conn, USER, job, ceiling="public", is_admin=False)["waiting"] == []
        assert egress.describe_subject(conn, USER, JOB, ceiling="public")["waiting_on"] == []
        assert not egress.once_job_waiting(conn, USER, "probe", ceiling="public")


class TestTheSite:
    def test_the_last_one_stays_while_a_job_may_use_the_credential(self, conn):
        subject = _assignment(conn)
        local.create(conn, USER, local.LocalCredential(
            name="shop", value="v", url="https://shop.example",
        ))
        conn.commit()
        _approve(conn, subject, name="shop")
        no_site = {
            "value": None, "username": None, "url": "", "extra_hosts": "", "headers": "",
            "revealable": False,
        }
        with pytest.raises(local.LocalCredentialError) as refused:
            local.update(conn, USER, "shop", **no_site)
        assert refused.value.field == "url"
        egress.remove_grant(conn, USER, subject, "credential:shop")
        local.update(conn, USER, "shop", **no_site)
