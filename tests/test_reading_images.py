"""Who decides which pictures a body loads: `Options.image_url`, through
`lib/html_clean.map_images`."""

import ast
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest

from istota.lib import html_clean
from istota.reading import clean
from istota.reading.profiles import LETTER, NEWSLETTER, POST
from istota.reading.render import Body, Options, render
from istota.reading.sanitize import sanitize_html

TESTS = Path(__file__).parent
MAILS = sorted((TESTS / "fixtures/mail_html").glob("*.html"))
PROFILES = [POST, NEWSLETTER, LETTER]
PICTURE = "https://x.test/a.jpg"
ANSWER = "/istota/api/mail/image?u=1"
GIF = "data:image/gif;base64,R0lGODlhAQABAAAAACw="


def _render(html, image_url=lambda url: None, profile=LETTER, plain=None, view="clean"):
    return render(Body(html, plain), Options(profile, view=view, image_url=image_url))


def _reply(quoted, above="<p>words</p>"):
    return (
        f'{above}<div class="gmail_quote"><div class="gmail_attr">On Mon, 5 Jan 2026 at 10:00, '
        'Jeanne Kane &lt;jeanne@example.com&gt; wrote:<br></div>'
        f'<blockquote class="gmail_quote"><p>before</p>{quoted}</blockquote></div>'
    )


class _Loads(HTMLParser):
    """All that a page fetches without a click. Every attribute counts except
    those that are known to fetch nothing."""

    QUIET = frozenset({"href", "alt", "title", "dir", "rel", "datetime", "scope", "loading"})

    def __init__(self, html):
        super().__init__()
        self.found = []
        self.tags = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        for name, value in attrs:
            if name not in self.QUIET or (name == "href" and tag != "a"):
                self.found.append((tag, name, value))


def _assert_loads_nothing(reading):
    for html in (reading.html, reading.quoted_html):
        loads = _Loads(html)
        assert [f for f in loads.found if not f[2].startswith("data:image/")] == []
        assert not loads.tags & {"source", "video", "picture", "style", "link", "iframe"}


def _bodies_of(name):
    """Every string of a test module that holds markup, the f-strings' parts too."""
    tree = ast.parse((TESTS / name).read_text(encoding="utf-8"))
    return [
        node.value for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "<" in node.value
    ]


HOSTILE = [
    f'<img src="{PICTURE}" srcset="https://x.test/b.jpg 2x" sizes="9px">',
    '<img srcset="https://x.test/b.jpg 2x">',
    '<img src="//x.test/a.jpg">',
    r'<img src="\\x.test\a.jpg">',
    r'<img src="/\x.test/a.jpg">',
    '<img src="/\t/x.test/a.jpg">',
    '<img src=" \x01ht\ntps://x.test/a.jpg">',
    '<img src="HTTPS:x.test/a.jpg">',
    '<img src="&#104;ttps&colon;//x.test/a.jpg">',
    '<img src="&amp;#104;ttps://x.test/a.jpg">',
    '<img src="relative.jpg"><img src="/a.jpg"><img src="?a"><img src="ftp://x.test/a">',
    '<img src="/istota/api/logout"><img src="/istota/api/../x">',
    '<img src="cid:a@example.com">',
    '<img src="data:image/svg+xml,<svg><image href=https://x.test/a></svg>">',
    '<img src="data:text/html,x"><img src="blob:https://x.test/a">',
    '<picture><source srcset="https://x.test/a.webp"><img src="https://x.test/a.jpg"></picture>',
    '<video src="https://x.test/c.mp4" poster="https://x.test/p.jpg"><source src="https://x.test/d.mp4">a</video>',
    '<table background="https://x.test/b.png"><tr><td background="https://x.test/b.png">a</td></tr></table>',
    '<div style="background:url(https://x.test/b.png)">a</div><style>@import "https://x.test/s"</style>',
    '<link rel="stylesheet" href="https://x.test/s.css"><base href="https://x.test/">a',
    '<svg><image href="https://x.test/a"/></svg><iframe src="https://x.test/"></iframe>',
    '<input type="image" src="https://x.test/a"><embed src="https://x.test/a"><object data="https://x.test/a">b</object>',
    '<audio src="https://x.test/a.mp3"></audio><body background="https://x.test/a">b',
    "<noscript><img src='https://x.test/a.jpg'></noscript>",
    '<img alt="&quot;><img src=https://x.test/a>" src=https://x.test/b.jpg>',
    "<img src='https://x.test/a.jpg' src='https://x.test/b.jpg'>",
]


