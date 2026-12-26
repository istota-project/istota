"""`browse --exit NAME` and `browse exits`: a page read through a named VPN exit.

Most of these run against a stub of the browser's API. `TestAgainstTheRealEndpoints`
runs the CLI against the container's own endpoints, with doubles for Chrome.
"""

import json

import httpx
import pytest

from istota.browser.admission import BrowserQueueTimeout
from istota.browser.owner import BROWSER_PROFILE_VAR, ISOLATED_PROFILE
from istota.skills.browse import USER_SCOPE_HEADER, main
from tests.test_browser_exit_reads import exits  # noqa: F401 -- fixture
from tests.test_browser_user_scope import api  # noqa: F401 -- fixture

URL = "https://shop.example/a"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"fake image data"
USED = {"name": "new_york", "relay": "us-nyc-wg-301"}
NAMES = ["default", "new_york", "warsaw"]

#: Each verb with a URL, and the endpoints it asks.
VERBS = {
    "get": (["get", URL], ["/browse"]),
    "render": (["render", URL], ["/render"]),
    "screenshot": (["screenshot", URL], ["/screenshot"]),
    "extract": (["extract", URL, "-s", "a"], ["/extract"]),
    "links": (["links", URL], ["/browse"]),
    "links of a selector": (["links", URL, "-s", "a"], ["/browse", "/extract"]),
}
each_verb = pytest.mark.parametrize(("argv", "paths"), VERBS.values(), ids=VERBS)


@pytest.fixture(autouse=True)
def task(monkeypatch, tmp_path):
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "db" / "istota.db"))
    monkeypatch.setenv("BROWSER_API_URL", "http://browser.test:9223")
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(tmp_path / "temp"))
    (tmp_path / "temp").mkdir()


class Stub:
    """A browser API: what it answers, and what it was asked for."""

    def __init__(self):
        self.health = httpx.Response(200, json={"status": "ok", "vpn_exits": NAMES})
        self.answers = {}
        self.sent = []

    def __call__(self, request):
        path = request.url.path
        if path == "/health":
            if isinstance(self.health, BaseException):
                raise self.health
            return self.health
        self.sent.append((path, json.loads(request.content)))
        if path in self.answers:
            return self.answers[path]
        if path == "/screenshot":
            return httpx.Response(200, content=PNG_BYTES, headers={
                "content-type": "image/png", USER_SCOPE_HEADER: "alice",
                "X-Browse-Exit": json.dumps(USED), "X-Browse-Capture-Error": "not_on_an_exit"})
        return httpx.Response(200, json={
            "status": "ok", "url": URL, "user_scope": "alice", "exit": USED,
            "links": [], "elements": []})


def serve(monkeypatch, transport):
    client = httpx.Client(transport=transport)
    for method in ("post", "get", "delete"):
        monkeypatch.setattr(httpx, method, getattr(client, method))


@pytest.fixture
def stub(monkeypatch):
    stub = Stub()
    serve(monkeypatch, httpx.MockTransport(stub))
    return stub


@pytest.fixture
def run(capsys):
    def run(*argv):
        """The answer on stdout, and the exit status."""
        try:
            code = main(list(argv)) or 0
        except SystemExit as stopped:
            code = stopped.code
        return json.loads(capsys.readouterr().out), code
    return run


