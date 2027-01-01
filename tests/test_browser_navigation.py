"""Navigation must not return a previous document as a successful fetch."""

import sys
import itertools
import types
from pathlib import Path
from unittest import mock

import pytest

from tests.support.browser_instance import browser_instance  # noqa: F401 -- autouse fixture

# Stub patchright before importing chrome -- chrome does
# `from patchright.sync_api import sync_playwright` at module top.
if "patchright" not in sys.modules:
    _patchright = types.ModuleType("patchright")
    _sync_api = types.ModuleType("patchright.sync_api")
    _sync_api.sync_playwright = mock.MagicMock(name="sync_playwright")
    _patchright.sync_api = _sync_api
    sys.modules["patchright"] = _patchright
    sys.modules["patchright.sync_api"] = _sync_api

# Stub markdownify -- browse_api imports render, which subclasses MarkdownConverter.
if "markdownify" not in sys.modules:
    _markdownify = types.ModuleType("markdownify")

    class _StubConverter:
        def __init__(self, **options):
            self.options = options

        def convert_hN(self, *a, **k):  # pragma: no cover - never converts here
            raise AssertionError("stub converter used for a real conversion")

    _markdownify.MarkdownConverter = _StubConverter
    sys.modules["markdownify"] = _markdownify

# Stub flask -- browse_api builds an app and registers routes at import time.
# Endpoint tests replace request and jsonify; no HTTP server runs here.
if "flask" not in sys.modules:
    _flask = types.ModuleType("flask")

    class _StubFlask:
        def __init__(self, *_a, **_k):
            pass

        def route(self, *_a, **_k):
            return lambda fn: fn

        def before_request(self, fn):
            return fn

        def teardown_request(self, fn):
            return fn

        def after_request(self, fn):
            return fn

    _flask.Flask = _StubFlask
    _flask.Response = type("Response", (), {})
    _flask.jsonify = lambda *a, **k: dict(*a, **k)
    _flask.request = types.SimpleNamespace()
    sys.modules["flask"] = _flask

_BROWSER_DIR = Path(__file__).resolve().parent.parent / "docker" / "browser"
if str(_BROWSER_DIR) not in sys.path:
    sys.path.insert(0, str(_BROWSER_DIR))

import chrome  # noqa: E402  (import after the stubs + path insert)

# Scope the skip to the one dependency that is genuinely optional here. bs4
# reaches the env transitively (yfinance, via the `markets` extra), so it can be
# absent. Skipping on `browse_api` itself would also swallow a syntax error or a
# new import in the module under test and report the whole file as skipped.
pytest.importorskip("bs4", reason="browser render module needs bs4")

import browse_api  # noqa: E402  (import after the stubs + path insert)



REQUESTED = "https://news.example/advisories/msg00411.html"
OLD = "https://news.example/advisories/msg00417.html"


class Page:
    def __init__(self):
        self.url = OLD
        self.main_frame = types.SimpleNamespace(url=OLD)
        self.listeners = {}
        self.pending = []
        self.fronted = 0

    def on(self, event, callback):
        self.listeners.setdefault(event, []).append(callback)

    def remove_listener(self, event, callback):
        self.listeners[event].remove(callback)

    def bring_to_front(self):
        self.fronted += 1

    def wait_for_timeout(self, milliseconds):
        for event, value in self.pending:
            if event == "framenavigated":
                self.url = value
                self.main_frame.url = value
                value = self.main_frame
            for callback in self.listeners.get(event, []):
                callback(value)
        self.pending.clear()

    def navigation(self, url, redirected_from=None, frame=None):
        req = types.SimpleNamespace(
            url=url, redirected_from=redirected_from,
            frame=frame or self.main_frame, is_navigation_request=lambda: True,
        )
        self.pending.append(("request", req))
        return req

    def fail(self, req, code):
        """Chrome's order for a page it cannot load: the failure, then its error page."""
        req.failure = f"net::{code}"
        self.pending.append(("requestfailed", req))

    def commit(self, url):
        self.pending.append(("framenavigated", url))

    def response(self, url, status=200, headers=None, frame=None, request=None):
        req = request or types.SimpleNamespace(
            url=url, frame=frame or self.main_frame, is_navigation_request=lambda: True,
        )
        self.pending.append(("response", types.SimpleNamespace(
            url=url, status=status, headers=headers or {}, request=req,
        )))


MARKER = {"x-istota-refused": "per-start-mark"}
METADATA = "http://169.254.169.254/latest/meta-data/"


@pytest.fixture
def navigation(monkeypatch):
    monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
    page = Page()
    monkeypatch.setattr(chrome, "connect_cdp", lambda inst: None)
    monkeypatch.setattr(chrome, "get_context", lambda inst: types.SimpleNamespace(pages=[page]))
    ticks = itertools.count()
    monkeypatch.setattr(browse_api, "time", types.SimpleNamespace(
        sleep=lambda _: None, monotonic=lambda: next(ticks),
    ))
    monkeypatch.setattr(browse_api.xdotool, "wait_for_challenges", lambda **kw: None)
    monkeypatch.setattr(browse_api.xdotool, "window_title", lambda *a, **kw: "News")
    navigate = mock.Mock()
    monkeypatch.setattr(browse_api.xdotool, "navigate", navigate)
    return page, navigate


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "screenshot", "extract"])
def test_wrong_document_is_an_error_at_each_endpoint(navigation, monkeypatch, endpoint):
    page, navigate = navigation
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"url": REQUESTED, "skip_behavior": True},
    ))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_create_session", lambda **kwargs: ("session", page))
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda p: False)
    close = mock.Mock()
    monkeypatch.setattr(browse_api, "_close_session", close)
    monkeypatch.setattr(browse_api.browsing, "wait_for_datadome", lambda p: None)
    monkeypatch.setattr(browse_api.browsing, "simulate_human_behavior", lambda p, *, display: None)
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda p: False)
    extract = mock.Mock(return_value={"url": OLD, "text": "Old advisory"})
    monkeypatch.setattr(browse_api.browsing, "extract_page_content", extract)

    result = getattr(browse_api, endpoint)()

    assert result == ({
        "status": "error", "error": "navigation_mismatch",
        "requested": REQUESTED, "landed": OLD,
    }, 502)
    assert navigate.call_count == 2
    extract.assert_not_called()
    close.assert_called_once_with("session")
    assert not any(page.listeners.values())


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "screenshot", "extract"])
def test_a_proxy_refusal_is_an_error_at_each_endpoint(navigation, monkeypatch, endpoint):
    page, navigate = navigation

    def refused(*a, **kw):
        page.response(METADATA, status=403, headers=MARKER)
        page.commit(METADATA)

    navigate.side_effect = refused
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"url": METADATA, "skip_behavior": True},
    ))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_create_session", lambda **kwargs: ("session", page))
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda p: False)
    close = mock.Mock()
    monkeypatch.setattr(browse_api, "_close_session", close)
    extract = mock.Mock(return_value={"url": METADATA, "text": "Refused"})
    monkeypatch.setattr(browse_api.browsing, "extract_page_content", extract)

    result = getattr(browse_api, endpoint)()

    assert result == ({
        "status": "error", "error": "private_address_refused", "url": METADATA,
    }, 403)
    assert navigate.call_count == 1
    extract.assert_not_called()
    close.assert_called_once_with("session")
    assert not any(page.listeners.values())


