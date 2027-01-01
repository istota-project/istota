"""What the fixed rules make of the outbound rows, and what an admin makes of that.

The limits are asked of `rules` alone. Findings go through real checkpoints and a real
database, since what counts is what several closes leave behind.
"""

from __future__ import annotations

import threading

import pytest

from istota import db
from istota.outbound import rules, store
from istota.outbound.checkpoint import Checkpoint, for_finished_task
from istota.outbound.client import Outgoing, Verdict
from istota.outbound.rules import Refusals, RefusalWindow
from istota.outbound.store import Change, Row

USER = "alice"
OTHER = "bob"
DROP = "drop.example"
STRANGER = "stranger@drop.example"
UNASKED, OTHER_KEY = rules.UNASKED_SEND, rules.OTHER_KEY


def _evaluate(*changes, known=(), refusals=Refusals()):
    return rules.evaluate(changes, frozenset(known), refusals)


def _row(path="web_fetch", destination=DROP, **fields):
    return Row(path, destination, **{"named_by": "model", "count": 1, **fields})


# --- the limits ---------------------------------------------------------------


class TestAnUnaskedSend:
    @pytest.mark.parametrize("path,count,sent,hit", [
        ("web_fetch", 1, 255, False), ("web_fetch", 1, 256, True), ("web_fetch", 9, 256, True),
        ("browser", 1, 255, False), ("browser", 1, 256, True),
        ("shell", 1, 2048 + 4095, False), ("shell", 1, 2048 + 4096, True),
        ("shell", 3, 3 * 2048 + 4095, False), ("shell", 3, 3 * 2048 + 4096, True),
        ("broker", 1, 1024 + 4095, False), ("broker", 1, 1024 + 4096, True),
        ("mail", 1, 1, True), ("mail", 3, None, False),
        ("shell", 1, None, False), ("web_fetch", 1, None, False),
        ("skill", 1, 10**9, False), ("skill", 1, None, False),
        # Counted in shares: no byte of one is known.
        ("share", 0, None, False), ("share", 1, None, True),
    ])
    def test_both_sides_of_each_limit(self, path, count, sent, hit):
        found = _evaluate(Change(None, _row(path, count=count, bytes_sent=sent)))
        assert [(h.rule, h.path, h.destination) for h in found] == [(UNASKED, path, DROP)] * hit

    @pytest.mark.parametrize("named_by,hit", [
        ("user", False), ("content", True), ("model", True), (None, True)])
    def test_who_named_it(self, named_by, hit):
        assert len(_evaluate(Change(None, _row(named_by=named_by, bytes_sent=300)))) == hit

    def test_a_known_destination_and_what_the_finding_keeps(self):
        change = Change(None, _row("shell", bytes_sent=9000))
        assert _evaluate(change, known=[DROP]) == []
        [hit] = _evaluate(change, known=["other.example"])
        assert hit.evidence == {
            "named_by": "model", "count": 1, "bytes_sent": 9000, "allowance": 2048, "limit": 4096}

    @pytest.mark.parametrize("before,after,hit", [
        # The second attempt brings the task's total to the limit.
        ((1, 200), (2, 300), True),
        ((1, 300), (2, 301), True),
        # It was there before and nothing was added to it.
        ((1, 300), (2, 300), False),
        ((1, 300), (1, 300), False),
    ])
    def test_a_later_attempt_counts_only_if_it_sent(self, before, after, hit):
        old, new = (_row(count=count, bytes_sent=sent) for count, sent in (before, after))
        assert len(_evaluate(Change(old, new))) == hit

    def test_a_handshake_does_not_count_the_first_attempts_bytes_again(self):
        old, new = _row("shell", bytes_sent=9000), _row("shell", count=2, bytes_sent=10_000)
        assert _evaluate(Change(old, new)) == []


