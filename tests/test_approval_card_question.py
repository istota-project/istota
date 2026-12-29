"""Which part of a parked answer the approval card holds.

A park stores the whole answer. The card is the request; everything before it
is an ordinary answer, so each carrier of the text says where the request
starts: the live and replayed frames, a turn drawn from its task, and one whose
task is gone.
"""
import json

import pytest

from istota import confirmations, db
from istota.lib.approval_question import asking_part, asking_paragraph, prose_paragraphs

from .test_approval_record import _answer, _expire, _messages, _say
from .test_confirmation_outcome import ACTION, _park
from .test_private_park_card import (  # noqa: F401 - `client` is a fixture
    _mod,
    _private,
    client,
)
from .test_web_chat import _login, _needs_web_deps

LEAD = (
    "Four small edits to the chat.\n\n1. **The catch** leaves out the bill.\n"
    "2. \"your notes\" is wrong.\n\n**Out of date**\n\n- The count says 76.\n\n"
)
ASK = (
    "Should I publish the four edits, then add the footer to the note? "
    "I'd leave the chat where it is unless you tell me to move it."
)


SOURCES = (
    "Sources:\n- [Guide](https://example.com/guide)\n- [Notes](https://example.com/notes), May"
)


def _parts(text, action=None, preview=False):
    return confirmations.card_parts(text, action=action, preview=preview)


def _cut(text, action=None, preview=False):
    return _parts(text, action, preview).get("question")


class TestTheCut:
    def test_the_request_is_the_paragraph_that_asks(self):
        assert _cut(LEAD + ASK, ACTION) == ASK

    @pytest.mark.parametrize("break_", ["\r\n\r\n", "\n \t\n", "\n\n\n\n"])
    def test_any_blank_line_ends_the_answer(self, break_):
        assert _cut(f"Edits.{break_}{ASK}") == ASK

    def test_a_draft_put_up_under_the_request_is_part_of_it(self):
        request = "Shall I send this to Bob?\n\n> Tuesday works.\n\nA line of the letter."
        assert _cut(f"I looked at the thread.\n\n{request}") == request

    def test_the_words_quoted_earlier_are_not_the_request(self):
        text = f"```\n{ASK}\n```\n\nThat was the old wording.\n\n{ASK}"
        assert _cut(text) == ASK

    def test_an_answer_that_is_only_the_request_is_not_cut(self):
        assert _cut("Shall I send it?") is None
        assert _cut("  Shall I send it?\n") is None

    def test_a_declared_ask_in_other_words_is_still_found(self):
        assert _cut("Two edits.\n\nOkay to go live with these?", ACTION) \
            == "Okay to go live with these?"

    def test_a_declared_ask_with_no_question_leaves_the_action_alone(self):
        assert _cut("Two edits are ready.", ACTION) == ""
        assert _cut("Two edits are ready.") is None

    def test_a_preview_is_never_cut(self):
        """Its words are somebody else's, and all of it is what a yes sends."""
        text = "Post this in Planning as Istota?\n\nMessage:\nHello.\n\nShould I proceed?"
        assert _cut(text, preview=True) is None
        assert _cut(text) == "Should I proceed?"

    def test_the_fixed_private_text_is_not_an_answer(self):
        assert _cut(confirmations.PRIVATE_GATE_TEXT, ACTION) is None

    @pytest.mark.parametrize("text", [
        LEAD + ASK, f"  indented\n\n   {ASK}", f"> quoted\n{ASK}\n> more",
        f"~~~\ncode\n~~~\n{ASK}\n\nAn aside.",
    ])
    def test_the_part_is_the_end_of_the_text_from_that_paragraph(self, text):
        part = asking_part(text)
        assert text.endswith(part)
        assert part.startswith(asking_paragraph(text))
        assert prose_paragraphs(part)[0] == ASK


