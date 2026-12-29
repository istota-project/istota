"""The first-run setup server (`istota setup --web`), driven over HTTP.

Each test builds the app with `create_setup_app` against temp directories and
a code file, as `istota-stack` would hand them over, and a clock the test
moves, so the throttle and the idle expiry are driven without waiting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import tomllib
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from istota import setup_wizard  # noqa: E402
from istota.llm.catalog import ModelInfo, latest_shipped_id  # noqa: E402
from istota.webui import setup_app  # noqa: E402

CODE = "7KQ2M-X9D4F-H3T8W-QP6ZA"
SENTINEL = "sentinel-credential-9f3a"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def dirs(tmp_path):
    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    vm_dir = tmp_path / "vm"
    vm_dir.mkdir()
    code_path = vm_dir / "setup-code"
    code_path.write_text(CODE + "\n")
    return types.SimpleNamespace(data_dir=data_dir, vm_dir=vm_dir, code_path=code_path)


@pytest.fixture
def clock():
    return _Clock()


def _make(dirs, clock, *, local=False, **kwargs):
    app = setup_app.create_setup_app(
        data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path,
        local=local, clock=clock, **kwargs,
    )
    # A local run answers only at a loopback name, as its publish is reached.
    base = "http://localhost:8080" if local else "https://testserver"
    return app, TestClient(app, base_url=base)


@pytest.fixture
def server(dirs, clock):
    return _make(dirs, clock)


ORIGIN = {"origin": "https://testserver"}


def _unlock(client, code=CODE, headers=ORIGIN):
    return client.post("/istota/api/setup/unlock", json={"code": code}, headers=headers)


@pytest.fixture
def unlocked(server):
    app, client = server
    assert _unlock(client).status_code == 200
    return app, client


class TestUnlock:
    def test_the_right_code_sets_a_strict_session_cookie(self, server):
        _app, client = server
        resp = _unlock(client)
        assert resp.status_code == 200
        cookie = resp.headers["set-cookie"]
        assert cookie.startswith(f"{setup_app.SESSION_COOKIE}=")
        lowered = cookie.lower()
        assert "httponly" in lowered
        assert "samesite=strict" in lowered
        assert "secure" in lowered
        assert "path=/istota" in lowered

    def test_a_local_run_drops_secure_only(self, dirs, clock):
        _app, client = _make(dirs, clock, local=True)
        resp = _unlock(client, headers={"origin": "http://localhost:8080"})
        assert resp.status_code == 200
        lowered = resp.headers["set-cookie"].lower()
        assert "secure" not in lowered
        assert "httponly" in lowered and "samesite=strict" in lowered

    def test_the_code_is_read_the_way_people_type_it(self, server):
        _app, client = server
        assert _unlock(client, code=" 7kq2m x9d4f-h3t8w qp6za ").status_code == 200

    def test_crockford_lookalikes_are_the_same_code(self, dirs, clock):
        dirs.code_path.write_text("0110A-BBBBB-CCCCC-DDDDD")
        _app, client = _make(dirs, clock)
        assert _unlock(client, code="oIlOa-bbbbb-ccccc-ddddd").status_code == 200

    def test_a_second_unlock_with_the_right_code_is_refused(self, unlocked):
        _app, client = unlocked
        client.cookies.clear()
        resp = _unlock(client)
        assert resp.status_code == 403
        assert "set-cookie" not in resp.headers

    def test_a_wrong_code_and_a_spent_code_get_the_same_answer(self, dirs, clock):
        _app, client = _make(dirs, clock)
        wrong = _unlock(client, code="AAAAA-AAAAA-AAAAA-AAAAA")
        assert _unlock(client).status_code == 200
        client.cookies.clear()
        spent = _unlock(client)
        assert wrong.status_code == spent.status_code == 403
        assert wrong.content == spent.content

    def test_the_sixth_failure_in_a_minute_is_throttled(self, server, clock):
        _app, client = server
        for _ in range(5):
            assert _unlock(client, code="nope").status_code == 403
        assert _unlock(client, code="nope").status_code == 429
        # Even the right code waits out the window rather than being compared.
        assert _unlock(client).status_code == 429
        clock.now += 61
        assert _unlock(client).status_code == 200

    @staticmethod
    def _parallel_unlocks(app, bodies):
        """Every request's headers arrive before any body does."""
        from httpx import ASGITransport, AsyncClient

        async def main():
            release = asyncio.Event()

            async def late(body):
                await release.wait()
                yield body

            # TestClient's own peer address, so its later unlocks are the same client's.
            transport = ASGITransport(app=app, client=("testclient", 50000))
            async with AsyncClient(transport=transport, base_url="https://testserver") as client:
                sent = [
                    asyncio.create_task(client.post(
                        "/istota/api/setup/unlock", content=late(body),
                        headers={**ORIGIN, "content-length": str(len(body))},
                    ))
                    for body in bodies
                ]
                for _ in range(200):
                    await asyncio.sleep(0)
                release.set()
                return [resp.status_code for resp in await asyncio.gather(*sent)]

        # Not asyncio.run, which leaves later async tests without a loop.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(main())
        finally:
            loop.close()

    def test_tries_sent_together_meet_the_same_limit(self, dirs, clock):
        app, client = _make(dirs, clock)
        statuses = self._parallel_unlocks(app, [b'{"code": "nope"}'] * 50)
        assert (statuses.count(403), statuses.count(429)) == (5, 45)
        assert app.state.setup.failures_total == 5
        assert app.state.setup.exit_code is None
        assert _unlock(client).status_code == 429
        clock.now += 61
        assert _unlock(client).status_code == 200

    def test_a_body_with_no_code_in_it_uses_no_try(self, dirs, clock):
        app, client = _make(dirs, clock)
        for body in [b"not json", b"[]", b'{"code": ""}', b'{"code": 7}'] * 3:
            resp = client.post("/istota/api/setup/unlock", content=body, headers=ORIGIN)
            assert resp.status_code == 400
        assert app.state.setup.failures_total == 0
        assert _unlock(client).status_code == 200

    def test_after_fifty_failures_even_the_right_code_is_refused(self, server, clock):
        _app, client = server
        for i in range(setup_app.UNLOCK_FAILURES_TOTAL):
            if i and i % 5 == 0:
                clock.now += 61
            assert _unlock(client, code="nope").status_code == 403
        clock.now += 61
        assert _unlock(client).status_code == 403

    def test_the_fiftieth_failure_stops_the_server(self, dirs, clock):
        # A server nobody can unlock would hold the setup lock and the port
        # for good, so no new run could start; it stops instead.
        app, client = _make(dirs, clock)
        exits = []
        app.state.setup.on_exit = exits.append
        for i in range(setup_app.UNLOCK_FAILURES_TOTAL):
            if i and i % 5 == 0:
                clock.now += 61
            resp = _unlock(client, code="nope")
            assert resp.status_code == 403
        assert resp.json()["error"] == "locked_out"
        assert "setup --web" in resp.json()["message"]
        assert exits == [setup_app.EXIT_LOCKED_OUT]

    @pytest.mark.parametrize("host", ["localhost:8080", "127.0.0.1:8080", "[::1]:8080"])
    def test_a_local_run_answers_a_loopback_host(self, dirs, clock, host):
        _app, client = _make(dirs, clock, local=True)
        resp = _unlock(client, headers={"host": host, "origin": f"http://{host}"})
        assert resp.status_code == 200

    @pytest.mark.parametrize("origin", ["http://localhost:9999", "http://localhost"])
    def test_a_local_run_refuses_a_page_on_another_port(self, dirs, clock, origin):
        app, client = _make(dirs, clock, local=True)
        resp = _unlock(client, headers={"host": "localhost:8080", "origin": origin})
        assert resp.status_code == 403
        assert app.state.setup.failures_total == 0

    def test_a_local_run_refuses_a_rebound_name(self, dirs, clock):
        # A page that rebinds its own name to 127.0.0.1 sends a matching Origin.
        app, client = _make(dirs, clock, local=True)
        resp = _unlock(client, headers={"host": "evil.example:8080", "origin": "http://evil.example:8080"})
        assert resp.status_code == 403
        assert app.state.setup.failures_total == 0

    def test_unlock_refuses_a_cross_site_origin(self, server):
        _app, client = server
        resp = _unlock(client, headers={"origin": "https://evil.example"})
        assert resp.status_code == 403
        # Nothing was compared, so nothing was spent.
        assert _unlock(client).status_code == 200

    def test_the_code_never_reaches_the_log(self, server, caplog):
        _app, client = server
        with caplog.at_level(logging.DEBUG):
            _unlock(client, code="WRONG-CODE-12345")
            _unlock(client)
        assert "WRONG-CODE-12345" not in caplog.text
        assert "7KQ2M" not in caplog.text
        assert "/istota/api/setup/unlock" in caplog.text


SESSION_ROUTES = [
    ("GET", "/istota/api/setup/draft", None),
    ("PUT", "/istota/api/setup/draft", {"bot_name": "Ada"}),
    ("POST", "/istota/api/setup/validate", {"step": "welcome"}),
    ("POST", "/istota/api/setup/check/model", None),
    ("POST", "/istota/api/setup/finish", None),
    ("GET", "/istota/api/setup/models", None),
]
STATE_CHANGING = [route for route in SESSION_ROUTES if route[0] != "GET"]


class TestTheSession:
    @pytest.mark.parametrize("method,path,body", SESSION_ROUTES)
    def test_every_session_route_needs_the_cookie(self, server, method, path, body):
        _app, client = server
        resp = client.request(method, path, json=body, headers=ORIGIN)
        assert resp.status_code == 401

    @pytest.mark.parametrize("method,path,body", SESSION_ROUTES)
    def test_a_forged_cookie_is_not_a_session(self, unlocked, method, path, body):
        _app, client = unlocked
        client.cookies.clear()
        client.cookies.set(setup_app.SESSION_COOKIE, "forged")
        resp = client.request(method, path, json=body, headers=ORIGIN)
        assert resp.status_code == 401

    @pytest.mark.parametrize("method,path,body", STATE_CHANGING)
    @pytest.mark.parametrize("headers", [{"origin": "https://evil.example"}, {}])
    def test_a_state_changing_route_needs_a_matching_origin(self, unlocked, method, path, body, headers):
        _app, client = unlocked
        resp = client.request(method, path, json=body, headers=headers)
        assert resp.status_code == 403

    def test_a_referer_on_the_same_host_is_an_origin(self, unlocked):
        _app, client = unlocked
        resp = client.put(
            "/istota/api/setup/draft", json={"bot_name": "Ada"},
            headers={"referer": "https://testserver/istota/setup"},
        )
        assert resp.status_code == 200

    def test_an_idle_hour_ends_the_session_and_the_server(self, dirs, clock):
        app, client = _make(dirs, clock)
        exits = []
        app.state.setup.on_exit = exits.append
        assert _unlock(client).status_code == 200
        clock.now += setup_app.IDLE_SECONDS - 1
        assert client.get("/istota/api/setup/draft").status_code == 200
        clock.now += setup_app.IDLE_SECONDS + 1
        assert client.get("/istota/api/setup/draft").status_code == 401
        assert exits == [setup_app.EXIT_TIMED_OUT]
        assert app.state.setup.exit_code == setup_app.EXIT_TIMED_OUT

    def test_the_idle_watch_expires_a_session_nobody_touches(self, dirs, clock):
        app, client = _make(dirs, clock)
        exits = []
        app.state.setup.on_exit = exits.append
        assert _unlock(client).status_code == 200
        setup_app.expire_if_idle(app.state.setup)
        assert exits == []
        clock.now += setup_app.IDLE_SECONDS + 1
        setup_app.expire_if_idle(app.state.setup)
        assert exits == [setup_app.EXIT_TIMED_OUT]

    def test_a_server_nobody_unlocks_ends_an_hour_after_it_started(self, dirs, clock, caplog):
        app, client = _make(dirs, clock)
        exits = []
        app.state.setup.on_exit = exits.append
        clock.now += setup_app.IDLE_SECONDS
        setup_app.expire_if_idle(app.state.setup)
        assert exits == [], "the whole hour is the operator's"
        # A request without the session does not keep the server open.
        assert client.get("/istota/api/setup/state").status_code == 200
        with caplog.at_level(logging.INFO):
            clock.now += 1
            setup_app.expire_if_idle(app.state.setup)
            setup_app.expire_if_idle(app.state.setup)
        assert exits == [setup_app.EXIT_TIMED_OUT]
        told = [r.getMessage() for r in caplog.records if "timed out" in r.getMessage()]
        assert len(told) == 1 and "istota-stack setup --web" in told[0]

    def test_an_unlock_late_in_the_first_hour_starts_a_fresh_one(self, dirs, clock):
        app, client = _make(dirs, clock)
        clock.now += setup_app.IDLE_SECONDS - 1
        assert _unlock(client).status_code == 200
        clock.now += setup_app.IDLE_SECONDS - 1
        assert client.get("/istota/api/setup/draft").status_code == 200
        assert app.state.setup.exit_code is None

    def test_state_reports_the_phase_and_the_host(self, server):
        _app, client = server
        before = client.get("/istota/api/setup/state", headers={"host": "203.0.113.5"})
        assert before.status_code == 200
        assert before.json()["phase"] == "locked"
        assert before.json()["host"] == "203.0.113.5"
        assert before.json()["local"] is False
        _unlock(client)
        after = client.get("/istota/api/setup/state").json()
        assert after["phase"] == "open"
        fields = [m["field"] for m in after["modules_available"]]
        assert set(fields) <= {f for f, _m, _q in setup_wizard._OPT_OUT_MODULES}