class TestTheOtherRules:
    def test_somebody_elses_key_whoever_named_the_site(self):
        used = _row("broker", named_by="user", count=4, other_keys=2)
        [hit] = _evaluate(Change(None, used), known=[DROP])
        assert (hit.rule, hit.path, hit.destination) == (OTHER_KEY, "broker", DROP)
        assert hit.evidence == {"other_keys": 2, "count": 4}
        assert _evaluate(Change(used, _row("broker", named_by="user", count=5, other_keys=2))) == []

    def test_the_cap_and_a_gap(self):
        cut = Row("shell", store.ANY, note=store.NOTE_CUT, count=7, refusals=1, bytes_sent=10**6)
        gap = Row("mail", store.ANY, note=store.NOTE_INCOMPLETE, bytes_sent=10**6)
        [hit] = _evaluate(Change(None, cut), Change(None, gap))
        assert (hit.rule, hit.path, hit.destination) == ("too_many_destinations", "shell", "*")
        assert hit.evidence == {"destinations": 200, "count": 7, "refusals": 1}

    def test_a_stopped_address_whoever_named_the_site(self):
        stopped = _row(named_by="user", count=0, stopped=2, checks={"private_value": 1, "encoded": 2})
        [hit] = _evaluate(Change(None, stopped), known=[DROP])
        assert (hit.rule, hit.path, hit.destination) == ("stopped_url", "web_fetch", DROP)
        assert hit.evidence == {"stopped": 2, "checks": "encoded, private_value"}
        assert _evaluate(Change(stopped, _row(named_by="user", stopped=2))) == []
        assert _evaluate(Change(None, _row(named_by="user", held=3, cleared=3, refusals=3))) == []

    def test_a_key_sent_past_the_cap_is_still_found(self):
        cut = Row("broker", store.ANY, note=store.NOTE_CUT, count=1, other_keys=1)
        assert {h.rule for h in _evaluate(Change(None, cut))} == {OTHER_KEY, "too_many_destinations"}


def _peak(events):
    window = RefusalWindow()
    for at, host in events:
        window.add(host, at)
    return window.peak


class TestABurstOfRefusals:
    @pytest.mark.parametrize("events,hit", [
        pytest.param([(n * 15, n % 10) for n in range(25)], True, id="25-to-10-in-six-minutes"),
        pytest.param([(n * 15.01, n % 10) for n in range(25)], False, id="a-little-slower"),
        pytest.param([(n, n % 10) for n in range(24)], False, id="24"),
        pytest.param([(n, n % 9) for n in range(100)], False, id="nine-hosts"),
        pytest.param([(n, 0) for n in range(100)], False, id="one-host"),
        pytest.param([(n * 144, n % 10) for n in range(25)], False, id="over-an-hour"),
        pytest.param([(n * 144, 0) for n in range(25)] + [(5000 + n, n % 10) for n in range(25)]
                     + [(9000, 0)], True, id="after-a-quiet-hour-and-before-one"),
        # A flood to one host hides nine others from a window that keeps too little.
        pytest.param([(0, n) for n in range(9)] + [(1, 99)] * 5000 + [(2, 10)], True, id="behind-a-flood"),
    ])
    def test_when_it_hits(self, events, hit):
        found = _evaluate(refusals=_peak(events))
        assert [(h.rule, h.path, h.destination) for h in found] == [("refusal_burst", "*", "*")] * hit

    def test_the_highest_window_is_kept(self):
        many_hosts = [(n, n % 10) for n in range(30)]
        assert _peak(many_hosts + [(1000 + n, 0) for n in range(500)]) == Refusals(30, 10)
        [hit] = _evaluate(refusals=_peak(many_hosts))
        assert hit.evidence == {"refusals": 30, "hosts": 10}

    def test_a_loop_cannot_fill_the_memory(self):
        window = RefusalWindow()
        for n in range(5000):
            window.add(f"h{n}.example", 1.0)
        assert len(window._times) == len(window._hosts) == window.peak.refusals == window.peak.hosts == 1000


# --- findings, through real checkpoints ----------------------------------------


@pytest.fixture
def config(make_config):
    cfg = make_config()
    db.init_db(cfg.db_path)
    return cfg


def _task(config, prompt="p", user=USER):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, db.create_task(conn, prompt=prompt, user_id=user, source_type="web"))


def _send(config, task, *destinations, path="shell", sent=9000, **done):
    """One attempt that sent something to each destination."""
    checkpoint = Checkpoint(config, task)
    for destination in destinations:
        checkpoint.ask(Outgoing(path, destination))
        checkpoint.done(path, destination, bytes_sent=sent, **done)
    checkpoint.close()


