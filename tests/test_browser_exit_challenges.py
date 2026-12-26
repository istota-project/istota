"""A challenge met on a page read through a VPN exit is pressed in that page's own window.

The page is a second window of the user's Chrome, over the one with their
sign-ins, on a display with no window manager. The solver and the xdotool
helpers are real and run against `x11_screen.Screen`, which knows the window a
press reached. The image tier has the real X server and Chrome.
"""

import json
import struct
import time

import pytest

from tests.support.sleep_spy import sleep_spy
from tests.test_browser_exit_reads import (  # noqa: F401 -- fixtures and doubles
    ENDPOINTS, EXIT_WINDOW, PROFILE_WINDOW, URL, api, exits, loads, post,
)

CHALLENGED = "Just a moment..."
#: The checkbox in the page, and where that is on the screen: under 87 pixels of Chrome.
CHECKBOX, ON_SCREEN = (322, 232), (322, 319)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", 1439, 812)


class Site:
    """A site behind a challenge that a press on its checkbox clears."""

    def __init__(self, seen):
        self.exits = seen
        self.in_title = True
        self.blocked = True
        self.clears = True
        self.lands_on = None
        self.widget = True
        self.after_load = lambda: None

    def goes(self, page, url):
        loads(page, url)
        self.blocked = True
        if self.in_title:
            page.titles = [CHALLENGED]
        self.after_load()

    def pressed(self, window, x, y):
        if (window, x, y) == (EXIT_WINDOW, *ON_SCREEN) and self.clears:
            self.clear()

    def clear(self):
        self.blocked = False
        self.exits.page.titles = ["News"]
        if self.lands_on:
            self.exits.page.commit(self.lands_on)

    @property
    def presses(self):
        return self.exits.screen.clicks


@pytest.fixture
def site(exits, monkeypatch):  # noqa: F811
    module, site = exits.module, Site(exits)
    exits.goes = site.goes
    exits.prepare = lambda page: page.shown.update(png=PNG)
    exits.screen.on_click = site.pressed

    now, real = [0.0], time.time
    monkeypatch.setattr(time, "time", lambda: real() + now[0])

    def sleep(seconds):
        now[0] += seconds
        site.tick()

    site.tick = lambda: None
    site.slept = now
    sleep_spy(monkeypatch, time, record=False, on_sleep=sleep)
    monkeypatch.setattr(module, "_capture_foreground", module.real_capture_foreground)
    monkeypatch.setattr(module.visual, "build_capture", module.real_build_capture)
    monkeypatch.setattr(module.browsing, "detect_captcha", lambda page: site.blocked)
    monkeypatch.setattr(module.browsing, "cloudflare_checkbox_target", lambda page: (
        (CHECKBOX, module.browsing.CF_TARGET_UNSOLVED) if site.widget and site.blocked
        else (None, module.browsing.CF_TARGET_NONE)))
    return site


def read(site, path="/browse", **more):
    return post(site.exits.module, path, url=URL, exit="new_york", **more)


def presses_counted(site):
    seen = site.exits.module.app.test_client().get("/health", environ_overrides={
        "istota.browser_api_token_matched": True}).json["challenge_presses"]
    return seen["cleared"], seen["failed"]


@pytest.mark.parametrize("path", ENDPOINTS)
class TestAtEachEndpoint:
    @pytest.mark.parametrize("in_title", [True, False])
    def test_the_checkbox_is_pressed_and_the_page_read(self, site, path, in_title):
        site.in_title = in_title
        response = read(site, path)
        assert site.presses == [(EXIT_WINDOW, *ON_SCREEN)]
        assert response.status_code == 200, response.get_data()
        if path == "/screenshot":
            assert response.data == PNG
            assert json.loads(response.headers["X-Browse-Exit"])["name"] == "new_york"
        else:
            assert (response.json["status"], response.json["challenge_solved"]) == ("ok", True)
            assert response.json["exit"] == {"name": "new_york", "relay": "us-nyc-wg-301"}
        assert presses_counted(site) == (1, 0)

    def test_a_challenge_that_stays(self, site, path):
        site.clears = False
        response = read(site, path)
        assert (response.status_code, response.json["status"]) == (200, "captcha")
        assert response.json["challenge_press"] == "still_challenged"
        assert response.json["session_retained"] is False and "session_id" not in response.json
        assert response.json["exit"] == {"name": "new_york", "relay": "us-nyc-wg-301"}
        assert site.presses == [(EXIT_WINDOW, *ON_SCREEN)]
        assert presses_counted(site) == (0, 1)


