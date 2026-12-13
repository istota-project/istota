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

    def test_with_no_account_hint_none_is_stored(self):
        # The view falls back to the filename, then the label (test_conversion_store).
        completer = Canned(layout_reply(sf.checking_layout()))
        result = convert.convert_with_model(
            sf.checking_csv().encode("utf-8"), convert.DELIMITED, completer,
        )
        assert result.account_hint == ""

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



# -- PDF statements -----------------------------------------------------------

def _chunk(pages: list[str]) -> transcribe.Chunk:
    (chunk,) = transcribe.chunk_pages(pages)
    return chunk


def _reply_for(chunk_rows, **summary):
    return sf.rows_reply(chunk_rows, summary=sf.card_summary(**summary))


def _replies(pages, *texts):
    chunk = _chunk(pages)
    return [transcribe.parse_rows_reply(text, chunk) for text in texts]


class TestChunking:
    def test_short_pages_go_four_to_a_chunk(self):
        pages = [f"page {n} " + "x" * 300 for n in range(1, 10)]
        chunks = transcribe.chunk_pages(pages)
        assert [(c.first_page, c.last_page) for c in chunks] == [(1, 4), (5, 8), (9, 9)]
        assert chunks[1].pages[0] == pages[4]

    def test_a_chunk_stops_at_its_character_limit(self):
        pages = ["y" * 10_000 for _ in range(5)]
        chunks = transcribe.chunk_pages(pages)
        assert [(c.first_page, c.last_page) for c in chunks] == [(1, 2), (3, 4), (5, 5)]

    def test_a_page_over_the_limit_is_its_own_chunk_cut_short(self):
        pages = ["short page", "z" * 30_000, "another short page"]
        chunks = transcribe.chunk_pages(pages)
        assert [(c.first_page, c.last_page) for c in chunks] == [(1, 1), (2, 2), (3, 3)]
        assert len(chunks[1].pages[0]) == transcribe.CHUNK_CHARS
        assert chunks[1].cut_pages == (2,)
        assert chunks[0].cut_pages == ()


class TestTheRowsPrompt:
    def test_the_page_text_is_inside_the_fence_and_nowhere_else(self):
        pages = sf.card_statement_pages()
        prompt = transcribe.rows_prompt(_chunk(pages))
        inside, outside = fenced_part(prompt)
        for row in sf.card_statement_rows():
            assert row.description in inside
            assert row.description not in outside
        assert "Account ending in 4821" in inside
        assert "4821" not in outside
        assert "pages 1 to 2" in outside

    def test_the_sign_rule_is_stated_for_a_card(self):
        prompt = transcribe.rows_prompt(_chunk(sf.card_statement_pages()))
        _inside, outside = fenced_part(prompt)
        assert "amount_text" in outside
        assert "purchase" in outside and "payment" in outside


class TestReadingTheRowsReply:
    def test_rows_and_summary_are_read(self):
        chunk = _chunk(sf.card_statement_pages())
        reply = transcribe.parse_rows_reply(
            _reply_for(sf.card_statement_rows()), chunk,
        )
        assert [row.amount for row in reply.rows] == [r.amount for r in sf.card_statement_rows()]
        assert reply.rows[1].amount_text == "1,021.07"
        assert reply.summary["kind"] == "card"
        assert reply.summary["opening_balance"] == sf.CARD_OPENING
        assert reply.label == "Example Bank card statement"

    def test_a_fenced_reply_after_prose_is_read(self):
        chunk = _chunk(sf.card_statement_pages())
        text = "Here you go:\n```json\n" + _reply_for(sf.card_statement_rows()) + "\n```\n"
        assert len(transcribe.parse_rows_reply(text, chunk).rows) == 5

    def test_a_summary_field_that_does_not_read_is_left_empty(self):
        chunk = _chunk(sf.card_statement_pages())
        reply = transcribe.parse_rows_reply(
            _reply_for(sf.card_statement_rows(), kind="savings", period_end="soon"), chunk,
        )
        assert reply.summary["kind"] is None
        assert reply.summary["period_end"] is None

    @pytest.mark.parametrize("change, message", [
        ({"page": 7}, "row 1: page"),
        ({"date": "11/03/2026"}, "row 1: date"),
        ({"amount": "4.50 USD"}, "row 1: amount"),
        ({"amount": "-4.505"}, "row 1: amount"),
        ({"amount_text": ""}, "row 1: amount_text"),
        ({"description": "  "}, "row 1: description"),
    ])
    def test_a_row_that_does_not_fit_the_schema_says_which(self, change, message):
        chunk = _chunk(sf.card_statement_pages())
        data = json.loads(_reply_for(sf.card_statement_rows()))
        data["rows"][0].update(change)
        with pytest.raises(transcribe.RowsReplyError) as raised:
            transcribe.parse_rows_reply(json.dumps(data), chunk)
        assert message in str(raised.value)
        assert "RIVERSIDE" not in str(raised.value)

    def test_an_answer_that_is_not_json_says_so(self):
        chunk = _chunk(sf.card_statement_pages())
        with pytest.raises(transcribe.RowsReplyError, match="not a JSON object"):
            transcribe.parse_rows_reply("I could not read this statement.", chunk)


