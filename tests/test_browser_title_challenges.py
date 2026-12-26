"""A challenge met by its window title on an ordinary read, in the profile's own window.

The title is what `xdotool getwindowname` prints for the page in the shipped
image, Chrome's suffix with it. The navigation wait, the title wait, the solver
and the xdotool helpers are real and run against `x11_screen.Screen`; the image
tier has the real X server and Chrome. A read through a VPN exit is
`test_browser_exit_challenges.py`'s.
"""

import subprocess
import types
from unittest.mock import MagicMock

import pytest

from tests.support.x11_screen import Screen
from tests.test_browser_exit_challenges import CHALLENGED, CHECKBOX, ON_SCREEN, PNG
from tests.test_browser_exit_reads import Page, loads
from tests.test_browser_user_scope import api, post  # noqa: F401 -- fixture and helper

URL = "https://news.example/a"
WINDOW = "100"


class Tab(Page):
    def close(self):
        pass

    def opener(self):
        return None


class Site:
    def __init__(self, module):
        self.module = module
        self.screen = Screen()
        self.page = Tab(None)
        self.page.shown["png"] = PNG
        self.screen.open(WINDOW, lambda: self.page.titles[0])
        self.screen.focus = WINDOW
        self.screen.on_click = self.pressed
        self.goes = loads
        self.after_arrival = lambda: None
        self.arrived = float("inf")
        self.page.wait_for_timeout = lambda ms: self.sleep(ms / 1000)
        self.typed = []
        self.answers_after = 0
        self.arriving = None
        self.steps = []
        self.now = [1000.0]
        self.blocked = True
        self.clears = True
        self.clears_at = None
        self.widget = True
        self.lands_on = None

    def navigate(self, url, **_kwargs):
        self.typed.append(url)
        self.now[0] += 1
        self.arriving = (self.now[0] + self.answers_after, url)
        self.tick()

    def tick(self):
        if self.arriving is None or self.now[0] < self.arriving[0]:
            return
        url, self.arriving = self.arriving[1], None
        self.goes(self.page, url)
        self.page.titles = [CHALLENGED if self.blocked else "News"]
        self.arrived = self.now[0]
        self.after_arrival()

    def sleep(self, seconds):
        self.now[0] += seconds
        self.tick()
        if self.clears_at is not None and self.now[0] - self.arrived > self.clears_at:
            self.clear()

    def pressed(self, window, x, y):
        self.steps.append("press")
        if (window, x, y) == (WINDOW, *ON_SCREEN) and self.clears:
            self.clear()

    def clear(self):
        self.blocked = False
        self.page.titles = ["News"]
        if self.lands_on:
            self.page.commit(self.lands_on)

    def did(self, step, result=None):
        def seam(*_args, **_kwargs):
            self.steps.append(step)
            return result
        return seam


