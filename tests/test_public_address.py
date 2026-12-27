"""A local install that also answers at a public name (`[site] public_hostname`).

`[site] hostname` stays `localhost:<port>`, where the Mac app's one-use codes
work. The public name is served beside it, through a tunnel or the person's own
front, and everything a request is judged by follows the name it came in at:
the host guard, the origin check, the session cookie, the login methods, the
client address and the OAuth redirects.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from istota.config import Config, GoogleWorkspaceConfig, SiteConfig, load_config
from istota.webui import auth as web_auth
from istota.webui.origin import (
    browser_origins, external_origin, is_on_the_other_name, is_public_request, own_hosts, request_origin,
    web_ui_url,
)
from istota.webui.request_guards import DOCTOR_FORWARDED_FOR, forwarded_chain_refusal
from tests.support import web_sign_in as page

pytest.importorskip("fastapi")
from fastapi.responses import RedirectResponse  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from tests import test_web_auth_routes as routes  # noqa: E402

_cheap_password_hash = routes._cheap_password_hash
configured = routes.configured
built = routes.built

LOCAL = "localhost:8181"
PUBLIC = "istota.example.com"
LOCAL_ORIGIN = f"http://{LOCAL}"
LOOPBACK = "127.0.0.1:8181"
LOOPBACK_ORIGIN = f"http://{LOOPBACK}"
PUBLIC_ORIGIN = f"https://{PUBLIC}"
CLIENT = "198.51.100.7"
FRONT = "172.18.0.5"


@pytest.mark.parametrize("site,names", [
    ({"hostname": LOCAL, "public_hostname": PUBLIC}, (PUBLIC,)),
    ({"hostname": LOCAL}, ()),
    ({"hostname": "Istota.Example.com:8443"}, (PUBLIC,)),
    ({"hostname": "istota.example.com."}, (PUBLIC,)),
    ({"hostname": "10.0.0.5:8080"}, ("10.0.0.5",)),
    ({"hostname": "b\u00fccher.example"}, ("xn--bcher-kva.example",)),
    ({}, ()),
])
def test_the_names_a_task_may_not_open(site, names):
    assert own_hosts(Config(site=SiteConfig(**site))) == names


@pytest.fixture(params=[True, False], ids=["local_code", "no_local_code"])
def local_code(request):
    return request.param


@pytest.fixture
def two_names(configured, local_code):
    configured._config.site = SiteConfig(hostname=LOCAL, public_hostname=PUBLIC)
    configured._config.web.auth = (["local_code"] if local_code else []) + ["email", "nextcloud"]
    configured._config.web.trusted_proxy_hops = 1
    return configured


@pytest.fixture
def with_codes(configured):
    configured._config.site = SiteConfig(hostname=LOCAL, public_hostname=PUBLIC)
    configured._config.web.auth = ["local_code", "email"]
    return configured


def _client(mod, host, **headers):
    """A browser at `host`; https so httpx's jar returns a Secure cookie either way."""
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url=f"https://{host.lower()}",
                       headers={"Host": host, **headers})


async def _sign_in(client, origin):
    token = await page.csrf(client)
    return await client.post(page.SIGN_IN, json={"email": "alice@example.com", "password": routes.PASSWORD},
                             headers={"Origin": origin, "X-CSRF-Token": token})


# ---------------------------------------------------------------------------
# Which name a request came in at
# ---------------------------------------------------------------------------