class TestTranscribeChunk:
    def test_bad_json_is_asked_for_again_with_the_reason(self):
        chunk = _chunk(sf.card_statement_pages())
        completer = Canned("no json here", _reply_for(sf.card_statement_rows()))
        reply = transcribe.transcribe_chunk(chunk, completer)
        assert len(reply.rows) == 5
        assert "not a JSON object" in completer.prompts[1]
        assert completer.prompts[1].startswith(completer.prompts[0])

    def test_a_row_failing_the_schema_is_asked_for_again(self):
        chunk = _chunk(sf.card_statement_pages())
        data = json.loads(_reply_for(sf.card_statement_rows()))
        data["rows"][2]["page"] = 9
        completer = Canned(json.dumps(data), _reply_for(sf.card_statement_rows()))
        transcribe.transcribe_chunk(chunk, completer)
        _inside, outside = fenced_part(completer.prompts[1])
        assert "row 3: page" in outside
        assert "PAYMENT" not in outside

    def test_two_bad_answers_fail_naming_the_pages(self):
        chunk = _chunk(sf.card_statement_pages())
        with pytest.raises(ConversionError) as raised:
            transcribe.transcribe_chunk(chunk, Canned("nope", "still nope"))
        assert str(raised.value) == "Could not read the transactions on pages 1 to 2"
        assert raised.value.reason == "pdf_rows"

    def test_no_answer_twice_says_the_model_did_not_answer(self):
        chunk = _chunk(sf.card_statement_pages())
        with pytest.raises(ConversionError, match=transcribe.MODEL_NO_ANSWER):
            transcribe.transcribe_chunk(chunk, Canned(None, RuntimeError("boom")))


class TestGrounding:
    def test_rows_whose_amounts_are_on_their_page_are_kept(self):
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(
            _replies(pages, _reply_for(sf.card_statement_rows())), pages, known_accounts=[],
        )
        assert [row.amount for row in result.rows] == [r.amount for r in sf.card_statement_rows()]
        assert result.checks["ungrounded"] == []
        assert result.method == "pdf"
        assert result.rows[0].description == "RIVERSIDE COFFEE 123"
        assert result.rows[0].payee == "RIVERSIDE COFFEE 123"

    def test_the_amount_text_matches_with_or_without_thousands_separators(self):
        rows = sf.card_statement_rows()
        rows[1].printed = "1021.07"  # the page prints 1,021.07
        pages = sf.card_statement_pages()
        plain_page = pages[0].replace("1,021.07", "1021.07")
        grouped = sf.card_statement_rows()  # amount_text 1,021.07 on a page printing 1021.07
        kept = transcribe.check_rows(
            _replies(pages, _reply_for(rows)), pages, known_accounts=[],
        )
        assert len(kept.rows) == 5
        plain_pages = [plain_page, pages[1]]
        kept = transcribe.check_rows(
            _replies(plain_pages, _reply_for(grouped)), plain_pages, known_accounts=[],
        )
        assert len(kept.rows) == 5

    def test_an_amount_not_on_its_page_is_reported_and_left_out(self):
        rows = sf.card_statement_rows()
        rows[3].amount, rows[3].printed = Decimal("-84.10"), "84.10"
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(_replies(pages, _reply_for(rows)), pages, known_accounts=[])
        assert len(result.rows) == 4
        assert result.checks["ungrounded"] == [
            {"page": 2, "message": "Amount not found on the page"},
        ]
        assert "84.10" not in json.dumps(result.checks)

    def test_an_amount_printed_on_another_page_is_not_grounded(self):
        rows = sf.card_statement_rows()
        rows[0].page = 2  # 4.50 is printed on page 1 only
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(_replies(pages, _reply_for(rows)), pages, known_accounts=[])
        assert result.checks["ungrounded"] == [{"page": 2, "message": "Amount not found on the page"}]

    def test_a_figure_inside_a_longer_number_does_not_ground(self):
        rows = sf.card_statement_rows()
        rows[0].amount, rows[0].printed = Decimal("-1.07"), "1.07"  # only in 1,021.07
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(_replies(pages, _reply_for(rows)), pages, known_accounts=[])
        assert len(result.rows) == 4

    def test_an_amount_differing_from_its_printed_text_is_reported(self):
        rows = sf.card_statement_rows()
        rows[0].amount = Decimal("-45.00")  # printed 4.50
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(_replies(pages, _reply_for(rows)), pages, known_accounts=[])
        assert result.checks["ungrounded"] == [
            {"page": 1, "message": "The amount does not match the printed figure"},
        ]

    def test_a_description_not_on_the_page_is_kept_with_a_warning(self):
        rows = sf.card_statement_rows()
        rows[0].description = "MOUNTAIN TEA HOUSE"
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(_replies(pages, _reply_for(rows)), pages, known_accounts=[])
        assert len(result.rows) == 5
        assert any("1 row's description" in w for w in result.checks["warnings"])
        assert "MOUNTAIN" not in json.dumps(result.checks)

    def test_a_cut_page_is_named_in_a_warning(self):
        long_page = sf.card_statement_pages()[0] + "filler line\n" * 3000
        pages = [long_page]
        chunk = transcribe.chunk_pages(pages)[0]
        rows = [r for r in sf.card_statement_rows() if r.page == 1]
        reply = transcribe.parse_rows_reply(_reply_for(rows), chunk)
        result = transcribe.check_rows([reply], pages, known_accounts=[])
        assert any("Page 1" in w and "first" in w for w in result.checks["warnings"])


