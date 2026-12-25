"""ntfy and Karakeep: a user's server, reached by the `[private_hosts]` rule.

Real loopback servers and the real clients; 127.0.0.1 is the private address.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import httpx
import pytest

from istota import db, doctor
from istota.config import Config
from istota.credentials import store as secrets_store
from istota.sandbox import service_http
from istota.sandbox.service_http import ServiceError
from istota.transport import DeliveryOptions
from istota.transport.ntfy import _post_ntfy_blocking, send_ntfy_async

NTFY_GRANT = 'below [private_hosts]: "127.0.0.1" = ["ntfy"].'
BOOKMARKS_GRANT = 'below [private_hosts]: "127.0.0.1" = ["bookmarks"].'


@pytest.fixture
def server():
    """A loopback server that records each request and answers with ``status``."""
    state = SimpleNamespace(seen=[], status=200, location="", body={"bookmarks": [{"id": "b1"}]})

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            length = int(self.headers.get("content-length") or 0)
            state.seen.append(SimpleNamespace(
                method=self.command, path=self.path, body=self.rfile.read(length),
                headers=dict(self.headers.items()),
            ))
            payload = json.dumps(state.body).encode()
            self.send_response(state.status)
            if state.location:
                self.send_header("location", state.location)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_DELETE = _answer

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_port}"
    yield state
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def granted(tmp_path, monkeypatch):
    """The config file a skill CLI reads its grants from."""
    path = tmp_path / "config.toml"

    def write(*consumers):
        named = ", ".join(f'"{name}"' for name in consumers)
        path.write_text(f'[private_hosts]\n"127.0.0.1" = [{named}]\n')
        monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(path))

    write()
    return write


def _settings(url, topic="alerts"):
    return {"server_url": url, "topic": topic, "token": "tok", "username": "", "password": ""}


def _skill(main, argv, capsys):
    try:
        code = (main(argv) if argv is not None else main()) or 0
    except SystemExit as exc:
        code = exc.code
    return code, json.loads(capsys.readouterr().out)


class TestTheNtfyTransport:
    def test_a_private_server_without_a_grant_gets_nothing(self, server, caplog):
        assert _post_ntfy_blocking(_settings(server.url), "hi", DeliveryOptions()) is False
        assert server.seen == []
        assert NTFY_GRANT in caplog.text

    def test_another_consumers_grant_is_not_enough(self, server):
        config = Config()
        config.bookmarks.private_hosts = ["127.0.0.1"]
        assert _post_ntfy_blocking(_settings(server.url), "hi", DeliveryOptions(),
                                   private_hosts=config.ntfy.private_hosts) is False
        assert server.seen == []

    def test_a_granted_server_gets_the_push(self, server):
        assert _post_ntfy_blocking(_settings(server.url + "/push/"), "hi é", DeliveryOptions(title="T"),
                                   private_hosts=["127.0.0.1"]) is True
        [call] = server.seen
        assert (call.method, call.path, call.body) == ("POST", "/push/alerts", "hi é".encode())
        assert call.headers["Authorization"] == "Bearer tok"
        assert call.headers["Title"] == "T"

    @pytest.mark.parametrize("topic, path", [
        ("admin/restart?now=1&", "/admin%2Frestart%3Fnow%3D1%26"),
        ("a#b", "/a%23b"),
    ])
    def test_the_topic_is_one_path_segment(self, server, topic, path):
        _post_ntfy_blocking(_settings(server.url, topic), "hi", DeliveryOptions(),
                            private_hosts=["127.0.0.1"])
        assert [call.path for call in server.seen] == [path]

    def test_a_dot_topic_sends_nothing(self, server):
        assert _post_ntfy_blocking(_settings(server.url, ".."), "hi", DeliveryOptions(),
                                   private_hosts=["127.0.0.1"]) is False
        assert server.seen == []

    def test_a_redirect_is_not_followed(self, server):
        server.status, server.location = 302, server.url + "/elsewhere"
        assert _post_ntfy_blocking(_settings(server.url), "hi", DeliveryOptions(),
                                   private_hosts=["127.0.0.1"]) is False
        assert len(server.seen) == 1

    async def test_a_send_reads_the_grant_from_the_config(self, server, db_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "synthetic-test-master-key-000000000000")
        secrets_store.set_secret(db_path, "alice", "ntfy", "server_url", server.url)
        secrets_store.set_secret(db_path, "alice", "ntfy", "topic", "alerts")
        config = Config(db_path=db_path)
        assert await send_ntfy_async(config, "alice", "hi") is False
        assert server.seen == []
        config.ntfy.private_hosts = ["127.0.0.1"]
        assert await send_ntfy_async(config, "alice", "hi") is True
        assert len(server.seen) == 1


class TestTheNtfySkill:
    def _send(self, server, monkeypatch, capsys):
        from istota.skills.ntfy import main

        monkeypatch.setenv("NTFY_SERVER_URL", server.url)
        monkeypatch.setenv("NTFY_TOPIC", "alerts")
        monkeypatch.setattr("sys.argv", ["ntfy", "send", "hi"])
        return _skill(main, None, capsys)

    def test_the_refusal_says_what_to_add(self, server, granted, monkeypatch, capsys):
        code, answer = self._send(server, monkeypatch, capsys)
        assert (code, answer["status"], answer["reason"]) == (1, "error", "host_refused")
        assert NTFY_GRANT in answer["error"]
        assert server.seen == []

    def test_a_granted_server_gets_the_push(self, server, granted, monkeypatch, capsys):
        granted("ntfy")
        assert self._send(server, monkeypatch, capsys) == (0, {"status": "ok"})
        assert [call.path for call in server.seen] == ["/alerts"]


    def test_a_config_that_cannot_be_read_is_not_a_missing_grant(
            self, server, granted, tmp_path, monkeypatch, capsys):
        granted("ntfy")
        (tmp_path / "config.toml").write_text("not toml [")
        code, answer = self._send(server, monkeypatch, capsys)
        assert (code, answer["reason"]) == (1, "config_unreadable")
        assert server.seen == []


class TestTheBookmarksSkill:
    def _run(self, server, monkeypatch, capsys, *argv, base="/api/v1"):
        from istota.skills.bookmarks import main

        monkeypatch.setenv("KARAKEEP_BASE_URL", server.url + base)
        monkeypatch.setenv("KARAKEEP_API_KEY", "key")
        return _skill(main, list(argv), capsys)

    def test_the_refusal_says_what_to_add(self, server, granted, monkeypatch, capsys):
        granted("ntfy")
        code, answer = self._run(server, monkeypatch, capsys, "stats")
        assert (code, answer["status"]) == (1, "error")
        assert BOOKMARKS_GRANT in answer["error"]
        assert server.seen == []

    def test_a_granted_server_answers(self, server, granted, monkeypatch, capsys):
        granted("bookmarks")
        code, answer = self._run(server, monkeypatch, capsys, "search", "a b&c", "--limit", "3")
        assert (code, answer["bookmarks"][0]["id"]) == (0, "b1")
        [call] = server.seen
        url = httpx.URL(call.path)
        assert url.path == "/api/v1/bookmarks/search"
        assert dict(url.params) == {
            "q": "a b&c", "sortOrder": "relevance", "includeContent": "false", "limit": "3"}
        assert call.headers["Authorization"] == "Bearer key"

    def test_a_body_goes_out_as_json(self, server, granted, monkeypatch, capsys):
        granted("bookmarks")
        server.body = {"attached": ["t1"]}
        code, _answer = self._run(server, monkeypatch, capsys, "tag", "b1", "x,y")
        assert code == 0
        [call] = server.seen
        assert call.path == "/api/v1/bookmarks/b1/tags"
        assert call.headers["Content-Type"] == "application/json"
        assert [tag["tagName"] for tag in json.loads(call.body)["tags"]] == ["x", "y"]

    def test_an_id_is_one_path_segment(self, server, granted, monkeypatch, capsys):
        granted("bookmarks")
        self._run(server, monkeypatch, capsys, "summarize", "../users?x=1")
        assert [call.path for call in server.seen] == ["/api/v1/bookmarks/..%2Fusers%3Fx%3D1/summarize"]

    @pytest.mark.parametrize("base", ["/meta-data/role#", "/private.json?x="])
    def test_an_address_with_a_query_or_a_fragment_is_refused(
            self, server, granted, monkeypatch, capsys, base):
        granted("bookmarks")
        code, answer = self._run(server, monkeypatch, capsys, "stats", base=base)
        assert code == 1 and "must not contain ? or #" in answer["error"]
        assert server.seen == []

    def test_an_error_status_names_the_address_the_user_typed(self, monkeypatch):
        monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: ["93.184.216.34"])
        monkeypatch.setattr(service_http, "_transport", lambda: httpx.MockTransport(
            lambda request: httpx.Response(404, json={})))
        answer = _get("https://keep.example.com/api/v1/x")
        with pytest.raises(httpx.HTTPStatusError) as exc:
            answer.raise_for_status()
        assert "https://keep.example.com/api/v1/x" in str(exc.value)
        assert "93.184" not in str(exc.value)


def _get(url, **kwargs):
    options = {"private_hosts": [], "timeout": 2, "deadline_seconds": 5, "max_bytes": 1000}
    return service_http.send("GET", url, consumer="ntfy", **{**options, **kwargs})


class TestSend:
    def _public(self, monkeypatch, handler):
        monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: ["93.184.216.34"])
        monkeypatch.setattr(service_http, "_transport", lambda: httpx.MockTransport(handler))

    def test_a_public_server_needs_no_grant_on_https_or_http(self, monkeypatch):
        self._public(monkeypatch, lambda request: httpx.Response(200, text=request.headers["host"]))
        assert _get("https://ntfy.sh/t").text == "ntfy.sh"
        assert _get("http://ntfy.example.com:8080/t").text == "ntfy.example.com:8080"

    @pytest.mark.parametrize("address", ["169.254.169.254", "10.0.0.5", "::1", "fd00::1"])
    def test_a_name_on_a_private_address_is_refused(self, monkeypatch, address):
        monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: [address])
        with pytest.raises(ServiceError) as exc:
            _get("https://ntfy.example.com/t")
        assert exc.value.code == "host_refused" and exc.value.nothing_sent
        assert '"ntfy.example.com" = ["ntfy"]' in str(exc.value)
        assert address not in str(exc.value)

    def test_an_answer_past_the_cap_is_refused(self, server):
        server.body = "x" * 2000
        with pytest.raises(ServiceError) as exc:
            _get(server.url, private_hosts=["127.0.0.1"])
        assert exc.value.code == "too_large" and not exc.value.nothing_sent

    @pytest.mark.parametrize("error, nothing_sent", [
        (httpx.ConnectError, True), (httpx.ConnectTimeout, True),
        (httpx.ReadTimeout, False), (httpx.RemoteProtocolError, False),
    ])
    def test_whether_anything_was_sent(self, monkeypatch, error, nothing_sent):
        def handler(request):
            raise error("x")

        self._public(monkeypatch, handler)
        with pytest.raises(ServiceError) as exc:
            _get("https://ntfy.example.com/t")
        assert exc.value.nothing_sent is nothing_sent


class TestTheStoredAddress:
    @pytest.mark.parametrize("raw, url", [
        ("https://ntfy.sh", "https://ntfy.sh"),
        (" https://ntfy.example.com/sub/ ", "https://ntfy.example.com/sub"),
        ("https://bücher.example", "https://xn--bcher-kva.example"),
        ("http://[fd00::1]:8080", "http://[fd00::1]:8080"),
    ])
    def test_accepted(self, raw, url):
        assert service_http.base_url(raw) == url

    @pytest.mark.parametrize("raw", [
        "", "ntfy.example.com", "ftp://ntfy.example.com", "http://", "https://u:p@ntfy.example.com",
        "https://ntfy.example.com/?x", "https://ntfy.example.com/#", "http://a\nb",
        "https://ntfy.example.com:99999", "http://xn--", "http://[::1",
    ])
    def test_refused(self, raw):
        with pytest.raises(ServiceError):
            service_http.base_url(raw)

    @pytest.mark.parametrize("url, host", [
        ("https://Bücher.example./x", "xn--bcher-kva.example"), ("http://[fd00::1]:80", "fd00::1"),
    ])
    def test_the_host_is_spelled_as_a_grant_is(self, url, host):
        assert service_http.host_of(url) == host

    def test_the_default_server_is_allowed(self):
        from istota.skills.ntfy import DEFAULT_SERVER
        from istota.transport.ntfy import _NTFY_DEFAULT_SERVER

        for url in (DEFAULT_SERVER, _NTFY_DEFAULT_SERVER):
            assert service_http.address_problem(
                url, consumer="ntfy", private_hosts=[],
                resolve=lambda host, port: ["93.184.216.34"]) is None


class TestTheDoctorCheck:
    @pytest.fixture
    def config(self, db_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "synthetic-test-master-key-000000000000")
        return Config(db_path=db_path)

    def _store(self, config, user, service, key, value):
        secrets_store.set_secret(config.db_path, user, service, key, value)

    def _check(self, config, probe=True, addresses=None):
        table = addresses or {}
        return doctor.check_user_service_addresses(
            config, probe, resolve=lambda host, port: table.get(host, []))

    def test_registered(self):
        assert "services.user_addresses" in dict(doctor.CHECKS)
        assert doctor.CHECK_SCOPES["services.user_addresses"] == doctor.DEPLOYMENT

    def test_nothing_stored_is_ok(self, config):
        assert self._check(config).status == doctor.OK

    def test_no_database_or_no_key_skips(self, config, tmp_path, monkeypatch):
        assert self._check(Config(db_path=tmp_path / "absent.db")).status == doctor.SKIP
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        assert self._check(config).status == doctor.SKIP

    def test_a_private_server_is_named_with_the_line_to_add(self, config):
        self._store(config, "alice", "ntfy", "server_url", "http://box.lan:8080/private-path")
        self._store(config, "bob", "karakeep", "base_url", "https://box.lan/api/v1")
        self._store(config, "bob", "ntfy", "server_url", "https://ntfy.example.com")
        addresses = {"box.lan": ["192.168.1.5"], "ntfy.example.com": ["93.184.216.34"]}
        result = self._check(config, addresses=addresses)
        assert result.status == doctor.WARN
        assert 'below [private_hosts] in config.toml: "box.lan" = ["bookmarks", "ntfy"].' in result.remedy
        said = result.detail + result.remedy
        assert "ntfy.example.com" not in said and "private-path" not in said and "alice" not in said
        config.ntfy.private_hosts = config.bookmarks.private_hosts = ["box.lan"]
        assert self._check(config, addresses=addresses).status == doctor.OK

    def test_without_a_probe_only_an_ip_address_is_judged(self, config):
        self._store(config, "alice", "ntfy", "server_url", "http://box.lan")
        assert self._check(config, probe=False, addresses={"box.lan": ["10.0.0.1"]}).status == doctor.OK
        self._store(config, "alice", "ntfy", "server_url", "http://10.0.0.1")
        assert '"10.0.0.1" = ["ntfy"]' in self._check(config, probe=False).remedy

    def test_an_address_that_cannot_be_used_is_counted(self, config):
        self._store(config, "alice", "ntfy", "server_url", "https://u:secret@ntfy.example.com")
        self._store(config, "bob", "ntfy", "server_url", "http://10.0.0.1")
        self._store(config, "bob", "karakeep", "base_url", "http://xn--")
        result = self._check(config)
        assert result.status == doctor.WARN and '"10.0.0.1" = ["ntfy"]' in result.remedy
        assert "2 stored" in result.detail and "secret" not in result.detail + result.remedy

    def test_a_read_records_no_access(self, config):
        self._store(config, "alice", "ntfy", "server_url", "https://ntfy.example.com")
        self._check(config)
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT last_accessed_at FROM secrets").fetchone()[0] is None