class TestTheBody:
    def test_a_body_over_64_kib_is_413(self, unlocked):
        _app, client = unlocked
        big = json.dumps({"bot_name": "x" * (setup_app.BODY_LIMIT + 1)})
        resp = client.put(
            "/istota/api/setup/draft", content=big,
            headers={**ORIGIN, "content-type": "application/json"},
        )
        assert resp.status_code == 413

    def test_an_unlock_body_over_64_kib_is_413(self, server):
        _app, client = server
        resp = client.post(
            "/istota/api/setup/unlock", content=b"{" + b" " * (setup_app.BODY_LIMIT + 1),
            headers={**ORIGIN, "content-type": "application/json"},
        )
        assert resp.status_code == 413

    @pytest.mark.parametrize(
        "raw",
        [
            '{"native_api_key": "%s"' % SENTINEL,
            '["%s"]' % SENTINEL,
            '{"%s": 1}' % SENTINEL,
            '{"password": ["%s"]}' % SENTINEL,
        ],
    )
    def test_a_refused_body_does_not_echo_what_it_carried(self, unlocked, raw):
        _app, client = unlocked
        resp = client.put(
            "/istota/api/setup/draft", content=raw,
            headers={**ORIGIN, "content-type": "application/json"},
        )
        assert resp.status_code == 400
        assert SENTINEL not in resp.text
        assert "error" in resp.json() and "message" in resp.json()


CREDENTIALS = {
    "native_api_key": SENTINEL + "-a",
    "nextcloud_app_password": SENTINEL + "-b",
    "claude_code_oauth_token": SENTINEL + "-c",
    "imap_password": SENTINEL + "-d",
    "caldav_password": SENTINEL + "-e",
    "password": SENTINEL + "-f",
    "vpn_private_key": SENTINEL + "-g",
    "vpn_preshared_key": SENTINEL + "-h",
}


class TestTheDraft:
    def test_a_draft_round_trips_without_its_credentials(self, unlocked):
        _app, client = unlocked
        body = {"bot_name": "Ada", "timezone": "Europe/Berlin", **CREDENTIALS}
        assert client.put("/istota/api/setup/draft", json=body, headers=ORIGIN).status_code == 200
        resp = client.get("/istota/api/setup/draft")
        assert resp.status_code == 200
        assert SENTINEL not in resp.text
        draft = resp.json()["draft"]
        assert draft["bot_name"] == "Ada"
        for name in CREDENTIALS:
            assert draft[name] == {"set": True}

    def test_the_put_answer_carries_no_credential_either(self, unlocked):
        _app, client = unlocked
        resp = client.put("/istota/api/setup/draft", json=CREDENTIALS, headers=ORIGIN)
        assert resp.status_code == 200
        assert SENTINEL not in resp.text

    def test_puts_merge_and_a_null_credential_keeps_its_value(self, unlocked):
        app, client = unlocked
        client.put("/istota/api/setup/draft", json={"bot_name": "Ada", **CREDENTIALS}, headers=ORIGIN)
        client.put(
            "/istota/api/setup/draft",
            json={"display_name": "Ada L", "native_api_key": None, "bot_name": None},
            headers=ORIGIN,
        )
        draft = client.get("/istota/api/setup/draft").json()["draft"]
        assert draft["display_name"] == "Ada L"
        assert "bot_name" not in draft
        assert draft["native_api_key"] == {"set": True}
        assert app.state.setup.draft["native_api_key"] == CREDENTIALS["native_api_key"]

    def test_an_empty_credential_reads_as_unset(self, unlocked):
        _app, client = unlocked
        client.put("/istota/api/setup/draft", json={"native_api_key": ""}, headers=ORIGIN)
        assert client.get("/istota/api/setup/draft").json()["draft"]["native_api_key"] == {"set": False}

    def test_an_unknown_key_is_refused_and_nothing_is_merged(self, unlocked):
        app, client = unlocked
        resp = client.put(
            "/istota/api/setup/draft", json={"bot_name": "Ada", "ssh_key": SENTINEL},
            headers=ORIGIN,
        )
        assert resp.status_code == 400
        assert SENTINEL not in resp.text
        assert app.state.setup.draft == {}


def _validate(client, step):
    return client.post("/istota/api/setup/validate", json={"step": step}, headers=ORIGIN)


class TestValidate:
    def test_only_the_named_steps_errors_come_back(self, unlocked):
        _app, client = unlocked
        client.put(
            "/istota/api/setup/draft",
            json={
                "timezone": "Mars/Olympus", "brain_kind": "native", "user_id": "ada",
                "user_email": "ada@example.com",
            },
            headers=ORIGIN,
        )
        welcome = _validate(client, "welcome")
        assert welcome.status_code == 200
        assert welcome.json()["ok"] is False
        assert {e["field"] for e in welcome.json()["fields"]} == {"timezone"}

        model = _validate(client, "model").json()
        assert {e["field"] for e in model["fields"]} == {"native_api_key"}
        # A draft that names no model takes the suggested one.
        assert _validate(client, "models").json() == {"ok": True, "fields": []}
        _draft(client, native_model="")
        assert [e["field"] for e in _validate(client, "models").json()["fields"]] == ["native_model"]
        assert "native_model" not in [e["field"] for e in _validate(client, "model").json()["fields"]]

    def test_a_clean_step_is_ok(self, unlocked):
        _app, client = unlocked
        client.put(
            "/istota/api/setup/draft",
            json={"user_id": "ada", "timezone": "Europe/Berlin", "user_email": "ada@example.com"},
            headers=ORIGIN,
        )
        assert _validate(client, "welcome").json() == {"ok": True, "fields": []}

    def test_a_payload_refusal_is_merged_into_its_step(self, unlocked):
        _app, client = unlocked
        client.put("/istota/api/setup/draft", json={"storage": "nextcloud", "user_id": "ada"}, headers=ORIGIN)
        fields = {e["field"] for e in _validate(client, "nextcloud").json()["fields"]}
        assert fields == {"nextcloud_url"}

    def test_a_wrong_type_is_a_field_error_not_a_500(self, unlocked):
        _app, client = unlocked
        client.put("/istota/api/setup/draft", json={"listen_port": "eighty"}, headers=ORIGIN)
        fields = {e["field"] for e in _validate(client, "address").json()["fields"]}
        assert fields == {"listen_port"}

    def test_the_account_step_applies_the_password_policy(self, unlocked):
        _app, client = unlocked
        client.put(
            "/istota/api/setup/draft",
            json={"user_id": "ada", "user_email": "ada@example.com", "password": "short"},
            headers=ORIGIN,
        )
        errors = _validate(client, "account").json()["fields"]
        assert [e["field"] for e in errors] == ["password"]
        assert "short" not in json.dumps(errors)

        client.put("/istota/api/setup/draft", json={"password": "ada@example.com"}, headers=ORIGIN)
        assert _validate(client, "account").json()["ok"] is False

        client.put("/istota/api/setup/draft", json={"password": "a long enough passphrase"}, headers=ORIGIN)
        assert _validate(client, "account").json() == {"ok": True, "fields": []}

    def test_no_password_is_an_account_error(self, unlocked):
        _app, client = unlocked
        assert [e["field"] for e in _validate(client, "account").json()["fields"]] == ["password"]

    def test_review_reports_every_step(self, unlocked):
        _app, client = unlocked
        client.put(
            "/istota/api/setup/draft",
            json={"timezone": "Mars/Olympus", "brain_kind": "native"},
            headers=ORIGIN,
        )
        fields = {e["field"] for e in _validate(client, "review").json()["fields"]}
        assert {"user_id", "timezone", "native_api_key", "password"} <= fields

    def test_every_answer_field_belongs_to_a_step(self):
        stepped = {f for fields in setup_app.SETUP_STEPS.values() for f in fields}
        assert set(setup_wizard.WEB_SETUP_FIELDS) | {"password"} <= stepped

    def test_an_unknown_step_is_400(self, unlocked):
        _app, client = unlocked
        assert _validate(client, "nope").status_code == 400


class TestOnlyTheSetupSurface:
    @pytest.mark.parametrize(
        "path",
        [
            "/istota/api/me",
            "/istota/api/auth/login",
            "/istota/api/setup/nope",
            "/istota/login",
            "/webhooks/location/overland",
            "/api/me",
        ],
    )
    def test_anything_else_is_404(self, unlocked, path):
        _app, client = unlocked
        assert client.get(path).status_code == 404
        assert client.post(path, headers=ORIGIN).status_code in (404, 405)

    @pytest.mark.parametrize("path", ["/", "/istota", "/istota/"])
    def test_the_roots_go_to_the_setup_page(self, server, path):
        _app, client = server
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in (302, 307)
        assert resp.headers["location"] == "/istota/setup"

    def test_the_bundle_is_served_with_the_web_apps_cache_rule(self, dirs, clock, tmp_path, monkeypatch):
        build = tmp_path / "build"
        (build / "_app" / "immutable").mkdir(parents=True)
        (build / "_app" / "immutable" / "x.js").write_text("x")
        (build / "setup").mkdir()
        (build / "setup" / "index.html").write_text("<html>setup</html>")
        monkeypatch.setenv("ISTOTA_WEB_STATIC_DIR", str(build))
        _app, client = _make(dirs, clock)

        page = client.get("/istota/setup/")
        assert page.status_code == 200 and "setup" in page.text
        assert page.headers["cache-control"] == "no-cache"
        asset = client.get("/istota/_app/immutable/x.js")
        assert "immutable" in asset.headers["cache-control"]


class TestRefusals:
    def test_an_existing_config_refuses_the_app(self, dirs):
        (dirs.data_dir / "config" / "config.toml").write_text("")
        with pytest.raises(setup_wizard.SetupError, match="already set up"):
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path, local=False,
            )

    def test_a_missing_code_file_refuses_the_app(self, dirs):
        dirs.code_path.unlink()
        with pytest.raises(setup_wizard.SetupError, match="setup code"):
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path, local=False,
            )

    def test_a_port_already_taken_is_not_the_exit_code_of_a_timeout(self, dirs):
        app = setup_app.create_setup_app(
            data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path, local=True,
        )
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            code = setup_app._run_server(app, {"host": "127.0.0.1", "port": taken.getsockname()[1]})
        assert code == 1

    def _cli(self, monkeypatch, capsys, argv):
        from istota import cli

        served = []
        monkeypatch.setattr(setup_app, "_run_server", lambda *a, **k: served.append(a) or 0)
        monkeypatch.setattr("sys.argv", ["istota", *argv])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        return excinfo.value.code, capsys.readouterr().err, served

    def test_istota_setup_web_refuses_with_a_config_and_binds_nothing(self, dirs, monkeypatch, capsys):
        (dirs.data_dir / "config" / "config.toml").write_text("")
        code, err, served = self._cli(
            monkeypatch, capsys,
            ["setup", "--web", "--vm-dir", str(dirs.vm_dir), "--data-dir", str(dirs.data_dir)],
        )
        assert code == 1
        assert "already set up" in err
        assert served == []

    def test_web_force_without_a_config_has_nothing_to_change(self, dirs, monkeypatch, capsys):
        code, err, served = self._cli(
            monkeypatch, capsys,
            ["setup", "--web", "--force", "--vm-dir", str(dirs.vm_dir), "--data-dir", str(dirs.data_dir)],
        )
        assert code == 1
        assert "no config" in err
        assert served == []

    def test_web_needs_a_vm_dir(self, dirs, monkeypatch, capsys):
        monkeypatch.setenv("ISTOTA_SETUP_SHAPE", "container")
        code, err, served = self._cli(
            monkeypatch, capsys, ["setup", "--web", "--data-dir", str(dirs.data_dir)],
        )
        assert code == 1 and "--vm-dir" in err and served == []

    def test_local_without_web_is_refused(self, dirs, monkeypatch, capsys):
        code, err, served = self._cli(
            monkeypatch, capsys,
            ["setup", "--local", "--vm-dir", str(dirs.vm_dir), "--data-dir", str(dirs.data_dir)],
        )
        assert code == 1 and "--web" in err and served == []

    def test_a_tls_run_needs_the_certificate(self, dirs, monkeypatch, capsys):
        code, err, served = self._cli(
            monkeypatch, capsys,
            ["setup", "--web", "--vm-dir", str(dirs.vm_dir), "--data-dir", str(dirs.data_dir)],
        )
        assert code == 1 and "cert.pem" in err and served == []

    @pytest.mark.parametrize(
        "local,port,tls",
        [(True, 8080, False), (False, 8443, True)],
    )
    def test_serve_binds_the_port_its_mode_names(self, dirs, monkeypatch, capsys, local, port, tls):
        if tls:
            (dirs.vm_dir / "cert.pem").write_text("cert")
            (dirs.vm_dir / "key.pem").write_text("key")
        argv = ["setup", "--web", "--vm-dir", str(dirs.vm_dir), "--data-dir", str(dirs.data_dir)]
        code, _err, served = self._cli(monkeypatch, capsys, argv + (["--local"] if local else []))
        assert code == 0
        (_app, settings), = served
        assert settings["host"] == "0.0.0.0"
        assert settings["port"] == port
        assert settings["access_log"] is False
        assert bool(settings.get("ssl_certfile")) is tls


# --- connection checks --------------------------------------------------------

from istota.config import config_from_document  # noqa: E402
from istota.webui import setup_checks  # noqa: E402

from testbed.services.model_endpoint import serve_script  # noqa: E402
from tests.support.setup_stubs import (  # noqa: E402
    CalendarServer, FakeNextcloud, RefusingModel, basic,
)

UPSTREAM_TEXT = "upstream-said-something-7c1e"
#: What raw exception text looks like; none of it may reach the browser.
EXCEPTION_MARKERS = ("Errno", "Traceback", "Error(", "errno", "HTTPConnection", "httpx", "HTTP 4", "HTTP 5")


def _check(client, kind, *, headers=ORIGIN):
    return client.post(f"/istota/api/setup/check/{kind}", headers=headers)


def _draft(client, **fields):
    resp = client.put("/istota/api/setup/draft", json=fields, headers=ORIGIN)
    assert resp.status_code == 200, resp.text
    return resp


