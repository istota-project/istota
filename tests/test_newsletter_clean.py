"""Cleaning a newsletter's mail body before it is sanitized (`feeds/newsletters/clean.py`)."""

import ast
import time
from pathlib import Path

import pytest

from istota.feeds.newsletters import clean
from istota.feeds.newsletters.clean import clean_newsletter
from istota.feeds.poller import body_fields
from istota.lib.mail_links import strip_tracking_params

SRC = Path(__file__).resolve().parent.parent / "src" / "istota"
READER = "reader@example.com"


def _html(html, plain="", **kwargs):
    return clean_newsletter(html, plain, own_address=READER, **kwargs).html


def _stored(html, plain="", **kwargs):
    """The body as the reader gets it, after the steps an RSS body takes."""
    return body_fields(_html(html, plain, **kwargs))


ISSUE = """<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" "x.dtd">
<html><head><title>Harbour Notes</title><style>td { color: red }</style></head>
<body style="margin:0">
<!--[if mso]><table><tr><td>For Outlook</td></tr></table><![endif]-->
<div style="display:none;max-height:0px;overflow:hidden">Boats, tides and a lost key &zwnj;&nbsp;&zwnj;&nbsp;</div>
<table role="presentation" width="100%"><tbody><tr><td align="center">
  <table width="600"><tbody>
    <tr><td>Trouble reading? <a href="https://click.example.net/x9">View this email in your browser</a></td></tr>
    <tr><td style="font-size:0px;padding:20px"><div style="font-size:15px">
      <h1>The tide table</h1>
      <p>Barbarella Kane walked the pier for a week, and wrote down what
      the water did. <a href="https://click.example.net/c?url=https%3A%2F%2Fexample.com%2Ftides%3Futm_source%3Dmail%26page%3D2">Read her notes</a> before the next spring tide.</p>
      <img src="https://example.com/pier.jpg" width="560" alt="The pier">
      <table><tr><th>Day</th><th>High</th></tr><tr><td>Monday</td><td>04:10</td></tr></table>
    </div></td></tr>
    <tr><td>&nbsp;</td></tr>
    <tr><td><p>Sent to reader@example.com by Harbour Notes, 1 Pier Road. <a href="https://click.example.net/u7">Unsubscribe</a></p></td></tr>
  </tbody></table>
</td></tr></tbody></table>
<img src="https://click.example.net/p/33" width="1" height="1">
</body></html>"""


class TestAnIssue:
    def test_what_is_left_is_the_article(self):
        cleaned = clean_newsletter(ISSUE, "", own_address=READER)
        body = body_fields(cleaned.html)
        assert body.content_text == (
            "The tide table Barbarella Kane walked the pier for a week, and wrote down what "
            "the water did. Read her notes before the next spring tide. Day High Monday 04:10"
        )
        assert 'href="https://example.com/tides?page=2"' in body.content_html
        assert body.image_urls == ["https://example.com/pier.jpg"]
        assert cleaned.web_url == "https://click.example.net/x9"

    def test_the_uncleaned_text_keeps_what_the_cleaning_took(self):
        text = clean_newsletter(ISSUE, "Plain  part\nhere", own_address=READER).text
        assert "Boats, tides and a lost key" in text
        assert "Sent to reader@example.com by Harbour Notes, 1 Pier Road. Unsubscribe" in text
        assert text.endswith("Plain part here")
        assert "color" not in text and "Outlook" not in text


class TestHidden:
    @pytest.mark.parametrize("attribute", [
        'style="display:none"', 'style="DISPLAY : NONE !important; color:red"',
        'style="visibility:hidden"', 'style="max-height:0"', 'style="max-height:0px"',
        'style="opacity:0"', 'style="opacity:0.0"', 'style="mso-hide:all"',
        'style="font-size:0"', 'style="font-size:0px"', "hidden", 'hidden=""',
    ])
    def test_hidden_text_is_removed(self, attribute):
        out = _html(f"<div {attribute}>preview <b>text</b></div><p>shown</p>")
        assert out == "<p>shown</p>"

    @pytest.mark.parametrize("style", [
        "display:block", "max-height:100px", "opacity:0.9", "font-size:10px", "opacity:",
    ])
    def test_shown_text_stays(self, style):
        assert "words" in _html(f'<div style="{style}">words</div>')

    def test_a_cell_of_font_size_zero_keeps_what_is_sized_in_it(self):
        """How common mail builders close the gaps between columns."""
        out = _html(
            '<table><tr><td style="font-size:0">gap'
            '<div style="font-size:100%">still none</div>'
            '<div style="font-size:16px">shown <b>too</b></div>'
            '<img src="https://example.com/a.jpg"></td></tr></table>'
        )
        assert "shown <b>too</b>" in out and "a.jpg" in out
        assert "gap" not in out and "still none" not in out

    def test_of_two_style_attributes_the_first_counts(self):
        assert _html('<p style="display:none" style="">a</p><p>b</p>') == "<p>b</p>"


