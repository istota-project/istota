"""The routes behind the Traffic section of Admin > Network access.

What matters: only an admin reads where tasks sent something, every write needs an
origin, the filters and the grouping count what the rows hold, a count nobody made is
null and not 0, and an answer that comes second is a 409 with the finding that stands.
"""

import json
import logging
import sqlite3
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient

from istota import db
from istota.config import OutboundConfig
from istota.outbound import evidence, report, store
from istota.outbound.paths import NOT_COVERED, PATHS
from istota.outbound.rules import Hit
from istota.webui import traffic_routes
from tests.test_network_request_routes import alice, carol, people, sign_in  # noqa: F401 -- shared fixtures
from tests.test_web_app import app, config  # noqa: F401 -- shared fixtures

TRAFFIC = "/istota/api/admin/traffic"
FINDINGS = f"{TRAFFIC}/findings"
ORIGIN = {"Origin": "https://example.com"}
DROP = "drop.example"
ALICE = {"user_id": "alice", "display_name": "Alice"}
BOB = {"user_id": "bob", "display_name": "Bob"}


@pytest.fixture
def record(config):  # noqa: F811
    """Writes a row, by default of `alice` from an hour ago."""
    def _record(task_id, path, destination, *, user="alice", days=1 / 24, **fields):
        seen = db.iso_utc_days_ago(days)
        values = {
            "task_id": task_id, "user_id": user, "source_type": "web", "path": path,
            "destination": destination, "first_seen": seen, "last_seen": seen, "count": 1, **fields,
        }
        for name in ("read_first", "checks"):
            if name in values:
                values[name] = json.dumps(values[name])
        with db.get_db(config.db_path) as conn:
            conn.execute(
                f"INSERT INTO task_traffic ({', '.join(values)}) "
                f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
    return _record


@pytest.fixture
def find(config):  # noqa: F811
    """Opens a finding and answers its id."""
    def _find(destination=DROP, *, rule="unasked_send", user="alice", state=None, days=0.0, reason=""):
        with db.get_db(config.db_path) as conn:
            store.add_hit(
                conn, user, 7, Hit(rule, "shell", destination, {"count": 2}), db.iso_utc_days_ago(days))
            finding_id = conn.execute("SELECT MAX(id) FROM traffic_findings").fetchone()[0]
            if state:
                store.set_state(conn, finding_id, state, admin="dana", reason=reason)
        return finding_id
    return _find


async def _read(http, **query):
    response = await http.get(TRAFFIC, params=query)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


async def _set(http, finding_id, state, reason="", headers=ORIGIN):
    return await http.post(
        f"{FINDINGS}/{finding_id}", json={"state": state, "reason": reason}, headers=headers)


def _stored(config, finding_id):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return store.finding(conn, finding_id)


def _destinations(view):
    return [row["destination"] for row in view["rows"]]


class TestWhoMayCallWhat:
    def test_these_are_all_the_routes(self):
        assert {(method, route.path) for route in traffic_routes.router.routes for method in route.methods} == {
            ("GET", "/admin/traffic"), ("GET", "/admin/traffic/rows"), ("POST", "/admin/traffic/findings/{finding_id}"),
            ("GET", "/admin/traffic/findings/{finding_id}/transcript")}

    @pytest.mark.parametrize("who,status", [("alice", 403), (None, 401)])
    async def test_nobody_but_an_admin(self, app, config, sign_in, record, find, who, status):  # noqa: F811
        record(1, "shell", DROP)
        finding_id = find()
        http = await sign_in(who) if who else AsyncClient(
            transport=ASGITransport(app=app), base_url="https://example.com")
        for response in (
            await http.get(TRAFFIC), await http.get(f"{TRAFFIC}/rows"),
            await _set(http, finding_id, "expected"),
        ):
            assert response.status_code == status
            assert DROP not in response.text
        assert _stored(config, finding_id).state == "open"
        if not who:
            await http.aclose()

    async def test_an_empty_admins_file_closes_them(self, carol, config, find):  # noqa: F811
        finding_id = find()
        config.admin_users = set()
        assert (await carol.get(TRAFFIC)).status_code == 403
        assert (await _set(carol, finding_id, "real")).status_code == 403

    async def test_a_write_from_another_origin_is_refused(self, carol, config, find):  # noqa: F811
        finding_id = find()
        response = await _set(carol, finding_id, "real", headers={"Origin": "https://evil.example.net"})
        assert response.status_code == 403
        assert _stored(config, finding_id).state == "open"


class TestTheRows:
    async def test_a_fresh_install(self, carol):  # noqa: F811
        view = await _read(carol)
        assert (view["findings"], view["rows"], view["users"]) == ([], [], [])
        assert (view["total"], view["next"], view["upto"]) == (0, None, 0)
        assert view["url_checks"] == {
            "count": 0, "composed": 0, "would_stop": 0, "held": 0, "stopped": 0, "cleared": 0, "checks": {}}
        paths = view["paths"]
        assert [path["key"] for path in paths["covered"]] == list(PATHS)
        assert {path["last_seen"] for path in paths["covered"]} == {None}
        assert [(path["label"], path["reason"]) for path in paths["not_covered"]] == [
            (path.label, path.reason) for path in NOT_COVERED.values()]
        assert paths["incomplete"] == []

    async def test_by_destination(self, carol, record):  # noqa: F811
        record(1, "web_fetch", DROP, days=0.2, named_by="content", count=3, composed=2, would_stop=1,
               checks={"encoded": 1}, bytes_sent=40, bytes_received=900, read_first=["WebFetch"])
        record(2, "shell", DROP, days=0.1, user="bob", named_by="model", refusals=6, other_keys=1,
               blocked=1, unlisted=3, held=0, stopped=1, source_type="scheduled", job_name="nightly")
        [row] = (await _read(carol))["rows"]
        newest, older = row.pop("entries")
        assert row == {
            "id": 1, "destination": DROP, "note": None, "notes": [], "new": False, "tasks": 2,
            "destinations": 1, "users": [ALICE, BOB], "paths": ["shell", "web_fetch"],
            "named_by": ["content", "model"], "count": 4, "composed": 2, "would_stop": 1,
            "checks": {"encoded": 1}, "bytes_sent": 40, "bytes_received": 900, "refusals": 6,
            "blocked": 1, "unlisted": 3, "held": 0, "stopped": 1, "other_keys": 1, "entries_total": 2, "first_seen": older["last_seen"],
            "last_seen": newest["last_seen"],
        }
        assert (newest["task_id"], newest["user"], newest["job_name"], newest["path"]) == (
            2, BOB, "nightly", "shell")
        assert (older["read_first"], older["named_by"]) == (["WebFetch"], "content")
        assert [[entry[name] for name in ("refusals", "blocked", "unlisted", "held", "stopped")]
                for entry in (newest, older)] == [[6, 1, 3, 0, 1], [0, 0, 0, 0, 0]]

    @pytest.mark.parametrize("group", ["destination", "task"])
    async def test_the_reasons_for_a_refusal_are_added_up(self, carol, record, group):  # noqa: F811
        """Different numbers each, so that one cannot be read for another."""
        record(1, "shell", DROP, refusals=9, blocked=1, unlisted=2)
        record(1, "web_fetch", DROP, refusals=30, blocked=4, held=3, stopped=8)
        [row] = (await _read(carol, group=group))["rows"]
        assert {name: row[name] for name in ("refusals", "blocked", "unlisted", "held", "stopped")} == {
            "refusals": 39, "blocked": 5, "unlisted": 2, "held": 3, "stopped": 8}

    async def test_it_says_whether_admins_are_notified(self, carol, config):  # noqa: F811
        assert (await _read(carol))["notify"] is True
        config.traffic.notify = False
        assert (await _read(carol))["notify"] is False

    async def test_it_says_what_becomes_of_an_address_that_fails_a_check(self, carol, config):  # noqa: F811
        assert (await _read(carol))["mode"] == {"url_checks": "record", "classifier": False}
        config.security.outbound = OutboundConfig(url_checks="hold", url_classifier=True)
        assert (await _read(carol))["mode"] == {"url_checks": "hold", "classifier": True}

    async def test_a_size_nobody_counted_is_null(self, carol, record):  # noqa: F811
        record(1, "skill", "calendar.example")
        [row] = (await _read(carol))["rows"]
        assert (row["bytes_sent"], row["bytes_received"], row["entries"][0]["bytes_sent"]) == (None, None, None)
        assert row["named_by"] == ["unknown"]

    async def test_by_task(self, carol, record):  # noqa: F811
        record(1, "shell", "a.example", days=0.3, job_name="nightly", source_type="scheduled")
        record(1, "mail", "b.example", days=0.2, bytes_sent=5, source_type="draft")
        record(1, "web_fetch", "*", days=0.2, note="incomplete", count=0, source_type="scheduled")
        record(2, "shell", "a.example", days=0.1, user="bob")
        second, first = (await _read(carol, group="task"))["rows"]
        assert (second["task_id"], second["users"], second["notes"]) == (2, [BOB], [])
        assert (first["task_id"], first["job_name"], first["source_type"]) == (1, "nightly", "scheduled")
        assert (first["destinations"], first["count"], first["bytes_sent"]) == (2, 2, 5)
        assert first["notes"] == ["incomplete"]
        assert "new" not in first

    async def test_the_rows_that_stand_for_more_than_one(self, carol, record):  # noqa: F811
        """What was cut and what is missing are two rows, though both are `*`."""
        record(1, "shell", "*", note="cut", days=0.1, count=9)
        record(1, "shell", "*", note="incomplete", days=0.2, count=0)
        view = await _read(carol)
        assert [(row["destination"], row["note"], row["count"]) for row in view["rows"]] == [
            ("*", "cut", 9), ("*", "incomplete", 0)]
        assert [row["named_by"] for row in view["rows"]] == [[], []]
        [gap] = view["paths"]["incomplete"]
        assert (gap["task_id"], gap["user"], gap["path"]) == (1, ALICE, "shell")

    async def test_the_filters(self, carol, record):  # noqa: F811
        record(1, "web_fetch", "a.example", named_by="user")
        record(2, "mail", "b@example.org", user="bob", named_by="model")
        record(3, "skill", "c.example", days=20)
        assert set(_destinations(await _read(carol))) == {"a.example", "b@example.org"}
        for query, expected in [
            ({"days": "30"}, {"a.example", "b@example.org", "c.example"}),
            ({"user": "bob"}, {"b@example.org"}),
            ({"user": "nobody"}, set()),
            ({"path": "web_fetch"}, {"a.example"}),
            ({"named_by": "model"}, {"b@example.org"}),
            ({"named_by": "unknown", "days": "90"}, {"c.example"}),
            ({"named_by": "user", "user": "bob"}, set()),
        ]:
            view = await _read(carol, **query)
            assert set(_destinations(view)) == expected, query
            # What the filters are picked from does not shrink with them.
            assert view["users"] == [ALICE, BOB]

    @pytest.mark.parametrize("name,value", [
        ("days", "2"), ("days", "canary"), ("days", "-1"), ("path", "canary"), ("named_by", "canary"),
        ("group", "canary"), ("group", ""), ("sort", "canary"), ("sort", ""),
        ("limit", "0"), ("limit", "501"), ("limit", "canary"), ("offset", "-1"), ("upto", "canary"),
    ])
    async def test_a_filter_there_is_not(self, carol, name, value):  # noqa: F811
        for url in (TRAFFIC, f"{TRAFFIC}/rows"):
            response = await carol.get(url, params={name: value})
            assert (response.status_code, response.json()["field"]) == (400, name)
            assert "canary" not in response.text

    async def test_a_destination_with_no_row_before_the_period_is_new(self, carol, record):  # noqa: F811
        record(1, "shell", "old.example", days=3)
        record(2, "shell", "old.example", days=0.1)
        record(3, "shell", "fresh.example", days=0.1)
        record(4, "shell", "*", days=0.1, note="cut")

        async def new(**query):
            return {row["destination"] for row in (await _read(carol, **query))["rows"] if row["new"]}

        assert await new(days="1") == {"fresh.example"}
        # The record is three days old, so nobody knows what is new to a week.
        assert await new(days="7") == set()
        record(5, "shell", "other.example", user="bob", days=3)
        record(6, "shell", "old.example", user="bob", days=0.1)
        assert await new(days="1", user="bob") == {"old.example"}

    async def test_the_pages_hold_every_row_once(self, carol, record):  # noqa: F811
        """Also where a task sends to an old and to a new place between two of them."""
        for n in range(5):
            record(10 + n, "shell", f"h{n}.example", days=0.5 - n / 10)
        query = {"limit": 2, "user": "alice"}
        view = await _read(carol, **query)
        assert (_destinations(view), view["total"]) == (["h4.example", "h3.example"], 5)
        record(20, "shell", "h0.example", days=0)
        record(20, "shell", "late.example", days=0)
        seen = _destinations(view)
        while view["next"] is not None:
            response = await carol.get(f"{TRAFFIC}/rows", params={
                **query, "offset": view["next"], "upto": view["upto"]})
            assert response.headers["cache-control"] == "no-store"
            view = response.json()
            assert set(view) == {"rows", "total", "next", "upto"}
            seen += _destinations(view)
        assert seen == [f"h{n}.example" for n in (4, 3, 2, 1, 0)]
        assert (view["rows"][0]["users"], view["rows"][0]["entries"][0]["user"]) == ([ALICE], ALICE)
        assert _destinations(await _read(carol, **query)) == ["late.example", "h0.example"]

    @pytest.mark.parametrize("sort,expected", [
        ("last", ["plain.example", "mail.example", DROP]),
        ("flagged", [DROP, "plain.example", "mail.example"]),
        ("count", ["mail.example", "plain.example", DROP]),
        # Nobody counted what went to the last one.
        ("sent", ["plain.example", DROP, "mail.example"]),
        ("received", [DROP, "plain.example", "mail.example"]),
    ])
    async def test_it_sorts_all_of_them_and_not_one_page(self, carol, record, sort, expected):  # noqa: F811
        record(1, "web_fetch", DROP, days=3, would_stop=2, bytes_sent=5, bytes_received=90)
        record(2, "mail", "mail.example", days=2, count=9)
        record(3, "shell", "plain.example", days=1, count=3, bytes_sent=70, bytes_received=10)
        assert _destinations(await _read(carol, sort=sort)) == expected
        assert _destinations(await _read(carol, sort=sort, limit=1)) == expected[:1]

    async def test_a_group_shows_its_newest_rows_and_says_how_many_there_are(self, carol, record):  # noqa: F811
        for n in range(12):
            record(n + 1, "shell", DROP, days=0.5 - n / 100)
        [row] = (await _read(carol))["rows"]
        assert (row["tasks"], row["entries_total"]) == (12, 12)
        assert [entry["task_id"] for entry in row["entries"]] == list(range(12, 2, -1))

    async def test_the_url_checks_add_up_the_two_paths_that_have_urls(self, carol, record):  # noqa: F811
        record(1, "web_fetch", "a.example", count=5, composed=2, would_stop=1, cleared=1,
               checks={"encoded": 1, "long_query": 1})
        record(2, "browser", "a.example", count=2, would_stop=2, held=1, stopped=1, refusals=2,
               checks={"encoded": 2})
        record(3, "shell", "a.example", count=9)
        view = await _read(carol)
        assert view["url_checks"] == {
            "count": 7, "composed": 2, "would_stop": 3, "held": 1, "stopped": 1, "cleared": 1,
            "checks": {"encoded": 3, "long_query": 1}}
        assert view["rows"][0]["checks"] == {"encoded": 3, "long_query": 1}
        assert (await _read(carol, path="shell"))["url_checks"]["count"] == 0

    async def test_the_coverage_ignores_the_filters(self, carol, record):  # noqa: F811
        record(1, "shell", "a.example", days=40)
        covered = (await _read(carol, days="1", path="mail"))["paths"]["covered"]
        assert [path["key"] for path in covered if path["last_seen"]] == ["shell"]

    async def test_nothing_hides_in_a_name(self, carol, record, find):  # noqa: F811
        record(1, "mail", "a\u200b@example.org", job_name="job\u202e")
        find("a\u200b@example.org")
        view = await _read(carol)
        assert view["rows"][0]["destination"] == "a\\u{200b}@example.org"
        assert view["rows"][0]["entries"][0]["job_name"] == "job\\u{202e}"
        assert view["findings"][0]["destination"] == "a\\u{200b}@example.org"

    async def test_a_database_that_fails(self, carol, caplog):  # noqa: F811
        with patch.object(report, "read", side_effect=sqlite3.OperationalError(DROP)):
            response = await carol.get(TRAFFIC)
        assert (response.status_code, response.json()["error"]) == (500, "error")
        assert DROP not in response.text + caplog.text


class TestTheFindings:
    async def test_open_then_real_then_expected_each_the_newest_first(self, carol, find):  # noqa: F811
        expected = find("e.example", state="expected", reason="Backup")
        real = find("r.example", state="real")
        old, new = find("o.example", days=2), find("n.example", days=1)
        findings = (await _read(carol))["findings"]
        assert [finding["id"] for finding in findings] == [new, old, real, expected]
        closed = findings[-1]
        assert closed == {
            "id": expected, "rule": "unasked_send", "user": ALICE, "path": "shell",
            "destination": "e.example", "task_ids": [7], "hits": 1, "evidence": {"count": 2},
            "state": "expected", "reason": "Backup", "transcripts": [], "comment": None, "destinations": [],
            "closed_by": {"user_id": "dana", "display_name": "Dana"}, "closed_at": closed["closed_at"],
            "first_seen": closed["first_seen"], "last_seen": closed["last_seen"],
        }
        assert findings[0]["closed_by"] is None

    async def test_there_is_a_limit(self, carol, find, monkeypatch):  # noqa: F811
        monkeypatch.setattr(store, "MAX_FINDINGS", 1)
        find("real.example", state="real")
        waiting = find()
        assert [finding["id"] for finding in (await _read(carol))["findings"]] == [waiting]

    @pytest.mark.parametrize("state", ["expected", "real"])
    async def test_closing_and_reopening(self, carol, config, find, caplog, state):  # noqa: F811
        finding_id = find()
        with caplog.at_level(logging.INFO, logger="istota"):
            response = await _set(carol, finding_id, state, "  canary-reason  ")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        closed = response.json()["finding"]
        assert (closed["state"], closed["reason"], closed["closed_by"]["display_name"]) == (
            state, "canary-reason", "Carol")
        assert _stored(config, finding_id).closed_by == "carol"
        assert "canary" not in caplog.text and DROP not in caplog.text
        opened = (await _set(carol, finding_id, "open")).json()["finding"]
        assert (opened["state"], opened["reason"], opened["closed_by"]) == ("open", None, None)

    @pytest.mark.parametrize("state", ["expected", "real"])
    async def test_closing_takes_the_notification_from_every_admin(self, carol, config, find, state):  # noqa: F811
        from istota.notifications.resolvers import traffic_finding

        finding_id, other = find(), find("other.example")
        with db.get_db(config.db_path) as conn:
            traffic_finding.tell(conn, config, "alice", [finding_id, other])
        await _set(carol, finding_id, state)

        def told():
            with db.get_db(config.db_path) as conn:
                return [tuple(row) for row in conn.execute(
                    "SELECT user_id, object_id, state FROM notifications "
                    "WHERE source = 'traffic_finding' ORDER BY user_id, id")]

        expected = [
            (admin, str(found), "open" if found == other else "resolved")
            for admin in ("carol", "dana") for found in (finding_id, other)]
        assert told() == expected
        await _set(carol, finding_id, "open")
        assert told() == expected, "an admin who opens one again needs no notification of it"

    async def test_marking_as_expected_deletes_the_transcript_unless_another_keeps_it(
        self, carol, config, find,  # noqa: F811
    ):
        from istota.outbound import evidence

        folder = evidence.root(config) / "alice"
        folder.mkdir(parents=True)
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO tasks (id, prompt, user_id, source_type, status) "
                         "VALUES (7, 'p', 'alice', 'web', 'completed')")
            conn.execute(
                "INSERT INTO traffic_evidence (task_id, user_id, attempt, format, source, file, "
                "bytes, created_at) VALUES (7, 'alice', 1, 'native', 's', 'task-7-1-1.jsonl', 3, 't')")
        copy = folder / "task-7-1-1.jsonl"
        copy.write_text("{}\n")
        first, second = find(), find("other.example")
        for finding_id, state, there in (
            (first, "expected", True), (second, "real", True), (second, "open", True),
            (second, "expected", False),
        ):
            assert (await _set(carol, finding_id, state)).status_code == 200
            assert copy.exists() is there, state
        with db.get_db(config.db_path) as conn:
            assert evidence.copies(conn) == []

    async def test_which_of_its_tasks_have_a_transcript(self, carol, config, find):  # noqa: F811
        first, second = find(), find("other.example")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE traffic_findings SET task_ids = '[9, 8, 7]' WHERE id = ?", (first,))
            for task_id, attempt in ((8, 1), (9, 1), (9, 2)):
                conn.execute(
                    "INSERT INTO traffic_evidence (task_id, user_id, attempt, format, source, file, bytes, "
                    "created_at) VALUES (?1, 'alice', ?2, 'native', ?2, ?1 || ?2, 1, 'now')", (task_id, attempt))
        found = {finding["id"]: finding["transcripts"] for finding in (await _read(carol))["findings"]}
        assert found == {first: [9, 8], second: []}
        assert (await _set(carol, first, "real")).json()["finding"]["transcripts"] == [9, 8]

    async def test_a_store_with_no_room_for_another_transcript(self, carol, monkeypatch):  # noqa: F811
        assert (await _read(carol))["evidence_full"] is False
        monkeypatch.setattr(evidence, "MAX_TOTAL_BYTES", 0)
        assert (await _read(carol))["evidence_full"] is True

    async def test_one_that_happened_again_says_who_closed_it(self, carol, find):  # noqa: F811
        finding_id = find(state="real", reason="Not ours")
        find()
        [finding] = (await _read(carol))["findings"]
        assert (finding["id"], finding["state"], finding["hits"]) == (finding_id, "open", 2)
        assert (finding["closed_by"]["user_id"], finding["reason"]) == ("dana", "Not ours")
        assert finding["closed_at"]

    async def test_the_second_answer_is_a_409_with_the_first(self, carol, config, find):  # noqa: F811
        finding_id = find(state="real", reason="Not ours")
        response = await _set(carol, finding_id, "expected")
        assert (response.status_code, response.json()["error"]) == (409, "conflict")
        stands = response.json()["finding"]
        assert (stands["id"], stands["state"], stands["closed_by"]["user_id"]) == (finding_id, "real", "dana")
        assert _stored(config, finding_id).state == "real"

    async def test_reopening_beside_a_live_one_is_a_409_with_that_one(self, carol, config, find):  # noqa: F811
        first = find(rule="other_key", state="expected")
        live = find(rule="other_key")
        assert live != first
        response = await _set(carol, first, "open")
        assert response.status_code == 409
        assert (response.json()["finding"]["id"], response.json()["finding"]["user"]) == (live, ALICE)
        assert _stored(config, first).state == "expected"

    async def test_one_that_is_gone(self, carol):  # noqa: F811
        for missing in ("999", "x", "9" * 40):
            assert (await _set(carol, missing, "real")).status_code == 404

    @pytest.mark.parametrize("body,field", [
        ({"state": "canary", "reason": ""}, "state"),
        ({"state": "real", "reason": "canary\nsecond"}, "reason"),
        ({"state": "real", "reason": "canary" * 51}, "reason"),
        ({"state": "real"}, None),
        ({"state": "real", "reason": None}, None),
    ])
    async def test_a_body_it_does_not_take(self, carol, config, find, body, field):  # noqa: F811
        finding_id = find()
        response = await carol.post(f"{FINDINGS}/{finding_id}", json=body, headers=ORIGIN)
        assert (response.status_code, response.json()["field"]) == (400, field)
        assert "canary" not in response.text
        assert _stored(config, finding_id).state == "open"


