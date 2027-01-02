"""The text view: a body as one column of words (`reading/text_view.py`)."""

import time
from pathlib import Path

import pytest

from istota.reading.profiles import LETTER, NEWSLETTER, POST
from istota.reading.render import Body, Options, render

MAILS = Path(__file__).parent / "fixtures/mail_html"


def _text(html, profile=LETTER, plain=None):
    return render(Body(html, plain), Options(profile, view="text")).html


class TestLines:
    def test_a_gmail_mail_of_div_lines_keeps_them(self):
        html = (
            '<div dir="ltr">Hi,<div><br></div><div>The boat <b>leaves</b> at nine.</div>'
            "<div>Bring a coat.</div><div>Jeanne</div></div>"
        )
        assert _text(html) == (
            '<p dir="ltr">Hi,</p><p dir="ltr">The boat leaves at nine.<br>Bring a coat.<br>Jeanne</p>'
        )

    @pytest.mark.parametrize("html, expected", [
        ("Hi,<div>one</div><div>two<br></div><div>three</div>", "<p>Hi,<br>one<br>two<br>three</p>"),
        ("<div>one<br><br></div><div>two</div>", "<p>one</p><p>two</p>"),
        # Two groups of lines, such as a mail and its signature.
        ("<div>one</div><div><div>Jeanne</div><div>Office</div></div><div>two</div>",
         "<p>one</p><p>Jeanne<br>Office</p><p>two</p>"),
        ('<div dir="rtl">one</div><div>two</div>', '<p dir="rtl">one</p><p>two</p>'),
        ("<div>one</div><p>two</p><div>three</div>", "<p>one</p><p>two</p><p>three</p>"),
    ])
    def test_lines_are_one_paragraph_up_to_a_blank_one(self, html, expected):
        assert _text(html) == expected

    def test_only_a_letter_is_read_as_typed_lines(self):
        assert _text("<div>one</div><div><br></div><div>two</div><div>three</div>", NEWSLETTER) == (
            "<p>one</p><p>two</p><p>three</p>")

    def test_a_newsletter_of_layout_tables_keeps_its_lines(self):
        html = (
            "<table><tr><td><table><tr><td><h1>Tides</h1></td></tr><tr><td>Low<br>at four</td></tr></table></td></tr>"
            '<tr><td><p>One</p><p>Two <a href="https://x.test/a?utm_source=m">more</a></p></td></tr></table>'
        )
        assert _text(html, NEWSLETTER) == (
            '<p>Tides</p><p>Low<br>at four</p><p>One</p><p>Two <a href="https://x.test/a">more</a></p>')

    @pytest.mark.parametrize("html, expected", [
        # A block with blocks in it goes, and the text beside them is a line.
        ("<div>a<p>b</p>c</div>", "<p>a</p><p>b</p><p>c</p>"),
        ("<h2>a</h2>b<hr>c", "<p>a</p><p>b</p><hr><p>c</p>"),
        ("<dl><dt>a</dt><dd>b</dd></dl>", "<p>a</p><p>b</p>"),
        ("<details><summary>a</summary>b</details>", "<p>a</p><p>b</p>"),
        ("<ul><li>a</li><li><p>b</p>c<ol><li>d</li></ol></li></ul>",
         "<ul><li>a</li><li>b<p>c</p><ol><li>d</li></ol></li></ul>"),
        ("<blockquote>a<div>b</div></blockquote>", "<blockquote><p>a<br>b</p></blockquote>"),
        ("<p>a<br><br>b<br></p>", "<p>a<br><br>b</p>"),
        ("<pre>\n\n a\n   <b>b</b><br>c</pre>d", "<pre>\n\n a\n   b\nc</pre><p>d</p>"),
        ("<p><i>a</i> <u>b</u> &lt;i&gt; &amp;amp;</p>", "<p>a b &lt;i&gt; &amp;amp;</p>"),
        ('<div dir="rtl">a<blockquote><p dir="ltr">b</p>c</blockquote></div>',
         '<p dir="rtl">a</p><blockquote dir="rtl"><p dir="ltr">b</p><p dir="rtl">c</p></blockquote>'),
        # A link over several blocks is one in each.
        ('<a href="https://x.test/a"><div>a</div><div>b</div></a>c',
         '<p><a href="https://x.test/a">a</a><br><a href="https://x.test/a">b</a><br>c</p>'),
    ])
    def test_each_kind_of_block(self, html, expected):
        assert _text(html) == expected

    def test_a_plain_part_and_a_folded_history_too(self):
        assert _text(None, plain="a  \nb\n\nc") == "<p>a<br>b</p><p>c</p>"
        mail = render(
            Body((MAILS / "gmail_reply.html").read_text(encoding="utf-8"), None),
            Options(LETTER, view="text"),
        )
        assert "Shall we meet" not in mail.html
        assert '<blockquote><p dir="ltr">Shall we meet at the harbour?</p>' in mail.quoted_html