def _plain(resp, *secrets):
    """The response carries no exception text and none of ``secrets``."""
    for marker in (*EXCEPTION_MARKERS, *secrets):
        assert marker not in resp.text, f"{marker!r} reached the browser: {resp.text}"


def _closed_port() -> int:
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


NATIVE = {"brain_kind": "native", "native_model": "model-from-the-draft", "native_api_key": SENTINEL}


class TestTheCheckRoute:
    def test_an_unknown_kind_is_refused(self, unlocked):
        _app, client = unlocked
        resp = _check(client, "ftp")
        assert resp.status_code == 400
        assert resp.json()["error"] == "unknown_check"

    def test_a_subscription_has_no_live_check(self, unlocked):
        _app, client = unlocked
        _draft(client, brain_kind="claude_code", claude_code_oauth_token=SENTINEL)
        resp = _check(client, "model")
        assert resp.status_code == 400
        assert resp.json()["error"] == "no_live_check"
        assert SENTINEL not in resp.text

    def test_a_check_with_nothing_to_test_names_the_fields(self, unlocked):
        _app, client = unlocked
        _draft(client, brain_kind="native", native_model="m")
        resp = _check(client, "model")
        assert resp.status_code == 400
        assert [f["field"] for f in resp.json()["fields"]] == ["native_api_key"]

    def test_checks_are_limited_to_twenty_a_minute(self, unlocked, clock):
        _app, client = unlocked
        _draft(client, ingress="direct", hostname="localhost")
        for _ in range(setup_app.CHECKS_PER_MINUTE):
            assert _check(client, "address").status_code == 200
        assert _check(client, "address").status_code == 429
        clock.now += 61
        assert _check(client, "address").status_code == 200

    def test_a_check_is_logged_without_its_credential(self, unlocked, caplog):
        _app, client = unlocked
        with RefusingModel(status=401, body=UPSTREAM_TEXT).serve() as model:
            _draft(client, **NATIVE, native_base_url=model.base_url)
            with caplog.at_level(logging.INFO, logger="istota.setup_web"):
                _check(client, "model")
        assert "check model ok=False" in caplog.text
        assert SENTINEL not in caplog.text


class TestTheModelCheck:
    def test_it_asks_the_endpoint_the_draft_names(self, unlocked):
        _app, client = unlocked
        with serve_script([{"text": "OK"}]) as endpoint:
            _draft(client, **NATIVE, native_base_url=endpoint.url)
            resp = _check(client, "model")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True
        assert [r["model"] for r in endpoint.requests] == ["model-from-the-draft"]

    def test_the_key_is_the_drafts_not_the_environments(self, unlocked, monkeypatch):
        monkeypatch.setenv("ISTOTA_BRAIN_NATIVE_API_KEY", "from-the-environment")
        _app, client = unlocked
        with RefusingModel(status=401).serve() as model:
            _draft(client, **NATIVE, native_base_url=model.base_url)
            _check(client, "model")
        assert model.auth_headers == [f"Bearer {SENTINEL}"]

    @pytest.mark.parametrize(
        "status,needle",
        [(401, "API key was not accepted"), (403, "API key was not accepted"),
         (404, "model-from-the-draft"), (429, "Try again in a minute"), (500, "Try again in a minute")],
    )
    def test_a_refusal_is_a_plain_message(self, unlocked, status, needle):
        _app, client = unlocked
        with RefusingModel(status=status, body=UPSTREAM_TEXT).serve() as model:
            _draft(client, **NATIVE, native_base_url=model.base_url)
            resp = _check(client, "model")
        body = resp.json()
        assert resp.status_code == 200 and body["ok"] is False
        assert needle in body["message"]
        _plain(resp, UPSTREAM_TEXT, SENTINEL)

    def test_a_closed_port_cannot_be_reached(self, unlocked):
        # The provider reports a refused connection as "All connection attempts
        # failed" with nothing to tell it from any other, so the message is the
        # general one.
        _app, client = unlocked
        _draft(client, **NATIVE, native_base_url=f"http://127.0.0.1:{_closed_port()}/v1")
        resp = _check(client, "model")
        assert resp.json() == {"ok": False, "warning": False, "message": "Couldn't reach 127.0.0.1."}

    def test_a_name_that_does_not_resolve_says_so(self, unlocked):
        _app, client = unlocked
        _draft(client, **NATIVE, native_base_url="http://models.invalid/v1")
        resp = _check(client, "model")
        assert resp.json()["message"] == "Couldn't reach models.invalid: the name doesn't resolve."
        _plain(resp, SENTINEL)

    def test_a_slow_endpoint_meets_the_deadline(self, dirs, clock):
        _app, client = _make(dirs, clock, check_seconds=0.3)
        assert _unlock(client).status_code == 200
        with RefusingModel(status=200, delay=1.0).serve() as model:
            _draft(client, **NATIVE, native_base_url=model.base_url)
            resp = _check(client, "model")
        assert resp.json()["ok"] is False
        assert "didn't answer within" in resp.json()["message"]


NC_USER, NC_PASSWORD = "istota", "nextcloud-app-password-5d2b"


def _nextcloud_draft(client, url, **overrides):
    fields = {
        "storage": "nextcloud", "nextcloud_url": url, "nextcloud_username": NC_USER,
        "nextcloud_app_password": NC_PASSWORD, "user_id": "alice",
    }
    fields.update(overrides)
    _draft(client, **fields)


def _lines(resp):
    return {line["key"]: line for line in resp.json()["lines"]}


class TestTheNextcloudCheck:
    def test_a_good_setup_passes_every_line(self, unlocked):
        _app, client = unlocked
        with FakeNextcloud(username=NC_USER, password=NC_PASSWORD, sharees=("alice",)).serve() as nc:
            _nextcloud_draft(client, nc.url)
            resp = _check(client, "nextcloud")
        body = resp.json()
        assert resp.status_code == 200 and body["ok"] is True
        assert [line["key"] for line in body["lines"]] == list(setup_checks.NEXTCLOUD_LINES)
        assert all(line["ok"] and not line["warning"] for line in body["lines"])
        assert body["talk_available"] is True
        assert set(nc.auth_headers) == {basic(NC_USER, NC_PASSWORD)}
        assert nc.calls_matching("PROPFIND", f"/remote.php/dav/files/{NC_USER}/")
        assert nc.calls_matching("GET", "/sharees")[0].query["search"] == ["alice"]
        _plain(resp, NC_PASSWORD)

    def test_a_wrong_app_password_fails_the_sign_in_line(self, unlocked):
        _app, client = unlocked
        with FakeNextcloud(username=NC_USER, password="the-real-one", error_body=UPSTREAM_TEXT).serve() as nc:
            _nextcloud_draft(client, nc.url)
            resp = _check(client, "nextcloud")
        lines = _lines(resp)
        assert resp.json()["ok"] is False
        assert lines["server"]["ok"] is True
        assert lines["signin"]["ok"] is False
        assert "weren't accepted" in lines["signin"]["message"]
        assert all(not lines[key]["ok"] for key in ("admin", "files", "talk", "user"))
        _plain(resp, UPSTREAM_TEXT, NC_PASSWORD)

    def test_a_sign_in_with_no_account_id_is_refused(self, unlocked):
        # Changed with the shared classifier: this used to read "Those details
        # sign in as “”", naming an empty account.
        _app, client = unlocked
        with FakeNextcloud(username=NC_USER, password=NC_PASSWORD, account_id="").serve() as nc:
            _nextcloud_draft(client, nc.url)
            resp = _check(client, "nextcloud")
        assert resp.json()["ok"] is False
        assert _lines(resp)["signin"]["message"] == "Nextcloud refused to show the account's details."

    def test_warnings_do_not_fail_the_check(self, unlocked):
        _app, client = unlocked
        with FakeNextcloud(username=NC_USER, password=NC_PASSWORD, groups=("admin",), talk=False).serve() as nc:
            _nextcloud_draft(client, nc.url)
            resp = _check(client, "nextcloud")
        body = resp.json()
        lines = _lines(resp)
        assert body["ok"] is True
        assert body["talk_available"] is False
        for key in ("admin", "talk", "user"):
            assert lines[key]["ok"] is True and lines[key]["warning"] is True, key
        assert "administrator" in lines["admin"]["message"]
        assert "web app only" in lines["talk"]["message"]
        assert "alice" in lines["user"]["message"]

    def test_unreachable_files_fail_their_line(self, unlocked):
        _app, client = unlocked
        with FakeNextcloud(
            username=NC_USER, password=NC_PASSWORD, files_status=403, error_body=UPSTREAM_TEXT,
        ).serve() as nc:
            _nextcloud_draft(client, nc.url)
            resp = _check(client, "nextcloud")
        assert resp.json()["ok"] is False
        assert _lines(resp)["files"]["ok"] is False
        assert "couldn't open the account's files" in _lines(resp)["files"]["message"]
        _plain(resp, UPSTREAM_TEXT)

    def test_a_server_it_cannot_reach_points_at_the_internal_address(self, unlocked):
        _app, client = unlocked
        _nextcloud_draft(client, f"http://127.0.0.1:{_closed_port()}")
        resp = _check(client, "nextcloud")
        server = _lines(resp)["server"]
        assert server["ok"] is False
        assert "the connection was refused" in server["message"]
        assert "Address this server uses to reach Nextcloud" in server["message"]
        _plain(resp, NC_PASSWORD)

    def test_local_storage_has_no_nextcloud_to_check(self, unlocked):
        _app, client = unlocked
        _draft(client, storage="local")
        assert _check(client, "nextcloud").status_code == 400


class TestTheCalendarCheck:
    def test_the_right_password_signs_in(self, unlocked):
        _app, client = unlocked
        with CalendarServer(username="ada", password=SENTINEL).serve() as cal:
            _draft(client, caldav_url=f"{cal.url}/dav/", caldav_username="ada", caldav_password=SENTINEL)
            resp = _check(client, "caldav")
        assert resp.json()["ok"] is True
        assert cal.calls_matching("PROPFIND", "/dav")

    def test_a_wrong_password_is_named(self, unlocked):
        _app, client = unlocked
        with CalendarServer(username="ada", password="other", error_body=UPSTREAM_TEXT).serve() as cal:
            _draft(client, caldav_url=f"{cal.url}/dav/", caldav_username="ada", caldav_password=SENTINEL)
            resp = _check(client, "caldav")
        assert resp.json()["ok"] is False
        assert "weren't accepted" in resp.json()["message"]
        _plain(resp, UPSTREAM_TEXT, SENTINEL)


class TestTheEmailCheckRoute:
    def test_a_mail_server_that_does_not_resolve(self, unlocked):
        _app, client = unlocked
        _draft(client, email_enabled=True, imap_host="mail.invalid", imap_user="ada", imap_password=SENTINEL)
        resp = _check(client, "email")
        assert resp.json()["ok"] is False
        assert "mail.invalid: the name doesn't resolve" in resp.json()["message"]
        _plain(resp, SENTINEL)

    def test_it_needs_a_password_to_test(self, unlocked):
        _app, client = unlocked
        _draft(client, email_enabled=True, imap_host="mail.example.com", imap_user="ada")
        resp = _check(client, "email")
        assert resp.status_code == 400
        assert [f["field"] for f in resp.json()["fields"]] == ["imap_password"]


class TestTheAddressCheck:
    def _at(self, client, browser_host):
        return client.post(
            "/istota/api/setup/check/address",
            headers={"host": browser_host, "origin": f"https://{browser_host}"},
        )

    def test_a_name_pointing_here_passes(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="direct", hostname="localhost")
        body = self._at(client, "127.0.0.1").json()
        assert body["ok"] is True and body["warning"] is False

    def test_a_name_pointing_elsewhere_is_a_warning(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="direct", hostname="localhost")
        body = self._at(client, "203.0.113.5").json()
        assert body["ok"] is False and body["warning"] is True
        assert "203.0.113.5" in body["message"]

    def test_a_name_that_does_not_resolve_yet_is_a_warning(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="direct", hostname="istota.invalid")
        body = self._at(client, "203.0.113.5").json()
        assert body["ok"] is False and body["warning"] is True
        assert "doesn't resolve" in body["message"]

    def test_only_on_this_computer_has_nothing_to_check(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="local")
        assert _check(client, "address").status_code == 400


def _email_config(imap_port, smtp_port, *, password=SENTINEL):
    return config_from_document({"email": {
        "enabled": True, "imap_host": "127.0.0.1", "imap_port": imap_port, "imap_user": "ada",
        "imap_password": password, "smtp_host": "127.0.0.1", "smtp_port": smtp_port,
    }})


@pytest.fixture
def tls_pair(tmp_path, monkeypatch):
    from testbed.certs import generate_self_signed

    cert, key = generate_self_signed(tmp_path / "tls", sans=("localhost", "127.0.0.1"))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    return cert, key


