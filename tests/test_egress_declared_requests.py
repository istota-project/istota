"""A job's declared requests told apart from what it was refused while running, and
decided all at once (#1336).

What matters: a request the CRON.md sync filed reads `declared` and a host a run was
refused reads `runtime`, and a name a page chose first stays `runtime` even once the
file names it too. Approve all and Deny all cover exactly the declared set the page
showed, in one transaction: a runtime refusal is never among them, a set that moved
since the page read it is refused whole, and a raised `reach` is approved only with
the digest of the text the person read.
"""

import pytest

from istota import db
from istota.cron_loader import CronJob, sync_cron_jobs_to_db
from istota.notifications import store
from istota.notifications.resolvers import egress_refused
from istota.rooms import egress
from tests.test_egress_routes import ORIGIN, login
from tests.test_web_app import app, client, config  # noqa: F401 -- shared fixtures

USER = "alice"
SUBJECT = "cron:probe"
HOST = "news.example.com"
OTHER = "api.example.com"
PAGE_HOST = "page-chose.example.net"
ROUTE = "/istota/api/settings/network/declared"
JOBS = "/istota/api/settings/jobs"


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


def _sync(conn, *jobs, user=USER, ceiling="limited"):
    return sync_cron_jobs_to_db(conn, user, list(jobs), ceiling=ceiling)


def _origins(conn, user=USER, subject=SUBJECT) -> dict[str, str]:
    view = egress.describe_subject(conn, user, subject)
    return {row["entry"]: row["origin"] for row in view["refused"]}


