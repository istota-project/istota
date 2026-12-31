"""Tests for the nightly fact operations (`memory/fact_ops.py`)."""

import json
import sqlite3
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from istota.memory import fact_ops
from istota.memory.fact_ops import (
    MAX_FACT_ENDS_PER_NIGHT,
    MAX_FACT_OBJECT_CHARS,
    apply_fact_ops,
    parse_fact_ops,
    record_rejects,
)
from istota.memory.knowledge_graph import ensure_table, get_fact, write_fact

FACT = {"subject": "alice", "predicate": "owns", "object": "red bicycle"}
OP = {
    "op": "add", **FACT, "valid_from": None, "valid_until": None, "replaces": [],
    "source_ref": None,
}

CHAT, BRIEFING, OTHER = 812, 815, 900
# Tonight's tasks. `OTHER` is one that was not shown, another user's included.
TASKS = [
    SimpleNamespace(id=CHAT, source_type="web"),
    SimpleNamespace(id=BRIEFING, source_type="briefing"),
]


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


def _reasons(rejects):
    return [r["reason"] for r in rejects]


class TestParseFactOps:
    def test_one_bare_entry_is_a_list_of_it(self):
        assert parse_fact_ops(json.dumps(FACT)) == ([OP], [])
        assert parse_fact_ops('{"facts": 3}')[1][0]["reason"] == "unreadable"

    @pytest.mark.parametrize("text", [
        "{}",
        "```json\n{}\n```",
        "```\n{}",
        "Here are the facts:\n{}",
        "Here are the facts: ```json\n{}\n```\nThat is all.",
    ])
    def test_the_list_is_found_however_it_is_wrapped(self, text):
        ops, rejects = parse_fact_ops(text.format(json.dumps([FACT, {**FACT, "op": "add"}])))
        assert ops == [OP, OP]
        assert rejects == []

    @pytest.mark.parametrize("text", ["", "  \n", "[]", "```json\n[]\n```", "Nothing new.\n[]"])
    def test_an_empty_section_has_no_ops_and_no_rejects(self, text):
        assert parse_fact_ops(text) == ([], [])

    @pytest.mark.parametrize("text", [
        "alice owns a red bicycle",
        '[{"subject": "alice", "predicate": "ow',
        # The inside of an object is not the list of facts.
        '{"subject": "alice", "sizes": [1, 2]}',
        "3",
        "[" * 200_000,
    ])
    def test_a_text_without_a_list_is_one_reject(self, text):
        assert parse_fact_ops(text) == ([], [{"entry": None, "reason": "unreadable"}])

    @pytest.mark.parametrize("bad, reason", [
        ("alice owns a kayak", "not_an_object"),
        (None, "not_an_object"),
        ({"subject": "alice", "predicate": "owns"}, "missing_field"),
        ({**FACT, "subject": None}, "missing_field"),
        ({**FACT, "subject": ""}, "missing_field"),
        ({**FACT, "predicate": "   "}, "missing_field"),
        ({**FACT, "object": "\n"}, "missing_field"),
        ({**FACT, "subject": 7}, "not_text"),
        ({**FACT, "predicate": ["owns"]}, "not_text"),
        ({**FACT, "object": {"name": "kayak"}}, "not_text"),
        ({**FACT, "object": "x" * (MAX_FACT_OBJECT_CHARS + 1)}, "object_too_long"),
        ({**FACT, "op": "forget"}, "unknown_op"),
        ({**FACT, "op": ["add"]}, "unknown_op"),
        ({"op": "end", "reason": "arrived", "source_ref": 812}, "missing_field"),
        ({"op": "confirm", "id": None}, "missing_field"),
    ])
    def test_a_bad_entry_is_rejected_alone(self, bad, reason):
        ops, rejects = parse_fact_ops(json.dumps([FACT, bad, FACT]))
        assert ops == [OP, OP]
        assert rejects == [{"entry": bad, "reason": reason}]

    def test_values_are_normalized(self):
        ops, _ = parse_fact_ops(json.dumps(
            [{"subject": " Alice", "predicate": "Works_At ", "object": "Acme Corp"}]
        ))
        assert (ops[0]["subject"], ops[0]["predicate"], ops[0]["object"]) == (
            "alice", "works_at", "acme corp",
        )

    def test_an_object_at_the_limit_and_a_freeform_predicate(self):
        entry = {"subject": "alice", "predicate": "favorite_color", "object": "x" * 100}
        ops, rejects = parse_fact_ops(json.dumps([entry]))
        assert ops[0]["predicate"] == "favorite_color" and rejects == []

    @pytest.mark.parametrize("given, ref", [
        ("812", 812), ('"812"', 812), ("0", None), ("-3", None), ("null", None),
        ("true", None), ('"diffuse"', None), ("[812]", None), ("1e400", None),
        ("99999999999999999999", None),
    ])
    def test_source_ref_is_a_task_id_or_nothing(self, given, ref):
        text = json.dumps([FACT])[:-2] + f', "source_ref": {given}}}]'
        ops, rejects = parse_fact_ops(text)
        assert ops[0]["source_ref"] == ref and rejects == []

    def test_edits_keep_their_fields(self):
        ops, rejects = parse_fact_ops(json.dumps([
            {"op": "end", "id": 44, "ended": "2026-12-20", "reason": " order\n arrived ",
             "source_ref": 815},
            {"op": "end", "id": 45, "reason": ["no text"]},
            {"op": "confirm", "id": 12, "source_ref": 812},
        ]))
        assert rejects == []
        assert ops == [
            {"op": "end", "id": 44, "ended": "2026-12-20", "reason": "order arrived",
             "source_ref": 815},
            {"op": "end", "id": 45, "ended": None, "reason": None, "source_ref": None},
            {"op": "confirm", "id": 12, "source_ref": 812},
        ]

    @pytest.mark.parametrize("given, kept", [
        (None, []), ([], []), ([31, 32], [31, 32]), (31, [31]), (["31", True], ["31", True]),
    ])
    def test_replaces_is_passed_on_for_the_guards(self, given, kept):
        """A bad id must not cost the statement, so it is no reject here."""
        ops, rejects = parse_fact_ops(json.dumps([{**FACT, "replaces": given}]))
        assert ops[0]["replaces"] == kept and rejects == []


