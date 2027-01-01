"""A page read through a named VPN exit a task asked for: `exit` on the four page endpoints.

The endpoints, the budget and the wording of a failure are real. The context and
its page are doubles, and so are the X server and what the egress proxy recorded;
the image tier has the real ones. A challenge is `test_browser_exit_challenges.py`'s.
"""

import json
import subprocess
import types
from contextlib import contextmanager

import pytest

from tests.support.x11_screen import Screen
from tests.test_browser_user_scope import api, post  # noqa: F401 -- fixture and helper

URL = "https://news.example/a"
ENDPOINTS = ["/browse", "/render", "/screenshot", "/extract"]
EXITS = {"exits": {"new_york": ["us-nyc-wg-301", "us-nyc-wg-302"], "warsaw": ["pl-waw-wg-101"]},
         "hosts": {"news.example": "warsaw"}}
MARK = {"x-istota-refused": "per-start-mark"}
PROFILE_WINDOW, EXIT_WINDOW = "100", "200"
PDF_PROBE = {"pdfUrl": "https://news.example/a.pdf", "userAgent": "Chrome"}


class Page:
    """A Patchright page, as far as an exit read uses one. `goes` drives `goto`."""

    def __init__(self, goes):
        self.url = "about:blank"
        self.main_frame = types.SimpleNamespace(url=self.url)
        self.frames = []
        self.listeners = {}
        self.goes = goes
        self.went = []
        self.titles = ["News"]
        self.shown = {}
        self.context = types.SimpleNamespace(cookies=lambda urls: [])

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def emit(self, event, value):
        for callback in list(self.listeners.get(event, [])):
            callback(value)

    def request(self, url, redirected_from=None):
        request = types.SimpleNamespace(
            url=url, redirected_from=redirected_from, frame=self.main_frame, failure=None,
            is_navigation_request=lambda: True)
        self.emit("request", request)
        return request

    def respond(self, request, status=200, headers=None):
        self.emit("response", types.SimpleNamespace(
            url=request.url, status=status, headers=headers or {}, request=request))

    def commit(self, url):
        self.url = self.main_frame.url = url
        self.emit("framenavigated", self.main_frame)

    def fail(self, request, code):
        request.failure = f"net::{code}"
        self.emit("requestfailed", request)

    def goto(self, url, **options):
        self.went.append((url, options))
        self.goes(self, url)

    def title(self):
        return self.titles.pop(0) if len(self.titles) > 1 else self.titles[0]

    def evaluate(self, script, *args):
        return self.shown.get("pdf") if "pdfUrl" in script else []

    def content(self):
        return "<p>Example</p>"

    def inner_text(self, selector):
        return "Example"

    def bring_to_front(self):
        pass

    def query_selector_all(self, selector):
        return []

    def screenshot(self, full_page=False):
        return self.shown.get("png", b"image-bytes")

    def is_closed(self):
        return False

    def wait_for_timeout(self, ms):
        pass

    def wait_for_load_state(self, state, timeout=None):
        pass

    def wait_for_selector(self, selector, timeout=None):
        self.shown.setdefault("waited", []).append(selector)


def loads(page, url):
    page.respond(page.request(url))
    page.commit(url)


class Exits:
    """What the test sets up and what the endpoints did with it."""

    def __init__(self, module):
        self.module = module
        self.goes = loads
        self.contexts = []
        self.open = 0
        self.asked = []
        self.causes = {}
        self.relays = {"news.example": "us-nyc-wg-301"}
        self.prepare = lambda page: None
        self.screen = Screen()
        self.screen.open(PROFILE_WINDOW, lambda: "The user's own page")
        self.screen.focus = PROFILE_WINDOW

    @contextmanager
    def temporary_context(self, inst, **options):
        page = Page(self.goes)
        self.prepare(page)
        self.contexts.append((inst.user_id, options, page))
        self.open += 1

        def new_page():
            self.open_window(page)
            return page

        try:
            yield types.SimpleNamespace(new_page=new_page)
        finally:
            self.open -= 1
            if EXIT_WINDOW in self.screen.windows:
                self.screen.close(EXIT_WINDOW)

    def open_window(self, page):
        """A context's first page gets a window of its own, on top and focused."""
        self.screen.open(EXIT_WINDOW, lambda: page.titles[0])
        self.screen.focus = EXIT_WINDOW

    @property
    def page(self):
        return self.contexts[-1][2]


