"""The model's half of a conversion, with a fake completer returning canned
replies: the layout prompt, reading the reply, the one retry.

Files come from `tests/money/statement_files.py`; banks, merchants, accounts
and figures are invented.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from istota.lib.untrusted import frame_untrusted
from istota.money.core.conversion import convert, layouts, transcribe
from istota.money.core.conversion.result import ConversionError

from . import statement_files as sf

OPEN, _, CLOSE = frame_untrusted("x", transcribe.UNTRUSTED_LABEL).split("\n")


def sniffed(text: str) -> layouts.TextFile:
    found = layouts.sniff_text(text.encode("utf-8"))
    assert found is not None
    return found


def layout_reply(layout: dict, *, label="Example Bank checking CSV", hint=None, fence=False):
    model_layout = {k: v for k, v in layout.items() if k != "encoding"}
    body = json.dumps({"layout": model_layout, "label": label, "account_hint": hint})
    if fence:
        return f"Here is the layout:\n```json\n{body}\n```\n"
    return body


class Canned:
    """Answers each call with the next reply, recording every prompt."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def fenced_part(prompt: str) -> tuple[str, str]:
    """The text inside the fence, and everything outside it."""
    start = prompt.index(OPEN)
    end = prompt.index(CLOSE) + len(CLOSE)
    return prompt[start:end], prompt[:start] + prompt[end:]


class TestThePrompt:
    def test_the_file_is_inside_the_fence_and_nowhere_else(self):
        title = ("Zebra Mutual Example", "Everyday Checking ...0042", "")
        text_file = sniffed(sf.checking_csv(title=title))
        prompt = transcribe.layout_prompt(text_file, 4)
        inside, outside = fenced_part(prompt)
        for value in ("Zebra Mutual Example", "Riverside Coffee 123", "1,021.07", "Balance"):
            assert value in inside
            assert value not in outside
        assert "line 4" in outside
        assert "Detected delimiter: comma" in outside

    def test_cells_are_cut_and_lines_numbered_as_records(self):
        lines = sf.sample_lines()
        lines[0].description = "Long " + "x" * 200
        prompt = transcribe.layout_prompt(sniffed(sf.checking_csv(lines)), 4)
        assert "Long " + "x" * (transcribe.CELL_CHARS - 5) + '"' in prompt
        assert "x" * (transcribe.CELL_CHARS + 1) not in prompt
        assert '4: ["Date", "Description", "Amount", "Balance"]' in prompt

    def test_a_long_file_is_sampled_with_its_last_lines(self):
        base = sf.sample_lines()[0]
        lines = [
            sf.Line(base.date, f"Shop number {n}", Decimal("-1.00"), None) for n in range(300)
        ]
        text = sf.checking_csv(lines, footer=("Ending balance", "Example Bank"))
        prompt = transcribe.layout_prompt(sniffed(text), 4)
        inside, _ = fenced_part(prompt)
        data_lines = [line for line in inside.splitlines() if line[:1].isdigit()]
        assert len(data_lines) == transcribe.HEAD_LINES + transcribe.SAMPLE_ROWS
        assert "Ending balance" in inside
        assert "Shop number 299" in inside
        assert "..." in inside

    def test_no_header_guess_is_said_plainly(self):
        prompt = transcribe.layout_prompt(sniffed(sf.checking_csv()), None)
        assert "No header line was found by code." in prompt


class TestReadingTheReply:
    def test_a_layout_is_read_and_its_encoding_is_the_sniffed_one(self):
        text_file = sniffed(sf.checking_csv())
        layout = {**sf.checking_layout(), "encoding": "cp1252"}
        reply = json.dumps({"layout": layout, "label": " Example  Bank\nCSV ", "account_hint": 7})
        parsed = transcribe.parse_layout_reply(reply, text_file)
        assert parsed.layout.encoding == "utf-8-sig"
        assert parsed.layout.header_line == 4
        assert parsed.header == sf.CHECKING_HEADER
        assert parsed.label == "Example Bank CSV"
        assert parsed.account_hint == ""

    def test_a_fenced_reply_after_prose_is_read(self):
        parsed = transcribe.parse_layout_reply(
            layout_reply(sf.checking_layout(), hint="Example Bank ...0042", fence=True),
            sniffed(sf.checking_csv()),
        )
        assert parsed.account_hint == "Example Bank ...0042"

    def test_the_header_is_read_at_the_replys_line_with_its_delimiter(self):
        text_file = sniffed(sf.euro_csv())
        parsed = transcribe.parse_layout_reply(layout_reply(sf.euro_layout()), text_file)
        assert parsed.header == sf.EURO_HEADER

    @pytest.mark.parametrize("reply, message", [
        ("I could not tell.", "not a JSON object with a layout"),
        (json.dumps({"layout": []}), "The layout is not an object"),
        (layout_reply(sf.checking_layout(extra=1)), "Unknown layout field"),
        (layout_reply(sf.checking_layout(date={"column": "When", "format": "%m/%d/%Y"})),
         "The date column is not in the header"),
        (layout_reply(sf.checking_layout(header_line=19)), "past the end of the file"),
    ])
    def test_a_reply_that_is_not_a_layout_says_why(self, reply, message):
        with pytest.raises(layouts.LayoutError, match=message):
            transcribe.parse_layout_reply(reply, sniffed(sf.checking_csv()))


