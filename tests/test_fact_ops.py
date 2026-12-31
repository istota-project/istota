"""Tests for the nightly fact operations (`memory/fact_ops.py`)."""

import json
import sqlite3

import pytest

from istota.memory.fact_ops import MAX_FACT_OBJECT_CHARS, apply_fact_ops, parse_fact_ops

FACT = {"subject": "alice", "predicate": "owns", "object": "red bicycle"}
OP = {
    "op": "add", **FACT, "valid_from": None, "valid_until": None, "source_ref": None,
}


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    yield connection
    connection.close()


def _reasons(rejects):
    return [r["reason"] for r in rejects]


class TestParseFactOps:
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


class TestApplyFactOps:
    def _apply(self, conn, *entries):
        ops, rejects = parse_fact_ops(json.dumps(list(entries)))
        assert rejects == []
        return apply_fact_ops(conn, "alice", ops)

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
        second = self._apply(conn, FACT)
        (_op, write), = second.applied
        assert (write.outcome, write.fact_id) == ("confirmed", first.applied[0][1].fact_id)
        row = conn.execute("SELECT source_task_id, last_confirmed_at FROM knowledge_facts").fetchone()
        assert row["source_task_id"] == 812 and row["last_confirmed_at"] is not None