class TestReconciliation:
    def _check(self, pages, rows, summary):
        replies = _replies(pages, sf.rows_reply(rows, summary=summary))
        return transcribe.check_rows(replies, pages, known_accounts=[]).checks

    def test_a_card_statement_reconciles(self):
        checks = self._check(sf.card_statement_pages(), sf.card_statement_rows(), sf.card_summary())
        assert checks["reconciliation"] == {
            "state": "reconciled", "opening": "1200.00", "closing": format(sf.CARD_CLOSING, "f"),
            "difference": "0.00", "kind": "card",
        }

    def test_a_bank_statement_reconciles(self):
        checks = self._check(sf.bank_statement_pages(), sf.bank_statement_rows(), sf.bank_summary())
        assert checks["reconciliation"]["state"] == "reconciled"
        assert checks["reconciliation"]["kind"] == "bank"

    def test_a_missing_row_is_a_mismatch_with_the_difference(self):
        rows = sf.card_statement_rows()
        del rows[0]  # the 4.50 coffee
        checks = self._check(sf.card_statement_pages(), rows, sf.card_summary())
        assert checks["reconciliation"]["state"] == "mismatch"
        assert checks["reconciliation"]["difference"] == "-4.50"

    def test_the_wrong_kind_is_a_mismatch(self):
        checks = self._check(
            sf.card_statement_pages(), sf.card_statement_rows(), sf.card_summary(kind="bank"),
        )
        assert checks["reconciliation"]["state"] == "mismatch"

    def test_a_missing_balance_is_unavailable(self):
        checks = self._check(
            sf.card_statement_pages(), sf.card_statement_rows(),
            sf.card_summary(opening_balance=None),
        )
        assert checks["reconciliation"]["state"] == "unavailable"

    def test_a_balance_not_printed_anywhere_is_unavailable(self):
        checks = self._check(
            sf.card_statement_pages(), sf.card_statement_rows(),
            sf.card_summary(closing_balance="999.99"),
        )
        assert checks["reconciliation"]["state"] == "unavailable"

    def test_the_balances_may_come_from_another_chunk(self):
        pages = sf.card_statement_pages()
        first = [r for r in sf.card_statement_rows() if r.page == 1]
        second = [r for r in sf.card_statement_rows() if r.page == 2]
        chunks = [
            transcribe.chunk_pages(pages[:1])[0],
            transcribe.Chunk(first_page=2, pages=(pages[1],)),
        ]
        replies = [
            transcribe.parse_rows_reply(sf.rows_reply(first, summary=sf.card_summary()), chunks[0]),
            transcribe.parse_rows_reply(sf.rows_reply(second, summary=None, label=None), chunks[1]),
        ]
        checks = transcribe.check_rows(replies, pages, known_accounts=[]).checks
        assert checks["reconciliation"]["state"] == "reconciled"