class TestTheOrigins:
    config = Config(site=SiteConfig(hostname=LOCAL, public_hostname=PUBLIC))
    alone = Config(site=SiteConfig(hostname=LOCAL))

    def test_a_link_uses_the_public_name(self):
        assert external_origin(self.config) == (PUBLIC, "https")
        assert self.config.site.link_hostname == PUBLIC
        self.config.web.enabled = True
        assert web_ui_url(self.config) == f"{PUBLIC_ORIGIN}/istota"

    def test_without_one_a_link_uses_the_hostname(self):
        assert external_origin(self.alone) == (LOOPBACK, "http")
        assert self.alone.site.link_hostname == LOCAL

    @pytest.mark.parametrize("host", [
        PUBLIC, "ISTOTA.Example.com", f"{PUBLIC}:443", "ISTOTA.example.com:443",
        f"{PUBLIC}:8443", f"{PUBLIC}:80", f"{PUBLIC}:", f"{PUBLIC}.", f"{PUBLIC}.:8443",
    ])
    def test_the_public_name_in_any_spelling(self, host):
        assert is_public_request(self.config, host)
        assert request_origin(self.config, host) == (PUBLIC, "https")

    @pytest.mark.parametrize("host", [
        LOCAL, "", None, f"{PUBLIC}..", f"{PUBLIC}:x",
        f"{PUBLIC}.evil.example", f"x{PUBLIC}", f"{PUBLIC}@evil.example", f"{PUBLIC},{LOCAL}",
    ])
    def test_anything_else_is_the_local_name_and_never_the_header(self, host):
        assert not is_public_request(self.config, host)
        assert request_origin(self.config, host) == (LOCAL, "http")

    @pytest.mark.parametrize("host", [PUBLIC, "", None, LOCAL])
    def test_with_no_public_name_no_request_is_public(self, host):
        assert not is_public_request(self.alone, host)
        assert not is_public_request(None, host)
        assert request_origin(self.alone, host) == (LOCAL, "http")

    @pytest.mark.parametrize("hostname, host, name", [
        (LOCAL, LOOPBACK, LOOPBACK),
        ("LocalHost:8181", LOOPBACK, LOOPBACK),
        (LOCAL, "127.0.0.1:9999", LOCAL),
        (LOCAL, "127.0.0.1", LOCAL),
        (LOCAL, "127.0.0.1:8181x", LOCAL),
        (LOCAL, "a@127.0.0.1:8181", LOCAL),
        (LOCAL, "[::1]:8181", LOCAL),
        (LOCAL, "127.0.0.2:8181", LOCAL),
        ("localhost:80", "127.0.0.1", "127.0.0.1:80"),
        ("localhost:80", "127.0.0.1:80", "127.0.0.1:80"),
        # Without a port the hostname does not say which one is published.
        ("localhost", "127.0.0.1:8080", "127.0.0.1"),
        ("127.0.0.1:8181", LOCAL, "127.0.0.1:8181"),
        (PUBLIC, LOOPBACK, PUBLIC),
        (PUBLIC, "127.0.0.1", PUBLIC),
    ])
    def test_a_localhost_install_is_at_127_0_0_1_too(self, hostname, host, name):
        config = Config(site=SiteConfig(hostname=hostname))
        assert request_origin(config, host) == (name, "https" if name == PUBLIC else "http")

    def test_every_address_a_browser_may_be_at(self):
        assert browser_origins(self.config) == [(PUBLIC, "https"), (LOOPBACK, "http"), (LOCAL, "http")]
        assert browser_origins(self.alone) == [(LOOPBACK, "http"), (LOCAL, "http")]
        for alone, scheme in ((PUBLIC, "https"), ("localhost", "http"), (LOOPBACK, "http")):
            assert browser_origins(Config(site=SiteConfig(hostname=alone))) == [(alone, scheme)]

    def test_no_hostname_is_still_an_error(self):
        with pytest.raises(ValueError):
            request_origin(Config(), PUBLIC)
        with pytest.raises(ValueError):
            external_origin(None)


# ---------------------------------------------------------------------------
# The host guard
# ---------------------------------------------------------------------------


CONTEXT = "/istota/public/api/context"