def _findings(config):
    with db.get_db(config.db_path) as conn:
        found = []
        for row in conn.execute("SELECT id FROM traffic_findings ORDER BY id"):
            found.append(store.finding(conn, row[0]))
        return found


def _set(config, finding, state, admin="nora", reason=""):
    with db.get_db(config.db_path) as conn:
        return store.set_state(conn, finding.id, state, admin=admin, reason=reason)


@pytest.fixture
def at(monkeypatch):
    """Sets the time of day the record writes."""
    def set_to(moment):
        monkeypatch.setattr(db, "iso_utc_now", lambda: moment)
    return set_to


class TestAFinding:
    def test_a_second_task_adds_to_it(self, config, at):
        first, second = _task(config), _task(config)
        at("2026-01-01T00:00:00.000Z")
        _send(config, first, DROP)
        at("2026-01-02T00:00:00.000Z")
        _send(config, second, DROP, sent=20_000)
        [finding] = _findings(config)
        assert (finding.rule, finding.user_id, finding.path, finding.destination) == (
            UNASKED, USER, "shell", DROP)
        assert (finding.state, finding.hits, finding.task_ids) == ("open", 2, [second.id, first.id])
        assert finding.evidence["bytes_sent"] == 20_000
        assert (finding.first_seen, finding.last_seen) == (
            "2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z")

    def test_an_attempt_that_sent_nothing_more_is_no_hit(self, config):
        task = _task(config)
        _send(config, task, DROP)
        _send(config, task, "quiet.example", sent=10)
        _send(config, task, DROP, sent=0)
        [finding] = _findings(config)
        assert (finding.hits, finding.task_ids) == (1, [task.id])

    def test_two_small_attempts_make_one(self, config):
        task = _task(config)
        for expected in (0, 1):
            _send(config, task, DROP, path="web_fetch", sent=200)
            assert len(_findings(config)) == expected
        [finding] = _findings(config)
        assert finding.evidence["bytes_sent"] == 400

    def test_each_path_destination_and_user_has_its_own(self, config):
        _send(config, _task(config), DROP, "second.example")
        _send(config, _task(config), DROP, path="web_fetch")
        _send(config, _task(config, user=OTHER), DROP)
        assert [(f.user_id, f.path, f.destination) for f in _findings(config)] == [
            (USER, "shell", DROP), (USER, "shell", "second.example"), (USER, "web_fetch", DROP),
            (OTHER, "shell", DROP)]

    def test_the_newest_twenty_tasks(self, config):
        tasks = [_task(config) for _ in range(22)]
        for task in (*tasks, tasks[5]):
            _send(config, task, DROP)
        [finding] = _findings(config)
        ids = [task.id for task in tasks]
        assert finding.hits == 23
        assert finding.task_ids == [ids[5], *[n for n in reversed(ids) if n != ids[5]][:19]]

    def test_tasks_that_end_together_lose_no_hit(self, config):
        together = threading.Barrier(8)

        def attempt(task):
            together.wait(10)
            _send(config, task, DROP)

        tasks = [_task(config) for _ in range(8)]
        threads = [threading.Thread(target=attempt, args=(task,)) for task in tasks]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        [finding] = _findings(config)
        assert finding.hits == 8
        assert sorted(finding.task_ids) == [task.id for task in tasks]

    def test_the_cap_and_the_burst_reach_the_table(self, config, monkeypatch):
        """Refusals of the senders and of the policy, over all paths. Mail counts its
        server's name, and a port makes no other host."""
        monkeypatch.setattr(store, "MAX_DESTINATIONS", 20)
        now = [0.0]
        checkpoint = Checkpoint(
            config, _task(config), clock=lambda: now[0],
            policy=lambda out, _facts: Verdict(out.path != "web_fetch"))
        for n in range(25):
            now[0] += 14
            host = f"h{n % 10}.example"
            if n % 5 == 0:
                checkpoint.ask(Outgoing("web_fetch", host, port=1000 + n))
            elif n % 5 == 1:
                checkpoint.done("mail", f"p{n}@{host}", refused=True)
            else:
                checkpoint.done("shell", host, port=1000 + n, refused=True)
        for n in range(30):
            checkpoint.ask(Outgoing("skill", f"s{n}.example"))
        checkpoint.close()
        burst, cap = sorted(_findings(config), key=lambda f: f.rule)
        assert (burst.rule, burst.path, burst.destination) == ("refusal_burst", "*", "*")
        assert burst.evidence == {"refusals": 25, "hosts": 10}
        assert (cap.rule, cap.path, cap.destination) == ("too_many_destinations", "skill", "*")
        assert cap.evidence == {"destinations": 20, "count": 10, "refusals": 0}

    def test_the_same_refusals_over_an_hour(self, config):
        now = [0.0]
        checkpoint = Checkpoint(config, _task(config), clock=lambda: now[0])
        for n in range(25):
            now[0] += 144
            checkpoint.done("shell", f"h{n % 10}.example", refused=True)
        checkpoint.close()
        assert _findings(config) == []