def test_a_refusal_names_the_address_chrome_asked_for(navigation):
    """Chrome rewrites a decimal host before the request; a redirect moves it too."""
    page, navigate = navigation
    landed = "http://127.0.0.1:9222/"

    def refused(*a, **kw):
        page.response(landed, status=403, headers=MARKER)
        page.commit(landed)

    navigate.side_effect = refused
    with pytest.raises(browse_api.AddressRefused) as raised:
        browse_api._navigate_and_wait(page, "http://2130706433:9222")
    assert (raised.value.url, raised.value.cause) == (landed, "private_address_refused")
    assert navigate.call_count == 1


def test_a_refusal_of_the_installs_own_name_says_so(navigation, causes):
    page, navigate = navigation
    own = "http://istota.example.com/"
    causes["istota.example.com", 80] = "own_address_refused"

    def refused(*a, **kw):
        page.response(own, status=403, headers=MARKER)
        page.commit(own)

    navigate.side_effect = refused
    with pytest.raises(browse_api.AddressRefused) as raised:
        browse_api._navigate_and_wait(page, own)
    assert (raised.value.url, str(raised.value)) == (own, "own_address_refused")
    assert navigate.call_count == 1


def test_an_upstream_403_is_a_page(navigation):
    page, navigate = navigation

    def forbidden(*a, **kw):
        page.response(REQUESTED, status=403)
        page.commit(REQUESTED)

    navigate.side_effect = forbidden
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


@pytest.mark.parametrize("response", [
    {"url": "http://public.example/", "status": 200, "headers": MARKER},
    {"url": "http://public.example/", "status": 403,
     "headers": {"x-istota-refused": "private_address"}},
    {"url": REQUESTED, "status": 403,
     "headers": {"x-istota-refused": "private_address"}},
])
def test_only_the_proxys_own_refusal_counts(navigation, response):
    page, navigate = navigation

    def served(*a, **kw):
        page.response(**response)
        page.commit(response["url"])

    navigate.side_effect = served
    assert browse_api._navigate_and_wait(page, response["url"]) is None


def test_with_no_mark_nothing_counts_as_a_refusal(navigation, monkeypatch):
    monkeypatch.delenv("BROWSER_REFUSAL_MARK")
    page, navigate = navigation

    def served(*a, **kw):
        page.response(REQUESTED, status=403, headers={"x-istota-refused": ""})
        page.commit(REQUESTED)

    navigate.side_effect = served
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


def test_a_refused_iframe_does_not_refuse_the_page(navigation):
    page, navigate = navigation

    def served(*a, **kw):
        page.response(METADATA, status=403, headers=MARKER, frame=object())
        page.commit(REQUESTED)

    navigate.side_effect = served
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


def test_a_refusal_the_page_moved_on_from_is_not_the_answer(navigation):
    page, navigate = navigation

    def served(*a, **kw):
        page.commit(REQUESTED)
        page.response(METADATA, status=403, headers=MARKER)
        page.commit(METADATA)
        page.commit(REQUESTED + "?next")

    navigate.side_effect = served
    assert browse_api._navigate_and_wait(page, REQUESTED) is None
    assert page.url == REQUESTED + "?next"


ERROR_PAGE = "chrome-error://chromewebdata/"


@pytest.fixture
def causes(monkeypatch):
    """What the egress proxy recorded, by (host, port), and what was asked of it."""
    known, asked = {}, []

    def failure_cause(slot, host, port, since, exit_name=None):
        assert exit_name is None
        asked.append((slot, host, port))
        return known.get((host, port))

    monkeypatch.setattr(browse_api.egress_proxy, "failure_cause", failure_cause, raising=False)
    known["asked"] = asked
    return known


def _fails(page, url, code, status=None):
    def drive(*a, **kw):
        req = page.navigation(url)
        if status is not None:
            page.response(url, status=status, request=req)
        page.fail(req, code)
        page.commit(ERROR_PAGE)
    return drive


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "screenshot", "extract"])
def test_a_page_that_did_not_load_says_why_at_each_endpoint(navigation, causes, monkeypatch, endpoint):
    page, navigate = navigation
    navigate.side_effect = _fails(page, REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED")
    causes["news.example", 443] = "connect_timeout"
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"url": REQUESTED, "skip_behavior": True},
    ))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_create_session", lambda **kwargs: ("session", page))
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda p: False)
    close = mock.Mock()
    monkeypatch.setattr(browse_api, "_close_session", close)

    result = getattr(browse_api, endpoint)()

    assert result == ({
        "status": "error", "error": "navigation_failed", "reason": "connect_timeout",
        "requested": REQUESTED, "landed": ERROR_PAGE, "url": REQUESTED,
        "net_error": "ERR_TUNNEL_CONNECTION_FAILED",
    }, 502)
    # A second navigation would wait the same timeout out again.
    assert navigate.call_count == 1
    close.assert_called_once_with("session")
    assert not any(page.listeners.values())


def _failed(page, url=REQUESTED):
    with pytest.raises(browse_api.NavigationFailed) as raised:
        browse_api._navigate_and_wait(page, url)
    return raised.value


@pytest.mark.parametrize(("url", "code", "status", "cause", "reason", "http_status", "tries"), [
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, "dns_failure", "dns_failure", None, 1),
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, "private_address_refused", "private_address_refused", None, 1),
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, "own_address_refused", "own_address_refused", None, 1),
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, "vpn_unavailable", "vpn_unavailable", None, 1),
    ("http://news.example/a", "ERR_HTTP_RESPONSE_CODE_FAILURE", 502, "vpn_no_ipv4", "vpn_no_ipv4", None, 1),
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, "vpn_exit_unavailable", "vpn_exit_unavailable", None, 1),
    # The proxy answers plain http itself, so its 502 is not the site's.
    ("http://news.example/a", "ERR_HTTP_RESPONSE_CODE_FAILURE", 502, "connection_refused",
     "connection_refused", None, 1),
    ("http://news.example/a", "ERR_HTTP_RESPONSE_CODE_FAILURE", 502, None, "http_error", 502, 2),
    # The same 407 from a site, over https and over plain http (both seen on Chrome 158).
    (REQUESTED, "ERR_UNEXPECTED_PROXY_AUTH", None, None, "http_error", 407, 1),
    ("http://news.example/a", "ERR_HTTP_RESPONSE_CODE_FAILURE", 407, None, "http_error", 407, 1),
    (REQUESTED, "ERR_HTTP_RESPONSE_CODE_FAILURE", 503, None, "http_error", 503, 2),
    # Chrome gave up on the tunnel first, with the proxy still trying addresses.
    (REQUESTED, "ERR_TIMED_OUT", None, "connect_timeout", "connect_timeout", None, 1),
    # Nothing recorded, or nothing to do with connecting: Chrome's own code, and a retry can help.
    (REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED", None, None, "ERR_TUNNEL_CONNECTION_FAILED", None, 2),
    (REQUESTED, "ERR_CONNECTION_RESET", None, None, "ERR_CONNECTION_RESET", None, 2),
])
def test_the_reason_a_page_did_not_load(
    navigation, causes, url, code, status, cause, reason, http_status, tries,
):
    page, navigate = navigation
    navigate.side_effect = _fails(page, url, code, status)
    causes["news.example", 443 if url.startswith("https") else 80] = cause
    failed = _failed(page, url)
    assert (failed.reason, failed.http_status, failed.net_error) == (reason, http_status, code)
    assert navigate.call_count == tries


def test_an_exits_failure_names_it(navigation, causes, monkeypatch):
    monkeypatch.setenv("VPN_EXITS", '{"exits": {"warsaw": []}, "hosts": {"news.example": "warsaw"}}')
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    page, navigate = navigation
    navigate.side_effect = _fails(page, REQUESTED, "ERR_TUNNEL_CONNECTION_FAILED")
    causes["news.example", 443] = "vpn_exit_unavailable"
    answer, _status = browse_api._navigation_error_response(_failed(page))
    assert (answer["reason"], answer["vpn_exit"]) == ("vpn_exit_unavailable", "warsaw")
    causes["news.example", 443] = "vpn_unavailable"
    answer, _status = browse_api._navigation_error_response(_failed(page))
    assert "vpn_exit" not in answer


