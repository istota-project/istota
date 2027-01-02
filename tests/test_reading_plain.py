"""A letter's plain text part as HTML (`reading/plain.py`)."""

import time

import pytest

from istota.reading.clean import MAX_INPUT_CHARS
from istota.reading.profiles import LETTER, NEWSLETTER
from istota.reading.render import Body, Options, render


def _letter(plain, *, subject="Re: Harbour", **body):
    return render(Body(None, plain, **body), Options(LETTER, subject=subject))


def _html(plain, **body):
    return _letter(plain, **body).html


def test_a_blank_line_makes_a_paragraph_and_a_single_break_stays():
    assert _html("\r\nOne <b>\r\ntwo & more  \r\n\r\n \r\nThree\r\n") == (
        "<p>One &lt;b&gt;<br>two &amp; more</p><p>Three</p>")


class TestFlowed:
    def test_lines_are_joined_as_rfc_3676_says(self):
        plain = (
            "The boat \nleaves at \nnine.\n From here.\n> Shall we \n> meet?\n>> Where \n> At the pier.\n"
            "Good.\nBye "
        )
        assert _html(plain, plain_flowed=True) == (
            "<p>The boat leaves at nine.<br>From here.</p>"
            "<blockquote><p>Shall we meet?</p><blockquote><p>Where</p></blockquote>"
            "<p>At the pier.</p></blockquote><p>Good.<br>Bye</p>"
        )
        assert "boat<br>leaves" in _html(plain)

    def test_delsp_takes_the_space_that_wrapped_the_line(self):
        plain = "海が \n見える"
        assert _html(plain, plain_flowed=True, plain_delsp=True) == "<p>海が見える</p>"
        assert _html(plain, plain_flowed=True) == "<p>海が 見える</p>"

    def test_a_mark_after_the_padding_is_a_character(self):
        assert _html(" > 5\n> > 6\nx", plain_flowed=True) == "<p>&gt; 5</p><blockquote><p>&gt; 6</p></blockquote><p>x</p>"

    def test_a_signature_is_never_joined(self):
        mail = _letter("See \n-- \nJeanne\n\n> old", plain_flowed=True)
        assert (mail.html, mail.quoted_html) == ("<p>See<br>--<br>Jeanne</p>", "<blockquote><p>old</p></blockquote>")


class TestQuotes:
    def test_marks_are_nested_quotes(self):
        assert _html("> a\n> > b\n>>c\nd") == (
            "<blockquote><p>a</p><blockquote><p>b<br>c</p></blockquote></blockquote><p>d</p>")

    def test_deeper_than_six_stays_at_six(self):
        html = _html(">" * 9 + " a\n" + ">" * 6 + " b\nc")
        assert html == "<blockquote>" * 6 + "<p>a<br>b</p>" + "</blockquote>" * 6 + "<p>c</p>"

    @pytest.mark.parametrize("plain, above, quoted", [
        ("new\n\nOn 5 Jan, Tomas\n<t@x.test> wrote:\n\n> old\n>\n> more\n\n", "<p>new</p>",
         "<p>On 5 Jan, Tomas<br>&lt;t@x.test&gt; wrote:</p><blockquote><p>old</p><p>more</p></blockquote>"),
        ("new\n\n> old", "<p>new</p>", "<blockquote><p>old</p></blockquote>"),
        ("new\n> old\n-- \nJeanne", "<p>new<br>--<br>Jeanne</p>",
         "<blockquote><p>old</p></blockquote>"),
        ("new\n-- \nJeanne\n\nIl 5 gennaio Gina ha scritto:\n> old", "<p>new<br>--<br>Jeanne</p>",
         "<p>Il 5 gennaio Gina ha scritto:</p><blockquote><p>old</p></blockquote>"),
        ("> q\nanswer\n> rest", "<blockquote><p>q</p></blockquote><p>answer</p>",
         "<blockquote><p>rest</p></blockquote>"),
        ("new\n\n-----Original Message-----\nFrom: Tomas\nSent: Monday\n\nold", "<p>new</p>",
         "<p>-----Original Message-----<br>From: Tomas<br>Sent: Monday</p><p>old</p>"),
        ("new\n\n________________________________\nFrom: Tomas\nSent: Monday\n\nold", "<p>new</p>",
         "<p>________________________________<br>From: Tomas<br>Sent: Monday</p><p>old</p>"),
        ("new\n\nFrom: Tomas\nDate: Monday\n\nold", "<p>new</p>",
         "<p>From: Tomas<br>Date: Monday</p><p>old</p>"),
        ("new\n\n------- Original Message -------\nOn 5 Jan, Tomas wrote:\n\n> old", "<p>new</p>",
         "<p>------- Original Message -------<br>On 5 Jan, Tomas wrote:</p><blockquote><p>old</p></blockquote>"),
    ])
    def test_the_trailing_history_is_folded(self, plain, above, quoted):
        mail = _letter(plain)
        assert (mail.html, mail.quoted_html) == (above, quoted)
        # A forward with Outlook has the same header, and only the subject tells.
        assert _letter(plain, subject="FW: Harbour").quoted_html == ""

    @pytest.mark.parametrize("plain", [
        "> old", "On 5 Jan, Tomas wrote:\n> old", "-- \nJeanne\n> old",
        "new\nOn 5 Jan, Tomas wrote:\n> old\nanswer",
        "new\n\n-----Original Message-----\n> old\nanswer",
        "new\n\nFrom: Tomas\nSent: Monday\n> old\n\nanswer",
        # No marks, so where the history ends is not known.
        "new\n\nOn 5 Jan, Tomas wrote:\nold",
        "new\n\n---------- Forwarded message ---------\nFrom: Tomas\nDate: Monday\n\nold",
        "new\n\n> ---------- Forwarded message ---------\n> old",
        "new\n\n____________________\nharbour mailing list\nold",
    ])
    def test_what_may_be_the_message_is_not(self, plain):
        mail = _letter(plain)
        assert mail.quoted_html == ""
        assert all(word in mail.html for word in ("old", "answer", "new", "Jeanne") if word in plain)


