"""A mail as its sender designed it: `reading/original.py`, the document and the
policy it is served with."""

import html as html_module
import re
import subprocess
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest

from istota.reading import clean, original
from istota.reading.original import (
    MAX_SHEETS, MAX_STYLE_CHARS, ORIGINAL_SANDBOX, original_csp, original_document,
)
from tests.test_reading_images import ANSWER, GIF, HOSTILE, PICTURE

WEB = Path(__file__).resolve().parents[1] / "web"
MAILS = sorted((Path(__file__).parent / "fixtures/mail_html").glob("*.html"))
HEAD = (
    '<!doctype html><html><head><meta charset="utf-8">'
    '<meta http-equiv="x-dns-prefetch-control" content="off">'
    "<style>html{color-scheme:light}"
    "body{background:#fff;box-sizing:border-box;overflow-x:auto!important}</style>"
)


def _document(html, image_url=lambda url: None, **kwargs):
    return original_document(html, image_url=image_url, **kwargs)


def _body(html, **kwargs):
    document = _document(html, **kwargs).html
    return re.fullmatch(r".*</head><body[^>]*>(.*)</body></html>", document, re.S)[1]


def _sheets(html):
    """The sender's stylesheets, tags included."""
    document = _document(html).html
    assert document.startswith(HEAD)
    return document[len(HEAD):document.index("</head>")]


class _Parsed(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.elements = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, attrs))


def _addresses_in(css):
    """Found without reading any token: the escapes undone, and what reads like
    the string of a selector, ``="…"``, taken out."""
    plain = re.sub(
        r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", lambda m: m[2] or chr(int(m[1], 16) % 0x110000), css,
    ).lower()
    plain = re.sub(r'="[^"\n]*"', "", plain)
    return re.findall(r"x\.test|url\(|@import|image-set\(|@font-face", plain)


# Written out, or a tag added to the allowlist would be added to the check.
HARMLESS_TAGS = frozenset("""
    a abbr address article aside b bdi bdo big blockquote body br caption center cite code col
    colgroup dd del details div dl dt em figcaption figure font footer h1 h2 h3 h4 h5 h6 header hr i
    img ins kbd li main mark nav ol p pre q s samp section small span strike strong style sub summary
    sup table tbody td tfoot th thead time tr tt u ul wbr
""".split())
HARMLESS_ATTRIBUTES = frozenset("""
    align alt bgcolor border bordercolor cellpadding cellspacing class clear color colspan datetime
    dir face frame height hidden href hspace id lang media noshade nowrap rel reversed rowspan rules
    scope size span src start style target title type valign value vspace width
""".split())


def _assert_harmless(document):
    """Nothing that runs, loads, submits or leads into our own app. Our own head
    is taken off first, so any `<meta>` is the sender's."""
    assert document.startswith(HEAD)
    for sheet in re.findall("<style[^>]*>(.*?)</style>", document[len(HEAD):], re.S):
        assert not _addresses_in(sheet)
    found = _Parsed(document[len(HEAD):]).elements
    assert {tag for tag, _ in found} <= HARMLESS_TAGS
    for tag, attrs in found:
        given = dict(attrs)
        assert len(given) == len(attrs)
        assert set(given) <= HARMLESS_ATTRIBUTES, tag
        assert given.get("src", "data:image/gif").startswith("data:image/")
        assert not _addresses_in(given.get("style", ""))
        if tag == "a":
            assert (given["target"], given["rel"]) == ("_blank", "noopener noreferrer")
            assert re.match(r"(?:https?:)?//|\\\\|mailto:", given.get("href", "//"), re.I)


