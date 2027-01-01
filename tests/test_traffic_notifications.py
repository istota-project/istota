"""Who is told of a traffic finding, when, and what a notification may say.

Findings come from real checkpoints over a real database. What matters: admins hear of a
new finding and of a problem that happened again, once each, nothing they get names a
destination, and a notification that fails costs neither the finding nor the task.
"""

from __future__ import annotations

import logging

import pytest

from istota import db, user_profiles
from istota.config import UserConfig, load_config
from istota.notifications import store as inbox
from istota.notifications.resolvers import traffic_finding
from istota.outbound import rules, store, url_policy
from istota.outbound.checkpoint import Checkpoint, for_finished_task
from istota.outbound.client import Outgoing

NORA, ADMINS = "nora", ["carol", "dana"]
DROP = "drop.example"
TITLE = "Check what a task sent"
BODY = "A task of Nora sent something that looks odd, or tried to. Review it in Istota."


@pytest.fixture
def config(make_config):
    cfg = make_config(
        admin_users={*ADMINS, "never-signed-in"}, users={NORA: UserConfig(display_name="Nora")})
    db.init_db(cfg.db_path)
    for user_id in (NORA, "bob", *ADMINS):
        user_profiles.ensure_profile(cfg.db_path, user_id)
    return cfg


@pytest.fixture
def sends(monkeypatch):
    calls: list[tuple] = []

    def fake(_config, user_id, message, **kwargs):
        calls.append((user_id, message, kwargs))
        return True

    monkeypatch.setattr("istota.notifications.delivery.send_notification", fake)
    return calls


def _task(config, user=NORA, prompt="p"):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, db.create_task(conn, prompt=prompt, user_id=user, source_type="web"))


def _send(config, *destinations, task=None, path="shell", sent=9000):
    checkpoint = Checkpoint(config, task or _task(config))
    for destination in destinations or (DROP,):
        checkpoint.ask(Outgoing(path, destination))
        checkpoint.done(path, destination, bytes_sent=sent)
    checkpoint.close()


def _findings(config):
    with db.get_db(config.db_path) as conn:
        return [store.finding(conn, row[0])
                for row in conn.execute("SELECT id FROM traffic_findings ORDER BY id").fetchall()]


def _close(config, state, finding=None):
    """What the route does: the admin's answer and the rows, in one transaction."""
    with db.get_db(config.db_path) as conn:
        for found in [finding] if finding else _findings(config):
            store.set_state(conn, found.id, state, admin="dana", reason="seen")
            traffic_finding.close(conn, found.id, by="web")