@each_verb
class TestAtEachVerb:
    def test_every_request_names_the_exit_and_the_answer_says_which_was_used(self, stub, run, argv, paths):
        answer, code = run(*argv, "--exit", "new_york")

        assert (answer["status"], code) == ("ok", 0)
        assert answer["exit"] == USED
        assert [path for path, _ in stub.sent] == paths
        for _, body in stub.sent:
            assert body["exit"] == "new_york"
            assert body["url"] == URL
            assert not body.get("session_id") and not body.get("keep_session")

    def test_a_read_without_an_exit_is_as_before(self, stub, run, argv, paths):
        stub.health = AssertionError("an ordinary read asks nothing first")
        for path in ("/browse", "/render", "/extract"):
            stub.answers[path] = httpx.Response(200, json={
                "status": "ok", "url": URL, "user_scope": "alice", "links": [], "elements": []})
        stub.answers["/screenshot"] = httpx.Response(200, content=PNG_BYTES, headers={
            "content-type": "image/png", USER_SCOPE_HEADER: "alice"})
        answer, code = run(*argv)

        assert code == 0
        assert "exit" not in answer
        assert [path for path, _ in stub.sent] == paths
        assert all("exit" not in body for _, body in stub.sent)

    def test_a_browser_that_knows_no_exits_is_never_asked_for_the_page(self, stub, run, argv, paths):
        stub.health = httpx.Response(200, json={"status": "ok", "per_user_profiles": True})
        answer, code = run(*argv, "--exit", "new_york")

        assert (answer["error"], code) == ("exit_not_supported", 1)
        assert stub.sent == []

    @pytest.mark.parametrize("health", [
        lambda: httpx.Response(503, json={"status": "ok", "vpn_exits": NAMES}),
        lambda: httpx.Response(401, json={"error": "unauthorized"}),
        lambda: httpx.Response(200, text="<html>not JSON</html>"),
        lambda: httpx.Response(200, json=NAMES),
        lambda: httpx.Response(200, json={"vpn_exits": None}),
        lambda: httpx.Response(200, json={"vpn_exits": "new_york"}),
        lambda: httpx.Response(200, json={"vpn_exits": {"new_york": []}}),
        lambda: httpx.Response(200, json={"vpn_exits": [7]}),
        lambda: httpx.ConnectError("refused"),
        lambda: httpx.ReadTimeout("timed out"),
        lambda: BrowserQueueTimeout("busy"),
    ], ids=["503", "401", "html", "a list", "null", "a string", "an object", "a number",
            "refused", "timeout", "queue"])
    def test_a_check_that_cannot_be_made_reads_nothing(self, stub, run, argv, paths, health):
        stub.health = health()
        answer, code = run(*argv, "--exit", "new_york")

        assert (answer["error"], code) == ("exit_check_failed", 1)
        assert stub.sent == []

    def test_a_session_and_an_exit_are_refused_before_anything_is_sent(self, stub, run, argv, paths):
        stub.health = AssertionError("nothing to ask")
        answer, code = run(*argv, "--session", "s1", "--exit", "new_york")

        assert (answer["error"], code) == ("exit_with_session", 1)
        assert stub.sent == []

    def test_an_empty_name_is_sent_as_one(self, stub, run, argv, paths):
        """A shell variable that came out empty. The container refuses it."""
        refusal = {"status": "error", "error": "unknown_exit", "exits": NAMES}
        stub.answers[paths[0]] = httpx.Response(400, json=refusal)
        answer, code = run(*argv, "--exit", "")

        assert code == 1
        assert refusal.items() <= answer.items()
        ((_, body),) = stub.sent
        assert body["exit"] == ""

    @pytest.mark.parametrize("refusal", [
        {"status": "error", "error": "exits_not_configured"},
        {"status": "error", "error": "private_address_refused", "url": URL, "exit": {"name": "new_york", "relay": None}},
        {"status": "error", "error": "navigation_failed", "reason": "vpn_exit_unavailable",
         "vpn_exit": "new_york", "url": URL, "exit": {"name": "new_york", "relay": None}},
        {"status": "captcha", "challenge_press": "still_challenged", "session_retained": False, "exit": USED},
    ], ids=lambda body: body.get("reason") or body.get("error") or body["status"])
    def test_what_the_container_answers_is_passed_on(self, stub, run, argv, paths, refusal):
        stub.answers[paths[0]] = httpx.Response(200 if refusal["status"] == "captcha" else 502, json=refusal)
        answer, code = run(*argv, "--exit", "new_york")

        assert refusal.items() <= answer.items()
        assert code == (0 if refusal["status"] == "captcha" else 1)
        assert "path" not in answer
        assert len(stub.sent) == 1


@pytest.mark.parametrize("verb", ["get", "render"])
def test_an_exit_keeps_no_session(stub, run, verb):
    stub.health = AssertionError("nothing to ask")
    answer, code = run(verb, URL, "--keep-session", "--exit", "new_york")
    assert (answer["error"], code) == ("exit_with_session", 1)
    assert stub.sent == []


def test_the_links_of_a_selector_name_the_exit_they_were_read_by(stub, run):
    """The verb opens the page twice, and the second may take another relay."""
    second = {"name": "new_york", "relay": "us-nyc-wg-302"}
    stub.answers["/extract"] = httpx.Response(200, json={
        "status": "ok", "url": URL, "user_scope": "alice", "exit": second,
        "elements": [{"text": "A", "href": "/a"}]})
    answer, _ = run("links", URL, "-s", "a", "--exit", "new_york")
    assert answer["exit"] == second
    assert answer["links"] == [{"text": "A", "href": "/a"}]