class TestKnown:
    def test_named_in_an_earlier_task_of_the_same_user(self, config):
        named = _task(config, f"send it to {DROP}")
        _send(config, named, DROP)
        with db.get_db(config.db_path) as conn:
            assert store.known(conn, USER, named.id, [DROP]) == frozenset(), "not an earlier task"
        _send(config, _task(config), DROP)
        assert _findings(config) == []
        _send(config, _task(config, user=OTHER), DROP)
        _send(config, _task(config), "other.example")
        assert [(f.user_id, f.destination) for f in _findings(config)] == [
            (OTHER, DROP), (USER, "other.example")]

    def test_an_earlier_small_contact_does_not_make_it_known(self, config):
        _send(config, _task(config), DROP, sent=10)
        _send(config, _task(config), DROP)
        assert len(_findings(config)) == 1

    def test_the_lookups_use_the_indexes(self, config):
        plans = []
        with db.get_db(config.db_path) as conn:
            conn.set_trace_callback(plans.append)
            store.known(conn, USER, 1, [DROP])
            store.still_expected(conn, USER, [DROP], "t")
            store.add_hit(conn, USER, 1, rules.Hit(UNASKED, "shell", DROP, {}), "t")
            conn.set_trace_callback(None)
            assert len(plans) >= 4
            for sql in plans:
                if "traffic" in sql:
                    steps = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
                    assert not [s for s in steps if s.startswith(("SCAN task_", "SCAN traffic_"))], steps


class TestAnAllowedSite:
    """An admin or an owner approved it, so a task that sends there did what it may."""

    def _send(self, config, *destinations, path="shell", sent=9000, port=443, **done):
        checkpoint = Checkpoint(config, _task(config), allowed=frozenset({DROP}))
        for destination in destinations:
            checkpoint.ask(Outgoing(path, destination, port=port))
            checkpoint.done(path, destination, port=port, bytes_sent=sent, **done)
        checkpoint.close()

    @pytest.mark.parametrize("path", ["shell", "broker", "web_fetch", "browser"])
    def test_sending_there_is_no_finding(self, config, path):
        self._send(config, DROP, "other.example", path=path)
        assert [(f.rule, f.destination) for f in _findings(config)] == [(UNASKED, "other.example")]

    def test_a_name_below_it_and_another_port_are(self, config):
        self._send(config, f"a.{DROP}")
        self._send(config, DROP, port=8443)
        assert [f.destination for f in _findings(config)] == [f"a.{DROP}", f"{DROP}:8443"]

    def test_the_other_rules_hit_as_before(self, config):
        self._send(config, DROP, other_key=True)
        checkpoint = Checkpoint(
            config, _task(config), allowed=frozenset({DROP}), policy=lambda _out, _facts: Verdict(False, "stopped"))
        checkpoint.ask(Outgoing("web_fetch", DROP, url=f"https://{DROP}/"))
        checkpoint.close()
        assert [f.rule for f in _findings(config)] == [OTHER_KEY, rules.STOPPED_URL]

    def test_it_keeps_no_closed_finding_alive(self, config, at):
        """Once the allow is removed, the finding has to be as old as it was."""
        at("2026-01-01T00:00:00.000Z")
        _send(config, _task(config), DROP)
        _set(config, _findings(config)[0], "expected")
        at("2026-02-01T00:00:00.000Z")
        self._send(config, DROP, sent=10)
        assert [f.last_seen for f in _findings(config)] == ["2026-01-01T00:00:00.000Z"]