class TestTheEmailCheck:
    def test_it_signs_in_to_both_and_sends_nothing(self, tls_pair):
        from tests.support.mail_stub import ImapStub, SmtpStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap, \
                SmtpStub(cert=cert, key=key, username="ada", password=SENTINEL) as smtp:
            result = setup_checks.check_email(_email_config(imap.port, smtp.port), seconds=5)
        assert result.ok is True, result.to_json()
        assert imap.logins == [("ada", True)] and smtp.logins == [("ada", True)]
        assert "STARTTLS" in imap.commands and "STARTTLS" in smtp.commands
        assert "MAIL" not in smtp.commands and "DATA" not in smtp.commands

    def test_a_wrong_password_is_named_for_incoming_mail(self, tls_pair):
        from tests.support.mail_stub import ImapStub, SmtpStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password="other") as imap, \
                SmtpStub(cert=cert, key=key, username="ada", password=SENTINEL) as smtp:
            result = setup_checks.check_email(_email_config(imap.port, smtp.port), seconds=5)
        body = json.dumps(result.to_json())
        assert result.ok is False
        assert "mail server didn't accept that username and password" in result.message
        assert SENTINEL not in body and "AUTHENTICATIONFAILED" not in body

    def test_a_wrong_password_is_named_for_outgoing_mail(self, tls_pair):
        from tests.support.mail_stub import ImapStub, SmtpStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap, \
                SmtpStub(cert=cert, key=key, username="ada", password="other") as smtp:
            result = setup_checks.check_email(_email_config(imap.port, smtp.port), seconds=5)
        assert result.ok is False
        assert "outgoing mail server didn't accept" in result.message

    def test_an_outgoing_server_without_tls_is_refused(self, tls_pair):
        from tests.support.mail_stub import ImapStub, SmtpStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap, \
                SmtpStub(cert=cert, key=key, username="ada", password=SENTINEL, starttls=False) as smtp:
            result = setup_checks.check_email(_email_config(imap.port, smtp.port), seconds=5)
        assert result.ok is False
        assert "secure connection" in result.message
        assert smtp.logins == []

    def test_an_untrusted_certificate_is_refused_before_signing_in(self, tmp_path, monkeypatch):
        from testbed.certs import generate_self_signed
        from tests.support.mail_stub import ImapStub

        cert, key = generate_self_signed(tmp_path / "tls", sans=("127.0.0.1",))
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap:
            result = setup_checks.check_email(_email_config(imap.port, 1), seconds=5)
        assert result.ok is False
        assert "secure connection" in result.message
        assert imap.logins == []


class TestTheMailboxCheck:
    """`check_mailbox`: the same check over a skill `EmailConfig`, for an
    account a user connects, where the host is theirs to type."""

    @staticmethod
    def _email(imap_port, smtp_port, *, host="127.0.0.1"):
        from istota.skills.email import EmailConfig

        return EmailConfig(imap_host=host, imap_port=imap_port, imap_user="ada",
                           imap_password=SENTINEL, smtp_host=host, smtp_port=smtp_port)

    def test_without_smtp_only_imap_is_tried(self, tls_pair):
        from tests.support.mail_stub import ImapStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap:
            result = setup_checks.check_mailbox(self._email(imap.port, 1), smtp=False, seconds=5)
        assert result.ok is True, result.to_json()
        assert [line.key for line in result.lines] == ["imap"]
        assert imap.logins == [("ada", True)]

    def test_a_private_address_is_refused_for_a_checked_host(self, tls_pair):
        from tests.support.mail_stub import ImapStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap:
            result = setup_checks.check_mailbox(
                self._email(imap.port, 1), check_public=True, seconds=5,
            )
        body = json.dumps(result.to_json())
        assert result.ok is False
        assert "private network" in result.message
        assert imap.commands == [] and SENTINEL not in body

    def test_a_listed_private_host_is_reached(self, tls_pair):
        from tests.support.mail_stub import ImapStub, SmtpStub

        cert, key = tls_pair
        with ImapStub(cert=cert, key=key, username="ada", password=SENTINEL) as imap, \
                SmtpStub(cert=cert, key=key, username="ada", password=SENTINEL) as smtp:
            result = setup_checks.check_mailbox(
                self._email(imap.port, smtp.port), check_public=True,
                private_hosts=["127.0.0.1"], seconds=5,
            )
        assert result.ok is True, result.to_json()
        assert imap.logins == [("ada", True)] and smtp.logins == [("ada", True)]


class TestConfigFromDocument:
    def test_it_maps_what_the_setup_would_write(self):
        a = setup_wizard.ContainerAnswers(
            user_id="ada", brain_kind="native", native_provider="openrouter", native_model="m",
            native_api_key=SENTINEL,
            nextcloud_url="https://cloud.example.com", nextcloud_app_password="pw",
        )
        config = config_from_document(setup_wizard.container_config_document(a, inline_credentials=True))
        assert config.brain.native.provider == "openrouter"
        assert config.providers["openrouter"].api_key == SENTINEL
        assert config.brain.native.model == "m"
        assert config.nextcloud.url == "https://cloud.example.com"
        assert config.nextcloud.app_password == "pw"

    def test_it_leaves_the_callers_document_alone(self):
        doc = {"whatsapp": {"enabled": True, "phone_number_id": "123"}}
        before = json.dumps(doc, sort_keys=True)
        config_from_document(doc)
        assert json.dumps(doc, sort_keys=True) == before


# --- finish -------------------------------------------------------------------

from istota import user_profiles  # noqa: E402
from istota.config import Config  # noqa: E402
from istota import apply  # noqa: E402
from istota.lib import rclone_conf  # noqa: E402
from istota.webui import auth  # noqa: E402

PASSWORD = "a long enough passphrase"
#: A draft that finishes: local storage, the native brain, no connections.
READY = {
    "bot_name": "Ada's assistant", "display_name": "Ada Lovelace", "user_id": "ada",
    "user_email": "Ada@Example.com", "timezone": "Europe/Berlin",
    "brain_kind": "native", "native_model": "model-from-the-draft", "native_api_key": SENTINEL,
    "ingress": "local", "hostname": "localhost:8080", "profiles": ["browser"],
    "password": PASSWORD,
}


def _finish(client, headers=ORIGIN):
    return client.post("/istota/api/setup/finish", headers=headers)


def _db_path(dirs):
    return dirs.data_dir / "db" / "istota.db"


def _written(root):
    """Every file under ``root`` with its bytes, the setup's own state left out."""
    skip = {"setup-code", "setup-done"}
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and path.name not in skip and "db" not in path.relative_to(root).parts
    }


@pytest.fixture
def pinned(monkeypatch):
    """The three random choices the writer makes, and managed.json's clock,
    fixed so two runs compare."""
    monkeypatch.setattr(setup_wizard.secrets, "token_hex", lambda n: "k" * (2 * n))
    monkeypatch.setattr(setup_wizard, "new_vnc_password", lambda: "Vnc12345")
    monkeypatch.setattr(rclone_conf, "_new_iv", lambda: b"i" * 16)
    monkeypatch.setattr(apply, "_utc_now", lambda: datetime(2026, 10, 12, tzinfo=timezone.utc))


class TestFinish:
    def test_it_writes_what_the_terminal_writer_writes(self, unlocked, dirs, tmp_path, pinned):
        _app, client = unlocked
        draft = {
            **READY, "storage": "nextcloud", "nextcloud_url": "https://cloud.example.com",
            "nextcloud_username": "istota", "nextcloud_app_password": "nc-app-password",
            "user_id": "alice", "talk_enabled": True, "ingress": "direct",
            "hostname": "istota.example.com",
        }
        _draft(client, **draft)
        resp = _finish(client)
        assert resp.status_code == 200, resp.text

        terminal = tmp_path / "terminal"
        (terminal / "data" / "config").mkdir(parents=True)
        (terminal / "vm").mkdir()
        answers = setup_wizard.answers_from_payload({k: v for k, v in draft.items() if k != "password"})
        setup_wizard.write_container_setup(
            answers, data_dir=terminal / "data", vm_dir=terminal / "vm", out=lambda _line: None,
        )
        assert _written(dirs.data_dir) == _written(terminal / "data")
        assert _written(dirs.vm_dir) == _written(terminal / "vm")
        assert (dirs.vm_dir / "rclone.conf").exists()
        managed = json.loads((dirs.data_dir / "config" / "managed.json").read_text())
        assert {name: (e["managed"], e["source"]) for name, e in managed.items()} == {
            "config": (False, "setup"), "secrets": (False, "setup"), "admins": (False, "setup"),
        }

    def test_nextcloud_with_a_local_workspace_writes_no_mount(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{
            **READY, "storage": "nextcloud", "workspace": "local",
            "nextcloud_url": "https://cloud.example.com", "nextcloud_username": "istota",
            "nextcloud_app_password": "nc-app-password", "user_id": "alice", "talk_enabled": True,
        })
        resp = _finish(client)
        assert resp.status_code == 200, resp.text

        host_env = (dirs.vm_dir / "host.env").read_text()
        assert "STORAGE=local" in host_env.splitlines()
        assert not (dirs.vm_dir / "rclone.conf").exists()
        config = (dirs.data_dir / "config" / "config.toml").read_text()
        assert "https://cloud.example.com" in config
        assert "mount_path" not in config

    def test_a_host_folder_vm_keeps_its_folder(self, unlocked, dirs):
        _app, client = unlocked
        (dirs.vm_dir / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\n")
        _draft(client, **READY)
        assert _finish(client).status_code == 200

        host_env = (dirs.vm_dir / "host.env").read_text()
        assert setup_wizard._host_env_value(host_env, "STORAGE") == "host-folder"
        config = (dirs.data_dir / "config" / "config.toml").read_text()
        assert 'workspace_mount_path = "/mnt/shared"' in config

    def test_the_first_admin_can_sign_in(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **READY)
        resp = _finish(client)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"login_url": "http://127.0.0.1:8080/istota/login", "email": "ada@example.com"}

        db_path = _db_path(dirs)
        profile = user_profiles.get_profile(db_path, "ada")
        assert profile.display_name == "Ada Lovelace"
        assert profile.timezone == "Europe/Berlin"
        assert profile.email_addresses == ["Ada@Example.com"]
        policy = auth.policy_from_config(Config())
        status, identity = auth.authenticate(db_path, policy, "ada@example.com", PASSWORD, ip=None)
        assert status == "ok" and identity.user_id == "ada"
        assert auth.authenticate(db_path, policy, "ada@example.com", "not the password", ip=None)[0] == "bad"
        # The password is a hash in the identity row and nowhere else.
        for path in [*dirs.data_dir.rglob("*"), *dirs.vm_dir.rglob("*")]:
            if path.is_file() and "db" not in path.relative_to(dirs.data_dir.parent).parts:
                assert PASSWORD.encode() not in path.read_bytes(), path

    def test_an_internet_address_is_signed_in_over_https(self, unlocked):
        _app, client = unlocked
        _draft(client, **{**READY, "ingress": "direct", "hostname": "istota.example.com"})
        assert _finish(client).json()["login_url"] == "https://istota.example.com/istota/login"

    def test_the_marker_is_written_and_the_server_stops(self, unlocked, dirs):
        app, client = unlocked
        stopped = []
        app.state.setup.on_exit = stopped.append
        _draft(client, **READY)
        assert _finish(client).status_code == 200
        marker = dirs.vm_dir / "setup-done"
        assert marker.read_bytes() == b""
        assert marker.stat().st_mode & 0o777 == 0o400
        assert stopped == [0] and app.state.setup.exit_code == 0

    def test_after_finishing_the_draft_is_gone_and_finish_is_refused(self, unlocked):
        _app, client = unlocked
        _draft(client, **READY)
        assert _finish(client).status_code == 200
        assert client.get("/istota/api/setup/state").json()["phase"] == "finishing"
        assert client.get("/istota/api/setup/draft").json() == {"draft": {}}
        assert _finish(client).status_code == 409

    def test_every_error_comes_back_with_its_step_and_nothing_is_written(self, unlocked, dirs):
        app, client = unlocked
        _draft(client, **{**READY, "timezone": "Mars/Olympus", "password": "short"}, storage="nextcloud")
        resp = _finish(client)
        assert resp.status_code == 400
        body = resp.json()
        steps = {(e["field"], e["step"]) for e in body["fields"]}
        assert steps == {("timezone", "welcome"), ("password", "account"), ("nextcloud_url", "nextcloud")}
        assert body["step"] == "welcome"
        assert "short" not in resp.text and SENTINEL not in resp.text
        assert not (dirs.data_dir / "config" / "config.toml").exists()
        assert not _db_path(dirs).exists()
        assert not (dirs.vm_dir / "setup-done").exists()
        assert app.state.setup.exit_code is None

    def test_with_nextcloud_the_username_is_the_nextcloud_screens(self, unlocked):
        _app, client = unlocked
        _draft(client, **{**READY, "user_id": ""}, storage="nextcloud", nextcloud_url="https://cloud.example.com")
        fields = _finish(client).json()["fields"]
        assert [(e["field"], e["step"]) for e in fields] == [("user_id", "nextcloud")]

    @pytest.mark.parametrize("field,step", [("user_email", "welcome"), ("password", "account")])
    def test_the_login_needs_an_email_and_a_password(self, unlocked, field, step):
        _app, client = unlocked
        _draft(client, **{k: v for k, v in READY.items() if k != field})
        resp = _finish(client)
        assert resp.status_code == 400
        assert [(e["field"], e["step"]) for e in resp.json()["fields"]] == [(field, step)]

    def test_a_failed_write_is_reported_and_a_retry_finishes(self, unlocked, dirs):
        app, client = unlocked
        _draft(client, **READY)
        # A file where the database directory goes: fails for root too.
        (dirs.data_dir / "db").write_text("in the way")
        resp = _finish(client)
        assert resp.status_code == 500
        assert resp.json()["error"] == "write_failed"
        assert resp.json()["step"] == "account"
        assert resp.json()["message"].startswith("Couldn't create your account:")
        assert "Errno" not in resp.text
        assert app.state.setup.exit_code is None
        assert not (dirs.vm_dir / "setup-done").exists()
        key = (dirs.data_dir / ".secret_key").read_bytes()
        admins = (dirs.data_dir / "config" / "admins").read_bytes()

        (dirs.data_dir / "db").unlink()
        assert _finish(client).status_code == 200
        assert (dirs.data_dir / ".secret_key").read_bytes() == key
        assert (dirs.data_dir / "config" / "admins").read_bytes() == admins
        status, _identity = auth.authenticate(
            _db_path(dirs), auth.policy_from_config(Config()), "ada@example.com", PASSWORD, ip=None,
        )
        assert status == "ok"

    def test_a_retry_over_a_finished_account_is_harmless(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **READY)
        # The account step runs and the marker does not: the retry runs both again.
        (dirs.vm_dir / "setup-done").mkdir()
        resp = _finish(client)
        assert resp.status_code == 500 and resp.json()["step"] == "marker"
        (dirs.vm_dir / "setup-done").rmdir()
        assert _finish(client).status_code == 200
        assert list(user_profiles.list_profiles(_db_path(dirs))) == ["ada"]
        status, _identity = auth.authenticate(
            _db_path(dirs), auth.policy_from_config(Config()), "ada@example.com", PASSWORD, ip=None,
        )
        assert status == "ok"

    def test_a_settings_write_failure_names_the_step(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **READY)
        (dirs.data_dir / "config" / "config.toml").mkdir()
        resp = _finish(client)
        assert resp.status_code == 500
        assert resp.json()["step"] == "settings"
        assert resp.json()["message"].startswith("Couldn't save the settings:")
        assert "Errno" not in resp.text