class TestNothingRemoteIsLoaded:
    """The test that matters most here: with every picture blocked, no address
    that loads by itself is left, whatever the body, profile or view."""

    @pytest.mark.parametrize("view", ["clean", "text"])
    @pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
    def test_over_the_fixtures(self, profile, view):
        assert len(MAILS) == 21
        for path in MAILS:
            body = path.read_text(encoding="utf-8").replace(
                "</blockquote>", f'<img src="{PICTURE}"></blockquote>')
            _assert_loads_nothing(_render(body, profile=profile, view=view))

    @pytest.mark.parametrize("view", ["clean", "text"])
    @pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
    def test_over_the_bodies_of_the_other_tests(self, profile, view):
        bodies = _bodies_of("test_reading_clean.py") + _bodies_of("test_reading_sanitize.py")
        assert len(bodies) > 400
        for html in bodies:
            _assert_loads_nothing(_render(html, profile=profile, view=view))

    @pytest.mark.parametrize("view", ["clean", "text"])
    @pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
    @pytest.mark.parametrize("html", HOSTILE)
    def test_over_ways_to_write_an_address(self, html, profile, view):
        _assert_loads_nothing(_render(f"<p>words</p>{html}", profile=profile, view=view))
        reading = _render(_reply(html), profile=profile, view=view)
        assert bool(reading.quoted_html) == (profile is LETTER)
        _assert_loads_nothing(reading)

    def test_the_collector_sees_what_it_should(self):
        """Without `image_url` the same bodies do load something."""
        loading = [h for h in HOSTILE if _Loads(
            render(Body(f"<p>words</p>{h}", None), Options(POST)).html).found]
        assert len(loading) > 12

    @pytest.mark.parametrize("broken", ["_survey", "read_tree"])
    @pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
    def test_when_the_cleaning_fails(self, monkeypatch, profile, broken):
        def fail(*args):
            raise KeyError
        monkeypatch.setattr(clean, broken, fail)
        reading = _render("".join(HOSTILE), profile=profile, plain="<img src=https://x.test/a>")
        _assert_loads_nothing(reading)
        if profile is POST and broken == "_survey":
            assert reading.blocked_images > 3

    def test_when_a_post_hides_all_of_its_body(self):
        reading = _render(f'<div style="display:none"><p>a</p><img src="{PICTURE}"></div>', profile=POST)
        assert (reading.html, reading.blocked_images) == ("<div><p>a</p></div>", 1)

    def test_without_the_packages(self):
        code = (
            "import sys; sys.modules['nh3'] = sys.modules['bs4'] = None\n"
            "from istota.reading.profiles import LETTER\n"
            "from istota.reading.render import Body, Options, render\n"
            "r = render(Body('<p>a</p><img src=\"https://x.test/a\">', None),"
            " Options(LETTER, image_url=lambda url: url))\n"
            "assert (r.html, r.blocked_images) == ('a', 0), r\n"
        )
        subprocess.run([sys.executable, "-c", code], check=True)