class TestTheHostGuard:
    @pytest.mark.parametrize("host", [LOCAL, "127.0.0.1:8181", PUBLIC, "ISTOTA.example.com", f"{PUBLIC}:443"])
    async def test_both_names_answer(self, two_names, host):
        async with _client(two_names, host) as client:
            assert (await client.get(CONTEXT)).status_code == 200

    @pytest.mark.parametrize("host", ["evil.example", f"{PUBLIC}:8443", "localhost:9999", f"{PUBLIC}.evil.example"])
    async def test_another_name_is_refused_only_with_local_codes(self, two_names, local_code, host):
        async with _client(two_names, host) as client:
            assert (await client.get(CONTEXT)).status_code == (403 if local_code else 200)

    async def test_with_the_public_name_off_it_is_another_name(self, with_codes):
        with_codes._config.site.public_hostname = ""
        async with _client(with_codes, PUBLIC) as client:
            assert (await client.get(CONTEXT)).status_code == 403

    @pytest.mark.parametrize("host", [LOCAL, "127.0.0.1:8181"])
    @pytest.mark.parametrize("headers", [
        {"X-Forwarded-For": f"{CLIENT}, {FRONT}"},
        {"CF-Connecting-IP": CLIENT},
        {"CF-Connecting-IP": CLIENT, "X-Forwarded-For": FRONT},
    ], ids=["chain", "cloudflare", "both"])
    async def test_a_front_that_rewrote_the_host_is_refused(self, two_names, local_code, host, headers):
        """It would put the password-free codes on the internet."""
        async with _client(two_names, host, **headers) as client:
            answer = await client.get(CONTEXT)
        assert answer.status_code == (403 if local_code else 200)

    async def test_that_holds_with_no_public_name_set(self, with_codes):
        with_codes._config.site.public_hostname = ""
        async with _client(with_codes, LOCAL, **{"X-Forwarded-For": f"{CLIENT}, {FRONT}"}) as client:
            assert (await client.get(CONTEXT)).status_code == 403

    async def test_the_stacks_own_nginx_adds_one_entry(self, two_names):
        async with _client(two_names, LOCAL, **{"X-Forwarded-For": FRONT}) as client:
            assert (await client.get(CONTEXT)).status_code == 200

    async def test_the_public_name_comes_through_a_chain(self, two_names):
        headers = {"X-Forwarded-For": f"{CLIENT}, {FRONT}", "CF-Connecting-IP": CLIENT}
        async with _client(two_names, PUBLIC, **headers) as client:
            assert (await client.get(CONTEXT)).status_code == 200

    @pytest.mark.parametrize("headers, refused", [
        ({}, False),
        ({"x-forwarded-for": FRONT}, False),
        ({"x-forwarded-for": f"{CLIENT},{FRONT}"}, True),
        ({"x-forwarded-for": f",{FRONT}"}, True),
        ({"cf-connecting-ip": ""}, True),
    ])
    def test_the_refusal_itself(self, headers, refused):
        assert (forwarded_chain_refusal(headers) is not None) is refused

    @pytest.mark.parametrize("raw, reaches", [
        ([(b"host", LOCAL.encode())], True),
        ([(b"host", PUBLIC.encode())], True),
        ([(b"host", b"evil.example")], False),
        ([(b"host", LOCAL.encode()), (b"cf-connecting-ip", b"198.51.100.7")], False),
        # Two header lines are one chain.
        ([(b"host", LOCAL.encode()), (b"x-forwarded-for", b"198.51.100.7"),
          (b"x-forwarded-for", b"172.18.0.5")], False),
    ])
    async def test_a_websocket_is_held_to_the_same_rule(self, with_codes, raw, reaches):
        inner, send = AsyncMock(), AsyncMock()
        await with_codes._LocalLoginHostGuard(inner)({"type": "websocket", "headers": raw}, None, send)
        assert inner.await_count == int(reaches)
        assert send.await_count == int(not reaches)

    async def test_no_auth_never_answers_at_the_public_name(self, configured):
        configured._config.site = SiteConfig(hostname="localhost:8766", public_hostname=PUBLIC)
        configured._config.web.auth = ["none"]
        async with _client(configured, PUBLIC) as client:
            assert (await client.get("/istota/api/me")).status_code == 403


# ---------------------------------------------------------------------------
# The origin check
# ---------------------------------------------------------------------------


