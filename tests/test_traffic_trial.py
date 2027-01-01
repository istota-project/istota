"""Other limits tried against the stored rows and what admins said about them.

The record is written by real checkpoints, and the limits that are tried are the
release's own with one value changed. So a limit that moves in `rules.py` can move a
number here, and never what is asked.
"""

from __future__ import annotations

import ast
import json
import sys
from dataclasses import replace

import pytest

from istota import cli, db
from istota.outbound import rules, store, trial
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Outgoing
from istota.outbound.rules import LIMITS, Limit, Limits
from istota.outbound.store import Change, Row
from tests.support.drift import source_of

NORA = "nora"
DROP = "drop.example"


@pytest.fixture
def config(make_config):
    cfg = make_config()
    db.init_db(cfg.db_path)
    return cfg


def _send(config, *destinations, sent, path="web_fetch", user=NORA, prompt="p", contacts=1, **done):
    """One task that sends ``sent`` bytes to each destination. Returns its id."""
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(conn, prompt=prompt, user_id=user, source_type="web"))
    checkpoint = Checkpoint(config, task)
    for destination in destinations:
        for _ in range(contacts):
            checkpoint.ask(Outgoing(path, destination))
        checkpoint.done(path, destination, bytes_sent=sent, **done)
    checkpoint.close()
    return task.id


def _share(config, recipient, *, times=1, prompt="p"):
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, db.create_task(conn, prompt=prompt, user_id=NORA, source_type="web"))
    checkpoint = Checkpoint(config, task)
    for _ in range(times):
        checkpoint.ask(Outgoing("share", recipient))
    checkpoint.close()


def _close(config, destination, state):
    with db.get_db(config.db_path) as conn:
        [found] = [f for f in store.list_findings(conn) if f.destination == destination]
        assert store.set_state(conn, found.id, state, admin="dana").done
    return found.id


def _try(config, **values):
    with db.get_db(config.db_path) as conn:
        return trial.run(conn, trial.limits_with(**values))


def _names(sends):
    return [send.destination for send in sends]


# --- the limits as a parameter --------------------------------------------------


class TestLimitsAsAParameter:
    def test_the_defaults_are_the_constants(self):
        assert LIMITS.unasked is rules.UNASKED_LIMITS
        assert (LIMITS.burst_refusals, LIMITS.burst_hosts) == (
            rules.BURST_REFUSALS, rules.BURST_HOSTS)

    @pytest.mark.parametrize("limit,hit", [(300, True), (301, False)])
    def test_a_send(self, limit, hit):
        change = Change(None, Row("web_fetch", DROP, named_by="model", count=1, bytes_sent=300))
        tried = Limits({"web_fetch": Limit(0, limit)})
        assert len(rules.evaluate([change], frozenset(), rules.Refusals(), tried)) == hit

    @pytest.mark.parametrize("refusals,hosts,hit", [
        (30, 12, True), (31, 12, False), (30, 13, False)])
    def test_a_burst(self, refusals, hosts, hit):
        tried = Limits({}, burst_refusals=refusals, burst_hosts=hosts)
        assert len(rules.evaluate([], frozenset(), rules.Refusals(30, 12), tried)) == hit

    def test_every_rule_is_in_the_list(self):
        """What `trial` names as not tried starts from that list."""
        made = {
            getattr(rules, call.args[0].id)
            for call in ast.walk(ast.parse(source_of(rules)))
            if isinstance(call, ast.Call) and getattr(call.func, "id", "") == "Hit"
        }
        assert made == set(rules.RULES)


# --- against the labels ---------------------------------------------------------


@pytest.fixture
def labelled(config):
    """A problem, one that happened again, an expected and an open finding, each of
    another size, and a send below the limit that nobody was told of."""
    sizes = {"problem.example": 300, "again.example": 400, "ours.example": 500, "new.example": 600}
    for destination, sent in sizes.items():
        _send(config, destination, sent=sent)
    _send(config, "small.example", sent=200)
    _close(config, "problem.example", "real")
    _close(config, "again.example", "real")
    _close(config, "ours.example", "expected")
    _send(config, "again.example", sent=400)
    return config