class TestPixels:
    @pytest.mark.parametrize("attributes", [
        'src="https://example.com/a.gif" width="1"',
        'src="https://example.com/a.gif" height="1px" width="600"',
        'src="https://example.com/a.gif" width="32"',
        'src="https://example.com/a.gif" style="width:1px;height:1px"',
        'src="https://example.com/a.gif" style="height: 0"',
        'src="https://example.com/wf/open?upn=abc"',
        'src="https://example.com/track/open.php?u=1"',
        'src="https://example.com/open?token=abc"',
        'src="https://example.com/e/o/abcdef"',
        'src="https://example.com/images/spacer.gif"',
        'src=""', 'alt="no source"',
    ])
    def test_a_pixel_is_removed(self, attributes):
        assert _html(f"<p>words</p><img {attributes}>") == "<p>words</p>"

    @pytest.mark.parametrize("attributes", [
        'src="https://example.com/a.jpg"',
        'src="https://example.com/a.jpg" width="33" height="200"',
        'src="https://example.com/a.jpg" width="20%" style="width:100%;height:auto"',
        'src="https://example.com/open-water.jpg"',
        'src="https://example.com/open/harbour.jpg"',
        'src="https://example.com/photo/o.jpg"',
    ])
    def test_a_picture_stays(self, attributes):
        assert "<img" in _html(f"<p>words</p><img {attributes}>")


class TestLinks:
    def test_a_redirect_is_unwrapped_and_tracking_dropped(self):
        out = _html(
            '<p><a href="https://click.example.net/?u=https%3A%2F%2Fexample.com%2Fa%3Futm_medium%3Demail%26id%3D7%26mc_eid%3Dabc">a</a></p>'
        )
        assert out == '<p><a href="https://example.com/a?id=7">a</a></p>'

    @pytest.mark.parametrize("link", [
        '<a href="https://click.example.net/1">Unsubscribe</a>',
        '<a href="https://click.example.net/1"> Unsubscribe » </a>',
        '<a href="https://example.com/unsubscribe/1">here</a>',
        '<a href="mailto:leave@example.com?subject=unsubscribe">here</a>',
        '<a href="https://example.com/preferences">Settings</a>',
        '<a href="https://click.example.net/1">Update your preferences</a>',
        '<a href="https://click.example.net/1">View in browser</a>',
        '<a href="https://www.facebook.com/sharer/sharer.php?u=https://example.com"><img src="https://example.com/fb.png" alt="f"></a>',
        '<a href="https://click.example.net/1"><img src="https://example.com/b.png" alt="Unsubscribe"></a>',
    ])
    def test_chrome_goes_with_the_short_block_around_it(self, link):
        assert _html(f"<p>Article</p><p>Not for you? {link}.</p>") == "<p>Article</p>"

    def test_a_long_block_loses_the_link_and_stays(self):
        words = "The harbour office answers letters on the first Tuesday of the month, and closes in winter."
        out = _html(f'<p>{words} <a href="https://click.example.net/1">Unsubscribe</a></p>')
        assert words in out and "nsubscribe" not in out

    def test_in_a_long_block_a_link_known_by_its_address_keeps_its_words(self):
        words = "The harbour office answers letters on the first Tuesday of the month, and closes in winter."
        out = _html(f'<p>{words} See <a href="https://example.com/why-people-unsubscribe">this essay</a> too.</p>')
        assert out == f"<p>{words} See this essay too.</p>"

    def test_the_limit_is_80_characters_of_other_text(self):
        link = '<a href="https://click.example.net/1">Unsubscribe</a>'
        assert _html(f"<p>x</p><p>{'a' * 80}{link}</p>") == "<p>x</p>"
        assert "a" * 81 in _html(f"<p>x</p><p>{'a' * 81}{link}</p>")

    def test_only_the_nearest_block_goes(self):
        out = _html(
            '<div>Short<div><a href="https://click.example.net/1">Unsubscribe</a></div></div>'
        )
        assert out == "<div>Short</div>"

    def test_a_block_with_a_picture_stays(self):
        out = _html(
            '<td><img src="https://example.com/hero.jpg">'
            '<a href="https://click.example.net/1">View in browser</a></td>'
        )
        assert "hero.jpg" in out and "browser" not in out

    def test_a_link_nobody_closed_does_not_take_the_issue(self):
        out = _html(
            '<div><a href="https://example.com/unsubscribe">Unsubscribe <p>First.</p>'
            + "<p>Another paragraph of the issue.</p>" * 5 + "</div>"
        )
        assert "First." in out and out.count("Another") == 5
        assert "href" not in out

    def test_a_link_to_the_reader_is_not_a_link(self):
        out = _html(f'<p>Dear <a href="mailto:{READER}">you</a>, hello</p>')
        assert out == "<p>Dear you, hello</p>"

    def test_an_ampersand_in_an_address_is_not_a_reference(self):
        out = _html('<p><a href="https://example.com/?a=1&copy=2&reg=3">a</a></p>')
        assert out == '<p><a href="https://example.com/?a=1&amp;copy=2&amp;reg=3">a</a></p>'

    def test_params_that_are_kept_are_kept_as_written(self):
        url = "https://example.com/a?q=a%20b+c&sig=%2f%2F&utm_source=x&empty=&flag#part?utm_x=1"
        assert strip_tracking_params(url) == (
            "https://example.com/a?q=a%20b+c&sig=%2f%2F&empty=&flag#part?utm_x=1"
        )

    def test_an_address_with_only_tracking_params_loses_its_question_mark(self):
        assert strip_tracking_params("https://example.com/a?utm_source=x&UTM_Term=y") == (
            "https://example.com/a"
        )


