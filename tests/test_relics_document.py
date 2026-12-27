"""What the server puts in front of a relic, and what it finds that cannot load."""

import json
import re
import shutil
import subprocess

import pytest

from istota.relics import document, store

SCRIPT = re.compile(r"<script>.*?</script>", re.S)


def _composed(html, data=None):
    return document.compose(html, data or {}).decode("utf-8")


# --- where the script goes ---------------------------------------------------


@pytest.mark.parametrize("before", [
    "<!doctype html>",
    "<!DOCTYPE HTML>",
    "\n  <!doctype html>",
    "\ufeff<!doctype html>",
    "<!-- made for Ann --><!doctype html>",
    "<!--> <!doctype html>",
    "<!-- a --!><!doctype html>",
    "<!-- <!doctype nothing> --><!doctype html>",
    "<?xml version='1.0'?>\n<!doctype html>",
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">',
])
def test_the_script_comes_right_after_the_doctype(before):
    page = _composed(before + "<script>own()</script>")
    assert page.startswith(before + "<script>(function")
    assert page.endswith("</script><script>own()</script>")


@pytest.mark.parametrize("html, start", [
    ("<h1>Trip</h1>", ""),
    ("", ""),
    ("\ufeff<h1>Trip</h1>", "\ufeff"),
    ("<!-- never closed <!doctype html>", ""),
    ("<!doctype html", ""),
    ("<p>text <!doctype html>", ""),
])
def test_without_a_doctype_the_script_is_at_the_top(html, start):
    page = _composed(html)
    assert page.startswith(start + "<script>(function")
    assert page.endswith("</script>" + html.removeprefix(start))


def test_many_comments_before_the_page_are_read_once():
    # A pattern that backtracks would not finish.
    page = _composed("<!-- a -->" * 50_000 + "<p>text")
    assert page.startswith("<script>(function")


# --- the phone's safe areas ---------------------------------------------------


@pytest.mark.parametrize("css, served", [
    ("padding: max(1rem, env(safe-area-inset-top))", "padding: max(1rem, 0px)"),
    ("padding: ENV( safe-area-inset-bottom , 20px )", "padding: 0px"),
    ("padding: env(safe-area-inset-left,)", "padding: 0px"),
    ("top: env(titlebar-area-height, 0px)", "top: env(titlebar-area-height, 0px)"),
    ("top: env(safe-area-inset-top", "top: env(safe-area-inset-top"),
])
def test_a_page_has_no_insets_since_its_frame_lies_inside_them(css, served):
    html = "<!doctype html><style>p { %s }</style>"
    assert _composed(html % css).endswith(f"<style>p {{ {served} }}</style>")
    assert document.compose_for_visitor(html % css).decode().endswith(f"<style>p {{ {served} }}</style>")


# --- the data in it ----------------------------------------------------------


@pytest.mark.parametrize("value", [
    "</script><script>alert(1)</script>",
    "<!--<script>",
    "\u2028 \u2029",
    '"; alert(1); "',
    "\\",
    "\ud83d",
])
def test_a_value_cannot_end_the_script(value):
    page = _composed("<!doctype html><p>x", {value: value})
    script = SCRIPT.search(page)
    assert script.end() == len(page) - len("<p>x")
    inside = script.group(0)[len("<script>"):-len("</script>")]
    assert "<!--" not in inside and "</" not in inside
    assert "\u2028" not in inside and "\u2029" not in inside


# --- what the script does ----------------------------------------------------

_HARNESS = r"""
const [script, steps] = process.argv.slice(1);
const sent = [];
const listeners = {};
globalThis.window = globalThis;
globalThis.parent = {postMessage: (message, target) => sent.push([message, target])};
globalThis.document = {currentScript: {remove() {}}};
globalThis.location = {href: "https://istota.example.com/istota/relics/a/document"};
globalThis.addEventListener = (type, listener) => { (listeners[type] ??= []).push(listener); };
Object.defineProperty(globalThis, "localStorage", {configurable: true, get() { throw new Error("no storage"); }});
Object.defineProperty(globalThis, "sessionStorage", {configurable: true, get() { throw new Error("no storage"); }});
(0, eval)(script);
const click = (href, extra) => {
  const event = {defaultPrevented: false, preventDefault() { this.defaultPrevented = true; },
                 composedPath: () => [{}, {tagName: "A", href}], ...extra};
  listeners.click.forEach((listener) => listener(event));
  return event.defaultPrevented;
};
const attempt = (run) => { try { return run(); } catch (error) { return error.name; } };
const result = (0, eval)("(" + steps + ")")(localStorage, sessionStorage, attempt, click);
console.log(JSON.stringify({result, sent}));
"""