def _rows(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM notifications WHERE source = 'traffic_finding' ORDER BY user_id, id")]


def _pushed(config, sends):
    sends.clear()
    inbox.deliver_handed_off(config)
    return [(user_id, message) for user_id, message, _ in sends]


class TestWhatIsRaised:
    def test_a_new_finding_tells_every_admin_through_the_daemon(self, config, sends):
        _send(config)
        [finding] = _findings(config)
        rows = _rows(config)
        assert [row["user_id"] for row in rows] == ADMINS
        for row in rows:
            assert (row["title"], row["body"], row["link"]) == (TITLE, BODY, "/admin/network")
            assert (row["dedup_key"], row["object_type"], row["object_id"]) == (
                f"finding:{finding.id}", "traffic_finding", str(finding.id))
            assert (row["state"], row["severity"], row["actionable"]) == ("open", "warning", 1)
        assert sends == []
        assert _pushed(config, sends) == [(admin, f"{TITLE}\n\n{BODY}") for admin in ADMINS]

    def test_a_loop_over_subdomains_that_is_refused_tells_of_five(self, config, sends):
        """A job whose addresses are held, with nobody to ask. Each subdomain is a finding."""
        config.security.outbound.url_checks = "hold"
        task = _task(config)
        checkpoint = Checkpoint(config, task, policy=url_policy.for_task(config, task, limited=False))
        for n in range(30):
            host = f"c3ludGhldGljLXByaXZhdG{n}.{DROP}"
            verdict = checkpoint.ask(Outgoing("web_fetch", host, url=f"https://{host}/{'z' * 101}"))
            assert verdict.reason == "stopped"
        checkpoint.close()
        found = _findings(config)
        assert [each.rule for each in found].count(rules.STOPPED_URL) == 30
        rows = _rows(config)
        assert [row["user_id"] for row in rows] == [admin for admin in ADMINS for _ in range(5)]
        assert [row["body"] for row in rows[:5]] == [BODY] * 4 + [f"{BODY} There are more on the page."]
        assert DROP not in str(rows)
        assert len(_pushed(config, sends)) == len(rows)

    def test_a_hit_on_an_open_one_tells_nobody_and_brings_nothing_back(self, config, sends):
        _send(config)
        _pushed(config, sends)
        with db.get_db(config.db_path) as conn:
            inbox.dismiss(conn, _rows(config)[0]["id"], "carol")
        _send(config)
        assert _findings(config)[0].hits == 2
        assert [(row["state"], row["occurrences"]) for row in _rows(config)] == [
            ("dismissed", 1), ("open", 1)]
        assert _pushed(config, sends) == []

    def test_a_retry_that_hits_again_tells_nobody_twice(self, config, sends):
        task = _task(config)
        _send(config, task=task)
        _send(config, task=task)
        assert _findings(config)[0].hits == 2
        assert len(_pushed(config, sends)) == len(ADMINS)

    def test_a_problem_that_happens_again_is_open_again_and_told_again(self, config, sends):
        _send(config)
        _pushed(config, sends)
        _close(config, "real")
        assert {row["state"] for row in _rows(config)} == {"resolved"}
        _send(config)
        [finding] = _findings(config)
        assert (finding.state, finding.hits) == ("open", 2)
        assert (finding.closed_by, finding.reason) == ("dana", "seen")
        assert finding.closed_at
        assert [(row["state"], row["occurrences"]) for row in _rows(config)] == [("open", 2)] * 2
        assert [user_id for user_id, _ in _pushed(config, sends)] == ADMINS
        _send(config)
        assert _pushed(config, sends) == []

    def test_an_expected_destination_tells_nobody(self, config, sends):
        _send(config)
        _pushed(config, sends)
        _close(config, "expected")
        _send(config)
        assert {row["state"] for row in _rows(config)} == {"resolved"}
        assert _pushed(config, sends) == []

    def test_one_attempt_by_two_paths_is_two(self, config):
        checkpoint = Checkpoint(config, _task(config))
        for path in ("shell", "web_fetch"):
            checkpoint.ask(Outgoing(path, DROP))
            checkpoint.done(path, DROP, bytes_sent=9000)
        checkpoint.close()
        assert len(_findings(config)) == 2
        assert len(_rows(config)) == 2 * len(ADMINS)

    def test_one_attempt_gives_an_admin_five_at_most(self, config):
        _send(config, *(f"h{n}.example" for n in range(5)))
        assert {row["body"] for row in _rows(config)} == {BODY}
        _send(config, *(f"more{n}.example" for n in range(8)), task=_task(config, user="bob"))
        assert len(_findings(config)) == 13
        bodies = [row["body"] for row in _rows(config) if row["user_id"] == "carol"][5:]
        bob = BODY.replace("Nora", "bob")
        assert bodies == [bob] * 4 + [f"{bob} There are more on the page."]
        with db.get_db(config.db_path) as conn:
            views, _total = inbox.list_open(config, conn, "carol")
        assert sum(view.body.endswith("There are more on the page.") for view in views) == 1

    def test_mail_after_the_attempt(self, config, sends):
        """Also where the web process sends it: the daemon does the pushing."""
        late = for_finished_task(config, _task(config).id)
        late.ask(Outgoing("mail", f"x@{DROP}"))
        late.done("mail", f"x@{DROP}", bytes_sent=900)
        late.close()
        assert len(_rows(config)) == len(ADMINS)
        assert sends == []
        assert len(_pushed(config, sends)) == len(ADMINS)


class TestTheSwitch:
    def test_off(self, config):
        config.traffic.notify = False
        _send(config)
        assert len(_findings(config)) == 1
        assert _rows(config) == []

    def test_in_the_file(self, tmp_path):
        path = tmp_path / "config.toml"
        path.write_text("")
        assert load_config(path).traffic.notify is True
        path.write_text("[traffic]\nnotify = false\n")
        assert load_config(path).traffic.notify is False

    def test_nobody_is_an_admin(self, config):
        config.admin_users = set()
        _send(config)
        assert len(_findings(config)) == 1
        assert _rows(config) == []


class TestClosing:
    def test_it_closes_for_everybody_and_leaves_the_others(self, config):
        _send(config, DROP, "other.example")
        config.admin_users = {"dana"}  # carol was one when it was raised
        _close(config, "real", _findings(config)[0])
        states = {(row["user_id"], row["object_id"]): (row["state"], row["resolved_by"])
                  for row in _rows(config)}
        first, second = (str(finding.id) for finding in _findings(config))
        assert states == {
            ("carol", first): ("resolved", "web"), ("dana", first): ("resolved", "web"),
            ("carol", second): ("open", None), ("dana", second): ("open", None)}

    def test_removing_the_user_closes_theirs(self, config):
        _send(config)
        _send(config, task=_task(config, user="bob"))
        assert user_profiles.delete_profile(config.db_path, NORA) is True
        assert [finding.user_id for finding in _findings(config)] == ["bob"]
        assert [(row["user_id"], row["state"], row["resolved_by"]) for row in _rows(config)] == [
            ("carol", "resolved", "system"), ("carol", "open", None),
            ("dana", "resolved", "system"), ("dana", "open", None)]


class TestWhatItSays:
    def test_no_destination_and_no_key_leaves_the_record(self, config, sends, caplog):
        key, host = "canary-key-0123456789", "canary-host.example"
        task = _task(config, prompt=f"the key is {key}")
        with caplog.at_level(logging.DEBUG, logger="istota"):
            checkpoint = Checkpoint(config, task)
            checkpoint.start()
            checkpoint.ask(Outgoing("web_fetch", host, url=f"https://{host}/?k={key}{'x' * 300}"))
            checkpoint.ask(Outgoing("broker", host))
            checkpoint.done("broker", host, other_key=True)
            checkpoint.close()
            assert len(_findings(config)) == 2
            inbox.deliver_handed_off(config)
        with db.get_db(config.db_path) as conn:
            kept = [tuple(row) for table in ("notifications", "shared_kv")
                    for row in conn.execute(f"SELECT * FROM {table}")]
            views = inbox.list_open(config, conn, "carol")
            columns = repr([list(row) for row in conn.execute("SELECT * FROM traffic_findings")])
        assert len(sends) == 4 and views[1] == 2
        for said in (repr(kept), repr(sends), repr(views), caplog.text):
            assert "canary" not in said
        assert key not in columns


class TestAFailure:
    def test_in_the_inbox_it_costs_the_notification_alone(self, config):
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE notifications")
        _send(config)
        assert len(_findings(config)) == 1

    def test_in_the_producer_it_costs_the_notification_alone(self, config, monkeypatch, caplog):
        def broken(*_args, **_kwargs):
            raise RuntimeError(DROP)

        monkeypatch.setattr(traffic_finding, "tell", broken)
        _send(config)
        assert len(_findings(config)) == 1
        assert _rows(config) == []
        [message] = [record.getMessage() for record in caplog.records
                     if "outbound_tell_failed" in record.getMessage()]
        assert "RuntimeError" in message and DROP not in caplog.text