class TestTheScreenshot:
    def test_its_note_does_not_speak_of_a_session(self, stub, run):
        answer, _ = run("screenshot", URL, "--exit", "new_york")
        assert answer["capture"] is None
        assert "through an exit" in answer["notes"][0]
        assert "this session" not in answer["notes"][0]

    @pytest.mark.parametrize("header", [None, "{", "[]"])
    def test_an_exit_it_does_not_name_is_unknown(self, stub, run, header):
        headers = {"content-type": "image/png", USER_SCOPE_HEADER: "alice"}
        if header is not None:
            headers["X-Browse-Exit"] = header
        stub.answers["/screenshot"] = httpx.Response(200, content=PNG_BYTES, headers=headers)
        answer, _ = run("screenshot", URL, "--exit", "new_york")
        assert answer["exit"] is None


class TestTheList:
    @pytest.mark.parametrize("names", [NAMES, []])
    def test_it_is_the_browsers(self, stub, run, names):
        stub.health = httpx.Response(200, json={"status": "ok", "vpn_exits": names})
        assert run("exits") == ({"status": "ok", "exits": names}, 0)
        assert stub.sent == []

    def test_an_old_browser_has_none_to_name(self, stub, run):
        stub.health = httpx.Response(200, json={"status": "ok"})
        answer, code = run("exits")
        assert (answer["error"], code) == ("exit_not_supported", 1)

    def test_a_browser_that_cannot_say(self, stub, run):
        stub.health = httpx.ConnectError("refused")
        answer, code = run("exits")
        assert (answer["error"], code) == ("exit_check_failed", 1)
        assert "ConnectError" in answer["message"]


class TestOnTheIsolatedProfile:
    @pytest.mark.parametrize("argv", [["exits"], ["render", URL, "--exit", "new_york"]], ids=["exits", "render"])
    def test_an_exit_may_be_used(self, stub, run, monkeypatch, argv):
        monkeypatch.setenv(BROWSER_PROFILE_VAR, ISOLATED_PROFILE)
        monkeypatch.setenv("ISTOTA_TASK_ID", "5")
        stub.health = httpx.Response(200, json={
            "status": "ok", "vpn_exits": NAMES, "isolated_browser_profile": True})
        answer, code = run(*argv)
        assert (answer["status"], code) == ("ok", 0)


class TestAgainstTheRealEndpoints:
    @pytest.fixture(autouse=True)
    def browser(self, exits, monkeypatch):  # noqa: F811
        exits.prepare = lambda page: page.shown.update(png=PNG_BYTES)
        exits.relays["shop.example"] = "us-nyc-wg-301"
        serve(monkeypatch, httpx.WSGITransport(app=exits.module.app))
        return exits

    @each_verb
    def test_a_read(self, browser, run, argv, paths):
        answer, code = run(*argv, "--exit", "new_york")

        assert (answer["status"], code) == ("ok", 0), answer
        assert answer["exit"] == USED
        assert "shared_profile" not in answer
        assert len(browser.contexts) == len(paths)
        for _, options, _ in browser.contexts:
            assert options["proxy"] == {"server": "http://127.0.0.1:9401"}

    def test_the_list(self, browser, run):
        assert run("exits") == ({"status": "ok", "exits": NAMES}, 0)

    @each_verb
    def test_an_unknown_name(self, browser, run, argv, paths):
        answer, code = run(*argv, "--exit", "paris")
        assert (answer["error"], answer["exits"], code) == ("unknown_exit", NAMES, 1)
        assert browser.contexts == []

    @pytest.mark.parametrize("argv", [["screenshot"], ["extract", "-s", "a"], ["links"]], ids=lambda argv: argv[0])
    def test_no_url(self, browser, run, argv):
        answer, code = run(*argv, "--exit", "new_york")
        assert (answer["error"], code) == ("exit_needs_url", 1)

    def test_no_exits_configured(self, browser, run, monkeypatch):
        monkeypatch.setenv("VPN_EXITS", "")
        assert run("exits") == ({"status": "ok", "exits": []}, 0)
        answer, code = run("render", URL, "--exit", "default")
        assert (answer["error"], code) == ("exits_not_configured", 1)

    def test_a_challenge_leaves_no_picture(self, browser, run, tmp_path, monkeypatch):
        monkeypatch.setattr(browser.module.browsing, "detect_captcha", lambda page: True)
        answer, code = run("screenshot", URL, "--exit", "new_york")
        assert (answer["status"], code) == ("captcha", 0)
        assert "path" not in answer
        assert not (tmp_path / "temp" / "screenshots").exists()