def test_a_passing_failure_is_still_retried(navigation, causes):
    page, navigate = navigation

    def drive(*a, **kw):
        if navigate.call_count == 1:
            _fails(page, REQUESTED, "ERR_CONNECTION_RESET")()
        else:
            page.navigation(REQUESTED)
            page.commit(REQUESTED)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


def test_a_dead_page_nobody_asked_for_is_retried(navigation, causes):
    """The omnibox can go to a remembered address; the next try can reach the real one."""
    page, navigate = navigation
    causes["old.example", 443] = "dns_failure"

    def drive(*a, **kw):
        if navigate.call_count == 1:
            _fails(page, "https://old.example/", "ERR_TUNNEL_CONNECTION_FAILED")()
        else:
            page.navigation(REQUESTED)
            page.commit(REQUESTED)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


def test_an_iframe_or_a_superseded_navigation_is_not_the_pages_failure(navigation, causes):
    page, navigate = navigation

    def drive(*a, **kw):
        first = page.navigation(REQUESTED)
        last = page.navigation(REQUESTED)
        page.fail(page.navigation("https://ads.example/", frame=object()), "ERR_BLOCKED_BY_CLIENT")
        page.fail(first, "ERR_ABORTED")
        page.fail(last, "ERR_CERT_DATE_INVALID")
        page.commit(ERROR_PAGE)

    navigate.side_effect = drive
    assert _failed(page).reason == "ERR_CERT_DATE_INVALID"


def test_a_failed_iframe_does_not_fail_the_page(navigation, causes):
    page, navigate = navigation

    def drive(*a, **kw):
        page.navigation(REQUESTED)
        page.commit(REQUESTED)
        page.fail(page.navigation("https://ads.example/", frame=object()), "ERR_TUNNEL_CONNECTION_FAILED")

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


@pytest.mark.parametrize("how", ["http", "client"])
def test_a_redirect_to_a_dead_host_names_that_host(navigation, causes, how):
    """A script redirect used to answer ok with the text of Chrome's error page."""
    page, navigate = navigation
    dead = "https://gone.example:8443/next"
    causes["gone.example", 8443] = "dns_failure"

    def drive(*a, **kw):
        first = page.navigation(REQUESTED)
        if how == "client":
            page.commit(REQUESTED)
        req = page.navigation(dead, redirected_from=first if how == "http" else None)
        page.fail(req, "ERR_TUNNEL_CONNECTION_FAILED")
        page.commit(ERROR_PAGE)

    navigate.side_effect = drive
    failed = _failed(page)
    assert (failed.reason, failed.requested, failed.url) == ("dns_failure", REQUESTED, dead)
    assert navigate.call_count == 1


def test_a_connection_still_being_tried_at_the_deadline_is_named(navigation, causes):
    """Several black-holed addresses take longer than the caller's timeout, so
    Chrome has shown no error page yet and the tab is where it was."""
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.navigation(REQUESTED)
    causes["news.example", 443] = "connect_timeout"
    failed = _failed(page)
    assert (failed.reason, failed.landed, failed.net_error) == ("connect_timeout", OLD, None)
    assert navigate.call_count == 1


def test_chromes_own_reload_of_the_error_page_does_not_hide_the_failure(navigation, causes):
    """Chrome requests the page again by itself, about a second after showing its error."""
    page, navigate = navigation

    def drive(*a, **kw):
        _fails(page, REQUESTED, "ERR_CERT_DATE_INVALID")()
        page.navigation(REQUESTED)

    navigate.side_effect = drive
    assert _failed(page).reason == "ERR_CERT_DATE_INVALID"


def test_a_failure_reported_after_its_error_page_is_read(navigation, causes):
    page, navigate = navigation

    def drive(*a, **kw):
        req = page.navigation(REQUESTED)
        page.commit(ERROR_PAGE)
        page.fail(req, "ERR_CERT_DATE_INVALID")

    navigate.side_effect = drive
    assert _failed(page).reason == "ERR_CERT_DATE_INVALID"


def test_a_failed_case_substitution_is_retried_with_what_was_asked(navigation, causes):
    """The omnibox would go to the remembered spelling again; only page.goto does not."""
    page, navigate = navigation
    requested = "https://news.example/Article"
    navigate.side_effect = _fails(page, requested.lower(), "ERR_HTTP_RESPONSE_CODE_FAILURE", 404)

    def goto(url, **kw):
        page.navigation(url)
        page.commit(url)

    page.goto = mock.Mock(side_effect=goto)
    assert browse_api._navigate_and_wait(page, requested) is None
    assert (navigate.call_count, page.goto.call_count) == (1, 1)


@pytest.mark.parametrize(("requested", "went_to"), [
    ("http://news.example/a", "https://news.example/a"),
    ("https://news.example/a", "http://news.example/a"),
    ("news.example/a", "http://news.example/a"),
])
def test_a_failed_change_of_scheme_is_retried_on_the_keyboard(navigation, causes, requested, went_to):
    """page.goto is for the one address the omnibox cannot reach, and it reaches this one."""
    page, navigate = navigation
    page.goto = mock.Mock()
    navigate.side_effect = _fails(page, went_to, "ERR_CONNECTION_RESET")
    assert _failed(page, requested).reason == "ERR_CONNECTION_RESET"
    assert navigate.call_count == 2
    page.goto.assert_not_called()


@pytest.fixture
def new_session(navigation, monkeypatch):
    """Call an endpoint on a session the request creates; `closed` records its closing."""
    page, _ = navigation
    closed = mock.Mock()
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_create_session", lambda **kwargs: ("session", page))
    monkeypatch.setattr(browse_api, "_get_session", lambda session_id: {"page": page})
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda p: False)
    monkeypatch.setattr(browse_api, "_close_session", closed)

    def call(endpoint, **data):
        monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
            get_json=lambda: {"url": REQUESTED, **data}))
        return getattr(browse_api, endpoint)()

    call.closed = closed
    return call


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "screenshot", "extract"])
def test_a_redirect_target_is_scrubbed_at_each_endpoint(navigation, causes, new_session, monkeypatch, endpoint):
    page, navigate = navigation
    monkeypatch.setattr(browse_api, "_credential_values", {"hunter2-secret"})
    dead = "https://gone.example/cb?code=847291&key=hunter2-secret"
    causes["gone.example", 443] = "dns_failure"

    def drive(*a, **kw):
        first = page.navigation(REQUESTED)
        page.fail(page.navigation(dead, redirected_from=first), "ERR_TUNNEL_CONNECTION_FAILED")
        page.commit(ERROR_PAGE)

    navigate.side_effect = drive
    answer, _ = new_session(endpoint, mask_secrets=True)
    assert answer["reason"] == "dns_failure"
    assert "847291" not in answer["url"] and "hunter2-secret" not in answer["url"]
    # The values the session has filled in are scrubbed without being asked.
    answer, _ = new_session(endpoint)
    assert "847291" in answer["url"] and "hunter2-secret" not in answer["url"]