class TestTheOriginCheck:
    @pytest.mark.parametrize("host, origin, allowed", [
        (LOCAL, LOCAL_ORIGIN, True),
        (LOOPBACK, LOOPBACK_ORIGIN, True),
        # Two spellings of this computer are two origins.
        (LOOPBACK, LOCAL_ORIGIN, False),
        (LOCAL, LOOPBACK_ORIGIN, False),
        (PUBLIC, LOOPBACK_ORIGIN, False),
        (LOOPBACK, PUBLIC_ORIGIN, False),
        (LOOPBACK, "http://127.0.0.1:9999", False),
        (LOOPBACK, "https://127.0.0.1:8181", False),
        (PUBLIC, PUBLIC_ORIGIN, True),
        (f"{PUBLIC}:443", PUBLIC_ORIGIN, True),
        ("ISTOTA.example.com", PUBLIC_ORIGIN, True),
        # A page at one name posting to the other.
        (LOCAL, PUBLIC_ORIGIN, False),
        (PUBLIC, LOCAL_ORIGIN, False),
        # The public name is https on its own port, whatever the front sends on.
        (PUBLIC, f"http://{PUBLIC}", False),
        (PUBLIC, f"{PUBLIC_ORIGIN}:8443", False),
        (PUBLIC, "https://evil.example", False),
        (LOCAL, "https://localhost:8181", False),
    ])
    @pytest.mark.parametrize("https_only", [True, False], ids=["secure", "insecure"])
    async def test_a_page_posts_only_to_its_own_name(
        self, two_names, monkeypatch, host, origin, allowed, https_only,
    ):
        monkeypatch.setattr(two_names, "_https_only", https_only)
        async with _client(two_names, host) as client:
            answer = await _sign_in(client, origin)
        assert (answer.status_code, answer.json()["state"]) == (
            (200, "redirect") if allowed else (403, "forbidden"))

    @pytest.mark.parametrize("host, origin", [
        (LOOPBACK, LOOPBACK_ORIGIN), ("127.0.0.1", "http://127.0.0.1"), (LOCAL, LOCAL_ORIGIN),
        (LOOPBACK, f"https://{LOOPBACK}"),
    ])
    @pytest.mark.parametrize("https_only", [True, False], ids=["secure", "insecure"])
    async def test_a_server_install_takes_no_loopback_origin(self, configured, monkeypatch, host, origin, https_only):
        monkeypatch.setattr(configured, "_https_only", https_only)
        configured._config.site = SiteConfig(hostname=PUBLIC)
        async with _client(configured, host) as client:
            answer = await _sign_in(client, origin)
        assert (answer.status_code, answer.json()["state"]) == (403, "forbidden")

    async def test_a_portless_local_name_keeps_taking_the_published_port(self, two_names, local_code):
        if local_code:
            pytest.skip("local codes need the port in [site] hostname")
        two_names._config.site.hostname = "localhost"
        async with _client(two_names, "localhost:8080") as client:
            assert page.redirected(await _sign_in(client, "http://localhost:8080"))
        async with _client(two_names, "127.0.0.1:8080") as client:
            assert (await _sign_in(client, "http://localhost:8080")).status_code == 403
            assert page.redirected(await _sign_in(client, "http://127.0.0.1:8080"))
        async with _client(two_names, PUBLIC) as client:
            assert page.redirected(await _sign_in(client, PUBLIC_ORIGIN))

    @pytest.mark.parametrize("host, origin, status", [
        (PUBLIC, PUBLIC_ORIGIN, 200), (LOCAL, LOCAL_ORIGIN, 200),
        (PUBLIC, LOCAL_ORIGIN, 403), (LOCAL, PUBLIC_ORIGIN, 403),
    ])
    async def test_the_phone_handoff_follows_the_name_too(self, two_names, host, origin, status):
        body = {"challenge": "A" * 43, "state": "E" * 43}
        async with _client(two_names, host) as client:
            answer = await client.post("/istota/auth/mobile/requests", json=body, headers={"Origin": origin})
        assert answer.status_code == status, answer.text


# ---------------------------------------------------------------------------
# The session cookie
# ---------------------------------------------------------------------------


class TestTheCookie:
    @pytest.fixture
    def cookies_built_with(self, two_names, monkeypatch):
        """Rebuild the app's middleware with `https_only` as the environment would set it."""
        def build(https_only):
            entry = next(m for m in two_names.app.user_middleware if "https_only" in m.kwargs)
            monkeypatch.setitem(entry.kwargs, "https_only", https_only)
            monkeypatch.setattr(two_names.app, "middleware_stack", None)
        return build

    @pytest.mark.parametrize("https_only, host, secure", [
        (False, LOCAL, False), (False, PUBLIC, True), (False, f"{PUBLIC}:443", True),
        (True, LOCAL, True), (True, PUBLIC, True),
    ])
    async def test_it_is_secure_at_the_public_name_whatever_the_setting(
        self, two_names, cookies_built_with, https_only, host, secure,
    ):
        cookies_built_with(https_only)
        async with _client(two_names, host) as client:
            answer = await client.get(CONTEXT, params={"page": "login"})
        cookie = answer.headers["set-cookie"].lower()
        assert cookie.startswith("istota_session=")
        assert ("; secure" in cookie) is secure
        for part in ("path=/istota/", "max-age=604800", "httponly", "samesite=lax"):
            assert part in cookie

    @pytest.mark.parametrize("https_only, host, origin, secure", [
        (False, LOCAL, LOCAL_ORIGIN, False), (False, PUBLIC, PUBLIC_ORIGIN, True), (True, LOCAL, LOCAL_ORIGIN, True),
    ])
    async def test_the_known_browser_cookie_follows_the_same_rule(
        self, two_names, monkeypatch, https_only, host, origin, secure,
    ):
        monkeypatch.setattr(two_names, "_https_only", https_only)
        async with _client(two_names, host) as client:
            answer = await _sign_in(client, origin)
        cookie = next(value for value in answer.headers.get_list("set-cookie") if "known_browser" in value).lower()
        assert ("; secure" in cookie) is secure

    @pytest.mark.parametrize("host, origin, other", [
        (LOCAL, LOCAL_ORIGIN, PUBLIC_ORIGIN), (PUBLIC, PUBLIC_ORIGIN, LOCAL_ORIGIN),
    ])
    async def test_logging_out_works_at_its_own_name_and_from_no_page_of_the_other(
        self, two_names, host, origin, other,
    ):
        async with _client(two_names, host) as client:
            assert page.redirected(await _sign_in(client, origin))
            assert (await client.post("/istota/logout", headers={"Origin": other})).status_code == 403
            assert (await client.get("/istota/api/me")).status_code == 200
            assert (await client.post("/istota/logout", headers={"Origin": origin})).status_code < 400
            assert (await client.get("/istota/api/me")).status_code == 401

    async def test_a_session_works_at_the_name_it_was_made_at(self, two_names):
        for host, origin in ((LOCAL, LOCAL_ORIGIN), (PUBLIC, PUBLIC_ORIGIN)):
            async with _client(two_names, host) as client:
                assert page.redirected(await _sign_in(client, origin))
                assert (await client.get("/istota/api/me")).status_code == 200