def _apply(conn, *entries, shown=None):
    """What the night does with these entries, every stored fact having been shown."""
    ops, rejects = parse_fact_ops(json.dumps(list(entries)))
    assert rejects == []
    ensure_table(conn)
    if shown is None:
        shown = {r[0] for r in conn.execute("SELECT id FROM knowledge_facts")}
    return apply_fact_ops(conn, "alice", ops, shown_ids=shown, tasks=TASKS)


class TestApplyFactOps:
    def _apply(self, conn, *entries):
        return _apply(conn, *entries)

    def _objects(self, conn):
        return [r[0] for r in conn.execute("SELECT object FROM knowledge_facts ORDER BY id")]

    def test_an_op_that_raises_costs_no_other(self, conn):
        report = self._apply(
            conn, FACT, {**FACT, "object": "kayak \ud800"}, {**FACT, "object": "tent"},
        )
        assert self._objects(conn) == ["red bicycle", "tent"]
        assert [w.outcome for _op, w in report.applied] == ["inserted", "inserted"]
        assert len(report.failed) == 1 and report.rejected == []

    def test_a_refused_write_is_a_reject(self, conn):
        backwards = {**FACT, "valid_from": "2026-05-02", "valid_until": "2026-05-01"}
        report = self._apply(conn, backwards, {**FACT, "object": "tent"})
        assert _reasons(report.rejected) == ["ends_before_start"]
        assert self._objects(conn) == ["tent"]

    def test_a_repeat_confirms_the_stored_row(self, conn):
        first = self._apply(conn, {**FACT, "source_ref": 812})
        second = self._apply(conn, {**FACT, "source_ref": 812})
        (_op, write), = second.applied
        assert (write.outcome, write.fact_id) == ("confirmed", first.applied[0][1].fact_id)
        row = conn.execute("SELECT source_task_id, last_confirmed_at FROM knowledge_facts").fetchone()
        assert row["source_task_id"] == 812 and row["last_confirmed_at"] is not None