class TestThePress:
    def test_the_profiles_window_came_over_it(self, site):
        site.after_load = lambda: site.exits.screen.run(["xdotool", "windowraise", PROFILE_WINDOW])
        assert read(site).json["status"] == "ok"
        assert site.presses == [(EXIT_WINDOW, *ON_SCREEN)]

    def test_a_window_that_cannot_be_raised_is_not_pressed(self, site):
        def under():
            site.exits.screen.run(["xdotool", "windowraise", PROFILE_WINDOW])
            site.exits.screen.stuck = {EXIT_WINDOW}

        site.after_load = under
        body = read(site).json
        assert (body["status"], body["challenge_press"]) == ("captcha", "window_not_raised")
        assert site.presses == []
        assert presses_counted(site) == (0, 0)

    @pytest.mark.parametrize("opened", [[], [EXIT_WINDOW, "300"]], ids=["none", "two"])
    def test_a_window_that_cannot_be_told_is_not_pressed(self, site, monkeypatch, opened):
        """None opened in time, or the person at the console opened another."""
        def open_window(page):
            for wid in opened:
                site.exits.screen.open(wid, lambda: page.titles[0])

        monkeypatch.setattr(site.exits, "open_window", open_window)
        try:
            body = read(site).json
        finally:
            if "300" in site.exits.screen.windows:
                site.exits.screen.close("300")
        assert (body["status"], body["challenge_press"]) == ("captcha", "window_not_found")
        assert site.presses == []

    def test_the_new_window_is_another_page(self, site, monkeypatch):
        monkeypatch.setattr(site.exits, "open_window",
                            lambda page: site.exits.screen.open(EXIT_WINDOW, lambda: "Bank"))
        site.in_title = False
        body = read(site).json
        assert (body["status"], body["challenge_press"]) == ("captcha", "tab_not_foreground")
        assert site.presses == []

    def test_no_window_of_the_profile_to_tell_it_from(self, site):
        """With none to compare with, the one that appears may be the profile's."""
        site.exits.screen.close(PROFILE_WINDOW)
        body = read(site).json
        assert (body["status"], body["challenge_press"]) == ("captcha", "window_not_found")
        assert site.presses == []
        site.exits.screen.open(PROFILE_WINDOW, lambda: "The user's own page")
        site.exits.screen.focus = PROFILE_WINDOW

    def test_a_page_read_without_a_challenge_needs_no_window(self, site, monkeypatch):
        monkeypatch.setattr(site.exits, "open_window", lambda page: None)
        monkeypatch.setattr(site.exits.module.browsing, "detect_captcha", lambda page: False)
        site.exits.goes = loads
        assert read(site).json["status"] == "ok"

    def test_one_that_clears_by_itself_is_not_pressed(self, site):
        def tick():
            if site.exits.contexts and site.slept[0] - loaded[0] > 6:
                site.clear()

        loaded = [float("inf")]
        site.after_load = lambda: loaded.__setitem__(0, site.slept[0])
        site.tick = tick
        body = read(site).json
        assert body["status"] == "ok" and "challenge_solved" not in body
        assert site.presses == []

    def test_it_is_never_pressed_twice(self, site, monkeypatch):
        """Cleared by its title, and then a widget on the page."""
        answers = [False, True]
        monkeypatch.setattr(site.exits.module.browsing, "detect_captcha", lambda page: answers.pop(0))
        body = read(site).json
        assert (body["status"], body["challenge_press"], body["challenge"]) == ("captcha", "still_challenged", None)
        assert len(site.presses) == 1
        assert presses_counted(site) == (0, 1)

    def test_no_cloudflare_checkbox(self, site):
        site.widget = False
        body = read(site).json
        assert (body["status"], body["challenge_press"]) == ("captcha", "no_challenge")
        assert site.presses == []

    def test_a_request_near_the_watchdog(self, site, monkeypatch):
        monkeypatch.setattr(site.exits.module, "CHALLENGE_SOLVE_BUDGET_S", -1)
        assert read(site).json["challenge_press"] == "no_time"
        assert site.presses == []

    @pytest.mark.parametrize("in_title", [True, False])
    def test_a_clear_that_lands_on_another_host(self, site, in_title):
        site.in_title = in_title
        site.lands_on = "https://other.example/"
        response = read(site)
        assert (response.status_code, response.json["error"]) == (502, "navigation_mismatch")

    def test_a_challenge_behind_a_redirect_to_another_host(self, site):
        """The host to stay on is the challenged page's, not the one asked for."""
        def redirected(page, url):
            page.respond(page.request("https://news-site.example/a", redirected_from=page.request(url)))
            page.commit("https://news-site.example/a")
            site.blocked, page.titles = True, [CHALLENGED]

        site.exits.goes = redirected
        body = read(site).json
        assert (body["status"], body["challenge_solved"]) == ("ok", True)

    def test_the_answer_names_the_challenge(self, site):
        site.clears = False
        assert read(site).json["challenge"] == "just a moment"

    def test_each_read_presses_again(self, site):
        site.clears = False
        assert [read(site).json["challenge_press"] for _ in range(2)] == ["still_challenged"] * 2
        assert len(site.presses) == 2


@pytest.mark.parametrize("on_top", [PROFILE_WINDOW, EXIT_WINDOW])
def test_the_chrome_window_is_the_profiles_while_an_exits_is_open(exits, on_top):  # noqa: F811
    """`xdotool search` lists windows bottom first, so a tie on size moved with the stacking."""
    screen, xdotool = exits.screen, exits.module.xdotool
    screen.open(EXIT_WINDOW, lambda: "News")
    try:
        assert xdotool.raise_window(on_top, display=":100")
        assert xdotool.chrome_wid(display=":100") == PROFILE_WINDOW
        assert xdotool.window_title(display=":100") == "The user's own page"
        assert xdotool.window_title(EXIT_WINDOW, display=":100") == "News"
    finally:
        screen.close(EXIT_WINDOW)
        xdotool.raise_window(PROFILE_WINDOW, display=":100")