@pytest.fixture
def site(api, monkeypatch):  # noqa: F811
    site = Site(api)
    clock = types.SimpleNamespace(
        time=lambda: site.now[0], monotonic=lambda: site.now[0], sleep=site.sleep)
    for module in (api, api.xdotool, api.visual, api.browsing):
        monkeypatch.setattr(module, "time", clock)
    context = MagicMock(pages=[site.page])
    context.new_page.return_value = site.page

    def get_context(inst, **_kwargs):
        inst.pw_context = context
        return context

    monkeypatch.setattr(api.chrome, "get_context", get_context)
    monkeypatch.setattr(api.xdotool, "subprocess", types.SimpleNamespace(
        run=site.screen.run, SubprocessError=subprocess.SubprocessError,
        TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(api.xdotool, "navigate", site.navigate)
    monkeypatch.setattr(api, "_navigate_and_wait", api.real_navigate_and_wait)
    monkeypatch.setattr(api, "_challenge_settle_pause", lambda: site.sleep(3.5))
    monkeypatch.setattr(api, "_capture_foreground", api.real_capture_foreground)
    monkeypatch.setattr(api.visual, "build_capture", api.real_build_capture)
    monkeypatch.setattr(api.browsing, "wait_for_datadome", site.did("datadome"))
    monkeypatch.setattr(api.browsing, "simulate_human_behavior", site.did("behaviour"))
    monkeypatch.setattr(api.browsing, "detect_captcha", lambda page: site.blocked)
    monkeypatch.setattr(api.browsing, "cloudflare_checkbox_target", lambda page: (
        (CHECKBOX, api.browsing.CF_TARGET_UNSOLVED) if site.blocked and site.widget
        else (None, api.browsing.CF_TARGET_NONE)))
    return site


@pytest.mark.parametrize("path", ["/browse", "/render"])
class TestAnOrdinaryRead:
    def test_it_is_pressed_before_anything_reads_the_page(self, site, path):
        body = post(site.module, path, url=URL).json
        assert (body["status"], body["challenge_solved"]) == ("ok", True)
        assert site.steps == ["press", "datadome", "behaviour"]
        assert site.typed == [URL]

    def test_the_answer_names_the_challenge(self, site, path):
        site.clears = False
        body = post(site.module, path, url=URL).json
        assert (body["status"], body["challenge"], body["challenge_press"]) == (
            "captcha", "just a moment", "still_challenged")
        assert site.steps == ["press"]

    def test_one_that_clears_by_itself_is_not_pressed(self, site, path):
        site.clears_at = 6
        body = post(site.module, path, url=URL).json
        assert body["status"] == "ok" and "challenge_solved" not in body
        assert site.steps == ["datadome", "behaviour"]

    @pytest.mark.parametrize(("clears_at", "status", "press"), [
        (15, "ok", None), (None, "captcha", "no_challenge")])
    def test_one_with_nothing_to_press_gets_longer_to_clear(self, site, path, clears_at, status, press):
        site.widget, site.clears_at = False, clears_at
        body = post(site.module, path, url=URL).json
        assert (body["status"], body.get("challenge_press")) == (status, press)
        assert "press" not in site.steps

    def test_a_clear_that_lands_on_another_host(self, site, path):
        site.lands_on = "https://other.example/"
        response = post(site.module, path, url=URL)
        assert (response.status_code, response.json["error"]) == (502, "navigation_mismatch")
        assert response.json["landed"] == "https://other.example/"

    def test_a_widget_found_on_the_page_is_checked_too(self, site, path):
        site.after_arrival = lambda: site.page.titles.__setitem__(0, "News")
        site.lands_on = "https://other.example/"
        response = post(site.module, path, url=URL)
        assert (response.status_code, response.json["error"]) == (502, "navigation_mismatch")

    @pytest.mark.parametrize("answers_after", [0.5, 2, 14])
    def test_a_challenge_that_arrives_late_on_a_used_tab(self, site, path, answers_after):
        """Until it does, the window shows the last page's title."""
        site.answers_after, site.clears = answers_after, False
        body = post(site.module, path, url=URL).json
        assert (body["status"], body["challenge"]) == ("captcha", "just a moment")
        assert site.steps == ["press"]

    def test_the_last_pages_challenge_is_not_the_new_pages(self, site, path):
        site.clears = False
        sid = post(site.module, path, url=URL).json["session_id"]
        site.blocked, site.answers_after, site.steps = False, 14, []
        body = post(site.module, path, session_id=sid, url="https://news.example/b").json
        assert body["status"] == "ok" and "challenge_solved" not in body
        assert site.steps == ["datadome", "behaviour"]

    def test_a_title_that_comes_up_in_the_pause_gets_its_wait(self, site, path, monkeypatch):
        real, waits = site.module.xdotool.wait_for_challenges, []

        def wait(**kwargs):
            waits.append(kwargs["timeout_s"])
            return real(**kwargs)

        monkeypatch.setattr(site.module.xdotool, "wait_for_challenges", wait)
        site.after_arrival = lambda: site.page.titles.__setitem__(0, "News")

        def pause():
            if site.blocked:
                site.page.titles = [CHALLENGED]

        monkeypatch.setattr(site.module, "_challenge_settle_pause", pause)
        assert post(site.module, path, url=URL).json["challenge_solved"] is True
        assert waits == [site.module.CHALLENGE_SELF_CLEAR_S] * 2 + [15]
        assert site.steps == ["press", "datadome", "behaviour"]

    def test_a_challenge_behind_a_redirect_to_another_host(self, site, path):
        """The host to stay on is the challenged page's, not the one typed."""
        def redirected(page, url):
            page.respond(page.request("https://www.news-site.example/a", redirected_from=page.request(url)))
            page.commit("https://www.news-site.example/a")

        site.goes = redirected
        body = post(site.module, path, url=URL).json
        assert (body["status"], body["challenge_solved"]) == ("ok", True)

    def test_a_challenge_on_a_page_nobody_asked_for_is_not_pressed(self, site, path):
        """The address bar went elsewhere, and the page there is a challenge."""
        def elsewhere(page, url):
            loads(page, "https://other.example/" if len(site.typed) == 1 else url)

        site.goes = elsewhere
        body = post(site.module, path, url=URL).json
        assert body["status"] == "ok"
        assert site.typed == [URL, URL]
        assert site.steps == ["press", "datadome", "behaviour"]


def test_extract_reads_the_passwords_once_the_challenge_is_gone(site):
    """The page is the site's own by then, so its password values are kept out of the answer."""
    def behaviour(*_args, **_kwargs):
        site.clear()

    site.module.browsing.simulate_human_behavior = behaviour
    asked = []
    site.page.evaluate = lambda script, *args: asked.append(script) or []
    assert post(site.module, "/extract", url=URL).json["status"] == "ok"
    assert site.module._PASSWORD_VALUES_JS in asked


# What `xdotool getwindowname` prints for these document titles in the shipped
# image, in the profile's window and in a fresh context's alike (Chrome 158).
@pytest.mark.parametrize(("printed", "title", "verdict"), [
    ("Just a moment... - Google Chrome", "Just a moment...", "just a moment"),
    ("Just a moment\u2026 - Google Chrome", "Just a moment\u2026", "just a moment"),
    ("Just a Moment - Lyrics - Google Chrome", "Just a Moment - Lyrics", None),
    ("How to install - Google Chrome - Google Chrome", "How to install - Google Chrome", None),
    ("Google Chrome - Google Chrome", "Google Chrome", None),
    ("127.0.0.1:8099/none - Google Chrome", "127.0.0.1:8099/none", None),
    ("about:blank - Google Chrome", "about:blank", None),
    ("", "", None),
])
def test_a_window_title_is_the_pages_own(site, printed, title, verdict):
    xdotool = site.module.xdotool
    site.screen.suffix = ""
    site.page.titles = [printed]
    for wid in (None, WINDOW):
        assert xdotool.window_title(wid, display=":100") == title
        assert xdotool.wait_for_challenges(timeout_s=2, wid=wid, display=":100") == verdict


def test_a_tab_whose_title_ends_like_chromes_is_still_told_apart(site):
    xdotool, visual = site.module.xdotool, site.module.visual
    site.page.titles = ["How to install - Google Chrome"]
    shown = xdotool.window_title(display=":100")
    assert visual.titles_agree(shown, "How to install - Google Chrome") is True
    assert visual.titles_agree(shown, "News") is False