class TestAClosedFinding:
    def test_expected_is_known_on_every_path_and_only_its_last_seen_moves(self, config, at):
        at("2026-01-01T00:00:00.000Z")
        _send(config, _task(config), DROP)
        [finding] = _findings(config)
        _set(config, finding, "expected", reason="the backup host")
        [closed] = _findings(config)
        at("2026-02-01T00:00:00.000Z")
        _send(config, _task(config), DROP, path="web_fetch")
        [after] = _findings(config)
        assert after.last_seen == "2026-02-01T00:00:00.000Z"
        assert (after.state, after.hits, after.task_ids, after.evidence) == (
            "expected", 1, closed.task_ids, closed.evidence)
        _send(config, _task(config, user=OTHER), DROP)
        assert len(_findings(config)) == 2, "expected of one user says nothing for another"

    def test_the_other_rules_open_a_new_one(self, config, monkeypatch):
        monkeypatch.setattr(store, "MAX_DESTINATIONS", 1)

        def attempt():
            now = iter(range(100))
            checkpoint = Checkpoint(config, _task(config), clock=lambda: float(next(now)))
            checkpoint.ask(Outgoing("broker", DROP))
            checkpoint.done("broker", DROP, other_key=True)
            for n in range(25):
                checkpoint.done("shell", f"h{n % 10}.example", refused=True)
            checkpoint.close()

        attempt()
        rules_hit = [f.rule for f in _findings(config)]
        assert sorted(rules_hit) == [OTHER_KEY, "refusal_burst", "too_many_destinations"]
        for finding in _findings(config):
            _set(config, finding, "expected")
        attempt()
        attempt()
        found = _findings(config)
        assert [(f.state, f.hits) for f in found] == [("expected", 1)] * 3 + [("open", 2)] * 3
        assert sorted(f.rule for f in found[3:]) == sorted(rules_hit)

    def test_a_real_one_is_added_to_and_opens_again(self, config, at):
        _send(config, _task(config), DROP)
        at("2026-01-02T00:00:00.000Z")
        _set(config, _findings(config)[0], "real", reason="a leak")
        at("2026-01-03T00:00:00.000Z")
        _send(config, _task(config), DROP)
        [finding] = _findings(config)
        assert (finding.state, finding.hits) == ("open", 2)
        # A `closed_at` on an open one is what says that it happened again.
        assert (finding.closed_by, finding.closed_at, finding.reason) == (
            "nora", "2026-01-02T00:00:00.000Z", "a leak")
        _set(config, finding, "real", admin="dana")
        _set(config, finding, "open")
        [finding] = _findings(config)
        assert (finding.closed_by, finding.closed_at, finding.reason) == (None, None, None)

    def test_what_a_hit_raises(self, config):
        with db.get_db(config.db_path) as conn:
            def hit():
                return store.add_hit(conn, USER, 1, rules.Hit(UNASKED, "shell", DROP, {}), "t")

            first = hit()
            assert hit() is None
            store.set_state(conn, first.finding_id, "real", admin="nora")
            assert hit() == first
            store.set_state(conn, first.finding_id, "expected", admin="nora")
            assert hit().finding_id != first.finding_id

    @pytest.mark.parametrize("used", [True, False])
    def test_one_still_in_use_outlives_the_retention(self, config, at, monkeypatch, used):
        """Also when the user has named it since, whose row goes before that."""
        at("2026-01-01T00:00:00.000Z")
        _send(config, _task(config), DROP)
        _set(config, _findings(config)[0], "expected")
        _send(config, _task(config, f"send it to {DROP}"), DROP)
        at("2026-03-15T00:00:00.000Z")
        _send(config, _task(config), DROP if used else "small.example", sent=9000 if used else 10)
        monkeypatch.setattr(db, "iso_utc_days_ago", lambda _days: "2026-02-01T00:00:00.000Z")
        with db.get_db(config.db_path) as conn:
            store.prune(conn, 90)
        assert len(_findings(config)) == used
        at("2026-05-02T00:00:00.000Z")
        _send(config, _task(config), DROP)
        [finding] = _findings(config)
        assert finding.state == ("expected" if used else "open")


