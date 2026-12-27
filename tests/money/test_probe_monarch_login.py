"""``scripts/probe_monarch_login.py`` against a stand-in for Monarch."""

from __future__ import annotations

import functools
import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from istota.money._vendor import monarch_client

CLOUDFLARE = "<html><title>Attention Required! | Cloudflare</title></html>"
SCRIPT = Path(__file__).parents[2] / "scripts" / "probe_monarch_login.py"
PRIVATE = {
    "email": "alice@example.com", "password": "hunter2-long", "session": "SESSION-VALUE",
    "token": "TOKEN-VALUE", "name": "Alice Vasseur", "account": "Joint Checking",
    "amount": "1234.56", "code": "820512",
}


@pytest.fixture
def probe(monkeypatch):
    spec = importlib.util.spec_from_file_location("probe_monarch_login", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(monarch_client, "_discovered_version", None)
    # Set, so that monkeypatch puts back what the probe replaces it with.
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "unused-by-the-probe-itself-0123456789")
    monkeypatch.setattr(module.sys.stdin, "isatty", lambda: False, raising=False)
    return module


class _Monarch:
    def __init__(self):
        self.sign_in: list[httpx.Response | None] = []
        self.graphql: dict[str, httpx.Response] = {}
        self.sent: list[dict] = []
        self.cookies: list[str] = []
        self.refused_get = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            if self.refused_get and self.refused_get in str(request.url):
                return httpx.Response(403, text=CLOUDFLARE)
            return httpx.Response(200, json={"version": "v1.0.4242"}, headers={
                "Set-Cookie": "csrftoken=BOOT-VALUE; Path=/; Secure"})
        body = json.loads(request.content)
        if "operationName" not in body:
            self.sent.append(body)
            answer = self.sign_in.pop(0)
            if answer is None:
                raise httpx.ReadError("", request=request)
            return answer
        self.cookies.append(request.headers["Cookie"])
        return self.graphql[body["operationName"]]


@pytest.fixture
def monarch(monkeypatch):
    fake = _Monarch()
    fake.sign_in = [httpx.Response(200, json={"name": PRIVATE["name"]}, headers=[
        ("Set-Cookie", f"session_id={PRIVATE['session']}; Path=/; Secure"),
        ("Set-Cookie", f"csrftoken={PRIVATE['token']}; Path=/; Secure"),
    ])]
    fake.graphql = {
        "ProbeMe": httpx.Response(200, json={"data": {"me": {
            "id": "u-1", "email": PRIVATE["email"], "name": PRIVATE["name"]}}}),
        "GetTransactionsList": httpx.Response(200, json={"data": {"allTransactions": {
            "totalCount": 1, "results": [{
                "id": "t-1", "amount": PRIVATE["amount"],
                "account": {"displayName": PRIVATE["account"]}}]}}}),
    }
    monkeypatch.setattr(monarch_client.httpx, "AsyncClient", functools.partial(
        httpx.AsyncClient, transport=httpx.MockTransport(fake)))
    for name in ("MM_MFA_TOTP", "MM_EMAIL_OTP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MM_EMAIL", PRIVATE["email"])
    monkeypatch.setenv("MM_PASSWORD", PRIVATE["password"])
    return fake


@pytest.mark.parametrize("path, step", [
    ("/version.json", "monarch_version_fetch_status"),
    ("/auth/csrf/", "monarch_csrf_bootstrap_status"),
])
def test_a_refused_request_before_the_sign_in_is_no_pass(probe, monarch, capfd, path, step):
    """The sign-in goes on without either, so nothing else would show it."""
    monarch.refused_get = path
    code, out = _run(probe, capfd)
    assert code == 10
    assert step in out


def _run(probe, capfd) -> tuple[int, str]:
    code = probe.main()
    captured = capfd.readouterr()
    printed = (captured.out + captured.err).lower()
    assert [name for name, value in PRIVATE.items() if value.lower() in printed] == []
    return code, captured.out