MORE_HOSTILE = [
    "<script>alert(1)</script><script src=https://x.test/a.js></script>",
    "<style></style><script>alert(1)</script><style></style >",
    "<style>a</style\n><script>alert(1)</script>",
    "<style><!--</style><script>alert(1)</script>--></style>",
    "<img src=x onerror=alert(1)><p onclick=alert(1) ONLOAD='alert(1)'>a</p>",
    "<body onload=alert(1) style='\"><script>alert(1)</script>' bgcolor='\"><script>'>a",
    "<form action=https://x.test/><input name=a><button formaction=https://x.test/>b</button></form>",
    '<meta http-equiv="refresh" content="0;url=https://x.test/">a<base href="https://x.test/" target=_self>',
    '<link rel=preload as=image href=https://x.test/a><link rel=dns-prefetch href=//x.test>a',
    "<a href='javascript:alert(1)'>a</a><a href=' java\tscript:alert(1)'>b</a><a href=data:text/html,x>c</a>",
    "<a href=https://x.test/ target=_top rel=opener ping=https://x.test/ download>a</a>",
    "<a href=/istota/api/logout>a</a><a href=x>b</a><a href=?x>c</a><a href='https:x'>d</a><a href='/\t/x'>e</a>",
    "<svg><style><img src=x onerror=alert(1)></style></svg>",
    "<svg></p><style><a id='</style><img src=x onerror=alert(1)>'>",
    "<math><mtext><table><mglyph><style><!--</style><img title='--&gt;&lt;img src=x onerror=alert(1)&gt;'>",
    "<form><math><mtext></form><form><mglyph><style></math><img src=x onerror=alert(1)>",
    "<noscript><p title='</noscript><img src=x onerror=alert(1)>'>",
    "<title><style></title><img src=x onerror=alert(1)></style>",
    "<textarea></textarea><xmp><script>alert(1)</script></xmp><plaintext><script>alert(1)</script>",
    "<select><option>a</select><template><img src=https://x.test/a></template><frameset><frame src=https://x.test/>",
    "<div id=a></div></div></body></html><script>alert(1)</script>",
]
CANARY = "https://x.test/a"
# Ways to name an address in CSS. Each goes into a sheet and into an attribute.
LOADING_CSS = [
    f"background:url({CANARY})", f"background:url( '{CANARY}' )", f'background:URL("{CANARY}"',
    rf"background:u\72l({CANARY})", rf"background:\55 \0052\00006c({CANARY})",
    rf"background:\u\r\l({CANARY})", rf'background:\75rl("{CANARY}")',
    r"background:url(\68ttps://x\.test/a)", r"background:url(https://x.\74 est/\)a)",
    f"background:url(/**/'{CANARY}')", f"background:url({CANARY} a'b\")", f"background:url({CANARY}",
    f"background:src('{CANARY}')", f"--a:'x';background:src(var(--a) {CANARY})",
    f"background:image-set('{CANARY}' 1x, url({CANARY}) 2x)", f"background:-webkit-image-set('{CANARY}' 1x)",
    f"background:image('{CANARY}')", f"background:cross-fade(url({CANARY}), red, 50%)",
    f"background:IMAGE\\-SET(({CANARY}) [)] '{CANARY}')", f"--a:url({CANARY});background:var(--a)",
    f"background:var(--b, url({CANARY}))", f"--a:{{b:url({CANARY})}}",
    f"filter:progid:DXImageTransform.Microsoft.AlphaImageLoader(src='{CANARY}')",
    f"background:#fff url({CANARY})url({CANARY})no-repeat", f"color:red;;}}a{{background:url({CANARY})",
    f"@import '{CANARY}';", f"@\\69mport '{CANARY}' screen;", f"@import url({CANARY});", f"@IMPORT '{CANARY}'",
    f"@font-face{{font-family:a;src:url({CANARY})}}", f"@namespace a url({CANARY});",
    f"ur@import 'a';url({CANARY})",
    f"background:image-set(attr(title) 1x, '{CANARY}' 2x)", f"content:attr(title type(<url>), url({CANARY}))",
]