class TestLinks:
    @pytest.mark.parametrize("text, url, rest", [
        ("https://x.test/a?b=1&c=2", "https://x.test/a?b=1&amp;c=2", ""),
        ("https://x.test/a.", "https://x.test/a", "."),
        ("https://x.test/a).", "https://x.test/a", ")."),
        ("https://x.test/Tide_(sea))", "https://x.test/Tide_(sea)", ")"),
        ("HTTP://x.test/a]*", "HTTP://x.test/a", "]*"),
        ("https://x.test/a>", "https://x.test/a", "&gt;"),
    ])
    def test_an_address_is_a_link(self, text, url, rest):
        assert _html(f"(see {text}") == f'<p>(see <a href="{url}">{url}</a>{rest}</p>'

    def test_it_leads_past_the_tracking(self):
        sent = "https://click.example.net/c?url=https%3A%2F%2Fx.test%2Fa%3Futm_source%3Dm"
        assert _html(sent) == f'<p><a href="https://x.test/a">{sent}</a></p>'

    @pytest.mark.parametrize("text", ["xhttps://x.test/a", "https://", "javascript:alert(1)", "ftp://x.test/a"])
    def test_anything_else_is_text(self, text):
        assert _html(text) == f"<p>{text}</p>"


class TestAlignedText:
    TABLE = "Port      High\nDover     04:10\nCalais    04:40"

    def test_columns_keep_their_spaces(self):
        html = _html(f"Hi,\n\n{self.TABLE}\n\nhttps://x.test/a\n\n\n> old   old\n\nbye")
        assert html == (
            f'<pre>Hi,\n\n{self.TABLE}\n\n<a href="https://x.test/a">https://x.test/a</a></pre>'
            "<blockquote><p>old   old</p></blockquote><pre>bye</pre>"
        )

    @pytest.mark.parametrize("plain", [
        "a   b\nc   d\ne  f", "a   b\n\nc   d\ne   f", "a   \nb   \nc   ", "   a\n   b\n   c",
        "> a   b\n> c   d\n> e   f\nx",
    ])
    def test_other_text_does_not(self, plain):
        assert "<pre>" not in _html(plain)


def test_a_newsletters_plain_part_is_as_it_was():
    plain = "See https://x.test/a\n> old"
    assert render(Body(None, plain, plain_flowed=True), Options(NEWSLETTER)).html == (
        "<p>See https://x.test/a<br>&gt; old</p>")


@pytest.mark.parametrize("piece", [
    "\n", "> a\n>> b\n", "a \n", "https://x.test/ ", "https://" + ")" * 3000 + " ",
    "From: a\nSent: b\n> c\n", "________\n",
], ids=lambda piece: piece[:12])
def test_time_grows_with_the_size_only(piece):
    plain = piece * (MAX_INPUT_CHARS // len(piece))
    started = time.monotonic()
    _letter(plain, plain_flowed=True)
    # A few seconds alone; the rest is room for a busy machine.
    assert time.monotonic() - started < 20