# ---------------------------------------------------------------------------
# The Mac app's one-use codes
# ---------------------------------------------------------------------------


class TestTheLocalCodes:
    async def test_they_do_not_exist_at_the_public_name(self, with_codes, built):
        path = with_codes._config.db_path
        code = web_auth.issue_token(path, "alice", "local_login", 60)
        async with _client(with_codes, PUBLIC) as client:
            assert (await client.get("/istota/auth/local")).status_code == 404
            answer = await page.local_sign_in(client, code, page_origin=PUBLIC_ORIGIN)
            assert answer.status_code == 404 and answer.json()["state"] == "method_off"
            context = await client.get(CONTEXT, params={"page": "login"})
            assert context.json()["methods"] == ["email"]
        # The refusal spent nothing, and the code still works where it belongs.
        async with _client(with_codes, LOCAL) as client:
            assert (await client.get("/istota/auth/local")).status_code == 200
            context = await client.get(CONTEXT, params={"page": "login"})
            assert context.json()["methods"] == ["local_code", "email"]
            assert page.redirected(await page.local_sign_in(client, code, page_origin=LOCAL_ORIGIN))


# ---------------------------------------------------------------------------
# The client address
# ---------------------------------------------------------------------------


class TestTheClientAddress:
    @pytest.mark.parametrize("host, hops, forwarded, expected", [
        (LOCAL, 1, FRONT, FRONT),
        (PUBLIC, 1, f"{CLIENT}, {FRONT}", CLIENT),
        # What the visitor sent itself is not believed.
        (PUBLIC, 1, f"203.0.113.9, {CLIENT}, {FRONT}", CLIENT),
        (PUBLIC, 1, FRONT, None),
        (PUBLIC, 0, f"{CLIENT}, {FRONT}", None),
        (LOCAL, 0, FRONT, None),
    ])
    async def test_the_sign_in_throttle_counts_the_visitor(
        self, two_names, monkeypatch, host, hops, forwarded, expected,
    ):
        two_names._config.web.trusted_proxy_hops = hops
        seen = MagicMock(return_value=None)
        monkeypatch.setattr(two_names, "_admit_password_request", seen)
        async with _client(two_names, host, **{"X-Forwarded-For": forwarded}) as client:
            await _sign_in(client, PUBLIC_ORIGIN if host == PUBLIC else LOCAL_ORIGIN)
        assert seen.call_args.args[1] == expected

    async def test_one_visitor_at_the_public_name_does_not_spend_anothers_attempts(self, two_names):
        two_names._config.web.auth_throttle_max_ip = 3
        async with _client(two_names, PUBLIC, **{"X-Forwarded-For": f"203.0.113.9, {FRONT}"}) as stranger:
            for n in range(3):
                token = await page.csrf(stranger)
                await stranger.post(page.SIGN_IN, json={"email": f"nobody{n}@example.com", "password": "wrong"},
                                    headers={"Origin": PUBLIC_ORIGIN, "X-CSRF-Token": token})
            assert not page.redirected(await _sign_in(stranger, PUBLIC_ORIGIN))
        async with _client(two_names, PUBLIC, **{"X-Forwarded-For": f"{CLIENT}, {FRONT}"}) as client:
            assert page.redirected(await _sign_in(client, PUBLIC_ORIGIN))

    @pytest.mark.parametrize("forwarded, visitor", [
        (f"{DOCTOR_FORWARDED_FOR}, {CLIENT}, {FRONT}", "known"),
        (f"{CLIENT}, {FRONT}", "known"),
        # The front passed on what it was sent, or nothing.
        (f"{DOCTOR_FORWARDED_FOR}, {FRONT}", "claimed"),
        (FRONT, "unknown"),
    ])
    async def test_doctor_is_told_whether_the_front_says_who_visits(self, two_names, forwarded, visitor):
        async with _client(two_names, PUBLIC, **{"X-Forwarded-For": forwarded}) as client:
            answer = await client.get("/istota/api/setup/state")
        assert answer.json() == {"phase": "configured", "public_name": True, "visitor": visitor}