class TestOrigin:
    def test_a_declared_host_reads_declared(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        assert _origins(conn) == {HOST: "declared"}

    def test_a_host_refused_while_running_reads_runtime(self, conn):
        _sync(conn, _job())
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        assert _origins(conn) == {PAGE_HOST: "runtime"}

    def test_a_declared_host_the_run_also_hit_stays_declared(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        egress.record_log(conn, USER, SUBJECT, [("connect", HOST)])
        assert _origins(conn) == {HOST: "declared"}

    def test_a_name_a_page_chose_stays_runtime_once_the_file_names_it(self, conn):
        """The page picked it first: writing it into CRON.md does not launder it."""
        _sync(conn, _job())
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        _sync(conn, _job(egress=(PAGE_HOST,)))
        assert _origins(conn) == {PAGE_HOST: "runtime"}

    def test_a_flood_evicts_declared_rows_before_runtime_ones(self, conn):
        """The sync files a declared row again from the file; a runtime row's origin
        is held nowhere else, so it is the one kept."""
        _sync(conn, _job())
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        # Declared after the refusal, so by age alone the runtime row would go first.
        _sync(conn, _job(egress=(HOST,)))
        flood =[("connect", f"h{n}.example.com") for n in range(egress.MAX_REFUSED_PER_SUBJECT - 1)]
        egress.record_log(conn, USER, SUBJECT, flood)
        origins = _origins(conn)
        assert HOST not in origins
        assert origins[PAGE_HOST] == "runtime"

    def test_a_declared_row_no_longer_in_the_file_is_not_declared(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        conn.execute(
            "UPDATE scheduled_jobs SET egress_request = '[]' WHERE user_id = ? AND name = 'probe'",
            (USER,),
        )
        assert _origins(conn) == {HOST: "runtime"}

    def test_a_row_from_before_the_column_reads_from_the_file(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        conn.execute("UPDATE egress_refused SET origin = NULL")
        assert _origins(conn) == {HOST: "declared", PAGE_HOST: "runtime"}

    def test_a_raised_reach_reads_declared(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)))
        assert _origins(conn) == {"open": "declared", HOST: "declared"}

    def test_full_access_a_browse_refusal_asked_for_reads_runtime(self, conn):
        _sync(conn, _job())
        egress.record_log(conn, USER, SUBJECT, [("browse", "open")])
        assert _origins(conn) == {"open": "runtime"}

    def test_an_upgraded_table_gets_the_column(self, tmp_path):
        p = tmp_path / "old.db"
        db.init_db(p)
        with db.get_db(p) as c:
            c.execute("ALTER TABLE egress_refused DROP COLUMN origin")
            c.commit()
        db.init_db(p)
        with db.get_db(p) as c:
            columns = {row[1] for row in c.execute("PRAGMA table_info(egress_refused)")}
        assert "origin" in columns


class TestNeedsDecision:
    def test_an_open_request_needs_a_decision(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        assert egress.describe_subject(conn, USER, SUBJECT)["needs_decision"] is True

    def test_a_dismissed_request_does_not(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        egress.dismiss_refused(conn, USER, SUBJECT, HOST)
        assert egress.describe_subject(conn, USER, SUBJECT)["needs_decision"] is False

    def test_a_job_the_default_covers_does_not(self, conn):
        _sync(conn, _job(reach="full", egress=(HOST,)), ceiling="full")
        assert egress.describe_subject(conn, USER, SUBJECT, ceiling="full")["needs_decision"] is False


class TestJobApprovalDigest:
    """What a one-use link and its page's POST are bound to (#1336): the open declared
    set and the job's text, so a later edit or decision moves it and a runtime refusal
    does not."""

    def test_it_is_the_digest_of_the_set_and_the_text(self, conn):
        import hashlib
        import json

        _sync(conn, _job(egress=(OTHER, HOST)))
        row = egress.job_row_by_subject(conn, USER, SUBJECT)
        shown = {"subject": SUBJECT, "entries": sorted([HOST, OTHER]), "job_digest": egress.job_digest(row)}
        encoded = json.dumps(shown, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        assert egress.job_approval_digest(conn, USER, SUBJECT) == hashlib.sha256(encoded.encode()).hexdigest()

    def test_none_for_a_job_that_is_not_there(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        assert egress.job_approval_digest(conn, USER, "cron:missing") is None
        assert egress.job_approval_digest(conn, "bob", SUBJECT) is None
        assert egress.job_approval_digest(conn, USER, "assignment:1") is None

    def test_it_is_stable_while_nothing_moves(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        first = egress.job_approval_digest(conn, USER, SUBJECT)
        _sync(conn, _job(egress=(HOST,)))
        assert egress.job_approval_digest(conn, USER, SUBJECT) == first

    def test_a_runtime_refusal_does_not_move_it(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        first = egress.job_approval_digest(conn, USER, SUBJECT)
        egress.record_log(conn, USER, SUBJECT, [("connect", PAGE_HOST)])
        assert egress.job_approval_digest(conn, USER, SUBJECT) == first

    def test_a_new_declared_entry_moves_it(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        first = egress.job_approval_digest(conn, USER, SUBJECT)
        _sync(conn, _job(egress=(HOST, OTHER)))
        assert egress.job_approval_digest(conn, USER, SUBJECT) != first

    def test_an_edit_to_the_job_text_moves_it(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        first = egress.job_approval_digest(conn, USER, SUBJECT)
        _sync(conn, _job(egress=(HOST,), prompt="check the news, and the weather"))
        assert egress.job_approval_digest(conn, USER, SUBJECT) != first

    def test_a_decision_elsewhere_moves_it(self, conn):
        _sync(conn, _job(egress=(HOST, OTHER)))
        first = egress.job_approval_digest(conn, USER, SUBJECT)
        egress.dismiss_refused(conn, USER, SUBJECT, OTHER)
        assert egress.job_approval_digest(conn, USER, SUBJECT) != first


class TestDecidedByLink:
    def test_a_link_is_a_decider(self, conn):
        _sync(conn, _job(egress=(HOST, OTHER)))
        row = egress.job_row_by_subject(conn, USER, SUBJECT)
        egress.decide_declared(
            conn, USER, SUBJECT, True, [HOST, OTHER], egress.job_digest(row),
            ceiling="limited", decided_via="link",
        )
        decided = {r["entry"]: r["decided_via"] for r in conn.execute(
            "SELECT entry, decided_via FROM egress_grants WHERE user_id = ? AND subject = ?",
            (USER, SUBJECT),
        )}
        assert decided == {HOST: "link", OTHER: "link"}
        assert egress.open_declared(conn, USER, SUBJECT) == []

    def test_an_unknown_decider_is_still_refused(self, conn):
        _sync(conn, _job(egress=(HOST,)))
        with pytest.raises(egress.EntryRefused):
            egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="page")


# The route, over the real store and the real app.


def _web_job(config, *, egress_entries=(HOST, OTHER), reach="private", user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as c:
        _sync(c, _job(egress=tuple(egress_entries), reach=reach), user=user)
        row = egress.job_row_by_subject(c, user, SUBJECT)
        return egress.job_digest(row)


def _view(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as c:
        return egress.describe_subject(c, user, SUBJECT)


def _granted(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as c:
        return egress.grants_for(c, user, SUBJECT)


def _runtime(config, host=PAGE_HOST, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as c:
        egress.record_log(c, user, SUBJECT, [("connect", host)])
        egress_refused.write(c, user, SUBJECT)
        c.commit()


@pytest.fixture
async def signed(client, config):  # noqa: F811
    await login(client, "alice")
    return client


def _body(entries, decision="approve", digest=""):
    return {"subject": SUBJECT, "decision": decision, "entries": list(entries), "digest": digest}


class TestApproveAll:
    async def test_it_approves_every_declared_host_at_once(self, signed, config):  # noqa: F811
        _web_job(config)
        response = await signed.post(ROUTE, json=_body([HOST, OTHER]), headers=ORIGIN)
        assert response.status_code == 200, response.text
        assert _granted(config) == {HOST, OTHER}
        assert _view(config)["refused"] == []
        with db.get_db(config.db_path) as c:
            rows, _ = store.list_open(config, c, "alice")
        assert [row for row in rows if row.source == egress_refused.SOURCE] == []

    async def test_a_runtime_refusal_is_never_covered(self, signed, config):  # noqa: F811
        _web_job(config)
        _runtime(config)
        response = await signed.post(ROUTE, json=_body([HOST, OTHER, PAGE_HOST]), headers=ORIGIN)
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "requests_changed"
        assert _granted(config) == frozenset()

    async def test_it_leaves_a_runtime_refusal_standing(self, signed, config):  # noqa: F811
        _web_job(config)
        _runtime(config)
        response = await signed.post(ROUTE, json=_body([HOST, OTHER]), headers=ORIGIN)
        assert response.status_code == 200, response.text
        assert _granted(config) == {HOST, OTHER}
        assert [row["entry"] for row in _view(config)["refused"]] == [PAGE_HOST]

    async def test_a_set_that_moved_since_the_page_read_it_is_refused_whole(self, signed, config):  # noqa: F811
        _web_job(config)
        response = await signed.post(ROUTE, json=_body([HOST]), headers=ORIGIN)
        assert response.status_code == 409, response.text
        assert _granted(config) == frozenset()

    async def test_one_refused_entry_approves_nothing(self, signed, config):  # noqa: F811
        """An endpoint this deployment does not allow, decided after the host that
        sorts first: the host's grant is rolled back with it."""
        endpoint = "zz.example.com:8443"
        _web_job(config, egress_entries=(HOST, endpoint))
        response = await signed.post(ROUTE, json=_body([HOST, endpoint]), headers=ORIGIN)
        assert response.status_code == 400, response.text
        assert _granted(config) == frozenset()
        assert {row["entry"] for row in _view(config)["refused"]} == {HOST, endpoint}

    async def test_a_raised_reach_is_approved_with_the_text_read(self, signed, config):  # noqa: F811
        digest = _web_job(config, reach="full")
        response = await signed.post(
            ROUTE, json=_body(["open", HOST, OTHER], digest=digest), headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _granted(config) == {HOST, OTHER, f"open:{digest}"}
        assert _view(config)["state"] == "open"

    async def test_a_raised_reach_with_stale_text_approves_nothing(self, signed, config):  # noqa: F811
        _web_job(config, reach="full")
        response = await signed.post(
            ROUTE, json=_body(["open", HOST, OTHER], digest="0" * 64), headers=ORIGIN,
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"] == "stale_job"
        assert _granted(config) == frozenset()

    async def test_it_needs_an_origin(self, signed, config):  # noqa: F811
        _web_job(config)
        response = await signed.post(ROUTE, json=_body([HOST, OTHER]))
        assert response.status_code == 403
        assert _granted(config) == frozenset()

    async def test_another_users_job_reads_as_missing(self, signed, config):  # noqa: F811
        _web_job(config, user="bob")
        response = await signed.post(ROUTE, json=_body([HOST, OTHER]), headers=ORIGIN)
        assert response.status_code == 404
        assert _granted(config, user="bob") == frozenset()

    async def test_a_refused_body_echoes_nothing(self, signed, config):  # noqa: F811
        _web_job(config)
        body = _body([HOST, OTHER])
        body["entries"] = ["canary-body-value", 3]
        response = await signed.post(ROUTE, json=body, headers=ORIGIN)
        assert response.status_code == 400
        assert "canary" not in response.text


class TestDenyAll:
    async def test_it_dismisses_every_declared_request_and_nothing_else(self, signed, config):  # noqa: F811
        _web_job(config, reach="full")
        _runtime(config)
        response = await signed.post(
            ROUTE, json=_body(["open", HOST, OTHER], decision="deny"), headers=ORIGIN,
        )
        assert response.status_code == 200, response.text
        assert _granted(config) == frozenset()
        assert [row["entry"] for row in _view(config)["refused"]] == [PAGE_HOST]


class TestTheListing:
    async def test_each_job_says_whether_it_waits_on_its_owner(self, signed, config):  # noqa: F811
        _web_job(config)
        response = await signed.get(JOBS)
        job = next(item for item in response.json()["jobs"] if item["name"] == "probe")
        assert job["network"]["needs_decision"] is True
        assert {row["entry"]: row["origin"] for row in job["network"]["refused"]} == {
            HOST: "declared", OTHER: "declared",
        }