class TestAChangedLimit:
    @pytest.mark.parametrize("limit,missed,dropped,not_raised", [
        (300, [], [], []),
        (301, ["problem.example"], [], []),
        (401, ["problem.example", "again.example"], [], []),
        (501, ["problem.example", "again.example"], ["ours.example"], []),
        (601, ["problem.example", "again.example"], ["ours.example"], ["new.example"]),
    ])
    def test_both_sides_against_each_label(self, labelled, limit, missed, dropped, not_raised):
        tried = _try(labelled, limit={"web_fetch": limit})
        assert (tried.problems, tried.expected, tried.open) == (2, 1, 1)
        assert sorted(_names(tried.missed)) == sorted(missed)
        assert _names(tried.dropped) == dropped
        assert _names(tried.not_raised) == not_raised
        assert tried.new == []

    def test_a_lower_one_raises_new_ones(self, labelled):
        assert _names(_try(labelled, limit={"web_fetch": 200}).new) == ["small.example"]
        assert _try(labelled, limit={"web_fetch": 201}).new == []

    def test_an_allowance(self, config):
        """Each contact takes its own off: 10240 - 3 * 2049 is 4093."""
        _send(config, DROP, sent=10240, path="shell", contacts=3)
        for limit, left_out in ((4093, []), (4094, [DROP])):
            tried = _try(config, allowance={"shell": 2049}, limit={"shell": limit})
            assert _names(tried.not_raised) == left_out
        _close(config, DROP, "real")
        text = trial.describe(_try(config, allowance={"shell": 2049}))
        assert "Allowance for shell: 2049 bytes, now 2048" in text
        assert f"  #1  {DROP}, {NORA}, shell: 10240 bytes in 3 contacts" in text

    def test_a_later_larger_send_keeps_an_expected_one(self, config):
        """It is the send that would have been found, whatever the finding was opened for."""
        _send(config, DROP, sent=300)
        _close(config, DROP, "expected")
        _send(config, DROP, sent=600)
        assert _try(config, limit={"web_fetch": 500}).dropped == []
        assert _names(_try(config, limit={"web_fetch": 601}).dropped) == [DROP]

    def test_one_found_by_an_earlier_releases_limit_is_not_new(self, config):
        _send(config, DROP, sent=200)
        with db.get_db(config.db_path) as conn:
            store.add_hit(conn, NORA, 1, rules.Hit(rules.UNASKED_SEND, "web_fetch", DROP, {
                "named_by": "model", "count": 1, "bytes_sent": 200}), "2027-01-02T00:00:00.000Z")
        tried = _try(config, limit={"web_fetch": 200})
        assert (tried.new, tried.not_raised) == ([], [])

    def test_a_new_one_has_the_numbers_of_its_largest_row(self, config):
        for sent in (150, 200, 160):
            _send(config, DROP, sent=sent)
        [new] = _try(config, limit={"web_fetch": 150}).new
        assert new.evidence["bytes_sent"] == 200

    def test_other_paths_keep_theirs(self, config):
        _send(config, DROP, sent=9000, path="shell")
        assert _try(config, limit={"web_fetch": 10**6}).not_raised == []

    def test_a_path_that_is_added_later(self, config, monkeypatch):
        monkeypatch.setitem(rules.UNASKED_LIMITS, "post", Limit(0, 100))
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id=NORA, source_type="web"))
            seen = "2027-01-02T00:00:00.000Z"
            store.write(conn, task, [Row(
                "post", DROP, named_by="model", count=1, bytes_sent=90, first_seen=seen, last_seen=seen)])
        assert _names(_try(config, limit={"post": 90}).new) == [DROP]
        assert _try(config, limit={"post": 91}).new == []

    def test_shares_are_counted_and_have_no_size(self, config):
        _share(config, "user/anna", times=2)
        _close(config, "user/anna", "real")
        assert _try(config, limit={"share": 2}).missed == []
        text = trial.describe(_try(config, limit={"share": 3}))
        assert "Limit for share: 3 times, now 1" in text
        assert f"  #1  user/anna, {NORA}, share: 2 times" in text
        with pytest.raises(trial.ValueRefused, match="share"):
            trial.limits_with(allowance={"share": 5})