class TestNothingHarmfulSurvives:
    @pytest.mark.parametrize("html", HOSTILE + MORE_HOSTILE)
    def test_over_hostile_bodies(self, html):
        for around in ("{}", "<table><tr><td>{}", '<p title="{}">a</p>', "<style>{}", "<!--{}-->{}"):
            document = _document(around.replace("{}", html))
            assert not document.fell_back
            _assert_harmless(document.html)

    @pytest.mark.parametrize("css", LOADING_CSS)
    def test_over_styles_with_an_address(self, css):
        written = html_module.escape(css)
        for html in (
            f"<style>{css}</style>", f"<style>a{{{css}}}</style>", f"<style>a{{color:red;{css};color:red}}</style>",
            f"<style>@media all{{a{{{css}}}}}b{{{css}", f"<p style='{written}'>a</p>",
            f"<body style='{written};color:red'><p style='color:red;{written};color:red'>a</p>",
        ):
            closed = html + ("</style>" if "b{" in html else "")
            document = _document(closed)
            assert not document.fell_back
            _assert_harmless(document.html)

    def test_over_all_of_them_at_once(self):
        document = _document("".join(HOSTILE + MORE_HOSTILE))
        _assert_harmless(document.html)
        assert document.blocked_images > 10

    def test_over_the_mail_fixtures(self):
        assert len(MAILS) == 21
        for path in MAILS:
            document = _document(path.read_text(encoding="utf-8"))
            assert not document.fell_back
            _assert_harmless(document.html)


class TestTheSendersDesign:
    def test_is_kept(self):
        html = (
            '<center><table align="center" bgcolor="#eeeeee" border="0" cellpadding="0" '
            'cellspacing="0" class="w" width="600"><tbody><tr><td height="40" style="color: red" '
            'valign="top"><font color="blue" face="Arial" size="2">a</font></td></tr></tbody></table>'
            '</center><p dir="rtl" id="b" lang="he">c</p><p hidden="">d</p>'
        )
        assert sorted(_body(html)) == sorted(html)

    @pytest.mark.parametrize("html, attributes", [
        ('<body bgcolor="#123456" style="margin:0">', ' style="background-color:#123456;margin:0"'),
        ("<body bgcolor=fff text=Red>", ' style="background-color:#fff;color:Red;"'),
        ('<body bgcolor="red;position:fixed" style="&quot;">', ' style="&quot;"'),
        ("<html dir=RTL lang=he><body class=a id=b>", ' class="a" dir="rtl" id="b" lang="he"'),
        ("<html dir=rtl><body dir=ltr>", ' dir="ltr"'),
        ("<body dir=sideways onload=alert(1) background=https://x.test/a>", ""),
        ("<body style=color:red><body style=color:blue>", ' style="color:red"'),
    ])
    def test_the_page_keeps_its_look(self, html, attributes):
        """On our own `<body>`, so that its colour reaches the edges of the frame
        and a margin of the sender's replaces the browser's."""
        out = _document(html + "a</div></body></html><p>b</p>").html
        assert out == f"{HEAD}</head><body{attributes}>a<p>b</p></body></html>"

    def test_light_unless_dark_is_wanted(self):
        out = _document("a", dark_ok=True).html
        assert "html{color-scheme:light dark}body{box-sizing" in out and "background" not in out

    def test_the_title_goes_with_its_text(self):
        assert _body("<head><title>A <b>\nsubject</title></head><p>a</p>") == "<p>a</p>"
        assert _body("<p>a <title>b</p>") == "<p>a b</p>"

    def test_links_open_outside(self):
        link = '<a href="https://x.test/?a=1&amp;b=2" target="_blank" rel="noopener noreferrer">a</a>'
        out = _body('<a target=_self rel="opener" href="https://x.test/?a=1&b=2">a</a>')
        assert sorted(out) == sorted(link)