class TestWebVersion:
    @pytest.mark.parametrize("label", [
        "View in browser", "View this email in your browser", "view it in your browser",
        "View online", "Read online", "Read Online »", "Open in browser", "Web version",
        "View web version", "View as a web page", "View as webpage", "Read on the web",
        "Trouble reading this? View it in your browser", "Click here to view online",
    ])
    def test_from_the_label(self, label):
        html = f'<p>words of the issue</p><p><a href="https://example.com/p/1?utm_source=m">{label}</a></p>'
        cleaned = clean_newsletter(html, "", own_address=READER)
        assert cleaned.web_url == "https://example.com/p/1"
        assert cleaned.html == "<p>words of the issue</p>"

    @pytest.mark.parametrize("label", [
        "Read the full story", "Online", "View the pictures", "The browser wars",
        "Read our post on the website redesign", "How to view the web",
    ])
    def test_not_from_another_link(self, label):
        html = f'<p><a href="https://example.com/p/1">{label}</a></p>'
        cleaned = clean_newsletter(html, "", own_address=READER)
        assert cleaned.web_url is None
        assert label in cleaned.html

    def test_the_first_one_counts_and_must_be_a_web_address(self):
        html = (
            '<p>words</p><a href="mailto:a@example.com">View online</a>'
            '<a href="https://example.com/1">View online</a>'
            '<a href="https://example.com/2">View online</a>'
        )
        assert clean_newsletter(html, "", own_address=READER).web_url == "https://example.com/1"

    def test_list_post_comes_first(self):
        html = '<p>words</p><a href="https://example.com/1">View online</a>'
        post = "<mailto:post@example.com>, <https://example.com/p/tides?utm_source=x>"
        cleaned = clean_newsletter(html, "", own_address=READER, list_post=post)
        assert cleaned.web_url == "https://example.com/p/tides"

    @pytest.mark.parametrize("post", [None, "", "NO", "<mailto:post@example.com>", "<javascript:x>"])
    def test_a_list_post_that_is_no_web_address(self, post):
        html = '<p>words</p><a href="https://example.com/1">View online</a>'
        cleaned = clean_newsletter(html, "", own_address=READER, list_post=post)
        assert cleaned.web_url == "https://example.com/1"