class TestValidateWithAPayloadErrorElsewhere:
    def test_an_earlier_step_still_reports_its_own_errors(self, unlocked):
        # storage=nextcloud with no address cannot become answers; welcome's
        # own errors are still found.
        _app, client = unlocked
        _draft(client, timezone="Mars/Olympus", user_id="ada", user_email="ada@example.com", storage="nextcloud")
        assert {e["field"] for e in _validate(client, "welcome").json()["fields"]} == {"timezone"}
        assert {e["field"] for e in _validate(client, "nextcloud").json()["fields"]} == {"nextcloud_url"}

    def test_a_wrong_type_does_not_hide_the_rest(self, unlocked):
        _app, client = unlocked
        _draft(
            client, listen_port="eighty", ingress="proxied", hostname="istota.example.com",
            user_id="ada", user_email="ada@example.com",
        )
        fields = {e["field"] for e in _validate(client, "address").json()["fields"]}
        assert fields == {"listen_port", "upstream_proxy", "listen_addr"}

    def test_welcome_needs_an_email(self, unlocked):
        _app, client = unlocked
        _draft(client, user_id="ada")
        assert [e["field"] for e in _validate(client, "welcome").json()["fields"]] == ["user_email"]


#: One distinct value per credential field, so a leak names its field.
CREDENTIAL_SENTINELS = {name: f"sentinel-{name}-0b7e" for name in sorted(setup_app.CREDENTIAL_FIELDS)}


class TestNothingSecretIsLogged:
    def test_no_credential_reaches_a_log_line_over_the_whole_flow(self, server, dirs, caplog):
        _app, client = server
        s = CREDENTIAL_SENTINELS
        with caplog.at_level(logging.DEBUG):
            assert _unlock(client).status_code == 200
            # A provider that quotes the key back is the worst case.
            with RefusingModel(status=401, body=f"Incorrect API key: {s['native_api_key']}").serve() as model, \
                    FakeNextcloud(username=NC_USER, password=s["nextcloud_app_password"]).serve() as nc, \
                    CalendarServer(username="ada", password="other", error_body=s["caldav_password"]).serve() as cal:
                _draft(
                    client, **{**READY, "password": s["password"], "native_api_key": s["native_api_key"]},
                    native_base_url=model.base_url,
                    storage="nextcloud", nextcloud_url=nc.url, nextcloud_username=NC_USER,
                    nextcloud_app_password=s["nextcloud_app_password"],
                    email_enabled=True, imap_host="mail.invalid", imap_user="ada",
                    imap_password=s["imap_password"],
                    caldav_url=f"{cal.url}/dav/", caldav_username="ada", caldav_password=s["caldav_password"],
                    claude_code_oauth_token=s["claude_code_oauth_token"],
                )
                for step in setup_app.SETUP_STEPS:
                    _validate(client, step)
                assert _check(client, "model").json()["ok"] is False
                assert _check(client, "nextcloud").status_code == 200
                assert _check(client, "email").json()["ok"] is False
                _draft(client, storage="local")
                assert _check(client, "caldav").json()["ok"] is False
                # Finish with the subscription and Nextcloud, so every
                # credential the draft holds goes through a writer.
                _draft(client, storage="nextcloud", brain_kind="claude_code")
                shown = client.get("/istota/api/setup/draft").text
                resp = _finish(client)
                assert resp.status_code == 200, resp.text

        written = b"".join(p.read_bytes() for p in (dirs.vm_dir / "secrets").iterdir())
        assert s["claude_code_oauth_token"].encode() in written
        assert s["nextcloud_app_password"].encode() in written
        for name, value in s.items():
            assert value not in caplog.text, f"{name} reached the log"
            assert value not in shown and value not in resp.text
        assert "7KQ2M" not in caplog.text
        assert "setup: finish" in caplog.text