class TestStylesheets:
    def test_go_to_the_head(self):
        html = (
            "<html><head><style type='text/css'>p{color:red}</style></head>"
            '<p>a</p><STYLE media="(max-width:600px)">a > b{}</STYLE\n><p>b</p>'
        )
        assert _sheets(html) == (
            "<style>p{color:red}</style><style media=\"(max-width:600px)\">a > b{}</style>")
        assert _body(html) == "<p>a</p><p>b</p>"

    @pytest.mark.parametrize("text, written", [
        ("a<b</styles><script>alert(1)</script>", r"a\3c b\3c /styles>\3c script>alert(1)\3c /script>"),
        # Outlook's. An escaped "<!--" would be part of the first selector.
        ("<!--\np{color:red}\n-->", " \np{color:red}\n-->"),
        ("/* open", "/**/"),
        ("\ud800", "?"),
    ])
    def test_no_tag_opens_in_one(self, text, written):
        """Each stays its own, so that one with an open comment or block does
        not take the next with it."""
        assert _sheets(f"<style>{text}</style><style>b{{}}</style>") == (
            f"<style>{written}</style><style>b{{}}</style>")

    @pytest.mark.parametrize("html", [
        "<!-- <style>a{}</style> -->b", "<!--[if mso]><style>a{}</style><![endif]-->b",
        "<script>'<style>a{}</style>'</script>b", "<title><style>a{}</style></title>b",
        "<style type=text/x-other>a{}</style>b", "<style> \n</style>b", "<style/></style>b",
    ])
    def test_what_is_not_one(self, html):
        assert (_sheets(html), _body(html)) == ("", "b")

    def test_a_lone_surrogate_can_be_sent(self):
        html = "<style media='\ud800'>a{}</style><body class='\ud800'>\ud800"
        assert _document(html).html.encode().endswith(
            b"<style media=\"?\">a{}</style></head><body class=\"?\">?</body></html>")

    def test_not_in_an_attribute(self):
        html = '<p title="<style>a{}</style>">b</p>'
        assert (_sheets(html), _body(html)) == ("", html.replace("<style>a{}</style>", "&lt;style&gt;a{}&lt;/style&gt;"))

    def test_behind_what_only_looks_like_a_comment(self):
        """How a part for other programs than Outlook is written."""
        html = "<!--[if !mso]><!--><style>a{}</style><!--<![endif]--><!--><style>b{}</style>"
        assert _sheets(html) == "<style>a{}</style><style>b{}</style>"

    def test_one_never_closed_keeps_the_words_after_it(self):
        assert (_sheets("<style>a<p>b</p>"), _body("<style>a<p>b</p>")) == ("", "a<p>b</p>")

    def test_are_bounded(self):
        big = "a" * (MAX_STYLE_CHARS - 2)
        html = f"<style>{big}</style><style>bcd</style><style>ef</style><p>x</p>"
        assert _sheets(html) == f"<style>{big}</style><style>ef</style>"
        assert _sheets("<style>a</style>" * (MAX_SHEETS + 1)).count("<style>") == MAX_SHEETS


class TestPictures:
    def test_are_asked_about(self):
        asked = []
        html = (
            f'<img src="{PICTURE}" width="600" alt="b"><img src="cid:a"><img src="//x.test/c">'
            f'<img src="{GIF}"><img src="/istota/api/x"><td background="{PICTURE}">'
            f'<img srcset="{PICTURE} 2x"><p style="background:url({PICTURE})"></p>'
        )
        document = _document(html, lambda url: asked.append(url) or (None if "cid" in url else ANSWER))
        assert asked == [PICTURE, "cid:a", "https://x.test/c"]
        assert re.findall('src="([^"]*)"', document.html) == [ANSWER, ANSWER, GIF]
        assert '<img src="/istota/api/mail/image?u=1" width="600" alt="b">' in document.html
        assert document.blocked_images == 1
        assert "srcset" not in document.html and "background=" not in document.html