@pytest.mark.parametrize("endpoint", ["browse", "render_page"])
@pytest.mark.parametrize("error", ["navigation_failed", "navigation_mismatch", "private_address_refused"])
def test_an_error_keeps_no_session_the_caller_was_not_told_of(navigation, causes, new_session, endpoint, error):
    """`keep_session` on a new tab: with no session_id in the answer it only held a slot."""
    page, navigate = navigation

    def refused(*a, **kw):
        page.response(METADATA, status=403, headers=MARKER)
        page.commit(METADATA)

    navigate.side_effect = {
        "navigation_failed": _fails(page, REQUESTED, "ERR_CONNECTION_RESET"),
        "navigation_mismatch": lambda *a, **kw: page.commit(OLD),
        "private_address_refused": refused,
    }[error]
    answer, _ = new_session(endpoint, keep_session=True)
    assert answer["error"] == error and "session_id" not in answer
    new_session.closed.assert_called_once_with("session")

    new_session.closed.reset_mock()
    answer, _ = new_session(endpoint, keep_session=True, session_id="theirs")
    assert answer["error"] == error
    new_session.closed.assert_not_called()


def test_masking_leaves_the_reason_readable(monkeypatch):
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    code = "ERR_HTTP2_PROTOCOL_ERROR"
    url = "https://news.example/reset?code=847291"
    answer, status = browse_api._navigation_error_response(
        browse_api.NavigationFailed(url, ERROR_PAGE, url, code, code), mask_secrets=True)
    assert (status, answer["reason"], answer["net_error"]) == (502, code, code)
    assert "847291" not in answer["requested"] + answer["url"]


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "extract"])
def test_a_page_that_moves_to_a_dead_host_before_it_is_read_is_an_error(navigation, monkeypatch, endpoint):
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.commit(REQUESTED)
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"url": REQUESTED, "selector": "p"},
    ))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_create_session", lambda **kwargs: ("session", page))
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda p: False)
    close = mock.Mock()
    monkeypatch.setattr(browse_api, "_close_session", close)
    monkeypatch.setattr(browse_api.browsing, "wait_for_datadome", lambda p: None)
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda p: False)

    def moved(p, *, display):
        p.url = ERROR_PAGE

    monkeypatch.setattr(browse_api.browsing, "simulate_human_behavior", moved)
    answer, status = getattr(browse_api, endpoint)()
    assert (status, answer["error"], answer["reason"]) == (502, "navigation_failed", "unknown")
    close.assert_called_once_with("session")


def test_an_error_page_with_no_failure_seen_is_still_not_a_page(navigation, causes):
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.commit(ERROR_PAGE)
    assert _failed(page).reason == "unknown"
    assert causes["asked"] == [(0, "news.example", 443)] * 2


def test_retry_can_recover(navigation):
    page, navigate = navigation

    def drive(*args, **kwargs):
        if navigate.call_count == 2:
            page.navigation(REQUESTED)
            page.commit(REQUESTED)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None
    assert page.url == REQUESTED
    assert navigate.call_count == 2
    assert page.fronted == 2
    assert not any(page.listeners.values())


@pytest.mark.parametrize("redirect", ["http", "client", "none"])
def test_navigation_and_observed_redirects_are_allowed(navigation, redirect):
    page, navigate = navigation
    destination = "https://archive.example/advisory" if redirect != "none" else REQUESTED

    def drive(*args, **kwargs):
        requested = page.navigation(REQUESTED)
        if redirect == "client":
            page.commit(REQUESTED)
            page.navigation(destination)
        elif redirect == "http":
            page.navigation(destination, redirected_from=requested)
        page.commit(destination)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None
    assert page.url == destination
    assert navigate.call_count == 1
    assert not any(page.listeners.values())


def test_an_uncommitted_request_does_not_legitimize_the_old_page(navigation):
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.navigation(REQUESTED)
    with pytest.raises(RuntimeError, match="navigation_mismatch"):
        browse_api._navigate_and_wait(page, REQUESTED)
    assert navigate.call_count == 2


@pytest.mark.parametrize("wrong", [OLD, "https://other.example/", REQUESTED + "?page=2"])
def test_an_iframe_request_does_not_legitimize_a_wrong_navigation(navigation, wrong):
    page, navigate = navigation

    def drive(*a, **kw):
        page.navigation(REQUESTED, frame=object())
        page.navigation(wrong)
        page.commit(wrong)

    navigate.side_effect = drive
    with pytest.raises(RuntimeError, match="navigation_mismatch"):
        browse_api._navigate_and_wait(page, REQUESTED)


@pytest.fixture
def challenged(monkeypatch):
    monkeypatch.setattr(browse_api.xdotool, "wait_for_challenges", lambda **kw: "just a moment")
    monkeypatch.setattr(browse_api.xdotool, "window_title", lambda *a, **kw: "Just a moment...")


def test_challenge_does_not_retry_or_read_the_page(navigation, challenged):
    """`Page` has no way to evaluate, so a read of it would raise."""
    page, navigate = navigation

    def drive(*a, **kw):
        page.navigation(REQUESTED)
        page.commit(REQUESTED)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) == "just a moment"
    assert navigate.call_count == 1
    assert not any(page.listeners.values())


def test_a_challenge_on_another_document_is_a_mismatch(navigation, challenged):
    page, navigate = navigation

    def drive(*a, **kw):
        page.navigation(OLD)
        page.commit(OLD)

    navigate.side_effect = drive
    with pytest.raises(browse_api.NavigationMismatch):
        browse_api._navigate_and_wait(page, REQUESTED)
    assert navigate.call_count == 2


def test_a_challenge_that_clears_in_the_settle_pause_is_none(navigation, challenged, monkeypatch):
    page, navigate = navigation
    titles = ["Just a moment..."]
    monkeypatch.setattr(browse_api.xdotool, "window_title", lambda *a, **kw: titles[0])
    monkeypatch.setattr(browse_api, "_challenge_settle_pause", lambda: titles.__setitem__(0, "News"))

    def drive(*a, **kw):
        page.navigation(REQUESTED)
        page.commit(REQUESTED)

    navigate.side_effect = drive
    assert browse_api._navigate_and_wait(page, REQUESTED) is None


@pytest.mark.parametrize(("requested", "landed"), [
    ("https://news.example", "https://news.example/"),
    ("news.example", "https://news.example/"),
    ("news.example", "http://news.example/"),
    ("http://news.example/", "https://news.example/"),
    ("https://NEWS.example:443/a#section", "https://news.example/a"),
    ("https://news.example/café", "https://news.example/caf%C3%A9"),
    ("https://news.example/advisories/../article", "https://news.example/article"),
    ("https://news.example/a/./b", "https://news.example/a/b"),
    ("https://news.example/a/%2E%2e/b", "https://news.example/b"),
    ("https://news.example/a/.%2e/b", "https://news.example/b"),
    ("https://news.example/a/..", "https://news.example/"),
    ("https://news.example/a/.", "https://news.example/a/"),
    ("https://news.example/../../b", "https://news.example/b"),
    ("https://news.example/a//../b", "https://news.example/a/b"),
])
def test_browser_url_spelling_and_upgrade(navigation, requested, landed):
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.commit(landed)
    assert browse_api._navigate_and_wait(page, requested) is None
    assert page.url == landed
    assert navigate.call_count == 1


@pytest.mark.parametrize(("requested", "landed"), [
    ("https://ja.wikipedia.org/wiki/日本語", "https://ja.wikipedia.org/wiki/%E6%97%A5%E6%9C%AC%E8%AA%9E"),
    ("ja.wikipedia.org/wiki/日本語", "https://ja.wikipedia.org/wiki/%E6%97%A5%E6%9C%AC%E8%AA%9E"),
    ("https://news.example/?q=zażółć", "https://news.example/?q=za%C5%BC%C3%B3%C5%82%C4%87"),
    ("https://bücher.example/", "https://xn--bcher-kva.example/"),
])
def test_the_typed_ascii_form_still_matches_where_chrome_lands(navigation, requested, landed):
    """Every endpoint hands `_navigate_and_wait` what `literal_url` returned."""
    page, navigate = navigation
    typed = browse_api.xdotool.literal_url(requested)
    assert typed.isascii()
    navigate.side_effect = lambda *a, **kw: page.commit(landed)
    assert browse_api._navigate_and_wait(page, typed) is None
    assert navigate.call_count == 1