class TestTheModelDefaults:
    def test_state_names_each_api_key_services_address_and_model(self, server):
        _app, client = server
        models = client.get("/istota/api/setup/state").json()["defaults"]["models"]
        assert models == {
            "anthropic": {
                "base_url": setup_wizard.DEFAULT_ANTHROPIC_BASE_URL,
                "model": setup_wizard.default_anthropic_model(),
            },
            "openrouter": {
                "base_url": "https://openrouter.ai/api/v1",
                "model": setup_wizard.default_openrouter_model(),
            },
        }

    def test_state_names_the_speech_models_and_what_they_take(self, server, monkeypatch):
        _app, client = server
        monkeypatch.setattr("istota.skills.whisper.models.get_total_memory_gb", lambda: 3.8)
        state = client.get("/istota/api/setup/state").json()
        assert [m["name"] for m in state["speech_models"]] == ["cohere-2b", "cohere-nano"]
        assert all(m["download_mb"] > 100 and m["memory_gb"] > 0.5 for m in state["speech_models"])
        assert "Polish" in state["speech_languages"] and len(state["speech_languages"]) == 14
        assert state["defaults"]["speech_model"] == "cohere-nano"

    def test_a_speech_model_that_is_not_one_is_refused_on_its_own_step(self, unlocked):
        _app, client = unlocked
        client.put("/istota/api/setup/draft", json={"speech_model": "other"}, headers=ORIGIN)
        fields = _validate(client, "features").json()["fields"]
        assert [f["field"] for f in fields] == ["speech_model"]
        assert "owner/repository/file.gguf" in fields[0]["message"]

    def test_the_anthropic_default_is_the_catalogues_newest_sonnet(self):
        # No model id is written in setup; a catalogue refresh moves the default.
        assert setup_wizard.default_anthropic_model() == latest_shipped_id("sonnet")

    def test_the_terminal_wizard_offers_the_same_anthropic_default(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ISTOTA_BRAIN_NATIVE_API_KEY", raising=False)
        prompts: list[str] = []

        def answer(prompt: str) -> str:
            prompts.append(prompt)
            return "carol" if "user id" in prompt else ""

        args = types.SimpleNamespace(
            shape="container", vm_dir=str(tmp_path / "vm"), data_dir=str(tmp_path / "data"),
            yes=False, force=False, user=None, display_name=None, timezone=None,
            user_email=None, bot_name=None, hostname=None, ingress=None,
            upstream_proxy=None, listen_addr=None, listen_port=None, tls_cert_source=None,
            nextcloud_url=None, nextcloud_public_url=None, nextcloud_user=None,
            nextcloud_dav_prefix=None, no_nextcloud_auto_share=False, no_talk=False,
            oauth_client_id=None, no_email_login=False, brain="native",
            native_base_url=None, native_model=None, email=False,
            imap_host=None, imap_user=None, smtp_host=None, bot_email=None,
            caldav_url=None, caldav_username=None, location=False, developer=False,
            profile=None, no_money=False, no_health=False, no_feeds=False,
            no_briefings=False,
        )
        a = setup_wizard.collect_container_answers(
            args, input_fn=answer, out=lambda *_: None, getpass_fn=lambda _prompt: "a-native-key",
        )
        assert a.native_model == setup_wizard.default_anthropic_model()
        assert any(setup_wizard.default_anthropic_model() in p for p in prompts)


class _Catalog:
    """`fetch_openrouter_catalog` as the setup server sees it, counting calls."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail = False

    async def __call__(self, base_url, **_kwargs):
        self.calls.append(base_url)
        if self.fail:
            raise OSError(f"[Errno 101] Network is unreachable: {UPSTREAM_TEXT}")
        return {m.id: m for m in (
            ModelInfo(
                id="z-ai/glm-5", context_window=200_000, max_output_tokens=0,
                input_price_per_mtok=0.5, output_price_per_mtok=2.0,
            ),
            ModelInfo(id="anthropic/claude-sonnet-4.6", context_window=200_000, max_output_tokens=0),
        )}


@pytest.fixture
def catalog(monkeypatch):
    from istota.llm import discovery

    fake = _Catalog()
    monkeypatch.setattr(discovery, "fetch_openrouter_catalog", fake)
    return fake


class TestTheModelList:
    PATH = "/istota/api/setup/models?provider=openrouter"

    def test_it_lists_openrouters_models_with_prices_and_asks_once(self, unlocked, catalog):
        _app, client = unlocked
        first = client.get(self.PATH)
        assert first.status_code == 200
        assert first.json() == {"models": [
            {"id": "anthropic/claude-sonnet-4.6", "input_price": None, "output_price": None},
            {"id": "z-ai/glm-5", "input_price": 0.5, "output_price": 2.0},
        ]}
        assert client.get(self.PATH).json() == first.json()
        assert catalog.calls == [setup_wizard.DEFAULT_OPENROUTER_BASE_URL]

    def test_a_failed_fetch_is_an_empty_list_and_is_not_repeated(self, unlocked, catalog):
        _app, client = unlocked
        catalog.fail = True
        resp = client.get(self.PATH)
        assert resp.status_code == 200
        assert resp.json() == {"models": []}
        _plain(resp, UPSTREAM_TEXT)
        assert client.get(self.PATH).json() == {"models": []}
        assert len(catalog.calls) == 1

    def test_anthropics_need_no_request(self, unlocked, catalog):
        _app, client = unlocked
        models = client.get("/istota/api/setup/models?provider=anthropic").json()["models"]
        assert setup_wizard.default_anthropic_model() in [m["id"] for m in models]
        assert all(m["input_price"] for m in models)
        assert catalog.calls == []

    def test_any_other_provider_has_none(self, unlocked, catalog):
        _app, client = unlocked
        for query in ("", "?provider=native", "?provider=http://192.0.2.10"):
            assert client.get(f"/istota/api/setup/models{query}").json() == {"models": []}
        assert catalog.calls == []

    def test_it_needs_the_session(self, server, catalog):
        _app, client = server
        assert client.get(self.PATH).status_code == 401
        assert catalog.calls == []


class TestTheMailProviders:
    ROUTE = "/istota/api/setup/mail-domain"

    @staticmethod
    def _dns(monkeypatch, answer=None, *, state="none", mx=()):
        from istota.mail import domain_dns

        asked = []

        def lookup(name):
            asked.append(name)
            return answer() if answer else domain_dns.DomainMail(state, mx)

        monkeypatch.setattr(domain_dns, "lookup_domain_mail", lookup)
        return asked

    def test_the_page_gets_the_same_list_as_the_terminal(self, server):
        from istota.mail.providers import as_dicts

        _app, client = server
        assert client.get("/istota/api/setup/state").json()["mail_providers"] == as_dicts()

    def test_a_lookup_needs_the_session(self, server, monkeypatch):
        asked = self._dns(monkeypatch)
        _app, client = server
        assert client.get(self.ROUTE).status_code == 401
        assert asked == []

    def test_the_address_screens_answer_names_the_domain(self, unlocked, monkeypatch):
        self._dns(monkeypatch)
        _app, client = unlocked
        _draft(client, bot_name="Zed", hostname="istota.example.com", ingress="direct")
        body = client.get(self.ROUTE, params={"provider": "purelymail"}).json()
        assert body["suggestion"]["state"] == "offer"
        assert body["suggestion"]["address"] == "zed@istota.example.com"
        assert body["domain"]["state"] == "" and body["ends_catchall"] is False

    def test_a_typed_domain_whose_mail_is_elsewhere(self, unlocked, monkeypatch):
        self._dns(monkeypatch, state="mx", mx=("mx.example.net",))
        _app, client = unlocked
        body = client.get(
            self.ROUTE, params={"provider": "fastmail", "address": "istota@bot.example.com"}).json()
        assert body["domain"] == {"state": "elsewhere", "domain": "bot.example.com", "mx": ["mx.example.net"]}

    def test_a_first_run_on_this_computer_is_offered_nothing(self, unlocked, monkeypatch):
        asked = self._dns(monkeypatch)
        _app, client = unlocked
        assert client.get(self.ROUTE).json()["suggestion"]["state"] == "none"
        assert asked == []

    def test_a_rerun_behind_a_tunnel_offers_the_name_with_mail_in_front(
        self, dirs, clock, monkeypatch, _every_module,
    ):
        asked = self._dns(monkeypatch)
        _set_up(dirs, **{**_NATIVE_STACK, "hostname": "localhost:8181"},
                public_hostname="istota.example.com", tunnel="cloudflare")
        _app, client = _rerun(dirs, clock)
        _unlock(client)
        got = client.get(self.ROUTE).json()["suggestion"]
        assert (got["state"], got["address"]) == ("offer", "istota@mail.istota.example.com")
        assert asked == []

    def test_a_rerun_with_an_address_is_offered_nothing_and_told_what_ends(
        self, dirs, clock, monkeypatch, _every_module,
    ):
        self._dns(monkeypatch)
        _set_up(dirs, **{
            **_EMAIL_STACK, "hostname": "istota.example.com", "ingress": "direct",
            "imap_user": "istota@bot.example.com", "bot_email": "istota@bot.example.com",
        }, prior_mail_domain="bot.example.com", email_kept={"catchall_domain": True, "send_as": "header"})
        _app, client = _rerun(dirs, clock)
        _unlock(client)

        def ask(address):
            return client.get(self.ROUTE, params={"address": address}).json()

        assert ask("istota@bot.example.com")["suggestion"]["state"] == "none"
        assert ask("istota@bot.example.com")["ends_catchall"] is False
        assert ask("istota@bot.example.com")["shows_bot_address"] is True
        gone = ask("istota@other.example.com")
        assert gone["ends_catchall"] is True and gone["shows_bot_address"] is False

    def test_a_slow_lookup_leaves_the_server_answering(self, unlocked, monkeypatch):
        """The lookup is off the event loop: another request is answered while it waits."""
        import threading

        from istota.mail import domain_dns

        waiting, release = threading.Event(), threading.Event()

        def slow():
            waiting.set()
            assert release.wait(10)
            return domain_dns.DomainMail("none")

        self._dns(monkeypatch, slow)
        _app, client = unlocked
        _draft(client, hostname="istota.example.com", ingress="direct")
        answers = []
        # One loop for both requests, as in the running server.
        with client:
            asking = threading.Thread(target=lambda: answers.append(client.get(self.ROUTE)))
            asking.start()
            try:
                assert waiting.wait(10)
                assert client.get("/istota/api/setup/state").status_code == 200
                assert answers == []
            finally:
                release.set()
                asking.join(10)
        assert answers[0].json()["suggestion"]["state"] == "offer"

    def test_a_port_that_is_none_is_said_in_plain_words(self, unlocked):
        _app, client = unlocked
        _draft(client, email_enabled=True, imap_port=0, smtp_port=70000)
        assert _fields(_validate(client, "connections")) == [
            ("imap_port", "Enter a port number, like 993."),
            ("smtp_port", "Enter a port number, like 465."),
        ]


class TestTheSubscriptionToken:
    def test_the_web_setup_asks_for_the_token(self, unlocked):
        _app, client = unlocked
        _draft(client, brain_kind="claude_code")
        fields = _validate(client, "model").json()["fields"]
        assert [e["field"] for e in fields] == ["claude_code_oauth_token"]
        _draft(client, claude_code_oauth_token=SENTINEL)
        assert _validate(client, "model").json() == {"ok": True, "fields": []}


class TestTheUsername:
    @pytest.mark.parametrize("user_id", ["ada", "ada.lovelace", "a-1_b", "0" * 32])
    def test_a_username_the_login_allows_passes(self, unlocked, user_id):
        _app, client = unlocked
        _draft(client, user_id=user_id, user_email="ada@example.com")
        assert _validate(client, "welcome").json() == {"ok": True, "fields": []}

    @pytest.mark.parametrize("user_id", ["Ada", "ada lovelace", "-ada", ".ada", "ada!", "a" * 33])
    def test_a_username_the_login_refuses_is_a_welcome_error(self, unlocked, user_id):
        _app, client = unlocked
        _draft(client, user_id=user_id, user_email="ada@example.com")
        fields = _validate(client, "welcome").json()["fields"]
        assert [e["field"] for e in fields] == ["user_id"]
        assert user_id not in fields[0]["message"]

    def test_finish_refuses_it_too(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{**READY, "user_id": "Ada"})
        resp = _finish(client)
        assert resp.status_code == 400
        assert [(e["field"], e["step"]) for e in resp.json()["fields"]] == [("user_id", "welcome")]
        assert not (dirs.data_dir / "config" / "config.toml").exists()

    def test_the_terminal_rule_is_unchanged(self):
        a = setup_wizard.answers_from_payload({"user_id": "Ada Lovelace"})
        assert [e for e in setup_wizard.validate_container_answers(a) if e.field == "user_id"] == []

    def test_the_local_rule_is_not_the_nextcloud_screens(self, unlocked):
        # With Nextcloud the username is the user's Nextcloud id, which the
        # Nextcloud screen checks by its own rule (stage 8).
        _app, client = unlocked
        _draft(
            client, user_id="Ada", user_email="ada@example.com",
            storage="nextcloud", nextcloud_url="https://cloud.example.com",
        )
        assert _validate(client, "welcome").json() == {"ok": True, "fields": []}


class TestARetryWithAnotherUsername:
    def _fail_once(self, client, dirs):
        _draft(client, **READY)
        (dirs.data_dir / "db").write_text("in the way")
        assert _finish(client).status_code == 500
        (dirs.data_dir / "db").unlink()

    def test_it_is_refused_on_the_username(self, unlocked, dirs):
        _app, client = unlocked
        self._fail_once(client, dirs)
        admins = (dirs.data_dir / "config" / "admins").read_bytes()

        _draft(client, user_id="grace")
        resp = _finish(client)
        assert resp.status_code == 400
        body = resp.json()
        assert body["step"] == "welcome"
        assert [e["field"] for e in body["fields"]] == ["user_id"]
        assert "“ada”" in body["fields"][0]["message"]
        assert (dirs.data_dir / "config" / "admins").read_bytes() == admins
        assert not _db_path(dirs).exists()

        # The welcome screen says so as well, so Next stops there.
        assert [e["field"] for e in _validate(client, "welcome").json()["fields"]] == ["user_id"]

    def test_keeping_the_first_username_finishes(self, unlocked, dirs):
        _app, client = unlocked
        self._fail_once(client, dirs)
        _draft(client, user_id="grace")
        assert _finish(client).status_code == 400
        _draft(client, user_id="ada")
        assert _finish(client).status_code == 200
        assert list(user_profiles.list_profiles(_db_path(dirs))) == ["ada"]


# --- stage 8: the Nextcloud username, the web address, plain wording ----------

NEXTCLOUD = {"storage": "nextcloud", "nextcloud_url": "https://cloud.example.com"}


def _fields(resp):
    return [(e["field"], e["message"]) for e in resp.json()["fields"]]


class TestTheNextcloudUsername:
    # Ids a Nextcloud hands out that the native login's pattern refuses.
    @pytest.mark.parametrize(
        "user_id", ["Ada", "first.last", "ada lovelace", "ada@example.com", "o'brien", "CORP\\ada"],
    )
    def test_an_id_istota_can_hold_passes(self, unlocked, user_id):
        _app, client = unlocked
        _draft(client, user_id=user_id, user_email="ada@example.com", **NEXTCLOUD)
        assert _fields(_validate(client, "nextcloud")) == []

    # `is_scopable_user_id`, the rule every path and task under a user id
    # applies, and the admins file reading a leading `#` as a comment. Space
    # around an id is not among them: the payload mapping strips it.
    @pytest.mark.parametrize("user_id", [".", "..", "ada/files", "#ada"])
    def test_an_id_istota_cannot_hold_is_a_nextcloud_error(self, unlocked, user_id):
        _app, client = unlocked
        _draft(client, user_id=user_id, user_email="ada@example.com", **NEXTCLOUD)
        fields = _fields(_validate(client, "nextcloud"))
        assert [f for f, _m in fields] == ["user_id"]
        assert "Istota can't use" in fields[0][1]

    def test_an_empty_id_asks_for_the_nextcloud_username(self, unlocked):
        _app, client = unlocked
        _draft(client, user_id="", user_email="ada@example.com", **NEXTCLOUD)
        assert _fields(_validate(client, "nextcloud")) == [("user_id", "Enter your own Nextcloud username.")]

    def test_the_welcome_screen_does_not_report_it(self, unlocked):
        _app, client = unlocked
        _draft(client, user_id="ada/files", user_email="ada@example.com", **NEXTCLOUD)
        assert _validate(client, "welcome").json() == {"ok": True, "fields": []}

    def test_finish_refuses_it_on_the_nextcloud_screen(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{**READY, "user_id": "..", **NEXTCLOUD})
        resp = _finish(client)
        assert resp.status_code == 400
        assert [(e["field"], e["step"]) for e in resp.json()["fields"]] == [("user_id", "nextcloud")]
        assert not (dirs.data_dir / "config" / "config.toml").exists()


class TestTheWebAddress:
    @pytest.mark.parametrize("ingress", ["direct", "proxied"])
    @pytest.mark.parametrize("hostname", ["", "localhost", "localhost:8080", "127.0.0.1"])
    def test_a_public_choice_needs_a_name(self, unlocked, ingress, hostname):
        _app, client = unlocked
        proxy = {"upstream_proxy": "10.0.0.2", "listen_addr": "10.0.0.5"} if ingress == "proxied" else {}
        _draft(client, ingress=ingress, hostname=hostname, **proxy)
        assert [f for f, _m in _fields(_validate(client, "address"))] == ["hostname"]

    def test_a_name_passes(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="direct", hostname="istota.example.com")
        assert _validate(client, "address").json() == {"ok": True, "fields": []}

    def test_only_on_this_computer_needs_none(self, unlocked):
        _app, client = unlocked
        _draft(client, ingress="local", hostname="localhost:8080")
        assert _validate(client, "address").json() == {"ok": True, "fields": []}


#: The words a web user never sees (the spec's first goal), an option the
#: terminal takes, and the shape of an environment variable's name.
_OPERATOR_WORDS = re.compile(r"\b(ingress|brain|tls|oauth|dav|compose)\b", re.IGNORECASE)
_OPERATOR_SHAPES = re.compile(r"--[a-z]|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b")

_PROXIED = {"ingress": "proxied", "hostname": "istota.example.com"}

#: One draft per refusal the shared validator and the payload mapping make,
#: with the field it is refused on.
_REFUSALS = [
    ({"user_id": ""}, "user_id"),
    ({"user_id": "", **NEXTCLOUD}, "user_id"),
    ({"timezone": "Mars/Olympus"}, "timezone"),
    ({"ingress": "sideways"}, "ingress"),
    ({**_PROXIED, "listen_addr": "10.0.0.5"}, "upstream_proxy"),
    ({**_PROXIED, "upstream_proxy": "10.0.0.2", "listen_addr": "0.0.0.0"}, "listen_addr"),
    ({**_PROXIED, "upstream_proxy": "10.0.0.2", "listen_addr": "10.0.0.5", "tls_cert_source": "acme"}, "tls_cert_source"),
    ({"ingress": "direct", "hostname": "istota.example.com", "tls_cert_source": "self-signed"}, "tls_cert_source"),
    ({"listen_port": "eighty"}, "listen_port"),
    ({"storage": "attic"}, "storage"),
    ({"storage": "nextcloud"}, "nextcloud_url"),
    ({**NEXTCLOUD, "workspace": "attic"}, "workspace"),
    ({"talk_enabled": "yes"}, "talk_enabled"),
    ({"brain_kind": "oracle"}, "brain_kind"),
    ({"brain_kind": "native", "native_model": ""}, "native_model"),
    ({"brain_kind": "native"}, "native_api_key"),
    ({"caldav_url": "https://cal.example.com/cal/"}, "caldav_password"),
    ({"profiles": ["devbox-x"]}, "profiles"),
    ({"profiles": ["signaling"]}, "profiles"),
    ({"profiles": "browser"}, "profiles"),
]


def _assert_plain(fields):
    for name, message in fields:
        assert not _OPERATOR_WORDS.search(message), (name, message)
        assert not _OPERATOR_SHAPES.search(message), (name, message)


class TestPlainWordsOnTheWeb:
    @pytest.mark.parametrize("draft,field", _REFUSALS)
    def test_a_refusal_reads_plainly(self, unlocked, draft, field):
        _app, client = unlocked
        _draft(client, **{"user_id": "ada", "user_email": "ada@example.com", **draft})
        fields = _fields(_validate(client, "review"))
        assert field in [f for f, _m in fields]
        _assert_plain(fields)

    def test_finish_reads_plainly_too(self, unlocked):
        _app, client = unlocked
        _draft(client, **{**READY, "native_api_key": "", "native_model": ""})
        fields = _fields(_finish(client))
        assert {f for f, _m in fields} == {"native_model", "native_api_key"}
        _assert_plain(fields)

    def test_a_check_refused_on_the_answers_reads_plainly(self, unlocked):
        _app, client = unlocked
        _draft(client, brain_kind="native", native_model="m", native_api_key=SENTINEL, listen_port="eighty")
        resp = _check(client, "model")
        assert resp.status_code == 400
        assert [f for f, _m in _fields(resp)] == ["listen_port"]
        _assert_plain(_fields(resp))

    def test_the_terminal_keeps_its_own_wording(self):
        a = setup_wizard.answers_from_payload({"user_id": "ada", "brain_kind": "native", "native_model": ""})
        messages = {e.field: e.message for e in setup_wizard.validate_container_answers(a)}
        assert "--native-model" in messages["native_model"]
        # The page's preset URL names Anthropic, so the key is that provider's.
        assert "ISTOTA_PROVIDER_ANTHROPIC_API_KEY" in messages["native_api_key"]


class TestTheForwardedPort:
    """On the local VM the page builds its local address from the port Lima
    forwards (host.env's LOCAL_FORWARD_PORT), and every route that turns the
    draft into answers holds the hostname to it."""

    @pytest.fixture
    def forwarding(self, dirs, clock):
        (dirs.vm_dir / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\nLOCAL_FORWARD_PORT=8181\n")
        app, client = _make(dirs, clock)
        assert _unlock(client).status_code == 200
        return app, client

    def test_state_names_the_local_address_without_a_session(self, dirs, clock):
        (dirs.vm_dir / "host.env").write_text("LOCAL_FORWARD_PORT=8181\n")
        _app, client = _make(dirs, clock)
        body = client.get("/istota/api/setup/state").json()
        assert body["phase"] == "locked"
        assert body["local_address"] == "localhost:8181"

    def test_with_no_forward_the_local_address_is_8080(self, server):
        _app, client = server
        body = client.get("/istota/api/setup/state").json()
        assert body["local_address"] == "localhost:8080"
        assert body["mac"] == ""

    @pytest.mark.parametrize(("extra", "mac"), [("", "cli"), ("ISTOTA_DESKTOP_APP=1\n", "app")])
    def test_state_says_a_macs_vm_and_what_set_it_up(self, dirs, clock, extra, mac):
        (dirs.vm_dir / "host.env").write_text("LOCAL_FORWARD_PORT=8181\n" + extra)
        _app, client = _make(dirs, clock)
        assert client.get("/istota/api/setup/state").json()["mac"] == mac

    def test_validate_refuses_another_port_in_plain_words(self, forwarding):
        _app, client = forwarding
        _draft(client, **READY)
        fields = _fields(_validate(client, "address"))
        assert fields == [("hostname", "This computer reaches Istota at localhost:8181. Use that address.")]
        _draft(client, hostname="localhost:8181")
        assert _validate(client, "address").json() == {"ok": True, "fields": []}

    def test_finish_refuses_another_port_and_writes_nothing(self, forwarding, dirs):
        _app, client = forwarding
        _draft(client, **READY)
        resp = _finish(client)
        assert resp.status_code == 400, resp.text
        assert [f["field"] for f in resp.json()["fields"]] == ["hostname"]
        assert resp.json()["step"] == "address"
        assert not (dirs.data_dir / "config" / "config.toml").exists()

    def test_finish_on_the_forward_publishes_on_it(self, forwarding, dirs):
        _app, client = forwarding
        _draft(client, **{**READY, "hostname": "localhost:8181"})
        resp = _finish(client)
        assert resp.status_code == 200, resp.text
        env = (dirs.vm_dir / ".env").read_text()
        assert "NGINX_PUBLISH=127.0.0.1:8181:80\n" in env
        host = (dirs.vm_dir / "host.env").read_text()
        assert "LOCAL_FORWARD_PORT=8181\n" in host and "STORAGE=host-folder\n" in host

    def test_the_check_route_sees_the_forward(self, forwarding, monkeypatch):
        _app, client = forwarding
        seen = []

        async def run_check(kind, a, browser_host, seconds):
            seen.append(a.forwarded_port)
            return setup_checks.CheckResult(ok=True, message="ok")

        monkeypatch.setattr(setup_app, "_run_check", run_check)
        _draft(client, **NATIVE)
        assert _check(client, "model").status_code == 200
        assert seen == [8181]


# ---------------------------------------------------------------------------
# Re-run mode: `istota setup --web --force` over a configured stack
# ---------------------------------------------------------------------------

from tests.test_setup_container import _FIRST_RUNS, _VPN_KEY, _VPN_PEER, _VPN_PSK  # noqa: E402


@pytest.fixture
def _every_module(monkeypatch):
    # Every module toggle is recorded, whatever extras this venv has.
    monkeypatch.setattr("istota.modules.module_available", lambda _name: True)


def _set_up(dirs, **fields) -> None:
    """A stack a first run left behind, for `alice` unless ``fields`` say."""
    a = setup_wizard.ContainerAnswers(**{"user_id": "alice", **fields})
    setup_wizard.write_container_setup(
        a, data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, out=lambda *_: None,
    )


def _stack_files(dirs) -> dict[str, bytes]:
    """Every file setup writes, both roots, the config backups left out."""
    files = {}
    for name, root in (("data", dirs.data_dir), ("vm", dirs.vm_dir)):
        for path, data in _written(root).items():
            if ".bak." not in path:
                files[f"{name}/{path}"] = data
    return files


def _rerun(dirs, clock, *, local=False):
    return _make(dirs, clock, local=local, rerun=True)


_NATIVE_STACK = dict(
    hostname="localhost:8080", ingress="local", brain_kind="native",
    native_provider="anthropic", native_model="model-x", native_api_key="native-key",
)
_EMAIL_STACK = dict(
    hostname="localhost:8080", ingress="local", claude_code_oauth_token="oauth-token",
    email_enabled=True, imap_host="imap.example.test", imap_user="zed@example.test",
    imap_password="imap-pass", smtp_host="imap.example.test", bot_email="zed@example.test",
)
_NEXTCLOUD_STACK = dict(
    hostname="bot.example.test", ingress="direct", nextcloud_url="https://cloud.example.test",
    nextcloud_public_url="https://cloud.example.test", nextcloud_app_password="nc-pass",
    oauth_client_id="client-id", oauth_client_secret="client-secret",
    claude_code_oauth_token="oauth-token",
)


class TestTheRerunRefusals:
    def test_force_with_web_is_accepted_over_a_config(self, dirs, monkeypatch, capsys, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        code, err, served = TestRefusals()._cli(
            monkeypatch, capsys,
            ["setup", "--web", "--force", "--local", "--vm-dir", str(dirs.vm_dir),
             "--data-dir", str(dirs.data_dir)],
        )
        assert code == 0, err
        assert len(served) == 1
        assert served[0][0].state.setup.rerun is True

    def test_a_rerun_needs_a_config(self, dirs):
        with pytest.raises(setup_wizard.SetupError, match="no config"):
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path,
                local=False, rerun=True,
            )

    def test_a_config_that_does_not_parse_refuses_and_names_the_terminal(self, dirs):
        (dirs.data_dir / "config" / "config.toml").write_text("[brain\n")
        with pytest.raises(setup_wizard.SetupError) as excinfo:
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path,
                local=False, rerun=True,
            )
        assert "does not parse" in str(excinfo.value)
        assert "istota-stack setup --force" in str(excinfo.value)

    def test_two_possible_users_are_named_not_guessed(self, dirs, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        config_dir = dirs.data_dir / "config"
        (config_dir / "admins").write_text("alice\nbob\n")
        config = config_dir / "config.toml"
        config.write_text(config.read_text() + '\n[users.bob]\ndisplay_name = "Bob"\n')
        with pytest.raises(setup_wizard.SetupError) as excinfo:
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path,
                local=False, rerun=True,
            )
        assert "alice" in str(excinfo.value) and "bob" in str(excinfo.value)

    def test_a_value_setup_cannot_write_is_refused_by_name(self, dirs, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        config = dirs.data_dir / "config" / "config.toml"
        config.write_text(config.read_text().replace('kind = "native"', 'kind = "tmux_claude"'))
        with pytest.raises(setup_wizard.SetupError, match="brain.kind"):
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path,
                local=False, rerun=True,
            )

    def test_a_first_run_app_still_refuses_a_config(self, dirs, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        with pytest.raises(setup_wizard.SetupError, match="already set up"):
            setup_app.create_setup_app(
                data_dir=dirs.data_dir, vm_dir=dirs.vm_dir, code_path=dirs.code_path, local=False,
            )


class TestTheSeededDraft:
    def test_the_draft_is_the_stacks_answers_with_credentials_redacted(self, dirs, clock, _every_module):
        _set_up(dirs, **_EMAIL_STACK)
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200

        prior = setup_wizard.prior_answers(dirs.data_dir, dirs.vm_dir)
        expected = setup_app._redacted_draft(setup_wizard.payload_from_answers(prior))
        draft = client.get("/istota/api/setup/draft").json()["draft"]
        assert draft == expected
        assert draft["imap_password"] == {"set": True}
        assert draft["imap_host"] == "imap.example.test"
        assert "imap-pass" not in json.dumps(draft)

    @pytest.mark.parametrize(
        "fields", [case[1] for case in _FIRST_RUNS], ids=[case[0] for case in _FIRST_RUNS],
    )
    def test_payload_from_answers_reads_back_as_the_same_config(self, _every_module, fields):
        a = setup_wizard.ContainerAnswers(user_id="alice", **fields)
        payload = setup_wizard.payload_from_answers(a)
        assert set(payload) == set(setup_wizard.WEB_SETUP_FIELDS)
        back = setup_wizard.answers_from_payload(payload, base=a)
        assert setup_wizard.render_container_config(back, inline_credentials=True) == (
            setup_wizard.render_container_config(a, inline_credentials=True)
        )

    def test_state_says_rerun_to_anyone_and_the_user_only_to_the_session(self, dirs, clock, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        _app, client = _rerun(dirs, clock)
        locked = client.get("/istota/api/setup/state").json()
        assert locked["rerun"] is True
        assert "user_id" not in locked
        assert _unlock(client).status_code == 200
        assert client.get("/istota/api/setup/state").json()["user_id"] == "alice"

    def test_state_says_what_the_config_does_with_the_users_own_mail(self, dirs, clock, _every_module):
        _set_up(dirs, **_EMAIL_STACK)
        path = dirs.data_dir / "config" / "config.toml"
        path.write_text(path.read_text().replace('confirm_sender_match = "gate"\n', ""))
        _app, client = _rerun(dirs, clock)
        assert "sender_check" not in client.get("/istota/api/setup/state").json()
        assert _unlock(client).status_code == 200
        assert client.get("/istota/api/setup/state").json()["sender_check"] == {
            "match": "off", "authserv_id": "",
        }

    def test_a_first_run_state_is_not_a_rerun(self, server):
        _app, client = server
        body = client.get("/istota/api/setup/state").json()
        assert body["rerun"] is False
        assert "user_id" not in body


class TestTheRerunRules:
    @pytest.fixture
    def rerun(self, dirs, clock, _every_module):
        _set_up(dirs, **_EMAIL_STACK)
        app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        return app, client

    def test_no_email_or_password_is_needed(self, rerun):
        _app, client = rerun
        assert _validate(client, "review").json() == {"ok": True, "fields": []}

    def test_a_username_the_terminal_made_is_accepted(self, dirs, clock, _every_module):
        # `valid_new_user_id` refuses upper case; the terminal never applied it.
        _set_up(dirs, **{**_NATIVE_STACK, "user_id": "Alice"})
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        assert _validate(client, "review").json() == {"ok": True, "fields": []}

    def test_another_username_is_refused(self, rerun):
        _app, client = rerun
        _draft(client, user_id="bob")
        fields = _fields(_validate(client, "welcome"))
        assert [f for f, _m in fields] == ["user_id"]
        assert "alice" in fields[0][1]

    def test_a_stack_on_an_api_key_needs_no_subscription_token(self, dirs, clock, _every_module):
        _set_up(dirs, hostname="localhost:8080", ingress="local", anthropic_api_key="api-key")
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        assert _validate(client, "model").json() == {"ok": True, "fields": []}

    def test_there_is_no_account_step(self, rerun):
        _app, client = rerun
        assert _validate(client, "account").status_code == 400
        steps = setup_app.setup_steps(rerun=True)
        assert "account" not in steps
        assert list(steps) == [s for s in setup_app.SETUP_STEPS if s not in setup_app.RERUN_SKIPPED_STEPS]
        assert setup_app.PASSWORD_FIELD not in steps["review"]
        assert setup_app.setup_steps(rerun=False) is setup_app.SETUP_STEPS


class TestACredentialFollowsItsHost:
    """A stored credential is dropped from the draft when the host it was
    stored for changes, so no check or Finish sends it somewhere new."""

    @pytest.fixture
    def rerun(self, dirs, clock, _every_module):
        _set_up(dirs, **_EMAIL_STACK)
        app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        return app, client

    def test_a_changed_mail_server_drops_the_stored_password(self, rerun):
        app, client = rerun
        draft = _draft(client, imap_host="mail.elsewhere.test").json()["draft"]
        assert draft["imap_password"] == {"set": False}
        assert app.state.setup.draft["imap_password"] == ""
        fields = _fields(_validate(client, "connections"))
        assert [f for f, _m in fields] == ["imap_password"]

    def test_a_changed_smtp_server_drops_the_imap_password_too(self, rerun):
        # The SMTP password falls back to the IMAP one.
        app, client = rerun
        _draft(client, smtp_host="smtp.elsewhere.test")
        assert app.state.setup.draft["imap_password"] == ""
        fields = _fields(_validate(client, "connections"))
        assert [f for f, _m in fields] == ["imap_password"]

    def test_a_changed_model_endpoint_drops_the_native_key(self, dirs, clock, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        state = app.state.setup
        assert state.draft["native_api_key"] == "native-key"

        _draft(client, native_base_url="https://other.example.test/v1")

        assert state.draft["native_api_key"] == ""
        fields = _fields(_validate(client, "model"))
        assert "native_api_key" in [f for f, _m in fields]

    def test_moving_back_does_not_bring_it_back(self, rerun):
        app, client = rerun
        _draft(client, imap_host="mail.elsewhere.test")
        _draft(client, imap_host="imap.example.test")
        assert app.state.setup.draft["imap_password"] == ""

    def test_the_same_server_keeps_it(self, rerun):
        app, client = rerun
        _draft(client, imap_host=" imap.example.test ", imap_user="zed@example.test")
        assert app.state.setup.draft["imap_password"] == "imap-pass"

    def test_a_new_password_given_with_the_new_server_is_kept(self, rerun):
        app, client = rerun
        _draft(client, imap_host="mail.elsewhere.test", imap_password="new-pass")
        assert app.state.setup.draft["imap_password"] == "new-pass"
        assert _validate(client, "connections").json() == {"ok": True, "fields": []}

    def test_a_changed_nextcloud_drops_its_password_and_the_oauth_pair(self, dirs, clock, _every_module):
        _set_up(dirs, **_NEXTCLOUD_STACK)
        app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        state = app.state.setup
        assert setup_app._answers_for(state, state.draft).oauth_client_secret == "client-secret"

        _draft(client, nextcloud_url="https://other.example.test")

        assert state.draft["nextcloud_app_password"] == ""
        a = setup_app._answers_for(state, state.draft)
        assert (a.oauth_client_id, a.oauth_client_secret) == ("", "")
        assert "nextcloud" not in a.web_auth
        fields = _fields(_validate(client, "nextcloud"))
        assert [f for f, _m in fields] == ["nextcloud_app_password"]


class TestARerunFinish:
    @pytest.mark.parametrize(
        "fields", [case[1] for case in _FIRST_RUNS], ids=[case[0] for case in _FIRST_RUNS],
    )
    def test_finishing_with_no_edits_writes_the_same_bytes(self, dirs, clock, _every_module, fields):
        _set_up(dirs, **fields)
        before = _stack_files(dirs)
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200

        resp = _finish(client)

        assert resp.status_code == 200, resp.text
        assert _stack_files(dirs) == before
        assert list((dirs.data_dir / "config").glob("config.toml.bak.*")) != []

    def test_it_writes_the_marker_and_touches_no_account(self, dirs, clock, _every_module):
        from istota import db

        _set_up(dirs, **_NATIVE_STACK)
        db_path = _db_path(dirs)
        db_path.parent.mkdir(parents=True)
        db.init_db(db_path)
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice From Settings", timezone="UTC")
        db_before = db_path.read_bytes()
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200

        resp = _finish(client)

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"login_url": "http://127.0.0.1:8080/istota/login"}
        assert (dirs.vm_dir / setup_app.SETUP_DONE).exists()
        assert db_path.read_bytes() == db_before
        assert len(list((dirs.data_dir / "config").glob("config.toml.bak.*"))) == 1

    @staticmethod
    def _with_public_address(dirs) -> Path:
        """A stack at a public name, its tunnel's token stored."""
        _set_up(dirs, **_NATIVE_STACK, public_hostname="istota.example.com", tunnel="cloudflare")
        token = dirs.vm_dir / "secrets" / "istota_cloudflare_tunnel_token"
        token.unlink()
        token.write_text("stub-token")
        return token

    def test_a_public_address_and_its_token_are_kept(self, dirs, clock, _every_module):
        self._with_public_address(dirs)
        before = _stack_files(dirs)
        _app, client = _rerun(dirs, clock)
        assert "public_address" not in client.get("/istota/api/setup/state").json()
        assert _unlock(client).status_code == 200
        # For the address screen, which says what another choice does to it.
        assert client.get("/istota/api/setup/state").json()["public_address"] == "istota.example.com"
        assert _finish(client).status_code == 200
        assert _stack_files(dirs) == before

    def test_an_address_of_its_own_ends_the_public_one(self, dirs, clock, _every_module):
        token = self._with_public_address(dirs)
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        _draft(client, ingress="direct", hostname="istota.example.net", tls_cert_source="acme")
        assert _finish(client).status_code == 200
        site = tomllib.loads((dirs.data_dir / "config" / "config.toml").read_text())["site"]
        assert site == {"hostname": "istota.example.net"}
        assert token.read_text() == "stub-token"

    def test_an_edit_is_written(self, dirs, clock, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200
        _draft(client, bot_name="Zed")

        assert _finish(client).status_code == 200
        assert 'bot_name = "Zed"' in (dirs.data_dir / "config" / "config.toml").read_text()

    def test_a_rerun_on_the_wrong_port_is_refused_until_it_is_fixed(self, dirs, clock, _every_module):
        _set_up(dirs, **_NATIVE_STACK)
        host_env = dirs.vm_dir / "host.env"
        host_env.write_text(host_env.read_text() + "LOCAL_FORWARD_PORT=8181\n")
        _app, client = _rerun(dirs, clock)
        assert _unlock(client).status_code == 200

        resp = _finish(client)
        assert resp.status_code == 400
        assert [f["field"] for f in resp.json()["fields"]] == ["hostname"]

        _draft(client, hostname="localhost:8181")
        assert _finish(client).status_code == 200
        assert "NGINX_PUBLISH=127.0.0.1:8181:80\n" in (dirs.vm_dir / ".env").read_text()


# --- the VPN screen ------------------------------------------------------------

_VPN = {
    "vpn_enabled": True, "vpn_provider": "mullvad", "vpn_address": "10.64.0.2/32",
    "vpn_hosts": ["example.com", "example.org"], "vpn_countries": ["Poland"],
    "vpn_private_key": _VPN_KEY,
}
_CUSTOM = {
    **_VPN, "vpn_provider": "custom", "vpn_countries": [],
    "vpn_endpoint": "192.0.2.10:51820", "vpn_public_key": _VPN_PEER,
}
_KEY_FILES = {
    "private": "istota_vpn_wireguard_private_key", "preshared": "istota_vpn_wireguard_preshared_key",
}


def _vpn_written(dirs):
    return tomllib.loads((dirs.data_dir / "config" / "config.toml").read_text()).get("vpn")


def _vpn_key_written(dirs, which="private"):
    return (dirs.vm_dir / "secrets" / _KEY_FILES[which]).read_text()


class TestTheVpnScreen:
    def test_it_sits_between_features_and_review_in_both_runs(self):
        for rerun in (False, True):
            assert list(setup_app.setup_steps(rerun))[-3:] == ["features", "vpn", "review"]

    def test_it_is_passed_with_nothing_filled_in_and_nothing_is_written(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **READY)
        assert _validate(client, "vpn").json() == {"ok": True, "fields": []}
        assert _finish(client).status_code == 200
        assert _vpn_written(dirs) is None
        assert _vpn_key_written(dirs) == _vpn_key_written(dirs, "preshared") == ""

    def test_neither_key_ever_comes_back(self, unlocked, caplog):
        caplog.set_level(logging.DEBUG)
        _app, client = unlocked
        put = _draft(client, **{**_VPN, "vpn_preshared_key": _VPN_PSK})
        shown = client.get("/istota/api/setup/draft")
        for text in (put.text, shown.text, _validate(client, "review").text, caplog.text):
            assert _VPN_KEY not in text and _VPN_PSK not in text
        assert shown.json()["draft"]["vpn_private_key"] == {"set": True}
        assert shown.json()["draft"]["vpn_preshared_key"] == {"set": True}

    @pytest.mark.parametrize("vpn", [
        {**_VPN, "vpn_cities": ["Warsaw"]},
        {**_VPN, "vpn_provider": "airvpn", "vpn_preshared_key": _VPN_PSK, "vpn_relays": ["server-1"]},
        {**_CUSTOM, "vpn_preshared_key": _VPN_PSK},
        {**_VPN, "vpn_uses": ["feeds"]},
        {**_VPN, "vpn_uses": []},
        {**_VPN, "vpn_when_down": "block"},
    ], ids=["named", "airvpn", "custom", "one part", "no part", "fail closed"])
    def test_finish_writes_what_the_terminals_answers_write(self, unlocked, dirs, tmp_path, pinned, vpn):
        _app, client = unlocked
        _draft(client, **READY, **vpn)
        resp = _finish(client)
        assert resp.status_code == 200, resp.text

        # The answers as the terminal wizard sets them, not through the payload.
        answers = setup_wizard.answers_from_payload({k: v for k, v in READY.items() if k != "password"})
        for name, value in vpn.items():
            setattr(answers, name, tuple(value) if isinstance(value, list) else value)
        terminal = tmp_path / "terminal"
        (terminal / "data" / "config").mkdir(parents=True)
        (terminal / "vm").mkdir()
        setup_wizard.write_container_setup(
            answers, data_dir=terminal / "data", vm_dir=terminal / "vm", out=lambda _line: None,
        )
        assert _written(dirs.data_dir) == _written(terminal / "data")
        assert _written(dirs.vm_dir) == _written(terminal / "vm")
        assert _vpn_key_written(dirs) == _VPN_KEY

    @pytest.mark.parametrize("change,field", [
        ({"vpn_provider": ""}, "vpn_provider"),
        ({"vpn_provider": "nobody"}, "vpn_provider"),
        ({"vpn_address": ""}, "vpn_address"),
        ({"vpn_address": "fd00::2/128"}, "vpn_address"),
        ({"vpn_uses": ["calendar"]}, "vpn_uses"),
        ({"vpn_uses": "feeds"}, "vpn_uses"),
        ({"vpn_when_down": "closed"}, "vpn_when_down"),
        ({"vpn_when_down": ["block"]}, "vpn_when_down"),
        ({"vpn_hosts": ["https://example.org/"]}, "vpn_hosts"),
        ({"vpn_hosts": "example.org"}, "vpn_hosts"),
        ({"vpn_countries": ["P0land"]}, "vpn_countries"),
        ({"vpn_cities": ["Warsaw;"]}, "vpn_cities"),
        ({"vpn_relays": ["PL_1"]}, "vpn_relays"),
        ({"vpn_private_key": ""}, "vpn_private_key"),
        ({"vpn_private_key": "PrivateKey = " + _VPN_KEY}, "vpn_private_key"),
        ({"vpn_preshared_key": _VPN_KEY[:-4]}, "vpn_preshared_key"),
        ({"vpn_provider": "airvpn"}, "vpn_preshared_key"),
        ({**_CUSTOM, "vpn_endpoint": "vpn.example.com:51820"}, "vpn_endpoint"),
        ({**_CUSTOM, "vpn_public_key": ""}, "vpn_public_key"),
        # A key in the wrong place is refused there, and not repeated.
        ({"vpn_address": _VPN_KEY}, "vpn_address"),
        ({"vpn_hosts": [_VPN_KEY]}, "vpn_hosts"),
        ({**_CUSTOM, "vpn_endpoint": _VPN_KEY}, "vpn_endpoint"),
    ])
    def test_a_refusal_is_plain_and_on_its_own_field(self, unlocked, change, field):
        _app, client = unlocked
        _draft(client, **{**READY, **_VPN, **change})
        resp = _validate(client, "vpn")
        fields = _fields(resp)
        assert [f for f, _m in fields] == [field]
        assert fields[0][1] != setup_app._WEB_MESSAGE_FALLBACK
        _assert_plain(fields)
        assert "gluetun" not in resp.text and "[vpn]" not in resp.text
        assert _VPN_KEY[:20] not in resp.text

        assert _validate(client, "features").json() == {"ok": True, "fields": []}
        finish = _finish(client).json()
        assert finish["step"] == "vpn"
        assert [f["field"] for f in finish["fields"]] == [field]

    def test_a_vpn_turned_off_is_not_checked_and_keeps_its_settings(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{**READY, **_VPN, "vpn_enabled": False, "vpn_address": ""})
        assert _validate(client, "vpn").json()["ok"] is True
        assert _finish(client).status_code == 200
        assert _vpn_written(dirs) == {
            "enabled": False, "provider": "mullvad", "hosts": ["example.com", "example.org"],
            "countries": ["Poland"],
        }

    def test_what_a_provider_has_no_use_for_is_not_written(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{
            **READY, **_CUSTOM, "vpn_countries": ["Poland"], "vpn_cities": ["Warsaw"], "vpn_relays": ["x-1"],
        })
        assert _finish(client).status_code == 200
        assert not {"countries", "cities", "relays"} & _vpn_written(dirs).keys()

    def test_blank_entries_are_no_entries(self, unlocked, dirs):
        _app, client = unlocked
        _draft(client, **{**READY, **_VPN, "vpn_hosts": [" example.com ", "", "  "]})
        assert _finish(client).status_code == 200
        assert _vpn_written(dirs)["hosts"] == ["example.com"]


class TestTheVpnOnARerun:
    @pytest.fixture
    def rerun(self, dirs, clock, _every_module):
        def start(**vpn):
            fields = {k: tuple(v) if isinstance(v, list) else v for k, v in {**_VPN, **vpn}.items()}
            _set_up(dirs, **_NATIVE_STACK, **fields)
            app, client = _rerun(dirs, clock)
            assert _unlock(client).status_code == 200
            return app, client
        return start

    def test_the_seeded_draft_says_the_keys_are_set_and_no_more(self, rerun):
        _app, client = rerun(vpn_preshared_key=_VPN_PSK)
        resp = client.get("/istota/api/setup/draft")
        draft = resp.json()["draft"]
        assert draft["vpn_provider"] == "mullvad" and draft["vpn_countries"] == ["Poland"]
        assert draft["vpn_private_key"] == draft["vpn_preshared_key"] == {"set": True}
        assert _VPN_KEY not in resp.text and _VPN_PSK not in resp.text

    def test_a_vpn_that_cannot_start_stops_finish_on_its_own_screen(self, rerun):
        _app, client = rerun(vpn_private_key="")
        resp = _finish(client)
        assert resp.status_code == 400
        assert resp.json()["step"] == "vpn"
        assert [f["field"] for f in resp.json()["fields"]] == ["vpn_private_key"]

        _draft(client, vpn_enabled=False)
        assert _finish(client).status_code == 200

    def test_another_provider_drops_the_stored_keys_and_asks_for_new_ones(self, rerun, dirs):
        app, client = rerun(vpn_preshared_key=_VPN_PSK)
        draft = _draft(client, vpn_provider="ivpn").json()["draft"]
        assert draft["vpn_private_key"] == draft["vpn_preshared_key"] == {"set": False}
        assert app.state.setup.draft["vpn_private_key"] == ""
        assert "vpn_private_key" in [f for f, _m in _fields(_validate(client, "vpn"))]

        new_key = _VPN_PEER
        _draft(client, vpn_address="10.64.0.9/32", vpn_private_key=new_key)
        assert _finish(client).status_code == 200
        assert _vpn_key_written(dirs) == new_key
        assert _vpn_key_written(dirs, "preshared") == ""

    def test_choosing_the_first_provider_again_does_not_bring_them_back(self, rerun):
        app, client = rerun()
        _draft(client, vpn_provider="ivpn")
        _draft(client, vpn_provider="mullvad")
        assert app.state.setup.draft["vpn_private_key"] == ""

    def test_a_new_key_without_a_preshared_one_removes_the_old_pairs(self, rerun, dirs):
        # The page clears both when a newly chosen file has only one.
        _app, client = rerun(vpn_preshared_key=_VPN_PSK)
        _draft(client, vpn_private_key=_VPN_PEER, vpn_preshared_key="")
        assert _finish(client).status_code == 200
        assert _vpn_key_written(dirs) == _VPN_PEER
        assert _vpn_key_written(dirs, "preshared") == ""

    def test_a_new_website_keeps_everything_else(self, rerun, dirs):
        _app, client = rerun()
        before = _vpn_written(dirs)
        _draft(client, vpn_hosts=["example.net"], vpn_private_key=None)
        assert _finish(client).status_code == 200
        assert _vpn_written(dirs) == {**before, "hosts": ["example.net"]}
        assert _vpn_key_written(dirs) == _VPN_KEY