def _store(conn, subject, predicate, obj, *, user="alice", said=False, **kw):
    ensure_table(conn)
    return write_fact(
        conn, user, subject, predicate, obj,
        source_type="user_stated" if said else "extracted", **kw,
    ).fact_id


def _ended(conn, fact_id):
    return get_fact(conn, fact_id).valid_until


def _audit(conn, op):
    return [
        json.loads(r[0]) for r in conn.execute(
            "SELECT after_json FROM knowledge_facts_audit WHERE op = ? ORDER BY id", (op,),
        )
    ]


@pytest.fixture
def errand(conn):
    return _store(conn, "alice", "relates_to", "waiting for the kayak")


class TestTheUsersWord:
    def test_a_found_fact_the_user_then_states_is_theirs(self, conn):
        fact = _store(conn, "alice", "decided", "sell the boat")
        assert _store(conn, "alice", "decided", "sell the boat", said=True) == fact
        [row] = _audit(conn, "restated")
        assert (row["id"], row["source_type"]) == (fact, "user_stated")
        report = _apply(conn, {"op": "end", "id": fact, "source_ref": BRIEFING})
        assert _reasons(report.rejected) == ["needs_user_turn"]
        assert _ended(conn, fact) is None

    def test_the_night_finding_it_again_takes_nothing_back(self, conn):
        fact = _store(conn, "alice", "decided", "sell the boat", said=True)
        _store(conn, "alice", "decided", "sell the boat")
        assert get_fact(conn, fact).source_type == "user_stated"
        assert _audit(conn, "restated") == []


class TestEdits:
    def test_other_dates_on_a_stored_fact_are_reported(self, conn):
        fact = _store(conn, "alice", "works_on", "harbour film")
        report = _apply(conn, {**FACT, "subject": "alice", "predicate": "works_on",
                               "object": "harbour film", "valid_until": "2099-06-01",
                               "source_ref": CHAT})
        assert [w.outcome for _op, w in report.applied] == ["confirmed"]
        assert _reasons(report.stored_alone) == ["other_dates"]
        assert _ended(conn, fact) is None

    def test_an_end_closes_the_fact_and_says_why(self, conn, errand):
        report = _apply(conn, {
            "op": "end", "id": errand, "ended": "2026-01-05", "reason": "it arrived",
            "source_ref": BRIEFING,
        })
        assert _ended(conn, errand) == "2026-01-05"
        (_op, write), = report.applied
        assert (write.outcome, write.ended) == ("ended", [errand])
        assert _audit(conn, "invalidate")[0]["reason"] == "it arrived"
        assert report.rejected == [] and _audit(conn, "rejected") == []

    def test_an_end_without_a_day_is_today(self, conn, errand):
        _apply(conn, {"op": "end", "id": errand, "source_ref": CHAT})
        assert _ended(conn, errand) == date.today().isoformat()

    def test_a_replacement_under_another_predicate(self, conn, errand):
        report = _apply(conn, {
            "op": "add", "subject": "alice", "predicate": "acquired", "object": "kayak",
            "replaces": [errand], "source_ref": CHAT,
        })
        (_op, write), = report.applied
        assert (write.outcome, write.ended) == ("inserted", [errand])
        assert get_fact(conn, errand).superseded_by == write.fact_id
        assert get_fact(conn, write.fact_id).source_task_id == CHAT

    def test_a_confirm_by_the_user_renews_the_fact(self, conn):
        soon = (date.today() + timedelta(days=3)).isoformat()
        fact = _store(conn, "alice", "interested_in", "canoes", valid_until=soon)
        report = _apply(conn, {"op": "confirm", "id": fact, "source_ref": CHAT})
        stored = get_fact(conn, fact)
        assert stored.last_confirmed_at is not None and stored.valid_until > soon
        assert [w.outcome for _op, w in report.applied] == ["confirmed"]
        assert report.changes == []

    def test_a_repeated_add_renews_only_from_a_user_turn(self, conn, errand):
        entry = {"subject": "alice", "predicate": "relates_to", "object": "waiting for the kayak"}
        for ref in (BRIEFING, OTHER, None):
            report = _apply(conn, {**entry, "source_ref": ref})
            assert [w.outcome for _op, w in report.applied] == ["confirmed"]
            assert get_fact(conn, errand).last_confirmed_at is None
        _apply(conn, {**entry, "source_ref": CHAT})
        assert get_fact(conn, errand).last_confirmed_at is not None

    def test_the_changes_carry_old_and_new_value(self, conn, errand):
        """What the curator is told, with no further look at the table."""
        home = _store(conn, "alice", "lives_in", "lisbon")
        note = _store(conn, "alice", "relates_to", "looking for a flat")
        report = _apply(
            conn,
            {**FACT, "source_ref": CHAT},
            {"subject": "alice", "predicate": "lives_in", "object": "warsaw",
             "valid_from": "2026-01-01", "replaces": [note], "source_ref": CHAT},
            {"op": "end", "id": errand, "ended": "2026-01-05", "source_ref": CHAT},
        )
        assert [
            (c.new and c.new.object, [(f.id, f.object, f.valid_until) for f in c.ended])
            for c in report.changes
        ] == [
            ("red bicycle", []),
            ("warsaw", [(note, "looking for a flat", _ended(conn, note)),
                        (home, "lisbon", "2026-01-01")]),
            (None, [(errand, "waiting for the kayak", "2026-01-05")]),
        ]