def test_stale_matching_url_without_a_commit_is_not_success(navigation):
    page, navigate = navigation
    page.url = REQUESTED
    with pytest.raises(RuntimeError, match="navigation_mismatch"):
        browse_api._navigate_and_wait(page, REQUESTED)
    assert navigate.call_count == 2


def test_no_navigation_from_blank_fails_cleanly(navigation):
    page, navigate = navigation
    page.url = "about:blank"
    with pytest.raises(RuntimeError, match="navigation_mismatch"):
        browse_api._navigate_and_wait(page, REQUESTED)
    assert navigate.call_count == 2


def test_a_slow_commit_is_waited_for(navigation):
    page, navigate = navigation
    dispatch = page.wait_for_timeout
    waits = []

    def pump(ms):
        waits.append(ms)
        if waits.count(100) == 2:
            page.commit(REQUESTED)
        dispatch(ms)

    page.wait_for_timeout = pump
    assert browse_api._navigate_and_wait(page, REQUESTED) is None
    assert waits.count(100) == 2
    assert navigate.call_count == 1


@pytest.mark.parametrize(("requested", "landed"), [
    ("https://news.example/a//b", "https://news.example/a/b"),
    ("https://news.example/a%2Fb", "https://news.example/a/b"),
    ("https://news.example/a/.../b", "https://news.example/a/b"),
])
def test_path_normalization_does_not_merge_distinct_documents(navigation, requested, landed):
    page, navigate = navigation
    navigate.side_effect = lambda *a, **kw: page.commit(landed)
    with pytest.raises(RuntimeError, match="navigation_mismatch"):
        browse_api._navigate_and_wait(page, requested)
    assert navigate.call_count == 2


@pytest.mark.parametrize(("requested", "remembered"), [
    ("https://news.example/search?q=a&gl=us", "https://news.example/search?q=a&gl=US"),
    ("https://news.example/Article", "https://news.example/article"),
    ("news.example/Article", "https://news.example/article"),
])
def test_an_omnibox_case_substitution_is_retried_with_what_was_asked(navigation, requested, remembered):
    # Chrome's omnibox folds case against addresses it remembers, so the typed
    # spelling never reaches the server, on either attempt.
    page, navigate = navigation
    goto = mock.Mock(side_effect=lambda url, **kw: page.commit(url))
    page.goto = goto

    def typed(*a, **kw):
        page.navigation(remembered)
        page.commit(remembered)

    navigate.side_effect = typed
    assert browse_api._navigate_and_wait(page, requested) is None
    assert navigate.call_count == 1
    verbatim = requested if "://" in requested else "https://" + requested
    goto.assert_called_once_with(verbatim, wait_until="commit", timeout=30000)
    page.wait_for_timeout(1)
    assert page.url == verbatim
    assert not any(page.listeners.values())


def test_a_verbatim_retry_follows_a_real_redirect(navigation):
    page, navigate = navigation
    requested = "https://news.example/search?gl=us"
    remembered = "https://news.example/search?gl=US"

    def verbatim(url, **kw):
        first = page.navigation(url)
        page.navigation(remembered, redirected_from=first)
        page.commit(remembered)

    page.goto = mock.Mock(side_effect=verbatim)

    def typed(*a, **kw):
        page.navigation(remembered)
        page.commit(remembered)

    navigate.side_effect = typed
    assert browse_api._navigate_and_wait(page, requested) is None
    page.goto.assert_called_once()
    assert page.url == remembered


def test_a_failed_verbatim_retry_is_still_a_mismatch(navigation):
    page, navigate = navigation
    requested = "https://news.example/Article"
    remembered = "https://news.example/article"
    page.goto = mock.Mock(side_effect=RuntimeError("net::ERR_ABORTED"))

    def typed(*a, **kw):
        page.navigation(remembered)
        page.commit(remembered)

    navigate.side_effect = typed
    with pytest.raises(browse_api.NavigationMismatch) as raised:
        browse_api._navigate_and_wait(page, requested)
    assert raised.value.landed == remembered
    assert not any(page.listeners.values())


@pytest.mark.parametrize("wrong", [OLD, "https://other.example/", REQUESTED + "?page=2"])
def test_a_wrong_document_is_never_retried_outside_the_omnibox(navigation, wrong):
    page, navigate = navigation
    page.goto = mock.Mock()
    navigate.side_effect = lambda *a, **kw: page.commit(wrong)
    with pytest.raises(browse_api.NavigationMismatch):
        browse_api._navigate_and_wait(page, REQUESTED)
    assert navigate.call_count == 2
    page.goto.assert_not_called()


def test_extract_keeps_textless_controls_and_scrubs_before_truncation(monkeypatch):
    page = mock.Mock()
    page.url = 'https://example.com/'
    page.is_closed.return_value = False
    field = mock.Mock()
    field.inner_text.return_value = ''
    field.evaluate.return_value = {
        'text': 'Search', 'html': '<input value="vault&amp;secret">',
        'tag': 'input', 'type': 'text', 'value': 'vault&secret',
        'value_present': True, 'name': 'query', 'checked': False,
    }
    page.query_selector_all.return_value = [field]
    page.evaluate.return_value = []
    monkeypatch.setattr(browse_api, '_credential_values', {'vault&secret'}, raising=False)
    monkeypatch.setattr(browse_api, '_cleanup_expired', lambda **kwargs: None)
    monkeypatch.setattr(browse_api, '_get_session', lambda _: {'page': page})
    monkeypatch.setattr(browse_api.chrome, 'connect_cdp', lambda inst: None)
    monkeypatch.setattr(browse_api, 'request', types.SimpleNamespace(
        get_json=lambda: {'session_id': 's1', 'selector': 'input', 'max_chars': 25}))
    monkeypatch.setattr(browse_api, 'jsonify', lambda value: value)
    result = browse_api.extract()
    assert result['count'] == 1
    entry = result['elements'][0]
    assert entry['text'] == 'Search'
    assert 'value' not in entry
    assert entry['value_present'] is True
    assert entry['checked'] is False
    assert 'vault' not in str(result)