class TestTheSourceList:
    """It says where the answer came from, so it is drawn with the answer."""

    @pytest.mark.parametrize("sources", [
        SOURCES, SOURCES.replace("Sources:\n", "Sources:\n\n"),
        SOURCES.replace("Sources:", "## Sources\n"), f"{SOURCES}\n",
    ])
    @pytest.mark.parametrize("lead", ["", LEAD])
    def test_the_list_under_the_request_is_not_in_the_card(self, lead, sources):
        text = f"{lead}{ASK}\n\n{sources}"
        parts = _parts(text)
        assert parts == {"question": ASK, "sources": f"\n\n{sources}"}
        assert text.endswith(parts["question"] + parts["sources"])

    def test_a_link_titled_as_the_question_does_not_move_the_cut(self):
        text = "Edits.\n\nShall I send it?\n\nSources:\n- [Shall I send it?](https://example.com/q)"
        assert _parts(text)["question"] == "Shall I send it?"

    @pytest.mark.parametrize("under", [
        # A draft put up for approval can end on a list of its own.
        f"A line of the letter.\n\n{SOURCES}",
        f"> A line of the letter.\n\n{SOURCES}",
        f"```\nrm old.log\n```\n\n{SOURCES}",
        # And one can stand under the list.
        f"{SOURCES}\n\n> A line of the letter.",
        f"{SOURCES}\n\n```\nrm old.log\n```",
        f"{SOURCES}\n\nA closing word.",
        "Sources:\n- Bob, by phone\n- the Acme file",
        "Sources disagree on this.",
        # Links with no such label can be what the request is about.
        "- [One](https://example.com/1)\n- [Two](https://example.com/2)",
        "Links:\n- [One](https://example.com/1)",
    ])
    def test_anything_else_under_the_request_stays_in_the_card(self, under):
        parts = _parts(f"Edits.\n\nShall I send this to Bob?\n\n{under}")
        assert parts == {"question": f"Shall I send this to Bob?\n\n{under}"}

    @pytest.mark.parametrize("ask, action", [
        ("Shall I delete these links?", None),
        ("Shall I publish the following?", None),
        ("Please confirm:", None),
        ("Okay to go ahead?", "Save the three sources to the reading list"),
    ])
    def test_a_list_the_request_is_about_stays_in_the_card(self, ask, action):
        parts = _parts(f"Edits.\n\n{ask}\n\n{SOURCES}", action)
        assert parts == {"question": f"{ask}\n\n{SOURCES}"}

    def test_a_list_in_the_middle_of_the_answer_moves_nothing(self):
        assert _parts(f"Edits.\n\n{SOURCES}\n\n{ASK}") == {"question": ASK}

    def test_a_preview_keeps_its_list(self):
        assert _parts(f"Post this?\n\n{SOURCES}", preview=True) == {}


@_needs_web_deps
class TestWhereItIsRead:
    async def test_the_source_list_comes_beside_the_question(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        text = f"{LEAD}{ASK}\n\n{SOURCES}"
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token, text=text)
            _say(conn, room.token, ident)
            db.append_task_event(conn, ident, "confirmation", {"prompt": text})
        segment = (await _messages(client, cookies, room))[-1]["segments"][-1]
        frame = _mod()._load_task_events(ident, 0, "alice")[-1]["payload"]
        for carrier in (segment, frame):
            assert (carrier["question"], carrier["sources"]) == (ASK, f"\n\n{SOURCES}")
        assert segment["text"] == frame["prompt"] == text

    async def test_every_stage_of_a_turn_cuts_it_alike(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        text = LEAD + ASK

        async def card():
            answer = (await _messages(client, cookies, room))[-1]
            return next(s for s in answer["segments"] if s["kind"] == "gate")

        def frames():
            return [e["payload"].get("question")
                    for e in _mod()._load_task_events(ident, 0, "alice")
                    if e["kind"] in ("confirmation", "confirmed")]

        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token, text=text)
            _say(conn, room.token, ident)
            db.append_task_event(conn, ident, "confirmation", {"prompt": text})
        waiting = await card()
        assert (waiting["text"], waiting["question"]) == (text, ASK)
        assert frames() == [ASK]
        with db.get_db(_mod()._config.db_path) as conn:
            confirmations.approve(conn, db.get_task(conn, ident), config=_mod()._config, by="web")
            _answer(conn, room.token, ident)
        assert (await card())["question"] == ASK
        assert frames() == [ASK]
        with db.get_db(_mod()._config.db_path) as conn:
            _expire(conn, ident)
        kept = await card()
        assert (kept["question"], kept["outcome"]) == (ASK, "approved")

    async def test_an_open_preview_reads_whole(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        text = "Post this in Planning?\n\nMessage:\nHello.\n\nShould I proceed?"
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token, text=text, action=None)
            _say(conn, room.token, ident)
            trace = confirmations.trace_with_gate(None, "[]", prompt=text, preview=True)
            conn.execute("UPDATE tasks SET execution_trace = ? WHERE id = ?", (trace, ident))
            db.append_task_event(
                conn, ident, "confirmation", {"prompt": text, "preview": True})
        assert json.loads(trace)[-1]["preview"] is True
        segment = (await _messages(client, cookies, room))[-1]["segments"][-1]
        assert segment["text"] == text and "question" not in segment
        assert "question" not in _mod()._load_task_events(ident, 0, "alice")[-1]["payload"]