# ---------------------------------------------------------------------------
# A session
# ---------------------------------------------------------------------------


class TestASessionHoldsAtOneName:
    @pytest.mark.parametrize("made_at, origin, copied_to", [
        (LOCAL, LOCAL_ORIGIN, PUBLIC), (PUBLIC, PUBLIC_ORIGIN, LOCAL),
    ])
    async def test_a_copied_cookie_is_refused_at_the_other(self, two_names, made_at, origin, copied_to):
        async with _client(two_names, made_at) as client:
            assert page.redirected(await _sign_in(client, origin))
            assert (await client.get("/istota/api/me")).status_code == 200
            cookies = {cookie.name: cookie.value for cookie in client.cookies.jar}
        assert cookies
        async with _client(two_names, copied_to) as other:
            other.cookies.update(cookies)
            assert (await other.get("/istota/api/me")).status_code == 401


# ---------------------------------------------------------------------------
# OAuth
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host, origin", [
    (LOCAL, LOCAL_ORIGIN), (PUBLIC, PUBLIC_ORIGIN),
])
class TestTheOAuthRedirects:
    """The state cookie is on the name the browser is at, so the return is too."""

    async def test_nextcloud_returns_to_the_name_it_left(self, two_names, host, origin):
        hop = two_names._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, host) as client:
            await client.get("/istota/login", params={"go": "1"})
        assert hop.call_args.args[1] == f"{origin}/istota/callback"

    async def test_an_explicit_nextcloud_redirect_still_wins(self, two_names, host, origin):
        two_names._config.web.oauth2_redirect_uri = "https://other.example.com/istota/callback"
        hop = two_names._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, host) as client:
            await client.get("/istota/login", params={"go": "1"})
        assert hop.call_args.args[1] == "https://other.example.com/istota/callback"

    @pytest.mark.parametrize("explicit", [f"{LOCAL_ORIGIN}/istota/callback", f"{PUBLIC_ORIGIN}/istota/callback"])
    async def test_an_explicit_redirect_to_the_other_name_gives_way(self, two_names, host, origin, explicit):
        """Setup writes one from `[site] hostname`, and the state cookie is not at that name."""
        two_names._config.web.oauth2_redirect_uri = explicit
        hop = two_names._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, host) as client:
            await client.get("/istota/login", params={"go": "1"})
        assert hop.call_args.args[1] == f"{origin}/istota/callback"

    async def test_google_returns_to_the_name_it_left(self, two_names, host, origin):
        two_names._config.google_workspace = GoogleWorkspaceConfig(
            enabled=True, client_id="id", client_secret="secret",
            scopes=["https://www.googleapis.com/auth/drive.readonly"],
        )
        hop = two_names._oauth.google.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, host) as client:
            assert page.redirected(await _sign_in(client, origin))
            await client.get("/istota/google/connect")
        assert hop.call_args.args[1] == f"{origin}/istota/google/callback"