@pytest.mark.parametrize('passwords, entry, expected', [
    ([], {'text': '', 'html': '', 'tag': 'input', 'value': 'typed query',
          'checked': True}, {'value': 'typed query', 'checked': True}),
    (['secret', 'default-secret'],
     {'text': 'secret', 'html': '<input value="default-secret">',
      'value_present': True, 'type': 'password'},
     {'text': '[REDACTED]', 'html': '<input value="[REDACTED]">',
      'value_present': True}),
    (["a\"b'c"],
     {'text': '', 'html': "<input type=\"password\" value=\"a&quot;b'c\">"},
     {'html': '<input type="password" value="[REDACTED]">'}),
    ([], {'text': 'Photo', 'html': '', 'src': '/photo.png', 'alt': 'Photo'},
     {'src': '/photo.png', 'alt': 'Photo'}),
    (['817'], {'text': '', 'html': '', 'tag': 'input', 'value': '48170'},
     {'value': '48170'}),
    (['817'], {'text': '', 'html': '', 'tag': 'input', 'value': 'cvc 817'},
     {'value': None}),
])
def test_extract_live_state_and_password_reflections(monkeypatch, passwords, entry, expected):
    page = mock.Mock()
    page.url = 'https://example.com/'
    page.is_closed.return_value = False
    field = mock.Mock()
    field.evaluate.return_value = entry
    page.query_selector_all.return_value = [field]
    page.evaluate.return_value = passwords
    monkeypatch.setattr(browse_api, '_credential_values', set())
    monkeypatch.setattr(browse_api, '_cleanup_expired', lambda **kwargs: None)
    monkeypatch.setattr(browse_api, '_get_session', lambda _: {'page': page})
    monkeypatch.setattr(browse_api.chrome, 'connect_cdp', lambda inst: None)
    monkeypatch.setattr(browse_api, 'request', types.SimpleNamespace(
        get_json=lambda: {'session_id': 's1', 'selector': '*'}))
    monkeypatch.setattr(browse_api, 'jsonify', lambda value: value)
    result = browse_api.extract()
    assert result['count'] == 1
    for key, value in expected.items():
        assert result['elements'][0].get(key) == value
    field.evaluate.assert_called_once_with(browse_api._EXTRACT_ELEMENT_JS, [])


def test_credential_fill_registers_before_failed_evaluation(monkeypatch):
    page = mock.Mock()
    page.wait_for_selector.return_value.evaluate.side_effect = RuntimeError('input failed')
    page.wait_for_selector.return_value.owner_frame.return_value.url = 'https://example.com/login'
    monkeypatch.setattr(browse_api, '_credential_values', set())
    monkeypatch.setattr(browse_api.visual, 'bring_to_front',
                        lambda *a, display: types.SimpleNamespace(ok=False, detail='hidden'))
    with pytest.raises(RuntimeError, match='input failed'):
        browse_api._selector_action({}, page, {
            'type': 'fill', 'selector': '#token', 'value': 'api-secret',
            'credential': True, 'bound_hosts': ['example.com'],
        })
    assert browse_api._credential_values == {'api-secret'}
    page.wait_for_selector.return_value.evaluate.assert_called_once_with(
        browse_api._CREDENTIAL_FILL_JS, {'value': 'api-secret', 'origin': 'https://example.com'})


def test_credential_fill_waits_for_field_before_marking(monkeypatch):
    page = mock.Mock()
    handle = mock.Mock()
    events = []

    def wait_for_field(selector, **kwargs):
        events.append('wait')
        return handle

    page.wait_for_selector.side_effect = wait_for_field
    page.eval_on_selector.side_effect = RuntimeError('field not inserted yet')
    handle.owner_frame.return_value.url = 'https://example.com/login'
    def evaluate(script, args):
        events.append('fill')
        return {'ok': True}
    handle.evaluate.side_effect = evaluate
    monkeypatch.setattr(browse_api, '_credential_values', set())
    monkeypatch.setattr(browse_api.visual, 'bring_to_front',
                        lambda *a, display: types.SimpleNamespace(ok=False, detail='hidden'))
    result = browse_api._selector_action({}, page, {
        'type': 'fill', 'selector': '#password', 'value': 'fixture-secret',
        'credential': True, 'bound_hosts': ['example.com'],
    })
    assert result['ok'] is True
    assert events == ['wait', 'fill']
    page.wait_for_selector.assert_called_once_with(
        '#password', state='visible', timeout=browse_api.SELECTOR_TIMEOUT_MS)


def test_extract_javascript_reads_live_properties_and_withholds_sensitive_values():
    import json
    import shutil
    import subprocess

    node = shutil.which('node')
    if not node:
        pytest.skip('node is needed to execute the browser extraction script')
    script = r'''
const extract = eval(process.argv[1]);
function field(tag, attrs, props = {}) {
  return {tagName: tag, innerText: '', innerHTML: '',
          getAttribute: name => attrs[name] ?? null, ...props};
}
const controls = [
  field('INPUT', {name: 'search', value: 'old'}, {value: 'typed', checked: false}),
  field('INPUT', {type: 'checkbox'}, {value: 'on', checked: true}),
  field('SELECT', {name: 'quantity'}, {value: '3', innerText: 'One Two Three'}),
  field('IMG', {src: '/photo.png', alt: 'Photo'}),
  field('BUTTON', {'aria-label': 'Close'}),
  field('INPUT', {type: 'password'}, {type: 'password', value: 'hidden'}),
];
console.log(JSON.stringify(controls.map(el => extract(el, []))));
'''
    result = subprocess.run([node, '-e', script, browse_api._EXTRACT_ELEMENT_JS],
                            capture_output=True, text=True, check=True)
    entries = json.loads(result.stdout)
    assert entries[0]['value'] == 'typed'
    assert entries[0]['text'] == 'search'
    assert entries[1]['checked'] is True
    assert entries[2]['value'] == '3'
    assert entries[3]['src'] == '/photo.png'
    assert entries[3]['text'] == 'Photo'
    assert entries[4]['text'] == 'Close'
    for entry in entries[5:]:
        assert 'value' not in entry
        assert entry['value_present'] is True


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "interact"])
def test_captcha_names_operator_instance_and_routes_console(navigation, monkeypatch, endpoint):
    from urllib.parse import parse_qs, urlsplit, unquote

    page, _ = navigation
    monkeypatch.setattr(browse_api, "_navigate_and_wait", lambda *a, **k: None)
    inst = types.SimpleNamespace(user_id="alice: team", slot=1, display=":101")
    monkeypatch.setattr(browse_api, "_instance", inst)
    monkeypatch.setenv("BROWSER_VNC_URL", "https://console.example/vnc.html")
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"session_id": "session", "url": REQUESTED, "skip_behavior": True, "actions": []},
    ))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda sid: {"page": page})
    monkeypatch.setattr(browse_api, "_session_page", lambda session: page)
    monkeypatch.setattr(browse_api, "_foreground_tabs", lambda page: ([], []))
    monkeypatch.setattr(browse_api, "_page_is_gone", lambda page: False)
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda page: True)
    monkeypatch.setattr(browse_api.browsing, "wait_for_datadome", lambda page: None)
    monkeypatch.setattr(browse_api.browsing, "simulate_human_behavior", lambda *a, **k: None)
    result = getattr(browse_api, endpoint)()
    assert result["status"] == "captcha"
    assert result["instance"] == {"user": "alice: team", "slot": 1}
    assert "operator" in result["message"]
    path = parse_qs(urlsplit(result["vnc_url"]).query)["path"][0]
    assert unquote(parse_qs(urlsplit(path).query)["token"][0]) == inst.user_id
    if endpoint == "interact":
        assert result["actions"] == []


@pytest.mark.parametrize("origin,hosts", [
    ("https://evil.example", ["portal.example"]),
    ("http://portal.example", ["portal.example"]),
    ("https://portal.example:8443", ["portal.example"]),
    ("https://portal.example", []),
])
def test_credential_origin_refused_before_input(monkeypatch, origin, hosts):
    page = mock.Mock()
    page.wait_for_selector.return_value.owner_frame.return_value.url = origin
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result = browse_api._selector_action({}, page, {
        "type": "fill", "selector": "#password", "value": "fixture-password",
        "credential": True, "bound_hosts": hosts,
    })
    assert result["error"] == "credential_origin_mismatch"
    page.fill.assert_not_called()
    page.wait_for_selector.return_value.fill.assert_not_called()