class TestTables:
    def test_a_row_is_a_line(self):
        html = (
            "<table><caption>Tides</caption><thead><tr><th>Port</th><th>High</th></tr></thead>"
            '<tbody><tr><td><a href="https://x.test/d">Dover</a></td><td><b>04</b>:10</td></tr>'
            "<tr><td></td><td>none</td></tr></tbody></table>after"
        )
        assert _text(html) == (
            '<p>Tides</p><p>Port \u00b7 High<br><a href="https://x.test/d">Dover</a> \u00b7 04:10'
            "<br>none</p><p>after</p>"
        )

    def test_blocks_and_a_table_in_a_cell_stay_in_its_row(self):
        html = (
            "<table><tr><td><p>a</p><p>b</p></td><td>c<table><tr><th>d</th><td>e</td></tr></table></td></tr>"
            "<tr><td>f</td><td><ul><li>g</li></ul></td></tr></table><p>after</p>"
        )
        assert _text(html, POST) == "<p>a b \u00b7 c \u00b7 d \u00b7 e<br>f \u00b7 g</p><p>after</p>"

    def test_the_lines_of_a_cell_stay_in_its_row(self):
        html = "<table><tr><td>Port</td><td>High</td></tr><tr><td>Dover<br>Kent</td><td>4</td></tr></table>"
        assert _text(html) == "<p>Port \u00b7 High<br>Dover Kent \u00b7 4</p>"


class TestMedia:
    @pytest.mark.parametrize("alt, expected", [
        ("The pier", "<p>a [The pier]</p>"), ("<b> &quot;", '<p>a [&lt;b&gt; "]</p>'),
        ("42", "<p>a</p>"), ("", "<p>a</p>"),
    ])
    def test_a_picture_is_its_words(self, alt, expected):
        assert _text(f'<p>a <img src="https://x.test/a.jpg" alt="{alt}"></p>').replace(" </p>", "</p>") == expected

    def test_a_linked_picture_is_a_link(self):
        html = '<a href="https://x.test/a"><img src="https://x.test/a.jpg" alt="Pier"></a>'
        assert _text(html) == '<p><a href="https://x.test/a">[Pier]</a></p>'

    @pytest.mark.parametrize("video", [
        '<video src="https://x.test/a.mp4?b=1&amp;c=2" poster="https://x.test/p.jpg"><p>No video</p></video>',
        '<video><source src="https://x.test/a.mp4?b=1&amp;c=2"><source src="https://x.test/a.webm">old</video>',
    ])
    def test_a_video_is_a_link_to_its_file(self, video):
        address = "https://x.test/a.mp4?b=1&amp;c=2"
        assert _text(f"<p>a</p>{video}<p>b</p>", POST) == (
            f'<p>a</p><p><a href="{address}">{address}</a></p><p>b</p>')

    def test_a_picture_with_sources_is_one_picture(self):
        html = '<picture><source srcset="https://x.test/a.webp"><img src="https://x.test/a.jpg" alt="Pier"></picture>'
        assert _text(html, POST) == "<p>[Pier]</p>"


@pytest.mark.parametrize("html", [
    "<p>a" + "<br>" * 49_000 + "b</p>", "<table>" + "<tr><td>a</td><td>b</td></tr>" * 16_000 + "</table>",
    "<div>" * 190 + "<a href='https://x.test/a'>" + "<div>a</div>" * 40_000, '<img alt="a">' * 49_000,
    "&nbsp;" * 300_000 + "a",
], ids=range(5))
def test_time_grows_with_the_size_only(html):
    started = time.monotonic()
    _text(html, POST)
    assert time.monotonic() - started < 20