class TestPeriodAndHint:
    def test_rows_outside_the_period_are_counted_and_kept(self):
        rows = sf.card_statement_rows()
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(
            _replies(pages, _reply_for(rows, period_start="2026-11-04")), pages, known_accounts=[],
        )
        assert len(result.rows) == 5
        assert result.checks["outside_period"] == 1
        assert result.checks["period"] == {"start": "2026-11-04", "end": "2026-11-30"}
        assert any("outside the statement period" in w for w in result.checks["warnings"])

    def test_the_hint_is_the_institution_and_last_four(self):
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(
            _replies(pages, _reply_for(sf.card_statement_rows())), pages, known_accounts=[],
        )
        assert result.account_hint == "Example Bank …4821"
        assert result.accounts_in_file is False
        assert result.label == "Example Bank card statement"

    def test_an_existing_account_ending_in_the_same_digits_is_the_hint(self):
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(
            _replies(pages, _reply_for(sf.card_statement_rows())), pages,
            known_accounts=["Example Checking 0042", "Rewards card 4821"],
        )
        assert result.account_hint == "Rewards card 4821"

    @pytest.mark.parametrize("summary, hint", [
        ({"account_last4": None}, "Example Bank"),
        ({"institution": None}, "…4821"),
        ({"institution": None, "account_last4": "ending 4821"}, "…4821"),
        ({"institution": None, "account_last4": None}, ""),
    ])
    def test_the_hint_with_half_the_facts(self, summary, hint):
        pages = sf.card_statement_pages()
        result = transcribe.check_rows(
            _replies(pages, _reply_for(sf.card_statement_rows(), **summary)), pages,
            known_accounts=[],
        )
        assert result.account_hint == hint


class TestConvertAPdf:
    @pytest.fixture
    def pages(self, monkeypatch):
        calls = []

        def page_texts(path, *, max_pages):
            calls.append({"path": path, "bytes": path.read_bytes(), "max_pages": max_pages})
            return sf.card_statement_pages()

        monkeypatch.setattr(convert.pdf_text, "page_texts", page_texts)
        return calls

    def _settings(self, tmp_path, **kwargs):
        staging = tmp_path / ".money-convert"
        staging.mkdir(mode=0o700)
        return convert.PdfSettings(staging=staging, **kwargs)

    def test_a_pdf_converts_through_its_page_texts(self, tmp_path, pages):
        settings = self._settings(tmp_path, max_pages=12, known_accounts=("Rewards card 4821",))
        completer = Canned(_reply_for(sf.card_statement_rows()))
        result = convert.convert_with_model(b"%PDF-1.7 statement", convert.PDF, completer, pdf=settings)
        assert result.method == "pdf"
        assert len(result.rows) == 5
        assert result.checks["pages"] == 2
        assert result.checks["reconciliation"]["state"] == "reconciled"
        assert result.account_hint == "Rewards card 4821"
        (call,) = pages
        assert call["path"].parent == settings.staging
        assert call["bytes"] == b"%PDF-1.7 statement"
        assert call["max_pages"] == 12
        assert list(settings.staging.iterdir()) == []

    def test_the_staged_file_is_removed_when_the_conversion_fails(self, tmp_path, pages):
        settings = self._settings(tmp_path)
        with pytest.raises(ConversionError):
            convert.convert_with_model(b"%PDF-1.7", convert.PDF, Canned(None, None), pdf=settings)
        assert list(settings.staging.iterdir()) == []

    def test_every_row_ungrounded_fails_plainly(self, tmp_path, pages):
        rows = sf.card_statement_rows()
        for row in rows:
            row.printed, row.amount = "777.77", Decimal("-777.77")
        with pytest.raises(ConversionError) as raised:
            convert.convert_with_model(
                b"%PDF-1.7", convert.PDF, Canned(_reply_for(rows)), pdf=self._settings(tmp_path),
            )
        assert raised.value.reason == "pdf_ungrounded"

    def test_a_pdf_with_no_settings_is_a_caller_error(self):
        with pytest.raises(ValueError):
            convert.convert_with_model(b"%PDF-1.7", convert.PDF, Canned())