def test_credential_fill_never_dispatches_to_current_focus(monkeypatch):
    page = mock.Mock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = "https://portal.example/login"
    handle.evaluate.return_value = {"ok": True}
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result = browse_api._selector_action({}, page, {
        "type": "fill", "selector": "#password", "value": "fixture-password",
        "credential": True, "bound_hosts": ["portal.example"],
    })
    assert result["ok"] is True
    # Patchright's handle.fill internally calls page.keyboard.insertText.
    # It can target another frame if a focus handler steals the focus.
    handle.fill.assert_not_called()
    page.fill.assert_not_called()
    handle.evaluate.assert_called_once_with(browse_api._CREDENTIAL_FILL_JS,
                                           {"value": "fixture-password", "origin": "https://portal.example"})


@pytest.mark.parametrize("endpoint", ["browse", "render_page"])
def test_page_reads_scrub_registered_card_values(monkeypatch, endpoint):
    page = mock.Mock()
    page.url = "https://shop.example/"
    page.is_closed.return_value = False
    page.content.return_value = "<p>4242424242424242</p>"  # a test card: private-data-ok
    page.title.return_value = "817"
    monkeypatch.setattr(browse_api, "_credential_values", {"4242" * 4, "817"})
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kwargs: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda _: {"page": page})
    monkeypatch.setattr(browse_api.chrome, "connect_cdp", lambda inst: None)
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda page: None)
    monkeypatch.setattr(browse_api.browsing, "extract_page_content", lambda *a, **kw: {
        "text": "4242" * 4, "links": [{"href": "https://shop.example/817"}]})
    monkeypatch.setattr(browse_api, "_collect_frames", lambda *a: ([], False))
    monkeypatch.setattr(browse_api.render, "to_markdown", lambda html, **kw: {"markdown": html})
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(
        get_json=lambda: {"session_id": "s1"}))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    result = getattr(browse_api, endpoint)()
    assert result["status"] == "ok"
    assert "4242" not in str(result)
    assert "817" not in str(result)


def test_browse_scrubs_before_text_and_link_windows():
    page = mock.Mock()
    page.title.return_value = "Checkout"
    page.url = "https://shop.example"
    secret = "4242" * 4
    page.inner_text.return_value = secret
    link = mock.Mock()
    link.inner_text.return_value = "x" * 95 + secret
    link.get_attribute.return_value = "/receipt"
    page.query_selector_all.return_value = [link]
    result = browse_api.browsing.extract_page_content(
        page, max_chars=8, scrub=lambda value: browse_api._scrub_extracted(value, {secret}),
    )
    assert result["text"] == "[REDACTE"
    assert "4242" not in str(result)


def test_card_failure_does_not_log_value(monkeypatch, caplog):
    page = mock.Mock(url="https://shop.example/pay")
    secret = "4242" * 4
    monkeypatch.setattr(browse_api, "_credential_values", {secret})
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kw: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda _: {"page": page})
    monkeypatch.setattr(browse_api, "_session_page", lambda _: page)
    monkeypatch.setattr(browse_api.chrome, "connect_cdp", lambda _: None)
    monkeypatch.setattr(browse_api, "_foreground_tabs", lambda _: ([], []))
    monkeypatch.setattr(browse_api, "_selector_action", mock.Mock(side_effect=RuntimeError(secret)))
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(get_json=lambda: {
        "session_id": "s1", "actions": [{"type": "fill", "credential": True, "card_field": "number"}],
    }))
    result, status = browse_api.interact()
    assert status == 500 and result["url"] == page.url
    assert secret not in str(result)
    assert secret not in caplog.text


@pytest.mark.parametrize("card_field, value, joins", [
    ("number", "4242" * 4, True), ("cvc", "817", True),
    ("exp_month", "12", False), ("exp_year", "2029", False), ("exp", "12/29", False),
    ("name", "Alice Example", False),
])
def test_only_card_secrets_join_the_redaction_set(monkeypatch, card_field, value, joins):
    # ISSUE-956: the set outlives the session, so a month of 12 hid every later "12".
    page = mock.Mock()
    handle = mock.Mock()
    handle.owner_frame.return_value.url = "https://shop.example/pay"
    handle.evaluate.return_value = {"ok": True}
    monkeypatch.setattr(browse_api, "_locate", lambda *a: handle)
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result = browse_api._selector_action({}, page, {
        "type": "fill", "selector": "#f", "value": value, "credential": True,
        "card_field": card_field, "bound_hosts": ["shop.example"],
    })
    assert result["ok"] is True
    assert (value in browse_api._credential_values) is joins


def test_the_container_and_the_skill_agree_on_the_card_secrets():
    from istota.skills.browse import CARD_SECRET_FIELDS
    assert browse_api.CARD_SECRET_FIELDS == CARD_SECRET_FIELDS


def test_a_numeric_secret_is_redacted_only_as_a_whole_number():
    text = "Order 48170 for $817.00, code 817, ref 817x"
    assert browse_api._scrub_extracted(text, {"817"}) == (
        "Order 48170 for $[REDACTED].00, code [REDACTED], ref [REDACTED]x")


@pytest.mark.parametrize("endpoint", ["browse", "render_page", "interact"])
def test_card_scrub_preserves_session_identifier(monkeypatch, endpoint):
    page = mock.Mock()
    page.url = "https://shop.example/"
    page.title.return_value = "CVC 817"
    page.content.return_value = "<p>CVC 817</p>"
    page.is_closed.return_value = False
    monkeypatch.setattr(browse_api, "_credential_values", {"817"})
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kw: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda _: {"page": page})
    monkeypatch.setattr(browse_api, "_session_page", lambda _: page)
    monkeypatch.setattr(browse_api.chrome, "connect_cdp", lambda _: None)
    monkeypatch.setattr(browse_api, "_foreground_tabs", lambda _: ([], []))
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda _: False)
    monkeypatch.setattr(browse_api.browsing, "extract_page_content", lambda *a, **kw: {"text": "CVC 817"})
    monkeypatch.setattr(browse_api, "_collect_frames", lambda *a: ([], False))
    monkeypatch.setattr(browse_api.render, "to_markdown", lambda html, **kw: {"markdown": html})
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(get_json=lambda: {
        "session_id": "abc817de", "actions": [],
    }))
    result = getattr(browse_api, endpoint)()
    assert result["session_id"] == "abc817de"
    assert "817" not in result.get("text", result.get("markdown", ""))


@pytest.mark.parametrize("fill_metadata,error", [
    ({"card_field": "exp_month"}, "credential_option_missing"),
    ({"expires_at": 90}, "otp_expired"),
    ({"expires_at": 90}, "credential_origin_mismatch"),
])
def test_failed_sensitive_fill_stops_before_submit(monkeypatch, fill_metadata, error):
    page = mock.Mock(url="https://shop.example/pay")
    monkeypatch.setattr(browse_api, "_credential_values", set())
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kw: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda _: {"page": page})
    monkeypatch.setattr(browse_api, "_session_page", lambda _: page)
    monkeypatch.setattr(browse_api.chrome, "connect_cdp", lambda _: None)
    monkeypatch.setattr(browse_api, "_foreground_tabs", lambda _: ([], []))
    selector_action = mock.Mock(return_value={"action": "fill", "ok": False, "error": error})
    monkeypatch.setattr(browse_api, "_selector_action", selector_action)
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(get_json=lambda: {
        "session_id": "s1", "actions": [
            {"type": "fill", "credential": True, **fill_metadata},
            {"type": "click", "selector": "#submit"},
        ],
    }))
    monkeypatch.setattr(browse_api.browsing, "extract_page_content", lambda *a, **kw: {"text": ""})
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda _: False)
    result = browse_api.interact()
    selector_action.assert_called_once()
    assert result["status"] == "error"
    assert result["error"] == error
    assert result["actions_not_run"] == 1
    assert result["url"] == page.url