class TestOAuthAtTheLoopbackAddress:
    """A Google app takes several return addresses, a Nextcloud client takes one."""

    async def test_google_returns_to_it(self, two_names):
        two_names._config.google_workspace = GoogleWorkspaceConfig(
            enabled=True, client_id="id", client_secret="secret",
            scopes=["https://www.googleapis.com/auth/drive.readonly"],
        )
        hop = two_names._oauth.google.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, LOOPBACK) as client:
            assert page.redirected(await _sign_in(client, LOOPBACK_ORIGIN))
            await client.get("/istota/google/connect")
        assert hop.call_args.args[1] == f"{LOOPBACK_ORIGIN}/istota/google/callback"

    @pytest.mark.parametrize("explicit, host, there", [
        ("", LOOPBACK, LOCAL_ORIGIN),
        (f"{LOCAL_ORIGIN}/istota/callback", LOOPBACK, LOCAL_ORIGIN),
        (f"{PUBLIC_ORIGIN}/istota/callback", LOOPBACK, LOCAL_ORIGIN),
        (f"{LOOPBACK_ORIGIN}/istota/callback", LOCAL, LOOPBACK_ORIGIN),
    ])
    async def test_nextcloud_sign_in_starts_where_it_returns(self, two_names, explicit, host, there):
        """The state cookie is made there, so the return finds it."""
        two_names._config.web.oauth2_redirect_uri = explicit
        hop = two_names._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, host) as client:
            sent = await client.get("/istota/login", params={"go": "1", "next": "settings"})
            assert sent.status_code == 302 and sent.headers["location"] == f"{there}/istota/login?go=1&next=settings"
            plain = await client.get("/istota/login", params={"go": "1", "next": "//evil.example"})
            assert plain.headers["location"] == f"{there}/istota/login?go=1"
        hop.assert_not_awaited()
        async with _client(two_names, there.removeprefix("http://")) as client:
            await client.get("/istota/login", params={"go": "1"})
        assert hop.call_args.args[1] == f"{there}/istota/callback"

    async def test_a_reconnect_goes_there_too(self, configured):
        configured._config.site = SiteConfig(hostname=LOCAL)
        hop = configured._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        configured._config.web.auth = ["email", "nextcloud"]
        async with _client(configured, LOOPBACK) as client:
            assert page.redirected(await _sign_in(client, LOOPBACK_ORIGIN))
            sent = await client.get("/istota/reconnect")
        assert sent.headers["location"] == f"{LOCAL_ORIGIN}/istota/login?go=1&next=settings"
        hop.assert_not_awaited()

    async def test_the_landing_key_leaves_with_the_browser(self, two_names):
        """Left behind, it would send a later sign-in at this name to a connection."""
        two_names._config.web.auth = ["email", "nextcloud"]
        async with _client(two_names, LOOPBACK) as client:
            await client.get("/istota/login", params={"next": "google-connect"})
            assert (await page.context(client)).json()["next"] == "google-connect"
            sent = await client.get("/istota/login", params={"go": "1", "next": "google-connect"})
            assert sent.headers["location"] == f"{LOCAL_ORIGIN}/istota/login?go=1&next=google-connect"
            assert (await page.context(client)).json()["next"] is None

    async def test_somebody_elses_address_is_left_alone(self, two_names):
        two_names._config.web.oauth2_redirect_uri = "https://other.example.com/istota/callback"
        hop = two_names._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=RedirectResponse("/x"))
        async with _client(two_names, LOOPBACK) as client:
            await client.get("/istota/login", params={"go": "1"})
        assert hop.call_args.args[1] == "https://other.example.com/istota/callback"


class TestTheOtherName:
    config = Config(site=SiteConfig(hostname=LOCAL, public_hostname=PUBLIC))

    @pytest.mark.parametrize("host, address, other", [
        (PUBLIC, f"{LOCAL_ORIGIN}/istota/callback", True),
        (PUBLIC, "http://LOCALHOST:8181/istota/callback", True),
        # A cookie is held to the host and not the port, so a local install's
        # published port is its own name too.
        (PUBLIC, "http://127.0.0.1:8080/istota/callback", True),
        (PUBLIC, f"{PUBLIC_ORIGIN}/istota/callback", False),
        (LOCAL, f"{PUBLIC_ORIGIN}/istota/callback", True),
        (LOCAL, "https://ISTOTA.example.com:443/istota/callback", True),
        (LOCAL, f"{LOCAL_ORIGIN}/other/path", False),
        # Anybody else's address is the operator's choice.
        (PUBLIC, "https://other.example.com/istota/callback", False),
        (LOCAL, "https://other.example.com/istota/callback", False),
        (LOCAL, f"{PUBLIC_ORIGIN}:8443/istota/callback", False),
        (PUBLIC, "https://localhost.example.com/istota/callback", False),
        (PUBLIC, "http://[broken/istota/callback", False),
        (PUBLIC, "/istota/callback", False),
    ])
    def test_which_address_is_on_it(self, host, address, other):
        assert is_on_the_other_name(self.config, host, address) is other

    def test_an_install_with_one_name_has_no_other(self):
        for hostname in (LOCAL, PUBLIC):
            alone = Config(site=SiteConfig(hostname=hostname))
            for host in (LOCAL, PUBLIC, None):
                assert not is_on_the_other_name(alone, host, f"{LOCAL_ORIGIN}/istota/callback")
                assert not is_on_the_other_name(alone, host, f"{PUBLIC_ORIGIN}/istota/callback")