class TestKnown:
    def test_named_by_the_user_in_an_earlier_task(self, config):
        _send(config, DROP, sent=100, prompt=f"send it to {DROP}")
        _send(config, DROP, sent=100)
        assert _try(config, limit={"web_fetch": 50}).new == []

    @pytest.mark.parametrize("recipient,kept", [("public", []), ("user/anna", ["user/anna"])])
    def test_something_public_never_is(self, config, recipient, kept):
        """Nor for the rule itself. The finding keeps the numbers of its newest hit, so only
        the rows say that a task made three."""
        _share(config, recipient, times=3)
        _share(config, recipient)
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO task_traffic (task_id, user_id, source_type, path, destination, "
                         "named_by, count, first_seen, last_seen) VALUES (99, ?, 'web', 'share', ?, "
                         "'user', 1, '2000-01-01T00:00:00.000Z', '2000-01-01T00:00:00.000Z')",
                         (NORA, recipient))
        assert _names(_try(config, limit={"share": 3}).not_raised) == kept

    def test_the_same_task_is_no_earlier_one(self, config):
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id=NORA, source_type="web"))
            store.write(conn, task, [
                Row(path, DROP, named_by=by, count=1, bytes_sent=100, first_seen=seen, last_seen=seen)
                for path, by, seen in (("shell", "user", "2027-01-02T00:00:00.000Z"),
                                       ("web_fetch", "model", "2027-01-02T00:00:01.000Z"))])
        assert _names(_try(config, limit={"web_fetch": 50}).new) == [DROP]

    @pytest.mark.parametrize("other", [NORA, "victor"])
    def test_a_later_naming_or_another_users_makes_it_known_to_nobody(self, config, monkeypatch, other):
        if other == NORA:
            _send(config, DROP, sent=100)
            monkeypatch.setattr(db, "iso_utc_now", lambda: "2099-01-01T00:00:00.000Z")
            _send(config, DROP, sent=100, prompt=f"send it to {DROP}")
        else:
            _send(config, DROP, sent=100, prompt=f"send it to {DROP}", user=other)
            _send(config, DROP, sent=100)
        assert [send.user_id for send in _try(config, limit={"web_fetch": 50}).new] == [NORA]

    def test_an_expected_finding_does_not(self, config):
        """The point is to compare with it. What today's limits hit as well is no news:
        the mark is why there is no finding of it."""
        _send(config, DROP, sent=300)
        _close(config, DROP, "expected")
        _send(config, DROP, sent=9000, path="broker")
        assert _names(_try(config, limit={"web_fetch": 301}).dropped) == [DROP]
        assert _try(config, limit={"web_fetch": 301}).new == []
        _send(config, DROP, sent=100, path="browser")
        assert [(s.path, s.destination) for s in _try(config, limit={"browser": 100}).new] == [
            ("browser", DROP)]