class TestThePolicy:
    def test_is_exact(self):
        assert ORIGINAL_SANDBOX == "allow-same-origin allow-popups allow-popups-to-escape-sandbox"
        assert original_csp("https://istota.example.com/istota/api/mail/image") == (
            "default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data: https://istota.example.com/istota/api/mail/image; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'self'; "
            "sandbox allow-same-origin allow-popups allow-popups-to-escape-sandbox"
        )

    def test_is_the_frame_s_too(self):
        # `ReadingOriginal.svelte` takes its `sandbox` from there. The browser
        # applies both, so a word only one has is lost without a sign.
        constant = (WEB / "src/lib/reading/original.ts").read_text(encoding="utf-8")
        assert re.findall(r"ORIGINAL_SANDBOX =\s*'([^']*)'", constant) == [ORIGINAL_SANDBOX]

    @pytest.mark.parametrize("source", [
        "http://localhost:8181/istota/api/mail/", "http://127.0.0.1:8181/istota/api/mail/3/parts/",
    ])
    def test_takes_a_picture_route(self, source):
        assert f"img-src data: {source};" in original_csp(source)

    @pytest.mark.parametrize("source", [
        "", "'self'", "*", "https:", "data:", "https://a.test", "https://a.test/", "https://a.test/istota/",
        "https://a.test/istota/api", "https://a.test/istota/api/", "https://a.test/istota/api/../x/",
        "https://a.test/istota/api//x", "/istota/api/mail/", "//a.test/istota/api/mail/",
        "https://*/istota/api/mail/", "https://u@a.test/istota/api/mail/",
        "https://a.test/istota/api/mail/; script-src *", "https://a.test/istota/api/mail/;",
        "https://a.test/istota/api/mail/ https://b.test/istota/api/mail/",
        "https://a.test/istota/api/mail/\n", "https://a.test/istota/api/mail/\r\nX-A: b",
        "https://a.test/istota/api/mail/,", 'https://a.test/istota/api/"mail/',
        "https://a.test/istota/api/mail'/", "https://a.test/istota/api/mail?u=", "https://a.test/istota/api/%3b/",
    ])
    def test_refuses_anything_else(self, source):
        with pytest.raises(ValueError):
            original_csp(source)


class TestNoOriginal:
    @pytest.mark.parametrize("html", [
        "", " \n", "x" * (clean.MAX_INPUT_CHARS + 1), "<p>x</p>" * (clean.MAX_ELEMENTS + 1),
        "<div>" * (clean.MAX_DEPTH + 1), "<font>" * 190 + "<p>x</p>" * 20_000,
        "<p " + " ".join(f"a{n}" for n in range(6000)) + ">x</p>",
    ], ids=["empty", "blank", "size", "elements", "depth", "tangled", "attributes"])
    def test_falls_back(self, html):
        assert _document(html) == original._NO_ORIGINAL

    def test_an_error_is_logged_by_its_type_alone(self, monkeypatch, caplog):
        def fail(*args, **kwargs):
            raise KeyError("words")
        monkeypatch.setattr(original, "clean_html", fail)
        assert _document("<p>words</p>").fell_back
        assert "KeyError" in caplog.text and "words" not in caplog.text

    @pytest.mark.parametrize("package", ["nh3", "bs4"])
    def test_without_a_package(self, package):
        code = (
            f"import sys; sys.modules[{package!r}] = None\n"
            "from istota.reading.original import OriginalUnavailable, original_document\n"
            "try: original_document('<p>a</p>', image_url=lambda url: None)\n"
            "except OriginalUnavailable: sys.exit(7)\n"
        )
        assert subprocess.run([sys.executable, "-c", code]).returncode == 7


def _filled(piece, head="", tail=""):
    return head + piece * ((clean.MAX_INPUT_CHARS - len(head) - len(tail)) // len(piece)) + tail


@pytest.mark.parametrize("html", [
    _filled("<style>"), _filled("</style ", head="<style>"), _filled("<style>a</style>"),
    _filled("<!--"), _filled('<a b="'), _filled("<a b='>\""), _filled("<", head="<style>", tail="</style>"),
    _filled("a", head="<p ", tail='="'), _filled(" ", head="<style a", tail=">x</style>"),
    "<p" + "".join(f" a{n}" for n in range(200_000)) + ' b="',
    '<p ="a b="> "' + "".join(f" a{n}" for n in range(200_000)) + ">x",
    _filled("& ", head='<p style="', tail='">x</p>'), _filled("& ", head='<body class="', tail='">x'),
    '<a href="https://x.test/">a</a>' * 49_000,
], ids=lambda html: html[:12] + "..." + html[-8:])
def test_time_grows_with_the_size_only(html):
    started = time.monotonic()
    _document(html)
    # Four seconds alone at the most; the rest is room for a busy machine.
    assert time.monotonic() - started < 20