def _run(steps, data=None):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is needed to run the relic's storage script")
    script = _composed("", data)[len("<script>"):-len("</script>")]
    done = subprocess.run([node, "-e", _HARNESS, script, steps], capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def test_saved_data_is_read_as_a_browser_s_storage_is():
    data = {"word": "żółw", "__proto__": "p", "2": "two", "1": "one"}
    out = _run("""(local) => [local.getItem("word"), local.word, local.getItem("__proto__"), local.getItem("none"),
        local.length, local.key(0), local.key(9), Object.keys(local), "word" in local, "none" in local,
        local.toString === undefined]""", data)
    assert out == {"result": ["żółw", "żółw", "p", None, 4, "word", None, ["word", "__proto__", "2", "1"],
                              True, False, False], "sent": []}


def test_a_write_changes_the_copy_and_tells_the_viewer():
    out = _run("""(local) => {
        local.setItem("score", 3); local.level = "two"; local.removeItem("old"); local.removeItem("none");
        delete local.level;
        const before = local.getItem("score");
        local.clear();
        return [before, local.length, local.getItem("score")];
    }""", {"old": "x"})
    assert out["result"] == ["3", 0, None]
    assert out["sent"] == [
        [{"type": "set", "key": "score", "value": "3"}, "*"],
        [{"type": "set", "key": "level", "value": "two"}, "*"],
        [{"type": "remove", "key": "old"}, "*"],
        [{"type": "remove", "key": "level"}, "*"],
        [{"type": "clear"}, "*"],
    ]


def test_session_storage_starts_empty_and_is_never_sent():
    out = _run("(local, session) => { session.setItem('a', 'b'); return [session.length, session.a, local.length]; }",
               {"x": "y"})
    assert out == {"result": [1, "b", 1], "sent": []}


def test_the_script_and_the_server_agree_on_the_caps():
    # "ż" is two bytes and the lone surrogate three, on both sides.
    value = "ż" * 1000 + "\ud83d"
    room = store.MAX_DATA_BYTES - store.data_size({"k": value})
    data = {"k": value}
    out = _run(f"""(local, session, attempt) => [
        attempt(() => local.setItem("a", "x".repeat({room}))),
        attempt(() => local.setItem("a", "x".repeat({room - 1}))) === undefined,
        attempt(() => local.setItem("a", "y".repeat({room - 1}))) === undefined,
        attempt(() => local.setItem("b", "")), local.length]""", data)
    assert out["result"] == ["QuotaExceededError", True, True, "QuotaExceededError", 2]
    assert len(out["sent"]) == 2
    store.merged(data, store.DataChange(set={"a": "x" * (room - 1)}))
    with pytest.raises(store.RelicError):
        store.merged(data, store.DataChange(set={"a": "x" * room}))


def test_the_script_holds_as_many_keys_as_the_server():
    data = {f"k{n}": "" for n in range(store.MAX_DATA_KEYS)}
    out = _run("""(local, session, attempt) => [attempt(() => local.setItem("more", "")),
        attempt(() => local.setItem("k1", "x")) === undefined]""", data)
    assert out["result"] == ["QuotaExceededError", True]


def test_a_link_out_is_handed_to_the_viewer():
    here = "https://istota.example.com/istota/relics/a/document"
    out = _run(f"""(local, session, attempt, click) => [
        click("https://example.org/?a=b"), click("mailto:ann@example.org"), click("HTTP://example.org"),
        click({here!r} + "#part"), click("tel:123"), click("javascript:void 0"),
        click("https://example.org/", {{defaultPrevented: true}}), click({here!r})]""")
    assert out["result"] == [True, True, True, False, False, False, True, True]
    assert [message for message, _target in out["sent"]] == [
        {"type": "open", "url": "https://example.org/?a=b"},
        {"type": "open", "url": "mailto:ann@example.org"},
        {"type": "open", "url": "http://example.org/"},
    ]


# --- what will not load ------------------------------------------------------


@pytest.mark.parametrize("html, found", [
    ('<img src="https://example.org/a.png">', ["<img src> https://example.org/a.png"]),
    ('<img src="photos/a.png">', ["<img src> photos/a.png"]),
    ("<img src=//example.org/a.png>", ["<img src> //example.org/a.png"]),
    ('<script src="app.js"></script>', ["<script src> app.js"]),
    ('<script src="data:text/javascript,1"></script>', ["<script src> data:text/javascript,1"]),
    ('<link rel="stylesheet" href="https://example.org/a.css">', ["<link href> https://example.org/a.css"]),
    ('<link rel="stylesheet" href="data:text/css,a{}">', ["<link href> data:text/css,a{}"]),
    ('<link rel="icon" href="icon.png">', ["<link href> icon.png"]),
    ('<iframe src="https://example.org"></iframe>', ["<iframe src> https://example.org"]),
    ('<video poster="a.jpg"><source src="a.mp4"></video>', ["<video poster> a.jpg", "<source src> a.mp4"]),
    ('<object data="a.pdf"></object>', ["<object data> a.pdf"]),
    ('<svg><image href="a.png"/><use xlink:href="icons.svg#x"/></svg>',
     ["<image href> a.png", "<use xlink:href> icons.svg#x"]),
    ('<img srcset="a.png 1x,b.png 2x, data:image/png;base64,AA== 3x">',
     ["<img srcset> a.png", "<img srcset> b.png"]),
    ("<style>@import 'a.css'; b { background: url(b.png) }</style>", ["@import a.css", "url() b.png"]),
    ("<style>@import url(\"https://example.org/a.css\");</style>", ["@import https://example.org/a.css"]),
    ('<style>@font-face { src: url( "https://example.org/f.woff2" ) }</style>', ["url() https://example.org/f.woff2"]),
    ('<p style="background:url(&quot;c.png&quot;)">', ["url() c.png"]),
    ('<img src="a.png"><img src="a.png">', ["<img src> a.png"]),
])
def test_what_will_not_load_is_listed(html, found):
    assert document.unloadable_refs(html) == found


@pytest.mark.parametrize("html", [
    '<a href="https://example.org">a site</a> <a href="mailto:ann@example.org">Ann</a>',
    '<img src="data:image/png;base64,AA=="><img src=" DATA:image/gif;base64,AA==">',
    '<link rel="icon" href="data:image/png;base64,AA==">',
    '<style>@font-face { src: url(data:font/woff2;base64,AA==) } a { filter: url(#blur) }</style>',
    "<style>a { background: url(\"data:image/svg+xml,<svg><rect fill='url(b.png)'/></svg>\") }</style>",
    "<style>/* url(a.png) @import 'b.css' */ a::after { content: 'url(c.png)' }</style>",
    '<!-- <img src="a.png"> -->',
    '<script>const row = `<img src="${url}">`; x.src = "a.png";</script>',
    '<svg><use href="#dot"/></svg><iframe src="about:blank"></iframe><img src="">',
])
def test_what_loads_is_not(html):
    assert document.unloadable_refs(html) == []


def test_a_long_address_is_shortened():
    [found] = document.unloadable_refs(f'<img src="https://example.org/{"a" * 5000}">')
    assert len(found) < 250 and found.endswith("...")


@pytest.mark.parametrize("piece", ["url(", "/*", '"', "@import ", "url('"])
def test_unfinished_css_is_read_in_one_pass(piece):
    # A pattern that rescans from each start would not finish.
    document.unloadable_refs(f"<style>{piece * 300_000}</style>")


# --- ways out that no policy closes everywhere (decision 11) -------------------


@pytest.mark.parametrize("html, found", [
    ("<script>const p = new RTCPeerConnection()</script>", ["<script> RTCPeerConnection"]),
    ("<script>window.webkitRTCPeerConnection || window.mozRTCPeerConnection</script>",
     ["<script> webkitRTCPeerConnection", "<script> mozRTCPeerConnection"]),
    ("<script type=module>new WebTransport(u); x instanceof RTCDataChannel</script>",
     ["<script> WebTransport", "<script> RTCDataChannel"]),
    ("<script type='text/javascript'>window['RTCPeerConnection']; self?.[`WebTransport`]</script>",
     ["<script> RTCPeerConnection", "<script> WebTransport"]),
    ('<button onclick="new RTCPeerConnection()">x</button>', ["<button onclick> RTCPeerConnection"]),
    ("<script>const a = 'it\\'s', b = /[\"]/;\nnew RTCPeerConnection()</script>", ["<script> RTCPeerConnection"]),
    ('<link rel="preconnect" href="//example.org">', ["<link rel> preconnect", "<link href> //example.org"]),
    ('<link rel="PREFETCH dns-prefetch">', ["<link rel> prefetch dns-prefetch"]),
    ('<link rel=prerender href="#a"><link rel=modulepreload href="#a">',
     ["<link rel> prerender", "<link rel> modulepreload"]),
])
def test_an_open_way_out_is_listed(html, found):
    assert document.unloadable_refs(html) == found


@pytest.mark.parametrize("html", [
    "<h1>How RTCPeerConnection works</h1><p title='WebTransport'>preconnect, prefetch</p>",
    "<pre>new RTCPeerConnection()</pre><!-- new WebTransport() -->",
    "<a rel=preconnect href='https://example.org'>a</a>",
    "<script>const quiz = [{q: 'What is RTCPeerConnection?', a: \"WebTransport\"}, `RTCDataChannel`]</script>",
    "<script>// no RTCPeerConnection here\n/* nor WebTransport */ let MyWebTransport, WebTransports</script>",
    '<script type="application/json">{"topic": RTCPeerConnection}</script>',
    "<script>new RTCPeerConnection()",  # never closed, so a browser does not run it
    '<style>.WebTransport { content: "RTCPeerConnection" }</style>',
])
def test_a_page_about_one_is_not(html):
    assert document.unloadable_refs(html) == []


@pytest.mark.parametrize("piece", ["/*", "`", "'", '"', "a[", "a['", "\\"])
def test_an_unfinished_script_is_read_in_one_pass(piece):
    document.unloadable_refs(f"<script>WebTransport;{piece * 300_000}</script>")


@pytest.mark.parametrize("html, is_page", [
    (" \n<!doctype html>", True), ("\ufeff<h1>x", True), ("<?xml version='1.0'?><html>", True), ("<!-- a --><p>", True),
    ("", False), ("# Trip", False), ('{"a": 1}', False), ("< 5", False), ("<", False),
])
def test_what_counts_as_html(html, is_page):
    assert document.is_html(html) is is_page