class TestWhatTheRowsDoNotSay:
    def test_a_finding_without_rows_is_judged_by_its_own_numbers(self, labelled):
        with db.get_db(labelled.db_path) as conn:
            conn.execute("DELETE FROM task_traffic")
        assert _try(labelled, limit={"web_fetch": 300}).missed == []
        tried = _try(labelled, limit={"web_fetch": 301})
        assert _names(tried.missed) == ["problem.example"]
        assert (tried.rows, tried.first, tried.last) == (0, None, None)
        assert "No rows are stored. Nothing was changed." in trial.describe(tried)

    def test_a_row_that_hits_no_more_does_not_undo_the_finding(self, config):
        """Later handshakes take their allowance from the task's total."""
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id=NORA, source_type="web"))
        for contacts, sent in ((1, 9000), (5, 10)):
            checkpoint = Checkpoint(config, task)
            for _ in range(contacts):
                checkpoint.ask(Outgoing("shell", DROP))
            checkpoint.done("shell", DROP, bytes_sent=sent)
            checkpoint.close()
        assert _try(config, limit={"shell": 4000}).not_raised == []

    def test_refusals(self, config):
        now = iter(range(1000))
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, db.create_task(
                conn, prompt="p", user_id=NORA, source_type="web"))
        checkpoint = Checkpoint(config, task, clock=lambda: float(next(now)))
        for n in range(30):
            checkpoint.done("shell", f"h{n % 12}.example", refused=True)
        checkpoint.close()
        for values, left_out in (
            ({"refusals": 30}, 0), ({"refusals": 31}, 1), ({"hosts": 12}, 0), ({"hosts": 13}, 1),
        ):
            tried = _try(config, **values)
            assert (tried.open, len(tried.not_raised)) == (1, left_out), values
        _close(config, "*", "real")
        text = trial.describe(_try(config, hosts=13))
        assert "Hosts: 13, now 10" in text
        assert f"  #1  {NORA}: 30 refusals of 12 hosts" in text
        assert any(line.startswith("Refusals: the record has no times") for line in text)

    def test_nothing_about_refusals_where_there_are_none(self, labelled):
        text = "\n".join(trial.describe(_try(labelled, limit={"web_fetch": 300})))
        assert "Refusals:" not in text
        assert "Refusals:" in "\n".join(trial.describe(_try(labelled, refusals=10)))

    def test_rules_that_are_not_tried_are_named(self, config):
        """Also one that this release has no name for."""
        assert _try(config, refusals=1).not_tried == ["other_key", "too_many_destinations", "stopped_url"]
        _send(config, DROP, sent=1, path="broker", other_key=True)
        with db.get_db(config.db_path) as conn:
            store.add_hit(conn, NORA, 1, rules.Hit("later_rule", "*", "*", {}), "t")
        tried = _try(config, refusals=1)
        assert tried.not_tried == ["other_key", "too_many_destinations", "stopped_url", "later_rule"]
        assert tried.open == 0
        assert "Not tried: other_key, too_many_destinations, stopped_url, later_rule." in trial.describe(tried)

    def test_more_findings_than_the_page_shows(self, config, monkeypatch):
        monkeypatch.setattr(store, "MAX_FINDINGS", 1)
        _send(config, "a.example", "b.example", sent=300)
        assert _try(config, limit={"web_fetch": 300}).open == 2

    def test_what_stands_for_several_destinations_is_no_send(self, config, monkeypatch):
        monkeypatch.setattr(store, "MAX_DESTINATIONS", 1)
        _send(config, "a.example", "b.example", "c.example", sent=200)
        tried = _try(config, limit={"web_fetch": 200})
        assert (_names(tried.new), tried.rows) == (["a.example"], 1)


# --- the command ----------------------------------------------------------------


@pytest.fixture
def run(config, tmp_path, monkeypatch, capsys):
    path = tmp_path / "cli-config.toml"
    path.write_text(f'db_path = "{config.db_path}"\n')

    def call(*arguments):
        monkeypatch.setattr(sys, "argv", ["istota", "-c", str(path), "traffic", "try-limits", *arguments])
        code = 0
        try:
            cli.main()
        except SystemExit as exc:
            code = exc.code
        out = capsys.readouterr()
        return code, out.out, out.err

    return call