class TestTheCallback:
    def _asked(self, html, **kwargs):
        asked = []
        reading = _render(html, lambda url: asked.append(url) or f"{ANSWER}{len(asked)}", **kwargs)
        return asked, reading

    def test_gets_each_address_once_as_it_was_sent(self):
        """Misnested, so that `clean_html` reads it back: a callback inside it
        would be handed its own answers."""
        html = (
            '<a href="/1">a<table><tr><td>b<a href="/2"><img src="https://x.test/a?b=1&amp;c=\xe9"></a>'
            '</table><img src="//x.test/b.jpg"><img src="cid:c@example.com">'
        )
        quoted = f'<img src="http://x.test/d.jpg"><img src="{GIF}">'
        asked, reading = self._asked(_reply(quoted, html))
        assert asked == [
            "https://x.test/a?b=1&c=\xe9", "https://x.test/b.jpg", "cid:c@example.com",
            "http://x.test/d.jpg",
        ]
        assert reading.blocked_images == 0
        assert re.findall('src="([^"]*)"', reading.html) == [f"{ANSWER}{n}" for n in (1, 2, 3)]
        assert re.findall('src="([^"]*)"', reading.quoted_html) == [f"{ANSWER}4", GIF]

    @pytest.mark.parametrize("src", [
        "//x.test/a.jpg", r"\\x.test/a.jpg", r"/\x.test/a.jpg", " /\t/x.test/a.jpg\n",
        "ht\ntps://x.test/a.jpg",
    ])
    def test_gets_the_address_a_browser_would_load(self, src):
        assert self._asked(f'<img src="{src}">')[0] == [PICTURE]

    def test_a_picture_shown_twice_is_asked_about_twice(self):
        asked, _ = self._asked(f'<img src="{PICTURE}"><img src="{PICTURE}">')
        assert asked == [PICTURE, PICTURE]

    @pytest.mark.parametrize("kind", ["png", "jpeg", "gif", "webp"])
    def test_is_not_asked_about_an_embedded_picture(self, kind):
        html = f'<p>a</p><img src="data:image/{kind};base64,AAAA">'
        asked, reading = self._asked(html)
        assert (asked, reading.html, reading.blocked_images) == ([], html, 0)

    @pytest.mark.parametrize("src", [
        "data:image/svg+xml;base64,AAAA", "data:image/pngx;base64,AA", "data:text/html,x",
        "a.jpg", "/a.jpg", "/istota/api/x", "ftp://x.test/a", "javascript:alert(1)",
    ])
    def test_another_address_is_dropped_and_not_counted(self, src):
        asked, reading = self._asked(f'<p>a</p><img src="{src}" alt="b">')
        assert (asked, reading.html, reading.blocked_images) == ([], '<p>a</p><img alt="b">', 0)

    def test_the_text_view_has_no_pictures_to_ask_about(self):
        asked, reading = self._asked(f'<img src="{PICTURE}" alt="A boat">', view="text")
        assert (asked, reading.html, reading.blocked_images) == ([], "<p>[A boat]</p>", 0)

    def test_an_address_past_the_marks_is_whole(self):
        """`clean_html` and this both put marks into long values."""
        src = "https://x.test/?" + "a=1&b=\xe9\xa0&" * 400
        asked, reading = self._asked(
            "<p>" + "&amp;" * 300 + f'</p><img alt="{"&amp;" * 300}" src="{src.replace("&", "&amp;")}">')
        assert asked == [src]
        assert "\ufdd0" not in reading.html and "&gt;" not in reading.html


