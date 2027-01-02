"""A sender's CSS without the addresses in it: `reading/css.py`. What reaches a
browser is tested in `test_reading_original.py`."""

import time

import pytest

from istota.reading.css import without_addresses

GIF = "data:image/gif;base64,R0lGODlhAQABAAAAACw="


@pytest.mark.parametrize("css", [
    "", "margin:0;color:#FFF", "font: 700 12px/1.5 'Segoe UI', Arial, sans-serif!important",
    "a:not(.b, [href^='https://x.test/url(']):nth-child(2n + 1)>p::before{content:\"url(a) \\201C\\\"@import\"}",
    "@media only screen and (max-width:600px){.w{width:100%!important}\n\t.h{display:none}}",
    "@charset \"utf-8\";@supports (display:grid) and (not (a:b)){c{}}@page{margin:1cm}",
    "@keyframes k{0%{opacity:0}to{opacity:1e0;margin:-1.5em +.5em}}",
    "a{background:linear-gradient(90deg, rgba(0,0,0,.5), var(--b, #fff) calc(100% - 2px))}",
    "a{content:attr(data-label) counter(n) '\u2022 \xa0';font-family:\uff2d\uff33}",
    ".\\31 0\\:a{}u{color:red}a\\{b{}", ":is(a,b){--c:{d:e};--f:;}", "--> a{}", "a{b:c}}]) d{e:f}", '"open',
])
def test_what_names_no_address_is_as_it_was(css):
    assert without_addresses(css) == css


@pytest.mark.parametrize("css, left", [
    # The rest of a declaration counts.
    ("background:#fff url(a) no-repeat", "background:#fff none  no-repeat"),
    ("background:url(a)no-repeat", "background:none no-repeat"),
    ("background-image:image-set('a' 1x), linear-gradient(red,red)",
     "background-image:none , linear-gradient(red,red)"),
    ("--a:url(a);color:red", "--a:none ;color:red"),
    # Whole rules, to the end a browser sees.
    ("@import url(a;b) screen;c{}", "/**/c{}"),
    ("@import 'a;' {d;e}c{}", "/**/c{}"),
    ("@media all{@import 'a'}c{}", "@media all{/**/}c{}"),
    ("@font-face{a:{b}c:url(d)}e{}", "/**/e{}"),
    ("@import 'a'", "/**/"),
    # Up to the first ")" without quotes, and to its own with them.
    ("url(a'b\\)c)d'", "none d'"), ("u\\72l(a'b)c'", "none c'"), ("url('a)' (b) )c", "none c"), ("url(a", "none "),
    ("src([)] '(' ')' /*)*/)c", "none c"),
    # A string that a line break ends is none, and what follows is read.
    ("a:'b url(\nc:url(d)", "a:'\nc:none "),
    ("attr(a url)attr(b)attr(c, 'd')", "none attr(b)none "),
    ("/* url(a) */b/*", "/**/b/**/"),
    ("<!-- a{} -->", "  a{} -->"),
])
def test_what_is_left(css, left):
    assert without_addresses(css) == left


@pytest.mark.parametrize("css, left", [
    ("ur@import 'a';l(b)", "ur/**/l(b)"),
    ("ur/**/l(b)", "ur/**/l(b)"),
    ("u+aurl(b)", "u/**/+aurl(b)"),
    ("\ud800url(b)", "?none "),
    ("\xa0url(b)", "\ufffdurl(b)"),
    (r"\<url(b)", r"\3c url(b)"),
    (r"'\\<'", r"'\\\3c '"),
    ("ur\0l(b)", "ur\ufffdl(b)"),
])
def test_nothing_becomes_a_function_by_what_is_changed(css, left):
    """Some of these are `url()` for a browser that reads names as an older or a
    newer CSS Syntax, or were once the text was written out."""
    assert without_addresses(css) == left


@pytest.mark.parametrize("url", [
    f"url({GIF})", f"url( '{GIF}' )", f'URL("{GIF}")', "url(" + GIF.replace(":", r"\3a ") + "\n)",
])
def test_an_embedded_picture_stays(url):
    assert without_addresses(f"a{{b:{url}x}}") == f"a{{b:url({GIF})x}}"


@pytest.mark.parametrize("address", [
    "data:image/svg+xml,a", "data:text/css,a", "data:image/gif", f"{GIF} a", f"{GIF}'", "data:image/gif,\\)",
])
def test_no_other_data(address):
    assert without_addresses(f'url("{address}")') == "none "


def _filled(piece, head="", tail=""):
    return head + piece * (512 * 1024 // len(piece)) + tail


@pytest.mark.parametrize("css", [
    _filled(piece) for piece in (
        "(", "{", "a(", "url(", "url('", "src(", "src('", "@import", "@import ", "@import{", "@a(", "/*", "/**/",
        "'", "'\n", "\\", "\\\n", "'\\", "a\\", "attr(", "attr(a", "<", "<!--", "u+", "-", "1", "1e", "\xa0", "#",
        "@import 'a';", "}", ")",
    )
] + [_filled("a", "attr("), _filled(" ", "url(", "'"), _filled("(", "@import"), _filled("\\6", "url(")],
    ids=lambda css: repr(css[:14]))
def test_time_grows_with_the_size_only(css):
    started = time.monotonic()
    once = without_addresses(css)
    # Under a second alone; the rest is room for a busy machine.
    assert time.monotonic() - started < 8
    assert without_addresses(once) == once