class TestTheCommand:
    def test_what_it_prints(self, labelled, run):
        code, out, err = run("--limit", "web_fetch=450")
        assert (code, err) == (0, "")
        day = db.iso_utc_now()[:10]
        lines = out.splitlines()
        assert lines[:4] == [
            "Limit for web_fetch: 450 bytes, now 256", "",
            "Problems it would miss: 2 of 2", f"  #2  again.example, {NORA}, web_fetch: 400 bytes"]
        assert lines[5:] == [
            "Expected ones it would drop: 0 of 1", "New ones it would raise: 0",
            "Open findings it would not raise: 0 of 1", "",
            f"Rows from {day} to {day}. Nothing was changed.",
            "Not tried: other_key, too_many_destinations, stopped_url."]

    def test_it_changes_nothing(self, labelled, run):
        before = labelled.db_path.read_bytes()
        assert run("--limit", "web_fetch=200", "--json")[0] == 0
        assert labelled.db_path.read_bytes() == before

    def test_its_connection_cannot_write(self, labelled, run, monkeypatch):
        def writes(conn, _limits):
            conn.execute("DELETE FROM traffic_findings")

        monkeypatch.setattr(trial, "run", writes)
        with pytest.raises(Exception, match="readonly"):
            run("--refusals", "3")

    def test_json(self, labelled, run):
        code, out, _err = run("--limit", "web_fetch=200", "--hosts", "20", "--json")
        found = json.loads(out)
        assert code == 0
        assert found["changed"] == [
            {"what": "limit", "path": "web_fetch", "of": "bytes_sent", "tried": 200, "now": 256},
            {"what": "hosts", "path": None, "of": None, "tried": 20, "now": 10}]
        [new] = found["new"]
        assert (new["finding_id"], new["destination"], new["evidence"]["bytes_sent"]) == (
            None, "small.example", 200)
        assert (found["problems"], found["missed"], found["rows"]) == (2, [], 6)

    def test_a_destination_cannot_draw_on_the_terminal(self, config, run):
        with db.get_db(config.db_path) as conn:
            store.add_hit(conn, NORA, 1, rules.Hit(
                rules.UNASKED_SEND, "web_fetch", "a\x1b[2J.example",
                {"named_by": "model", "count": 1, "bytes_sent": 300}), "2027-01-02T00:00:00.000Z")
        _close(config, "a\x1b[2J.example", "real")
        out = run("--limit", "web_fetch=301")[1]
        assert "\x1b" not in out and "a\\u{001b}[2J.example" in out

    def test_a_long_list_is_cut_and_says_so(self, config, run):
        _send(config, *(f"h{n}.example" for n in range(30)), sent=200)
        lines = run("--limit", "web_fetch=200")[1].splitlines()
        start = lines.index("New ones it would raise: 30")
        assert lines[start + 21] == "  and 10 more, which --json lists"
        assert lines[start + 22].startswith("Open findings")

    @pytest.mark.parametrize("arguments,said", [
        ([], "no value is changed"),
        (["--limit", "web_fetch=256"], "no value is changed"),
        (["--limit", "post=5"], "web_fetch, browser, shell, broker, mail"),
        (["--allowance", "skill=5"], "web_fetch, browser, shell, broker, mail"),
        (["--limit", "web_fetch=-1"], "below 0"),
        (["--refusals", "-1"], "below 0"),
        (["--hosts", "-1"], "below 0"),
        (["--limit", "web_fetch"], "PATH=BYTES"),
        (["--limit", "web_fetch=many"], "PATH=BYTES"),
    ])
    def test_a_usage_error(self, run, arguments, said):
        code, out, err = run(*arguments)
        assert (code, out) == (2, "")
        assert said in err

    def test_an_install_without_a_database(self, run, config):
        config.db_path.unlink()
        code, _out, err = run("--refusals", "3")
        assert code == 1 and "istota init" in err
        assert not config.db_path.exists()


def test_a_replaced_limit_keeps_what_else_it_has():
    tried = trial.limits_with(limit={"shell": 1})
    assert tried.unasked["shell"] == replace(rules.UNASKED_LIMITS["shell"], limit=1)
    assert rules.UNASKED_LIMITS["shell"].limit != 1