class TestInferLayout:
    def test_a_good_first_answer_is_applied(self):
        completer = Canned(layout_reply(sf.checking_layout(), hint="Example Bank ...0042"))
        inferred = transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert len(completer.prompts) == 1
        assert len(inferred.result.rows) == 5
        assert inferred.signature == layouts.signature(",", sf.CHECKING_HEADER)
        assert inferred.label == "Example Bank checking CSV"
        assert inferred.account_hint == "Example Bank ...0042"
        assert inferred.result.checks["balance_check"] == "consistent"

    def test_bad_json_is_asked_for_again(self):
        completer = Canned("not json at all", layout_reply(sf.checking_layout()))
        inferred = transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert len(inferred.result.rows) == 5
        assert len(completer.prompts) == 2
        assert completer.prompts[1].startswith(completer.prompts[0])
        assert "not a JSON object with a layout" in completer.prompts[1]

    def test_a_failing_layout_is_asked_for_again_with_the_reason(self):
        wrong = sf.checking_layout(amount={"mode": "signed", "column": "Total"})
        completer = Canned(layout_reply(wrong), layout_reply(sf.checking_layout()))
        transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert "The amount column is not in the header" in completer.prompts[1]

    def test_a_layout_most_rows_fail_under_is_asked_for_again_by_count(self):
        wrong = sf.checking_layout(date={"column": "Date", "format": "%Y-%m-%d"})
        completer = Canned(layout_reply(wrong), layout_reply(sf.checking_layout()))
        transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        retry = completer.prompts[1]
        assert "5 of 5 rows did not read" in retry
        assert "Not a date in the layout's format: 5" in retry
        _, outside = fenced_part(retry)
        assert "Riverside" not in outside and "11/02/2026" not in outside

    def test_two_bad_answers_fail_the_conversion(self):
        completer = Canned("nope", "still nope")
        with pytest.raises(ConversionError) as raised:
            transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert str(raised.value) == transcribe.NO_LAYOUT
        assert raised.value.reason == "no_layout"

    def test_no_answer_twice_says_the_model_did_not_answer(self):
        completer = Canned(None, RuntimeError("provider down"))
        with pytest.raises(ConversionError) as raised:
            transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert str(raised.value) == transcribe.MODEL_NO_ANSWER
        assert raised.value.reason == "model_no_answer"
        assert completer.prompts[0] == completer.prompts[1]

    def test_no_answer_then_a_good_one_succeeds(self):
        completer = Canned(None, layout_reply(sf.checking_layout()))
        inferred = transcribe.infer_layout(sniffed(sf.checking_csv()), completer)
        assert len(inferred.result.rows) == 5

    def test_the_model_may_pick_another_header_line_and_delimiter(self):
        """The signature is recomputed from the reply's header, not the guess."""
        text_file = sniffed(sf.typed_tsv())
        completer = Canned(layout_reply(sf.typed_layout()))
        inferred = transcribe.infer_layout(text_file, completer)
        assert inferred.signature == layouts.signature("\t", sf.TYPED_HEADER)
        assert inferred.result.accounts_in_file


class TestConvertWithModel:
    def test_a_delimited_file_converts_with_a_model_layout(self):
        completer = Canned(layout_reply(sf.checking_layout(), hint="Example Bank ...0042"))
        result = convert.convert_with_model(
            sf.checking_csv().encode("utf-8"), convert.DELIMITED, completer,
        )
        assert result.method == "model_layout"
        assert result.layout_id is None
        assert json.loads(result.layout_json)["header_line"] == 4
        assert result.signature == layouts.signature(",", sf.CHECKING_HEADER)
        assert result.account_hint == "Example Bank ...0042"
        assert [str(row.amount) for row in result.rows][:2] == ["-4.50", "-1021.07"]

    def test_with_no_account_hint_the_label_stands_in(self):
        completer = Canned(layout_reply(sf.checking_layout()))
        result = convert.convert_with_model(
            sf.checking_csv().encode("utf-8"), convert.DELIMITED, completer,
        )
        assert result.account_hint == "Example Bank checking CSV"

    def test_a_file_naming_its_accounts_takes_no_hint(self):
        completer = Canned(layout_reply(sf.typed_layout(), hint="Example Bank ...0042"))
        result = convert.convert_with_model(
            sf.typed_tsv().encode("utf-8"), convert.DELIMITED, completer,
        )
        assert result.accounts_in_file
        assert result.account_hint == ""

    def test_a_layout_reading_only_zero_amounts_fails(self):
        lines = [sf.Line(line.date, line.description, Decimal("0.00")) for line in sf.sample_lines()]
        text = sf.checking_csv(lines)
        completer = Canned(layout_reply(sf.checking_layout()))
        with pytest.raises(ConversionError, match=convert.NO_TRANSACTIONS):
            convert.convert_with_model(text.encode("utf-8"), convert.DELIMITED, completer)

    def test_bytes_that_are_not_delimited_text_are_refused_without_a_call(self):
        completer = Canned()
        with pytest.raises(ConversionError, match="Not a file Istota can read"):
            convert.convert_with_model(b"\x00\x01\x02binary", convert.DELIMITED, completer)
        assert completer.prompts == []

    def test_a_pdf_is_not_converted_yet(self):
        completer = Canned()
        with pytest.raises(ConversionError) as raised:
            convert.convert_with_model(b"%PDF-1.7\n", convert.PDF, completer)
        assert raised.value.reason == "pdf_unsupported"
        assert completer.prompts == []