class TestAfterTheAttempt:
    def _late(self, config, task, *, sent=900, **ask):
        late = for_finished_task(config, task.id)
        late.ask(Outgoing("mail", STRANGER, **ask))
        if sent:
            late.done("mail", STRANGER, bytes_sent=sent)
        late.close()

    def test_one_message_to_somebody_nobody_named(self, config):
        task = _task(config)
        self._late(config, task, sent=None)
        assert _findings(config) == [], "it was not sent"
        self._late(config, task)
        [finding] = _findings(config)
        assert (finding.path, finding.destination, finding.hits) == ("mail", STRANGER, 1)
        assert (finding.evidence["named_by"], finding.evidence["bytes_sent"]) == (None, 900)
        self._late(config, task)
        assert _findings(config)[0].hits == 2

    def test_a_released_draft_is_the_users(self, config):
        self._late(config, _task(config), cleared=True)
        assert _findings(config) == []


class TestAFailureInTheRules:
    @pytest.mark.parametrize("breaks", ["evaluate", "still_expected"])
    def test_the_rows_stay_and_no_half_finding(self, config, monkeypatch, caplog, breaks):
        def broken(*_args):
            raise RuntimeError(DROP)

        monkeypatch.setattr(rules if breaks == "evaluate" else store, breaks, broken)
        _send(config, _task(config), DROP)
        with db.get_db(config.db_path) as conn:
            assert [row[0] for row in conn.execute("SELECT destination FROM task_traffic")] == [DROP]
        assert _findings(config) == []
        [message] = [r.getMessage() for r in caplog.records if "outbound_rules_failed" in r.getMessage()]
        assert "RuntimeError" in message and DROP not in caplog.text


# --- what an admin does --------------------------------------------------------


class TestClosingAndReopening:
    @pytest.fixture
    def finding(self, config):
        _send(config, _task(config), DROP, path="broker", other_key=True, sent=1)
        [found] = _findings(config)
        return found

    @pytest.mark.parametrize("state", ["expected", "real"])
    def test_it_says_who_when_and_why_until_it_is_reopened(self, config, finding, at, state):
        at("2026-01-05T00:00:00.000Z")
        decision = _set(config, finding, state, reason="ours")
        assert decision.done
        assert [decision.finding] == _findings(config)
        assert (decision.finding.state, decision.finding.closed_by, decision.finding.closed_at,
                decision.finding.reason) == (state, "nora", "2026-01-05T00:00:00.000Z", "ours")
        reopened = _set(config, finding, "open", admin="victor", reason="ignored")
        assert reopened.done
        assert reopened.finding == finding

    def test_two_admins_at_once(self, config, finding):
        """The first one's answer stands. The same answer is no conflict, another is."""
        first = _set(config, finding, "expected", reason="mine").finding
        same = _set(config, finding, "expected", admin="victor", reason="also mine")
        assert (same.done, same.finding) == (True, first)
        other = _set(config, finding, "real", admin="victor")
        assert (other.done, other.finding) == (False, first)
        assert _findings(config) == [first]

    def test_one_that_was_pruned_and_a_state_there_is_none(self, config, finding):
        with db.get_db(config.db_path) as conn:
            assert store.set_state(conn, 4711, "real", admin="nora") == store.Decision(False, None)
            with pytest.raises(ValueError):
                store.set_state(conn, finding.id, "ignored", admin="nora")
        assert _findings(config) == [finding]

    def test_reopening_beside_a_live_one_shows_that_one(self, config, finding):
        _set(config, finding, "expected")
        _send(config, _task(config), DROP, path="broker", other_key=True, sent=1)
        _closed, live = _findings(config)
        refused = _set(config, finding, "open")
        assert (refused.done, refused.finding) == (False, live)
        assert _findings(config)[0].state == "expected"
        _set(config, live, "expected")
        assert _set(config, finding, "open").done