class TestTables:
    def test_layout_becomes_blocks(self):
        out = _html(
            "<table><tbody><tr><td><p>one</p></td><td><p>two</p></td></tr>"
            "<tr><td><p>three</p></td><td><p>four</p></td></tr></tbody></table>"
        )
        assert out == (
            "<div><div><div><p>one</p></div><div><p>two</p></div></div>"
            "<div><div><p>three</p></div><div><p>four</p></div></div></div>"
        )

    @pytest.mark.parametrize("table", [
        "<table><tr><th>a</th></tr><tr><td><p>b</p></td></tr></table>",
        "<table><caption>c</caption><tr><td>b</td></tr></table>",
        "<table><tbody><tr><td>a</td><td><b>b</b></td></tr><tr><td>c</td><td>d</td></tr></tbody></table>",
    ])
    def test_a_data_table_is_kept(self, table):
        assert _html(table) == table

    @pytest.mark.parametrize("table", [
        "<table><tr><td>a</td><td>b</td></tr></table>",
        "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>",
        "<table><tr><td>a</td><td>b</td></tr><tr hidden><td>c</td><td>d</td></tr></table>",
    ])
    def test_one_row_or_one_column_is_layout(self, table):
        assert "<table" not in _html(table) and "<td" not in _html(table)

    def test_a_data_table_inside_layout(self):
        data = "<table><tr><th>a</th></tr><tr><td>b</td></tr></table>"
        assert _html(f"<table><tr><td>{data}</td></tr></table>") == (
            f"<div><div><div>{data}</div></div></div>"
        )

    def test_an_empty_cell_of_data_keeps_its_place(self):
        out = _html(
            "<table><tr><th>a</th><th>b</th></tr><tr><td></td><td>1</td></tr>"
            '<tr><td><a href="https://click.example.net/1">Unsubscribe</a></td><td>2</td></tr></table>'
        )
        assert out.count("<td></td>") == 2


class TestOwnAddress:
    def test_removed_from_text_in_any_case(self):
        assert _html("<p>For Reader@Example.com only, %72 reader%40example.com.</p>") == (
            "<p>For  only, %72 .</p>"
        )

    def test_another_address_stays(self):
        out = _html("<p>From a.reader@example.com and editor@example.com</p>")
        assert out == "<p>From a.reader@example.com and editor@example.com</p>"

    @pytest.mark.parametrize("value", [
        READER, "reader%40example.com", "READER%40example.com", "reader%2540example.com",
    ])
    def test_removed_from_link_params(self, value):
        out = _html(f'<p><a href="https://example.com/a?who={value}&amp;id=1">a</a></p>')
        assert 'href="https://example.com/a?id=1"' in out

    def test_removed_from_the_web_version_and_the_plain_part(self):
        cleaned = clean_newsletter(
            "", f"For {READER}: hello", own_address=READER,
            list_post=f"<https://example.com/p?to={READER}>",
        )
        assert cleaned.web_url == "https://example.com/p"
        assert cleaned.html == "<p>For : hello</p>"

    def test_no_address_removes_nothing(self):
        assert clean_newsletter("<p>a@example.com</p>", "", own_address="").html == "<p>a@example.com</p>"


class TestEmptyBlocks:
    def test_blocks_that_show_nothing_are_removed(self):
        out = _html(
            "<p>a</p><p></p><div><p>&nbsp;</p><br></div><ul><li>\u200b</li></ul>"
            '<p><a href="https://example.com"></a></p><blockquote><hr></blockquote>'
        )
        assert out == "<p>a</p><blockquote><hr></blockquote>"

    def test_words_around_an_empty_span_stay_apart(self):
        assert _html("<p>a<span> </span>b<i></i>c</p>") == "<p>a bc</p>"

    def test_unknown_elements_keep_their_words(self):
        assert _html("<section>a <font color=red>b</font><o:p>c</o:p></section>") == "<div>a bc</div>"

    def test_text_that_looks_like_markup_stays_text(self):
        out = _stored("<p>if a &lt;script&gt; is b &amp;amp; c</p>").content_html
        assert out == "<p>if a &lt;script&gt; is b &amp;amp; c</p>"


class TestFallback:
    PLAIN = "One <b>\r\nline\r\n\r\nTwo & more\n\n\n"
    AS_HTML = "<p>One &lt;b&gt;<br>line</p><p>Two &amp; more</p>"

    @pytest.mark.parametrize("html", [
        "", None, "  ", "<html><body><style>x</style></body></html>",
        "<p hidden>preview</p>", "<title>never closed <p>x</p>",
    ])
    def test_no_html_worth_showing(self, html):
        assert _html(html, self.PLAIN) == self.AS_HTML

    def test_too_big(self):
        html = "<p>" + "x" * clean.MAX_INPUT_CHARS + "</p>"
        cleaned = clean_newsletter(html, self.PLAIN, own_address=READER)
        assert cleaned.html == self.AS_HTML
        assert cleaned.text == "One <b> line Two & more"

    def test_too_deep(self):
        def nested(levels):
            return "<div>" * levels + "x" + "</div>" * levels
        assert _html(nested(clean.MAX_DEPTH), self.PLAIN) == nested(clean.MAX_DEPTH)
        assert _html(nested(clean.MAX_DEPTH + 1), self.PLAIN) == self.AS_HTML

    def test_too_many_elements(self):
        assert _html("<b>x</b>" * (clean.MAX_ELEMENTS + 1), self.PLAIN) == self.AS_HTML

    def test_a_recursion_error(self, monkeypatch):
        def fail(*args):
            raise RecursionError
        monkeypatch.setattr(clean, "_write_children", fail)
        assert _html("<p>x</p>", self.PLAIN) == self.AS_HTML

    def test_a_reference_of_thousands_of_digits(self):
        assert _html(f"<p>x&#{'1' * 5000};</p>", self.PLAIN) == self.AS_HTML

    def test_neither_part(self):
        cleaned = clean_newsletter(None, None, own_address=READER)
        assert (cleaned.html, cleaned.text, cleaned.web_url) == (None, "", None)

    def test_an_unclosed_style_does_not_take_the_rest(self):
        assert _html("<p>a</p><style>.x{} <p>b</p>", self.PLAIN).endswith("<p>b</p>")

    def test_a_malformed_reference_does_not_turn_the_rest_into_text(self):
        assert _html("<p>a &#; b &#; c</p><p>d</p>") == "<p>a &amp;#; b &amp;#; c</p><p>d</p>"