class TestAnswers:
    @pytest.mark.parametrize("answer", [
        None, "", 7, b"/istota/api/x", PICTURE, "//x.test/a", "/istota/apix", "/istota/api/",
        "/istota/api/../x", "/istota/api/a/../../../x", "/istota/api/%2e%2E/x", "/istota/api/.%2e",
        "/istota/api/..?a", "/istota/api/a%2f..%2fx", "/istota/api/a%5c..%5cx",
        r"/istota/api/..\x", r"/istota/api\x", r"\istota/api/x", "/istota/api/a\nb", "/istota/api/a b",
        " /istota/api/a", "/istota/api/\ud800", "/istota/api/\xe9", "/ISTOTA/api/x",
        "https://x.test/istota/api/a", "data:image/png;base64,AA",
    ])
    def test_any_other_blocks_the_picture(self, answer):
        reading = _render(f'<p>a</p><img src="{PICTURE}" alt="A boat">', lambda url: answer)
        assert reading.html == '<p>a</p><img alt="A boat">'
        assert reading.blocked_images == 1

    @pytest.mark.parametrize("answer", [
        "/istota/api/mail/image/a..b?next=../x&c=1", '/istota/api/a"><b>',
    ])
    def test_a_path_below_the_api_is_written_as_a_value(self, answer):
        reading = _render(f'<img src="{PICTURE}">', lambda url: answer)
        (found,) = _Loads(reading.html).found
        assert found == ("img", "src", answer)

    def test_one_that_raises_blocks_and_logs_its_type_alone(self, caplog):
        """nh3 keeps the old address when its filter raises."""
        def fail(url):
            raise KeyError(url)
        reading = _render(f'<p>a</p><img src="{PICTURE}">', fail)
        assert (reading.html, reading.blocked_images) == ("<p>a</p>", 1)
        assert "KeyError" in caplog.text and "x.test" not in caplog.text

    def test_the_count_covers_both_parts(self):
        reading = _render(_reply(
            f'<img src="{PICTURE}" alt="Pier"><img src="cid:a">', f'<p>a</p><img src="{PICTURE}">',
        ))
        assert reading.quoted_html.count("<img") == 1
        assert reading.blocked_images == 3

    def test_a_mail_of_pictures_alone_is_its_placeholders(self):
        reading = _render(f'<img src="{PICTURE}" alt="One"><img src="{PICTURE}">')
        assert reading.html == '<img alt="One">'
        assert (reading.blocked_images, reading.fell_back) == (2, False)


class TestNoDescription:
    """A box that says nothing helps nobody."""

    @pytest.mark.parametrize("alt", ["", ' alt=""', ' alt=" "', ' alt="&#8230;"', ' alt="42"'])
    def test_a_blocked_one_goes_with_what_held_it(self, alt):
        reading = _render(
            f'<p>a</p><div><a href="https://x.test/"><span><img src="{PICTURE}"{alt}></span></a></div><p>b</p>'
        )
        assert (reading.html, reading.blocked_images) == ("<p>a</p><p>b</p>", 1)

    def test_what_holds_more_stays(self):
        reading = _render(
            f'<div>a</div><div><br></div><div><img src="{PICTURE}"> words</div><ul><li><img src="{PICTURE}"></li>'
            f'<li>b<img src="{PICTURE}"></li></ul><table>{"<tr><td>c</td><td><img src=x.gif></td></tr>" * 2}</table>'
        )
        assert reading.html.startswith("<div>a</div><div><br></div><div> words</div><ul><li>b</li></ul>")

    def test_a_shown_one_stays(self):
        assert _render(f'<img src="{PICTURE}">', lambda url: ANSWER).html.startswith("<img src=")


class TestWithoutIt:
    def test_addresses_stay_and_cid_goes(self):
        html = f'<p>a</p><img src="{PICTURE}" alt="b"><img src="cid:a" alt="c">'
        reading = _render(html, None)
        assert reading.html == f'<p>a</p><img src="{PICTURE}" alt="b"><img alt="c">'
        assert reading.blocked_images == 0

    def test_cid_is_for_pictures_alone(self):
        """And what was kept for one caller is not served to another."""
        html = '<a href="cid:a">x</a><img src="cid:a"><video src="cid:b" poster="cid:c"></video>'
        kept = sanitize_html(html, keep_cid=True)
        assert kept == '<a>x</a><img src="cid:a"><video controls=""></video>'
        assert "cid:" not in sanitize_html(html)


@pytest.mark.parametrize("html", [
    f'<img src="{PICTURE}">' * 40_000,
    '<img alt="' + "&amp;" * 400_000 + '" src="https://x.test/?' + "&amp;\xa9" * 200_000 + '">',
    "<p>" + "\xa0" * 1_000_000 + "</p>",
    '<img src="' + "/" * 2_000_000 + '">',
], ids=["pictures", "escapes", "text", "slashes"])
def test_is_linear(html):
    started = time.monotonic()
    html_clean.map_images(
        html, lambda url: None, tags={"img", "p"}, attributes={"img": {"alt"}}, url_schemes=set(),
    )
    assert time.monotonic() - started < 4