def test_the_google_card_lists_every_address_to_register(two_names):
    payload = two_names._google_workspace_connection_payload
    assert payload(two_names._config)["redirect_uris"] == [
        f"{PUBLIC_ORIGIN}/istota/google/callback", f"{LOOPBACK_ORIGIN}/istota/google/callback",
        f"{LOCAL_ORIGIN}/istota/google/callback",
    ]
    two_names._config.site.public_hostname = ""
    assert payload(two_names._config)["redirect_uris"] == [
        f"{LOOPBACK_ORIGIN}/istota/google/callback", f"{LOCAL_ORIGIN}/istota/google/callback",
    ]


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestTheSettings:
    def _load(self, tmp_path, hostname=LOCAL, extra="", **site):
        path = tmp_path / "config.toml"
        lines = "".join(f'{key} = "{value}"\n' for key, value in site.items())
        path.write_text(f'[site]\nhostname = "{hostname}"\n{lines}{extra}')
        return load_config(path)

    def test_both_are_off_by_default(self, tmp_path):
        site = self._load(tmp_path).site
        assert (site.public_hostname, site.tunnel, site.link_hostname) == ("", "", LOCAL)

    @pytest.mark.parametrize("hostname", [LOCAL, "localhost", "127.0.0.1:8181", "[::1]:8181"])
    def test_a_name_beside_a_loopback_hostname(self, tmp_path, hostname):
        site = self._load(tmp_path, hostname, public_hostname="Istota.Example.COM", tunnel="cloudflare").site
        assert (site.public_hostname, site.tunnel, site.link_hostname) == (PUBLIC, "cloudflare", PUBLIC)

    @pytest.mark.parametrize("name", [
        "a.b", "xn--mnchen-3ya.example.com", "a-b.example.com", "1.example.com", ".".join(["a" * 63] * 3 + ["b" * 61]),
    ])
    def test_a_dns_name_is_taken(self, tmp_path, name):
        assert self._load(tmp_path, public_hostname=name).site.public_hostname == name

    @pytest.mark.parametrize("name", [
        "https://istota.example.com", "istota.example.com:443", "istota.example.com/istota",
        "user@istota.example.com", "*.example.com", "192.0.2.4", "[2001:db8::1]", "2001:db8::1", "istota",
        "localhost", "app.localhost", "LOCALHOST", "istota.example.com.", ".example.com", "a..example.com",
        "-a.example.com", "a-.example.com", "a_b.example.com", "münchen.example.com", "\u212aelvin.example.com",
        " istota.example.com", "istota.example.com ", " ", "istota.example.com?x", "istota.example.com#x",
        "0x7f.1", "1.0x7f", "$request_uri.example.com", "a" * 64 + ".example.com",
        ".".join(["a" * 63] * 3 + ["b" * 62]), "istota.example.com\\n",
    ])
    def test_a_malformed_name_stops_the_load(self, tmp_path, name):
        with pytest.raises(ValueError, match="public_hostname"):
            self._load(tmp_path, public_hostname=name)

    @pytest.mark.parametrize("hostname", ["istota.example.com", "other.example.com:8443", "", "app.localhost"])
    def test_an_install_with_a_public_hostname_takes_no_second_one(self, tmp_path, hostname):
        with pytest.raises(ValueError, match="public_hostname.*localhost"):
            self._load(tmp_path, hostname, public_hostname="second.example.com")

    @pytest.mark.parametrize("site", [
        {"tunnel": "cloudflare"},
        {"public_hostname": PUBLIC, "tunnel": "ngrok"},
        {"public_hostname": PUBLIC, "tunnel": "Cloudflare"},
    ], ids=["no_name", "unknown", "case"])
    def test_a_tunnel_that_cannot_run_reads_as_none(self, tmp_path, caplog, site):
        config = self._load(tmp_path, **site)
        assert config.site.tunnel == ""
        assert config.site.public_hostname == site.get("public_hostname", "")
        assert "[site] tunnel" in caplog.text

    def test_folder_shares_may_not_take_the_nextclouds_own_public_name(self, tmp_path):
        extra = (f'\n[sharing.ocm]\nenabled = true\n\n[nextcloud]\nurl = "https://{PUBLIC}"\n')
        path = tmp_path / "ws"
        path.mkdir()
        config = tmp_path / "config.toml"

        def write(site):
            config.write_text(f'workspace_path = "{path}"\n[site]\nhostname = "{LOCAL}"\n{site}{extra}')
            return load_config(config)

        assert write("").site.link_hostname == LOCAL
        with pytest.raises(ValueError, match="sharing.ocm"):
            write(f'public_hostname = "{PUBLIC}"\n')
        assert write('public_hostname = "bot.example.com"\n').site.link_hostname == "bot.example.com"