def _filled(piece, *, head="", tail=""):
    room = clean.MAX_INPUT_CHARS - len(head) - len(tail)
    return head + piece * (room // len(piece)) + tail


class TestHostileInput:
    """At the size limit, where a pass that is not linear takes minutes.

    The comment over a case names what is slow on it without its guard. Taking
    out the parser's, the declarations', the cut tag's or the marks in
    ``clean_html`` runs past 25 seconds.
    """

    @pytest.mark.parametrize("html", [
        # `<br>`: bs4 searches a list of them for every end tag. Under the
        # element limit, with as many end tags as fit.
        _filled("</p>", head="<p>x</p>" + "<br>" * 49_000),
        # `Tag.extract` searches the parent's children for the one to remove.
        "<p>x</p>" + "<i hidden>x</i>" * 49_000,
        "<p>x</p>" + '<a href="https://example.com/1">Unsubscribe</a>' * 40_000,
        # `get_text` for each of 190 links around the same content.
        "<a href=x>" * 190 + "<i>a</i>" * 40_000,
        # The standard parser looks for the end of each to the end of the input.
        _filled("<!--"), _filled("<![if x "), _filled("<?x "), _filled("<a "), _filled("</a "),
        _filled("<!--", head="<p>x</p>", tail=">"),
        _filled('<a b="'), _filled("<a b='>\""), _filled("&#"), _filled("&a"),
        # nh3 searches the rest of the text for each of these.
        _filled("& ", head="<p>"), _filled("&nbsp;", head="<p>x"), _filled("<", tail=">"),
        # Nesting, which the parser's tree has no limit on.
        _filled("<div>"), _filled("<p>x"),
        _filled("=" , head="<p a", tail=">x</p>"), _filled(" ", head="<p a", tail=">x</p>"),
        _filled("0", head='<p style="opacity:', tail='!">x</p>'),
        _filled("view-", head='<p><a href="', tail='">x</a></p>'),
        _filled("view ", head="<a href=x>", tail="</a>"),
    ], ids=lambda html: html[:12] + "..." + html[-8:])
    def test_time_grows_with_the_size_only(self, html):
        started = time.monotonic()
        body_fields(_html(html, "plain"))
        # A second or two alone; the rest is room for a busy machine.
        assert time.monotonic() - started < 20

    def test_a_plain_part_of_only_ampersands_is_kept(self):
        out = _stored("", "& " * 100_000).content_html
        assert out.count("&amp;") == 100_000

    def test_the_size_limit_holds_for_the_plain_part(self):
        out = _html("", "x" * (clean.MAX_INPUT_CHARS + 10))
        assert len(out) == clean.MAX_INPUT_CHARS + len("<p></p>")


def test_no_module_runs_a_css_selector_on_a_parsed_document():
    """`soupsieve`, which runs them, is not safe on a hostile document."""
    users = [
        path for path in SRC.rglob("*.py")
        if "from bs4" in (text := path.read_text(encoding="utf-8")) or "import bs4" in text
    ]
    assert SRC / "feeds/newsletters/clean.py" in users
    selectors = {"select", "select_one", "css", "soupsieve"}
    for path in users:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        used |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        assert not used & selectors, path


def test_a_link_whose_target_holds_the_readers_address_keeps_its_target():
    link = ("https://click.example.net/c?url=https%3A%2F%2Fexample.com%2Fa%3Fid%3D7%26u%3D"
            + READER.replace("@", "%2540"))
    html = clean_newsletter(f'<p><a href="{link}">Read it</a></p>', "", own_address=READER).html
    assert 'href="https://example.com/a?id=7"' in html