class TestGuards:
    @pytest.fixture
    def stated(self, conn):
        return _store(conn, "alice", "lives_in", "lisbon", said=True)

    @pytest.mark.parametrize("make_id", [
        lambda i: True, lambda i: str(i), lambda i: float(i), lambda i: [i],
        lambda i: {"id": i}, lambda i: 0, lambda i: -i, lambda i: 10**30, lambda i: i + 7,
    ])
    @pytest.mark.parametrize("op", ["end", "confirm", "replaces"])
    def test_only_a_shown_id_is_an_id(self, conn, op, make_id):
        # The first row, so that True would be its id if types were not asked.
        fact = _store(conn, "alice", "owns", "tent")
        assert fact == 1
        given = make_id(fact)
        entry = {"op": op, "id": given} if op != "replaces" else {**FACT, "replaces": [given]}
        report = _apply(conn, {**entry, "source_ref": CHAT})
        rejects = report.rejected if op != "replaces" else report.stored_alone
        assert _reasons(rejects) == ["unknown_id"]
        assert _ended(conn, fact) is None and get_fact(conn, fact).last_confirmed_at is None
        assert [w.outcome for _op, w in report.applied] == (
            ["inserted"] if op == "replaces" else []
        )

    def test_a_current_fact_that_was_not_shown(self, conn, errand):
        theirs = _store(conn, "bob", "owns", "tent", user="bob")
        for fact in (errand, theirs):
            report = _apply(conn, {"op": "end", "id": fact, "source_ref": CHAT}, shown=set())
            assert _reasons(report.rejected) == ["unknown_id"]
        # Even a wrong list cannot reach another user's row.
        report = _apply(conn, {"op": "end", "id": theirs, "source_ref": CHAT}, shown={theirs})
        assert len(report.rejected) == 1
        assert _ended(conn, errand) is None and _ended(conn, theirs) is None

    @pytest.mark.parametrize("ref", [OTHER, None, True, "the chat", -1])
    def test_ending_needs_one_of_tonights_tasks(self, conn, errand, ref):
        report = _apply(
            conn,
            {"op": "end", "id": errand, "source_ref": ref},
            {"op": "confirm", "id": errand, "source_ref": ref},
            {**FACT, "replaces": [errand], "source_ref": ref},
        )
        assert _reasons(report.rejected) == ["no_evidence", "no_evidence"]
        assert _reasons(report.stored_alone) == ["no_evidence"]
        assert _ended(conn, errand) is None
        (_op, write), = report.applied
        # A task that was not shown is not the fact's source either.
        assert get_fact(conn, write.fact_id).source_task_id is None

    def test_a_job_cannot_end_what_the_user_said(self, conn, stated):
        report = _apply(
            conn,
            {"op": "end", "id": stated, "source_ref": BRIEFING},
            {"op": "confirm", "id": stated, "source_ref": BRIEFING},
            {**FACT, "replaces": [stated], "source_ref": BRIEFING},
        )
        assert _reasons(report.rejected) == ["needs_user_turn", "needs_user_turn"]
        assert _reasons(report.stored_alone) == ["needs_user_turn"]
        assert _ended(conn, stated) is None and get_fact(conn, stated).last_confirmed_at is None
        assert [op["object"] for op, _w in report.applied] == ["red bicycle"]

    def test_a_fact_of_unknown_origin_is_guarded_too(self, conn, errand):
        conn.execute("UPDATE knowledge_facts SET source_type = 'imported'")
        report = _apply(conn, {"op": "end", "id": errand, "source_ref": BRIEFING})
        assert _reasons(report.rejected) == ["needs_user_turn"]

    @pytest.mark.parametrize("replaces", [False, True])
    @pytest.mark.parametrize("ref", [BRIEFING, OTHER, None])
    def test_nor_take_its_place(self, conn, stated, ref, replaces):
        """The slot holds one value, so the new one is not stored beside it."""
        entry = {"subject": "alice", "predicate": "lives_in", "object": "porto", "source_ref": ref}
        report = _apply(conn, {**entry, "replaces": [stated] if replaces else []})
        assert _reasons(report.rejected) == ["needs_user_turn"]
        assert report.applied == report.changes == report.stored_alone == []
        assert _ended(conn, stated) is None
        assert conn.execute("SELECT COUNT(*) FROM knowledge_facts").fetchone()[0] == 1
        assert _audit(conn, "supersede") == []

    def test_a_user_turn_can(self, conn, stated):
        report = _apply(conn, {
            "subject": "alice", "predicate": "lives_in", "object": "porto", "source_ref": CHAT,
        })
        assert [w.ended for _op, w in report.applied] == [[stated]]

    def test_a_refused_replacement_keeps_the_statement(self, conn):
        """The fact has not started, so it cannot end today."""
        start = (date.today() + timedelta(days=30)).isoformat()
        move = _store(conn, "alice", "visiting", "lisbon", valid_from=start)
        report = _apply(conn, {**FACT, "replaces": [move], "source_ref": CHAT})
        assert _reasons(report.stored_alone) == ["replaces_not_started"]
        assert [w.outcome for _op, w in report.applied] == ["inserted"]
        assert _ended(conn, move) is None and get_fact(conn, move).superseded_by is None

    def test_a_second_op_on_the_same_fact(self, conn, errand):
        report = _apply(
            conn,
            {"op": "end", "id": errand, "source_ref": CHAT},
            {"op": "end", "id": errand, "source_ref": CHAT},
            {"op": "confirm", "id": errand, "source_ref": CHAT},
            {**FACT, "replaces": [errand], "source_ref": CHAT},
        )
        assert _reasons(report.rejected) == ["not_ended", "not_current"]
        assert _reasons(report.stored_alone) == ["replaces_not_current"]
        assert len(report.applied) == 2

    @pytest.mark.parametrize("ended, reason, detail", [
        ("2026-01-31", "not_ended", "starts on 2026-02-01"),
        ("next week", "unreadable_date", None),
        ([2026], "unreadable_date", None),
    ])
    def test_an_end_date_that_cannot_be(self, conn, ended, reason, detail):
        fact = _store(conn, "alice", "owns", "tent", valid_from="2026-02-01")
        report = _apply(conn, {"op": "end", "id": fact, "ended": ended, "source_ref": CHAT})
        assert _reasons(report.rejected) == [reason]
        assert detail is None or detail in _audit(conn, "rejected")[0]["detail"]
        assert _ended(conn, fact) is None

    def test_a_tonights_fact_has_no_id_to_edit(self, conn, errand):
        report = _apply(
            conn, {**FACT, "source_ref": CHAT},
            {"op": "end", "id": errand + 1, "source_ref": CHAT},
        )
        assert _reasons(report.rejected) == ["unknown_id"]