def test_a_pass_covers_the_stored_session(probe, monarch, capfd):
    code, out = _run(probe, capfd)
    assert code == 0, out
    assert out.endswith("PASS\n")
    assert '"library": "httpx ' in out
    assert '"live_version": "v1.0.4242"' in out
    cookie = f"csrftoken={PRIVATE['token']}; session_id={PRIVATE['session']}"
    assert monarch.cookies == [cookie, cookie]


def test_everything_is_asked_for_at_a_terminal(probe, monarch, capfd, monkeypatch):
    monarch.sign_in.insert(0, httpx.Response(
        403, json={"detail": "Retrieve the code", "error_code": "EMAIL_OTP_REQUIRED"}))
    for name in ("MM_EMAIL", "MM_PASSWORD"):
        monkeypatch.delenv(name)
    typed = [PRIVATE["email"], PRIVATE["password"], PRIVATE["code"]]
    monkeypatch.setattr(probe.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(probe.getpass, "getpass", lambda _question: typed.pop(0))
    code, out = _run(probe, capfd)
    assert code == 0, out
    assert [body.get("email_otp") for body in monarch.sent] == [None, PRIVATE["code"]]
    assert {body["password"] for body in monarch.sent} == {PRIVATE["password"]}


@pytest.mark.parametrize("status, body, code, kind", [
    (500, {}, 5, "auth_error"),
    (404, {"detail": f"no {PRIVATE['email']}"}, 5, "auth_error"),
    (403, CLOUDFLARE, 3, "cloudflare_blocked"),
    (403, {"error_code": "MFA_REQUIRED"}, 4, "mfa_required"),
    (403, {"detail": "Please update to the latest version"}, 7, "client_outdated"),
    (429, {"error_code": "CAPTCHA_REQUIRED"}, 8, "captcha_required"),
    (403, {"error_code": "EMAIL_OTP_REQUIRED"}, 9, "email_otp_required"),
])
def test_each_refusal_has_its_own_exit_code(probe, monarch, capfd, status, body, code, kind):
    text = body if isinstance(body, str) else json.dumps(body)
    monarch.sign_in = [httpx.Response(status, text=text)]
    got, out = _run(probe, capfd)
    assert got == code, out
    assert f'"kind": "{kind}"' in out
    assert out.endswith(f"FAIL (exit {code})\n")


@pytest.mark.parametrize("error_code", ["", "MFA_REQUIRED", "EMAIL_OTP_REQUIRED"])
def test_what_monarch_repeats_is_not_printed(probe, monarch, capfd, monkeypatch, error_code):
    monkeypatch.setenv("MM_EMAIL_OTP", PRIVATE["code"])
    said = f"Code {PRIVATE['code']} is not valid for {PRIVATE['email'].title()}"
    monarch.sign_in = [httpx.Response(
        403, json={"detail": said, "error_code": error_code})]
    assert _run(probe, capfd)[0] in (4, 5, 9)


def test_no_answer_is_not_a_refusal(probe, monarch, capfd):
    monarch.sign_in = [None]
    code, out = _run(probe, capfd)
    assert code == 1
    assert '"kind": "no_usable_answer"' in out


@pytest.mark.parametrize("operation", ["ProbeMe", "GetTransactionsList"])
@pytest.mark.parametrize("status, body", [
    (403, f"no {PRIVATE['email']}"), (200, f'{{"cut": "{PRIVATE["account"]}'),
], ids=["refused", "cut"])
def test_a_session_that_does_not_work_fails(probe, monarch, capfd, operation, status, body):
    monarch.graphql[operation] = httpx.Response(status, text=body)
    code, out = _run(probe, capfd)
    assert code == 6
    assert '"error": "Monarch' in out


def test_cloudflare_after_the_sign_in_is_named(probe, monarch, capfd):
    monarch.graphql["ProbeMe"] = httpx.Response(403, text=CLOUDFLARE)
    assert _run(probe, capfd)[0] == 3


def test_nothing_entered_sends_nothing(probe, monarch, capfd, monkeypatch):
    monkeypatch.delenv("MM_PASSWORD")
    assert _run(probe, capfd)[0] == 2
    assert monarch.sent == []
