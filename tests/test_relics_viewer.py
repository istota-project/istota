"""The viewer's document: what goes into its markup, and which bundle files it names."""

import json
import re
from html.parser import HTMLParser

import pytest

from istota.relics import viewer

HOSTILE = "</title></script><img src=x onerror=alert(1)>\"'&"


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    folder = tmp_path / "render" / "relic-viewer"
    folder.mkdir(parents=True)
    (folder / "viewer.js").write_text("run()")
    (folder / "viewer.css").write_text("a{}")
    monkeypatch.setenv("ISTOTA_WEB_RENDER_DIR", str(tmp_path / "render"))
    return folder


class _Markup(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.tags, self.title, self._in = [], "", None
        self.feed(page)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self._in = tag

    def handle_data(self, data):
        if self._in == "title":
            self.title += data

    def handle_endtag(self, tag):
        self._in = None

    def only(self, tag):
        found = [attrs for name, attrs in self.tags if name == tag]
        assert len(found) == 1, (tag, found)
        return found[0]


def test_the_view_and_the_title_cannot_add_markup(bundle):
    plain = _Markup(viewer.page({"title": "Words"}, "Words", viewer.assets()))
    hostile = _Markup(viewer.page({"title": HOSTILE}, HOSTILE, viewer.assets()))

    assert [tag for tag, _ in hostile.tags] == [tag for tag, _ in plain.tags]
    assert hostile.title == HOSTILE
    assert json.loads(hostile.only("main")["data-view"]) == {"title": HOSTILE}


def test_the_page_runs_nothing_inline_and_holds_no_frame(bundle):
    """The script makes the frame, once it is listening for the frame's messages."""
    markup = _Markup(viewer.page({}, "Words", viewer.assets()))
    assert markup.only("script")["type"] == "module"
    assert {"iframe", "style"}.isdisjoint(tag for tag, _ in markup.tags)
    assert not [name for _, attrs in markup.tags for name in attrs if name.startswith("on") or name == "style"]


def test_the_page_says_something_where_the_script_never_runs(bundle):
    page = viewer.page({}, "Words", viewer.assets())
    assert viewer.NO_SCRIPT in re.search(r"<main[^>]*>(.*)</main>", page, re.S)[1]


def test_an_asset_is_named_by_its_content(bundle):
    first = viewer.assets()
    markup = _Markup(viewer.page({}, "Words", first))
    assert markup.only("script")["src"] == first.script.path
    assert {"rel": "stylesheet", "href": first.style.path} in [attrs for tag, attrs in markup.tags if tag == "link"]
    assert re.fullmatch(r"/istota/relics/viewer-[0-9a-f]{16}\.js", first.script.path)
    assert (first.script.content, first.style.content) == (b"run()", b"a{}")

    (bundle / "viewer.js").write_text("run(2)")
    second = viewer.assets()
    assert second.script.path != first.script.path
    assert second.style.path == first.style.path


@pytest.mark.parametrize("missing", ["viewer.js", "viewer.css"])
def test_a_half_built_bundle_is_no_bundle(bundle, missing):
    (bundle / missing).unlink()
    assert viewer.assets() is None


def test_the_page_reaches_the_edges_of_a_phone_and_names_a_colour_for_them(bundle):
    """Without `viewport-fit=cover` the iOS app reports no safe area and draws the page under the clock."""
    markup = _Markup(viewer.page({}, "Words", viewer.assets()))
    metas = {attrs.get("name"): attrs.get("content") for tag, attrs in markup.tags if tag == "meta"}
    assert "viewport-fit=cover" in metas["viewport"]
    assert re.fullmatch(r"#[0-9a-f]{6}", metas["theme-color"])