@pytest.fixture
def review(config):  # noqa: F811
    """Stores a review, by default a finished one that said ``comments``."""
    def _review(comments=None, *, days=0.0, failure=None, model="model-1", finish=True, **figures):
        created = db.iso_utc_days_ago(days)
        with db.get_db(config.db_path) as conn:
            last = store.last_review(conn)
            review_id = store.start_review(
                conn, period_from=db.iso_utc_days_ago(days + 7), period_to=created, figures=figures,
                now=created, after=last.id if last else None)
            if failure:
                store.fail_review(conn, review_id, failure, model=model)
            elif finish:
                store.finish_review(conn, review_id, comments=comments or {}, dropped=0, model=model)
        return review_id
    return _review


class TestTheReview:
    async def test_none_and_whether_it_is_on(self, carol, config):  # noqa: F811
        view = await _read(carol)
        assert (view["review"], view["reviews"]) == (False, [])
        config.traffic.review = True
        assert (await _read(carol))["review"] is True

    async def test_the_newest_first_with_its_figures_and_no_comment(self, carol, find, review):  # noqa: F811
        finding_id = find()
        for days in range(14, 1, -1):
            review(days=days)
        newest = review({finding_id: "canary-comment"}, tasks=3, stopped=["mail"])
        view = await _read(carol)
        assert len(view["reviews"]) == 12
        first = view["reviews"][0]
        assert first == {
            "id": newest, "state": "done", "failure": None, "period_from": first["period_from"],
            "period_to": first["created_at"], "figures": {"tasks": 3, "stopped": ["mail"]},
            "comments": 1, "created_at": first["created_at"]}
        assert "canary" not in json.dumps(view["reviews"])

    @pytest.mark.parametrize("stored,state,failure", [
        ({"failure": "unreadable"}, "failed", "unreadable"),
        ({"finish": False}, "running", None),
        ({"finish": False, "days": 1 / 24}, "failed", None),
    ], ids=["failed", "running", "its process died"])
    async def test_one_that_did_not_finish(self, carol, review, stored, state, failure):  # noqa: F811
        review(**stored)
        [found] = (await _read(carol))["reviews"]
        assert (found["state"], found["failure"]) == (state, failure)

    async def test_a_finding_has_the_newest_comment(self, carol, find, review):  # noqa: F811
        first, second, third = find(), find("b.example"), find("c.example")
        review({first: "Old", second: "Kept"}, days=8, model="model-0")
        review({first: "New"})
        found = {finding["id"]: finding["comment"] for finding in (await _read(carol))["findings"]}
        assert (found[first]["text"], found[first]["model"]) == ("New", "model-1")
        assert (found[second]["text"], found[second]["model"]) == ("Kept", "model-0")
        assert found[first]["at"] > found[second]["at"]
        assert found[third] is None
        assert (await _set(carol, first, "real")).json()["finding"]["comment"] == found[first]

    async def test_a_finding_of_the_review_names_the_places(self, carol, config, record):  # noqa: F811
        record(1, "shell", "b\u200b.example")
        record(2, "mail", "a@desk.example")
        record(3, "shell", "b\u200b.example")
        record(4, "shell", "not-hers.example", user="bob")
        with db.get_db(config.db_path) as conn:
            for path, destination in (("*", "*"), ("shell", DROP)):
                store.add_hit(
                    conn, "alice", 1, Hit("review", path, destination, {"rows": [1, 2, 3, 4, 99], "count": 2}),
                    db.iso_utc_now())
        one, several = (await _read(carol))["findings"]
        assert several["destinations"] == ["a@desk.example", "b\\u{200b}.example"]
        assert one["destinations"] == []
        assert several["evidence"] == one["evidence"] == {"count": 2}