@pytest.mark.parametrize("origin,hosts", [
    ("https://evil.example", ["acme.example"]),
    ("http://acme.example", ["acme.example"]),
    ("https://acme.example", []),
])
def test_recovery_read_refused_off_the_bound_origin(monkeypatch, origin, hosts):
    page = mock.Mock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = origin + "/settings"
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result, text = browse_api._read_recovery_action(page, {
        "type": "read_recovery", "selector": "#codes", "bound_hosts": hosts})
    assert result["error"] == "credential_origin_mismatch"
    assert text == ""
    handle.evaluate.assert_not_called()


def test_recovery_read_registers_codes_for_redaction_but_not_headings(monkeypatch):
    page = mock.Mock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = "https://acme.example/settings"
    codes = "Recovery codes\n1111-aaaa-2222\n3333-bbbb-4444\n"
    handle.evaluate.return_value = {"ok": True, "text": codes}
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result, text = browse_api._read_recovery_action(page, {
        "type": "read_recovery", "selector": "#codes", "bound_hosts": ["acme.example"]})
    assert result["ok"] is True and text == codes
    assert "1111-aaaa-2222" not in str(result)
    handle.evaluate.assert_called_once_with(browse_api._RECOVERY_READ_JS,
                                           {"origin": "https://acme.example"})
    assert {"1111-aaaa-2222", "3333-bbbb-4444"} <= browse_api._credential_values
    assert "Recovery codes" not in browse_api._credential_values


def test_recovery_redactions_take_each_code_token_but_not_plain_words():
    found = browse_api._recovery_redactions(
        "Your codes\nabcd-efgh-ijkl  mnop-qrst-uvwx\n12345678 87654321\nDownload")
    assert {"abcd-efgh-ijkl", "mnop-qrst-uvwx", "12345678", "87654321"} <= found
    assert not {"Your", "codes", "Download"} & found


def test_an_over_broad_recovery_read_registers_nothing(monkeypatch):
    page = mock.Mock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = "https://acme.example/settings"
    handle.evaluate.return_value = {"ok": True, "text": "\n".join(f"line-{n:04d}" for n in range(65))}
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result, text = browse_api._read_recovery_action(page, {
        "type": "read_recovery", "selector": "body", "bound_hosts": ["acme.example"]})
    assert result["error"] == "recovery_too_large" and text == ""
    assert not browse_api._credential_values


@pytest.mark.parametrize("captcha", [False, True])
def test_interact_returns_codes_beside_a_scrubbed_response(monkeypatch, captcha):
    page = mock.Mock(url="https://acme.example/codes")
    codes = "1111-aaaa-2222\n3333-bbbb-4444"

    def read(_page, action):
        browse_api._credential_values.update(browse_api._recovery_redactions(codes))
        return {"action": "read_recovery", "selector": "#codes", "ok": True}, codes

    monkeypatch.setattr(browse_api, "_credential_values", set())
    monkeypatch.setattr(browse_api, "_read_recovery_action", read)
    monkeypatch.setattr(browse_api, "_cleanup_expired", lambda **kw: None)
    monkeypatch.setattr(browse_api, "_get_session", lambda _: {"page": page})
    monkeypatch.setattr(browse_api, "_session_page", lambda _: page)
    monkeypatch.setattr(browse_api.chrome, "connect_cdp", lambda _: None)
    monkeypatch.setattr(browse_api, "_foreground_tabs", lambda _: ([], []))
    monkeypatch.setattr(browse_api.browsing, "detect_captcha", lambda _: captcha)
    monkeypatch.setattr(browse_api, "_solve_challenge", lambda *a, **kw: "not_cleared")
    monkeypatch.setattr(browse_api, "_request_instance", mock.Mock())
    monkeypatch.setattr(browse_api.browsing, "extract_page_content",
                        lambda *a, **kw: {"url": page.url, "text": "Save these: " + codes})
    monkeypatch.setattr(browse_api, "jsonify", lambda value: value)
    monkeypatch.setattr(browse_api, "request", types.SimpleNamespace(get_json=lambda: {
        "session_id": "s1", "actions": [{"type": "read_recovery", "selector": "#codes",
                                         "bound_hosts": ["acme.example"], "credential": True}],
    }))
    result = browse_api.interact()
    assert (result["status"], result["url"]) == ("captcha" if captcha else "ok", page.url)
    assert result["recovery"] == [codes]
    assert result["actions"][0]["recovery"] == 0
    without = {key: value for key, value in result.items() if key != "recovery"}
    assert "1111-aaaa-2222" not in str(without)
    assert "3333-bbbb-4444" not in str(without)


@pytest.mark.parametrize("now,accepted", [(88.99, True), (89, False), (90, False)])
def test_otp_expiry_checked_after_waiting_for_selector(monkeypatch, now, accepted):
    page = mock.MagicMock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = "https://acme.example/login"
    handle.evaluate.return_value = {"ok": True}
    clock = [60]
    def wait_for_selector(*args, **kwargs):
        clock[0] = now
        return handle

    page.wait_for_selector.side_effect = wait_for_selector
    monkeypatch.setattr(browse_api.time, "time", lambda: clock[0])
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result = browse_api._selector_action({}, page, {
        "type": "fill", "selector": "#code", "value": "123456",
        "credential": True, "bound_hosts": ["acme.example"], "expires_at": 90,
    })
    assert result["ok"] is accepted
    if accepted:
        handle.evaluate.assert_called_once()
        assert "123456" in browse_api._credential_values
    else:
        assert result["error"] == "otp_expired"
        handle.evaluate.assert_not_called()
        assert not browse_api._credential_values
    page.fill.assert_not_called()


@pytest.mark.parametrize("suffix,source,attr", [("", "text", None), ("::value", "value", None), ("::attr(data-secret)", "attr", "data-secret")])
def test_secret_capture_frame_and_sources(monkeypatch, suffix, source, attr):
    page = mock.Mock(url="https://unbound.example")
    handle = page.frame_locator.return_value.locator.return_value.element_handle.return_value
    handle.owner_frame.return_value.url = "https://acme.example/setup"
    handle.evaluate.return_value = {"ok": True, "text": "JBSW Y3DP EHPK 3PXP"}
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result, text = browse_api._read_secret_action(page, {"selector": "iframe>>>#seed" + suffix, "kind": "otp", "bound_hosts": ["acme.example"]})
    assert result["ok"] and text
    assert result["host"] == "acme.example"
    assert handle.evaluate.call_args.args[1] == {"origin": "https://acme.example", "source": source, "attr": attr}
    assert "JBSWY3DPEHPK3PXP" in browse_api._credential_values
    handle.owner_frame.return_value.url = "https://unbound.example"
    result, text = browse_api._read_secret_action(page, {"selector": "iframe>>>#seed", "kind": "otp", "bound_hosts": ["acme.example"]})
    assert result["error"] == "credential_origin_mismatch" and not text


def test_capture_phrase_redacts_lines_and_joined_readback(monkeypatch):
    page = mock.Mock()
    handle = page.wait_for_selector.return_value
    handle.owner_frame.return_value.url = "https://acme.example/setup"
    phrase = "apple berry cherry\nlemon mango peach\napple berry cherry\nlemon mango peach"
    handle.evaluate.return_value = {"ok": True, "text": phrase}
    monkeypatch.setattr(browse_api, "_credential_values", set())
    result, text = browse_api._read_secret_action(page, {"selector": "#phrase", "kind": "phrase", "bound_hosts": ["acme.example"]})
    assert result["ok"] and text == phrase
    assert {"apple berry cherry", "lemon mango peach", " ".join(phrase.split())} <= browse_api._credential_values