class TestTheCap:
    def test_every_kind_of_end_counts(self, conn, monkeypatch):
        """`end`, `replaces` and a single value's automatic supersession."""
        monkeypatch.setattr(fact_ops, "MAX_FACT_ENDS_PER_NIGHT", 4)
        notes = [_store(conn, "alice", "relates_to", f"errand {n}") for n in range(5)]
        home = _store(conn, "alice", "lives_in", "lisbon")
        job = _store(conn, "alice", "works_at", "initech")
        report = _apply(
            conn,
            {"op": "end", "id": notes[0], "source_ref": CHAT},
            {**FACT, "replaces": [notes[1]], "source_ref": CHAT},
            {"subject": "alice", "predicate": "lives_in", "object": "porto", "source_ref": CHAT},
            # Two, and one is left: neither ends, and the fact is stored.
            {**FACT, "object": "tent", "replaces": notes[2:4], "source_ref": CHAT},
            # One id, however often it is named.
            {**FACT, "object": "kayak", "replaces": [notes[4]] * 3, "source_ref": CHAT},
            {"op": "end", "id": notes[2], "source_ref": CHAT},
            {"subject": "alice", "predicate": "works_at", "object": "acme", "source_ref": CHAT},
        )
        ended = [bool(_ended(conn, f)) for f in [*notes, home, job]]
        assert ended == [True, True, False, False, True, True, False]
        assert _reasons(report.stored_alone) == ["over_cap"]
        assert _reasons(report.rejected) == ["over_cap", "over_cap"]
        objects = {r[0] for r in conn.execute("SELECT object FROM knowledge_facts")}
        assert "tent" in objects and "acme" not in objects

    def test_one_entry_over_both_ways(self, conn, monkeypatch):
        """One fact by `replaces` and one by the slot, with room for one."""
        monkeypatch.setattr(fact_ops, "MAX_FACT_ENDS_PER_NIGHT", 1)
        note = _store(conn, "alice", "relates_to", "looking for a flat")
        home = _store(conn, "alice", "lives_in", "lisbon")
        report = _apply(conn, {
            "subject": "alice", "predicate": "lives_in", "object": "porto",
            "replaces": [note], "source_ref": CHAT,
        })
        assert _reasons(report.stored_alone) == ["over_cap"]
        assert [w.ended for _op, w in report.applied] == [[home]]
        assert _ended(conn, note) is None

    def test_a_night_told_to_end_everything(self, conn):
        facts = [_store(conn, "alice", "relates_to", f"errand {n}") for n in range(50)]
        report = _apply(
            conn, *({"op": "end", "id": f, "source_ref": BRIEFING} for f in facts),
        )
        assert sum(_ended(conn, f) is not None for f in facts) == MAX_FACT_ENDS_PER_NIGHT == 20
        assert set(_reasons(report.rejected)) == {"over_cap"}


class TestRejectsInTheAudit:
    def test_with_the_entry_and_the_reason(self, conn, errand):
        entry = {"op": "end", "id": 999, "source_ref": CHAT}
        _apply(conn, entry, {**FACT, "replaces": [999], "source_ref": CHAT})
        rows = _audit(conn, "rejected")
        assert [(r["reason"], r["entry"]["op"]) for r in rows] == [
            ("unknown_id", "end"), ("unknown_id", "add"),
        ]
        assert rows[0]["entry"]["id"] == 999

    @pytest.mark.parametrize("entry", [
        None, "alice owns a kayak \ud800", 7, [1, 2], {"object": "x" * 100_000},
    ])
    def test_an_entry_of_any_shape(self, conn, entry):
        record_rejects(conn, "alice", [{"entry": entry, "reason": "not_an_object"}])
        (row,) = _audit(conn, "rejected")
        assert row["reason"] == "not_an_object"
        assert len(json.dumps(row)) < 3000

    def test_no_reject_touches_nothing(self, conn):
        record_rejects(conn, "alice", [])
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