@pytest.fixture
def exits(api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("VPN_EXITS", json.dumps(EXITS))
    monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
    seen = Exits(api)

    def failure_cause(slot, host, port, since, exit_name=None):
        seen.asked.append((slot, exit_name, host, port))
        return seen.causes.get((host, port))

    def relay_used(slot, exit_name, host, port, since):
        return seen.relays.get(host)

    monkeypatch.setattr(api.egress_proxy, "failure_cause", failure_cause)
    monkeypatch.setattr(api.egress_proxy, "relay_used", relay_used)
    monkeypatch.setattr(api.chrome, "temporary_context", seen.temporary_context)
    monkeypatch.setattr(api, "_challenge_settle_pause", lambda: None)

    def typed(*args, **kwargs):
        raise AssertionError("this is for a page in the profile's window")

    for name in ("navigate", "xdo"):
        monkeypatch.setattr(api.xdotool, name, typed, raising=False)
    monkeypatch.setattr(api, "_navigate_and_wait", typed)
    monkeypatch.setattr(api, "_create_session", typed)
    monkeypatch.setattr(api.browsing, "simulate_human_behavior", typed)
    monkeypatch.setattr(api.xdotool, "subprocess", types.SimpleNamespace(
        run=seen.screen.run, SubprocessError=subprocess.SubprocessError,
        TimeoutExpired=subprocess.TimeoutExpired))
    yield seen
    # Whatever became of the read, nothing of it is left, and the next typed
    # address goes to the profile's window.
    assert seen.open == 0
    assert (seen.screen.stack, seen.screen.focus) == ([PROFILE_WINDOW], PROFILE_WINDOW)
    assert not api._temporary_contexts


def used(response):
    if response.is_json:
        return response.json.get("exit")
    return json.loads(response.headers["X-Browse-Exit"])


@pytest.mark.parametrize("path", ENDPOINTS)
class TestAtEachEndpoint:
    def test_the_page_is_read_in_a_context_of_that_exit(self, exits, path):
        response = post(exits.module, path, url=URL, exit="warsaw")

        assert response.status_code == 200, response.get_data()
        ((user, options, page),) = exits.contexts
        assert user == "alice"
        assert options == {"proxy": {"server": "http://127.0.0.1:9402"}, "no_viewport": True,
                           "accept_downloads": False}
        assert [url for url, _ in page.went] == [URL]
        assert used(response) == {"name": "warsaw", "relay": "us-nyc-wg-301"}
        assert exits.module._sessions == {}
        assert not any(page.listeners.values())

    def test_an_answer_without_an_exit_says_nothing_of_one(self, exits, path, monkeypatch):
        monkeypatch.setattr(exits.module, "_create_session", lambda owner=None: ("s", Page(loads)))
        monkeypatch.setattr(exits.module, "_navigate_and_wait", lambda *a, **k: None)
        monkeypatch.setattr(exits.module.browsing, "simulate_human_behavior", lambda *a, **k: None)
        response = post(exits.module, path, url=URL)
        assert response.status_code == 200, response.get_data()
        assert "X-Browse-Exit" not in response.headers
        assert not response.is_json or "exit" not in response.json
        assert exits.contexts == []

    @pytest.mark.parametrize(("asked", "error"), [
        ({"exit": "paris", "url": URL}, "unknown_exit"),
        ({"exit": "", "url": URL}, "unknown_exit"),
        ({"exit": ["warsaw"], "url": URL}, "unknown_exit"),
        ({"exit": {"name": "warsaw"}, "url": URL}, "unknown_exit"),
        ({"exit": 1, "url": URL}, "unknown_exit"),
        ({"exit": False, "url": URL}, "unknown_exit"),
        ({"exit": "warsaw"}, "exit_needs_url"),
        ({"exit": "warsaw", "url": ""}, "exit_needs_url"),
        ({"exit": "warsaw", "url": URL, "keep_session": True}, "exit_with_session"),
        ({"exit": "warsaw", "url": "file:///etc/passwd"}, None),
    ])
    def test_a_refusal_opens_nothing(self, exits, path, asked, error):
        response = post(exits.module, path, **asked)
        assert response.status_code == 400
        assert exits.contexts == []
        if error is not None:
            assert response.json["error"] == error
        if error == "unknown_exit":
            assert response.json["exits"] == ["default", "new_york", "warsaw"]
            assert "paris" not in response.get_data(as_text=True)

    def test_a_session_and_an_exit_do_not_go_together(self, exits, path):
        # Starts the user's browser, without which any session is a 404 first.
        assert post(exits.module, path, url=URL, exit="warsaw").status_code == 200
        exits.contexts.clear()
        session = {"user_id": "alice", "page": Page(loads), "last_used_at": 0, "owner": None}
        exits.module._sessions["tab"] = session
        response = post(exits.module, path, url=URL, exit="warsaw", session_id="tab")
        assert (response.status_code, response.json["error"]) == (400, "exit_with_session")
        assert exits.module._sessions == {"tab": session}
        assert exits.contexts == []

    @pytest.mark.parametrize("configured", ["", "{", '{"exits": {}, "hosts": {}}'])
    def test_no_exits_configured(self, exits, path, monkeypatch, configured):
        monkeypatch.setenv("VPN_EXITS", configured)
        for name in ("warsaw", "default", 7):
            response = post(exits.module, path, url=URL, exit=name)
            assert (response.status_code, response.json["error"]) == (400, "exits_not_configured")
        assert exits.contexts == []

    def test_a_private_address_is_refused_with_a_grant_or_without(self, exits, path):
        """The listener's 403 on plain http, which names no address of ours."""
        def refused(page, url):
            page.respond(page.request(url), 403, MARK)
            page.commit(url)

        exits.goes = refused
        response = post(exits.module, path, url="http://wiki.corp/", exit="new_york")
        assert (response.status_code, response.json["error"], response.json["url"]) == (
            403, "private_address_refused", "http://wiki.corp/")
        assert used(response) == {"name": "new_york", "relay": None}

    def test_a_page_that_did_not_load_says_why(self, exits, path):
        def fails(page, url):
            first = page.request(url)
            page.fail(page.request("https://moved.example/", redirected_from=first), "ERR_TUNNEL_CONNECTION_FAILED")
            page.commit("chrome-error://chromewebdata/")
            raise RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED")

        exits.goes = fails
        exits.causes["moved.example", 443] = "vpn_exit_unavailable"
        response = post(exits.module, path, url=URL, exit="new_york")
        assert response.status_code == 502
        body = response.json
        assert (body["error"], body["reason"], body["url"], body["vpn_exit"]) == (
            "navigation_failed", "vpn_exit_unavailable", "https://moved.example/", "new_york")
        assert body["exit"] == {"name": "new_york", "relay": None}
        # Asked of the exit's own listener, in this user's Chrome.
        assert exits.asked == [(0, "new_york", "moved.example", 443)]

    def test_no_room_in_the_users_budget_evicts_nothing(self, exits, path, monkeypatch):
        monkeypatch.setattr(exits.module, "MAX_SESSIONS", 1)
        kept = {"user_id": "alice", "page": Page(loads), "last_used_at": exits.module.time.time(),
                "created_at": exits.module.time.time(), "owner": None}
        exits.module._sessions["tab"] = kept
        monkeypatch.setattr(exits.module, "_evict_expired", lambda: None)
        response = post(exits.module, path, url=URL, exit="warsaw")
        assert response.status_code == 503
        assert response.json["retry_after_seconds"] == 30
        assert exits.module._sessions == {"tab": kept}
        assert exits.contexts == []

    def test_a_context_that_does_not_open_gives_its_place_back(self, exits, path, monkeypatch):
        @contextmanager
        def broken(inst, **options):
            raise RuntimeError("CDP is gone")
            yield

        monkeypatch.setattr(exits.module.chrome, "temporary_context", broken)
        response = post(exits.module, path, url=URL, exit="warsaw")
        assert (response.status_code, response.json["status"]) == (500, "error")
        assert response.json["exit"] == {"name": "warsaw", "relay": "us-nyc-wg-301"}


class TestTheRead:
    def test_the_tunnels_own_exit_by_name(self, exits):
        exits.relays.clear()
        response = post(exits.module, "/browse", url=URL, exit="default")
        assert exits.contexts[0][1]["proxy"] == {"server": "http://127.0.0.1:9400"}
        assert response.json["exit"] == {"name": "default", "relay": None}

    def test_the_relay_is_the_one_of_the_page_it_ended_on(self, exits):
        def moves(page, url):
            page.respond(page.request("https://other.example/b", redirected_from=page.request(url)))
            page.commit("https://other.example/b")

        exits.goes = moves
        exits.relays["other.example"] = "us-nyc-wg-302"
        response = post(exits.module, "/render", url=URL, exit="new_york")
        assert response.status_code == 200, response.json
        assert response.json["exit"] == {"name": "new_york", "relay": "us-nyc-wg-302"}

    def test_an_address_typed_without_a_scheme(self, exits):
        assert post(exits.module, "/browse", url="news.example/a", exit="warsaw").status_code == 200
        assert exits.page.went[0][0] == URL

    def test_a_download_is_not_a_page(self, exits):
        def downloads(page, url):
            page.fail(page.request(url), "ERR_ABORTED")
            raise RuntimeError("Page.goto: Download is starting")

        exits.goes = downloads
        response = post(exits.module, "/browse", url=URL, exit="warsaw")
        assert (response.status_code, response.json["error"], response.json["reason"]) == (
            502, "navigation_failed", "ERR_ABORTED")

    def test_a_slow_page_that_arrived_is_read(self, exits):
        def slow(page, url):
            loads(page, url)
            raise RuntimeError("Page.goto: Timeout 30000ms exceeded")

        exits.goes = slow
        assert post(exits.module, "/browse", url=URL, exit="warsaw").json["text"] == "Example"

    def test_a_page_that_never_arrived(self, exits):
        def silent(page, url):
            page.request(url)
            raise RuntimeError("Page.goto: Timeout 30000ms exceeded")

        exits.goes = silent
        response = post(exits.module, "/browse", url=URL, exit="warsaw")
        assert (response.status_code, response.json["error"], response.json["reason"]) == (
            502, "navigation_failed", "unknown")

    def test_it_waits_for_what_the_caller_asked(self, exits):
        post(exits.module, "/browse", url=URL, exit="warsaw", wait_for="#late")
        assert exits.page.shown["waited"] == ["#late"]

    def test_the_credential_scrub_applies(self, exits, monkeypatch):
        exits.module._credentials_by_user["alice"] = {"hunter2pass"}
        monkeypatch.setattr(exits.module.browsing, "extract_page_content", lambda *a, **k: {"text": "hunter2pass"})
        assert post(exits.module, "/browse", url=URL, exit="warsaw").json["text"] == "[REDACTED]"

    def test_a_large_screenshot_is_refused_as_before(self, exits, monkeypatch):
        monkeypatch.setattr(exits.module.visual, "MAX_SCREENSHOT_BYTES", 4)
        response = post(exits.module, "/screenshot", url=URL, exit="warsaw", full_page=True)
        assert response.status_code == 413
        assert used(response) == {"name": "warsaw", "relay": "us-nyc-wg-301"}

    def test_a_screenshot_has_no_frame_to_click_in(self, exits):
        response = post(exits.module, "/screenshot", url=URL, exit="warsaw")
        assert response.data == b"image-bytes"
        assert response.headers["X-Browse-Capture-Error"] == "not_on_an_exit"
        assert "X-Browse-Capture" not in response.headers

    @pytest.mark.parametrize("asked", [{"exit": "warsaw"}, {"measure": False}])
    def test_a_screenshot_says_which_site_it_is_of(self, exits, monkeypatch, asked):
        """Where no capture record does, or a caller that may not read some sites would have
        to refuse every one."""
        landing = "https://landing.example/x?" + "y" * 200_000

        def lands(page, url):
            page.respond(page.request(landing, redirected_from=page.request(url)))
            page.commit(landing)

        page = Page(loads)
        lands(page, URL)
        exits.goes = lands
        monkeypatch.setattr(exits.module, "_create_session", lambda owner=None: ("s", page))
        monkeypatch.setattr(exits.module, "_navigate_and_wait", lambda *a, **k: None)
        monkeypatch.setattr(exits.module.browsing, "simulate_human_behavior", lambda *a, **k: None)
        response = post(exits.module, "/screenshot", url=URL, **asked)
        assert response.data == b"image-bytes"
        assert json.loads(response.headers["X-Browse-Page-Site"]) == "https://landing.example"


class TestAPdf:
    @pytest.fixture
    def read(self, exits, monkeypatch):
        monkeypatch.setenv("BROWSER_PRIVATE_HOSTS", "wiki.corp")
        monkeypatch.setenv("BROWSER_OWN_HOSTS", "istota.example")
        exits.prepare = lambda page: page.shown.update(pdf=PDF_PROBE)
        calls = []
        pdf_text = exits.module.pdf_text

        def read_pdf(url, **options):
            calls.append((url, options))
            return pdf_text.PdfFailure(url, "pdf_unreadable")

        monkeypatch.setattr(pdf_text, "read_pdf", read_pdf)
        return calls

    @pytest.mark.parametrize("path", ["/browse", "/render"])
    def test_it_is_fetched_through_the_exit_with_no_grants(self, exits, read, path):
        response = post(exits.module, path, url="https://news.example/a.pdf", exit="new_york")
        assert response.status_code == 422, response.json
        ((url, options),) = read
        assert url == PDF_PROBE["pdfUrl"]
        assert options["private_hosts"] == () and options["own_hosts"] == ["istota.example"]
        way = options["vpn"].way("news.example", True)
        assert (way.exit, way.relays) == ("new_york", ("us-nyc-wg-301", "us-nyc-wg-302"))
        assert used(response) == {"name": "new_york", "relay": "us-nyc-wg-301"}

    def test_extract_says_it_has_no_elements(self, exits, read):
        response = post(exits.module, "/extract", url="https://news.example/a.pdf", exit="new_york")
        assert (response.status_code, response.json["error"]) == (422, "pdf_document")
        assert read == []


class TestTheIsolatedProfile:
    def _post(self, exits, owner, **data):
        headers = {"X-Istota-User": "__isolated__", **({"X-Istota-Owner": owner} if owner else {})}
        return exits.module.app.test_client().post("/browse", json=data, headers=headers)

    def test_it_may_read_by_an_exit(self, exits):
        assert self._post(exits, "task-1", url=URL, exit="warsaw").status_code == 200

    def test_it_needs_its_owner_first(self, exits):
        assert self._post(exits, None, url=URL, exit="warsaw").status_code == 403
        assert exits.contexts == []

    def test_another_tasks_tabs_are_not_in_its_budget(self, exits, monkeypatch):
        monkeypatch.setattr(exits.module, "MAX_SESSIONS", 1)
        monkeypatch.setattr(exits.module, "_evict_expired", lambda: None)
        exits.module._sessions["tab"] = {
            "user_id": "__isolated__", "page": Page(loads), "last_used_at": 0, "owner": "task-2"}
        assert self._post(exits, "task-1", url=URL, exit="warsaw").status_code == 200
        assert self._post(exits, "task-2", url=URL, exit="warsaw").status_code == 503


class TestHealth:
    @pytest.mark.parametrize(("configured", "names"), [
        (json.dumps(EXITS), ["default", "new_york", "warsaw"]),
        ("", []), ("{", []), ('{"exits": {}, "hosts": {}}', []),
    ])
    def test_it_lists_the_names_alone(self, api, monkeypatch, configured, names):  # noqa: F811
        monkeypatch.setenv("VPN_EXITS", configured)
        response = api.app.test_client().get("/health")
        assert response.json["vpn_exits"] == names
        assert "wg-" not in response.get_data(as_text=True)
