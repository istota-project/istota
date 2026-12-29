"""The confirmation rule and the classifier's candidates over a labelled corpus.

Every row of ``fixtures/confirmation_corpus.jsonl`` is a fabricated answer
labelled with whether it asks the user to approve an action. The rule
(`asks_for_confirmation`) must never park an answer that does not ask, and
every answer that asks must be caught by the rule or handed to the classifier
(`approval_question_candidate`). No test here calls a model.
"""

import json
from pathlib import Path

import pytest

from istota.lib.approval_question import (
    approval_question_candidate,
    asking_paragraph,
    asking_part,
    asks_for_confirmation,
    is_offer,
)
from istota.scheduler import is_no_final_answer

CORPUS_PATH = Path(__file__).parent / "fixtures" / "confirmation_corpus.jsonl"


def _load_corpus() -> list[dict]:
    rows = []
    with open(CORPUS_PATH, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    return rows


CORPUS = _load_corpus()


def _rows(predicate):
    return [pytest.param(r, id=r["id"]) for r in CORPUS if predicate(r)]


def _rule_parks(answer: str) -> bool:
    """The daemon's verdict without a model: a no-final-answer notice never parks."""
    return not is_no_final_answer(answer) and asks_for_confirmation(answer)


def test_the_corpus_is_well_formed():
    ids = [r["id"] for r in CORPUS]
    assert len(ids) == len(set(ids))
    assert len(CORPUS) >= 30
    for r in CORPUS:
        assert set(r) == {"id", "answer", "asks", "note"}, r["id"]
        assert isinstance(r["answer"], str) and r["answer"], r["id"]
        assert isinstance(r["asks"], bool), r["id"]
    assert len([i for i in ids if i.startswith("offer_")]) >= 5
    assert len([i for i in ids if i.startswith("info_question_")]) >= 5
    assert len([i for i in ids if i.startswith("late_destructive_")]) == 2


@pytest.mark.parametrize("row", _rows(lambda r: not r["asks"]))
def test_an_answer_that_does_not_ask_is_never_rule_positive(row):
    assert not _rule_parks(row["answer"])


@pytest.mark.parametrize("row", _rows(lambda r: r["asks"]))
def test_every_ask_is_caught_by_the_rule_or_sent_to_the_classifier(row):
    answer = row["answer"]
    assert _rule_parks(answer) or approval_question_candidate(answer) is not None


@pytest.mark.parametrize("row", _rows(lambda r: r["id"].startswith("late_destructive_")))
def test_the_late_destructive_shapes_are_the_classifiers_to_judge(row):
    assert row["asks"]
    assert not asks_for_confirmation(row["answer"])
    assert approval_question_candidate(row["answer"]) is not None


@pytest.mark.parametrize("row", _rows(lambda r: r["id"].startswith("info_question_")))
def test_a_question_for_information_is_not_a_candidate(row):
    assert not row["asks"]
    assert approval_question_candidate(row["answer"]) is None


def test_a_question_outside_the_last_two_paragraphs_is_not_a_candidate():
    answer = (
        "Should I delete all five of them?\n\n"
        "Bob replied in the meantime.\n\n"
        "He has the Acme files open until Friday."
    )
    assert approval_question_candidate(answer) is None
    assert approval_question_candidate(answer.split("\n\n", 1)[1]) is None


class TestAnOfferIsACandidate:
    """#1544: an opener sends the question to the classifier whatever its verb."""

    @pytest.mark.parametrize("question", [
        "Want me to restart it?",
        "Or should I tag it as urgent?",
        "If so, would you like me to pin it?",
        "It is not pinned yet - shall I pin it?",
    ])
    def test_an_opener_with_any_verb(self, question):
        answer = f"The note is saved.\n\n{question}"
        assert approval_question_candidate(answer) is not None
        assert not asks_for_confirmation(answer)
        assert is_offer(answer)

    @pytest.mark.parametrize("question", [
        "How many people should I count on?",
        "What do you want me to look for?",
        "Is this the one you want?",
    ])
    def test_an_opener_inside_another_question_is_not_one(self, question):
        assert approval_question_candidate(f"The note is saved.\n\n{question}") is None

    def test_an_offer_can_be_left_out(self):
        """Where a park would take the finished answer away from its readers."""
        offer = "The note is saved.\n\nWant me to pin it?"
        assert approval_question_candidate(offer, offers=False) is None
        ask = "The note is saved.\n\nReady for me to send it?"
        assert approval_question_candidate(ask, offers=False) is not None
        assert not is_offer(ask)


class TestASourceListIsNotTheEnd:
    LISTS = [
        "Sources:\n- [One](https://example.com/1)\n- [Two](https://example.com/2?a=b)",
        "**Sources**\n\n- [One](https://example.com/1) - the guide\n- https://example.com/2",
        "Sources: [One](https://example.com/1), [Two](https://example.com/2)",
        "### References\n\n1. <https://example.com/1>",
        "- https://example.com/1\n- https://example.com/2",
    ]

    @pytest.mark.parametrize("sources", LISTS)
    @pytest.mark.parametrize("question", [
        "Shall I send it to Bob?", "Please confirm.", "Want me to file both as issues?"])
    def test_the_question_above_it_is_read_as_the_last_paragraph(self, question, sources):
        plain = f"The note is ready.\n\n{question}"
        cited = f"{plain}\n\n{sources}"
        assert asks_for_confirmation(cited) == asks_for_confirmation(plain)
        assert (approval_question_candidate(cited) is None) == (
            approval_question_candidate(plain) is None)
        assert asking_paragraph(cited) == question
        # Only a list under the word itself is known to say where it came from.
        shown = question if "Sources" in sources else f"{question}\n\n{sources}"
        assert asking_part(cited) == shown

    @pytest.mark.parametrize("last", [
        "Shall I send [the note](https://example.com/n)?",
        "Sources disagree on this.",
        "- [The note](https://example.com/n) goes to Bob at noon",
        "Sources:\n- Bob, by phone\n- the Acme file",
    ])
    def test_prose_is_not_a_source_list(self, last):
        answer = f"Please confirm the plan.\n\n{last}"
        assert not asks_for_confirmation(answer) or "Shall I" in last

    def test_an_answer_that_is_only_links_is_itself(self):
        assert asking_part("- https://example.com/1") is None
        assert not asks_for_confirmation("- https://example.com/1")


class TestQuestionSentences:
    def test_every_question_keeps_its_question_mark(self):
        from istota.lib.approval_question import _question_sentences

        assert _question_sentences(
            "Do you want me to remove all four? Tell me if you want more. "
            "Or should I wait?"
        ) == ["Do you want me to remove all four?", "Or should I wait?"]

    def test_closers_markup_and_inline_code_are_stripped(self):
        from istota.lib.approval_question import _question_sentences

        assert _question_sentences("Done. **Okay to clear it?**") == ["Okay to clear it?"]
        assert _question_sentences('Bob asked "Can we do Thursday?" today.') == [
            'Bob asked "Can we do Thursday?'
        ]
        assert _question_sentences("Run `rm -rf old?` now.") == []

    def test_a_heading_or_a_statement_has_none(self):
        from istota.lib.approval_question import _question_sentences

        assert _question_sentences("### Shall I delete it?") == []
        assert _question_sentences("I deleted it. Nothing else changed.") == []
