"""The listener for `[site] public_hostname`, as a tunnel's container meets it.

The shipped nginx image, with the shipped `docker/nginx/`, on the two networks
`docker-compose.tunnel.yml` puts it on: the one `web` is on, and the tunnel's, where
it is `istota`. The requests come from a container on the tunnel's network alone,
at the Service URL a person types into Cloudflare's dashboard.

What must not happen here is a request reaching the app under a name nobody
configured, and a token in a path or query landing in the access log.
"""

from __future__ import annotations

import shutil
import uuid

import pytest

from istota.doctor import TUNNEL_SERVICE_URL
from tests.image.test_nginx_ingress import PUBLIC, _nginx_image
from tests.image.test_nginx_starting_page import _docker, _start_nginx, _start_web

pytestmark = pytest.mark.image

ECHO = '"proto=$http_x_forwarded_proto host=$http_host uri=$request_uri"'


@pytest.fixture(scope="module")
def stack():
    """`{nginx, client}`: container names, the client on the tunnel's network alone."""
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    tag = uuid.uuid4().hex[:8]
    default, tunnel, client = (f"istota-public-{part}-{tag}" for part in ("default", "tunnel", "client"))
    containers = [client]
    try:
        _docker("network", "create", default)
        _docker("network", "create", tunnel)
        containers.append(_start_web(default, 200, ECHO))
        nginx = _start_nginx(default, "-e", f"ISTOTA_PUBLIC_HOSTNAME={PUBLIC}")
        containers.append(nginx)
        _docker("network", "connect", "--alias", "istota", tunnel, nginx)
        _docker("run", "-d", "--name", client, "--network", tunnel, "--entrypoint", "sleep",
                _nginx_image(), "600")
        yield {"nginx": nginx, "client": client}
    finally:
        for name in containers:
            _docker("rm", "-f", name, check=False)
        for name in (default, tunnel):
            _docker("network", "rm", name, check=False)


def _ask(stack, path: str, *headers: str, host: str | None = PUBLIC, url: str = TUNNEL_SERVICE_URL):
    args = [arg for header in headers for arg in ("-H", header)]
    if host is not None:
        args += ["-H", f"Host: {host}"]
    out = _docker("exec", stack["client"], "curl", "-s", "-i", "--max-time", "10", *args, f"{url}{path}").stdout
    head, _, body = out.replace("\r\n", "\n").partition("\n\n")
    lines = head.splitlines()
    sent = dict(line.lower().split(": ", 1) if i else ("status", line.split()[1]) for i, line in enumerate(lines))
    return int(sent.pop("status")), sent, body


def _logs(stack) -> str:
    result = _docker("logs", stack["nginx"])
    return result.stdout + result.stderr


def test_the_public_name_reaches_web_as_https(stack):
    """`web` is found through Docker's resolver with nginx on two networks."""
    status, headers, body = _ask(stack, "/istota/chat", "X-Forwarded-Proto: https")

    assert status == 200
    assert body.strip() == f"proto=https host={PUBLIC} uri=/istota/chat"
    assert "strict-transport-security" not in headers


def test_a_request_with_no_scheme_named_is_https(stack):
    status, _, body = _ask(stack, "/istota/chat")

    assert status == 200
    assert "proto=https " in body


@pytest.mark.parametrize("host", ["localhost", "localhost:8181", "other.example.com", "istota", f"x.{PUBLIC}", "127.0.0.1"])
@pytest.mark.parametrize("path", ["/istota/chat", "/webhooks/overland?token=SENTINEL-421"])
def test_any_other_name_is_refused_and_not_logged(stack, host, path):
    status, _, body = _ask(stack, path, host=host)

    assert status == 421
    assert "proto=" not in body
    assert "SENTINEL-421" not in _logs(stack)


@pytest.mark.parametrize("path", ["/istota/chat", "/istota/secret?t=SENTINEL-301", "/webhooks/overland?token=SENTINEL-301", "/"])
def test_plain_http_is_sent_to_https_and_not_logged(stack, path):
    status, headers, body = _ask(stack, path, "X-Forwarded-Proto: http")

    assert status == 301
    assert headers["location"] == f"https://{PUBLIC}{path}".lower()
    assert "proto=" not in body
    assert "SENTINEL-301" not in _logs(stack)


def test_the_redirects_location_is_not_reachable_by_name(stack):
    status, headers, _ = _ask(stack, "/_istota_to_https")

    assert status == 404
    assert "location" not in headers


def test_the_no_log_locations_hold_at_the_public_name(stack):
    """With a request that is logged, so an empty log would not pass."""
    _ask(stack, "/istota/chat?seen=LOGGED-ONE")
    _ask(stack, "/istota/auth/set-password?token=SENTINEL-LINK")
    _ask(stack, "/istota/public/api/x?token=SENTINEL-LINK")
    _, _, body = _ask(stack, "/r/SENTINEL-LINK")
    assert body.strip() == f"proto=https host={PUBLIC} uri=/r/SENTINEL-LINK"

    logs = _logs(stack)
    assert "LOGGED-ONE" in logs
    assert "SENTINEL-LINK" not in logs


def test_the_local_listener_is_unchanged(stack):
    """Port 80 answers at any name, the public one included, for a person's own front."""
    base = TUNNEL_SERVICE_URL.rsplit(":", 1)[0]
    for host in ("localhost:8181", PUBLIC):
        status, _, body = _ask(stack, "/istota/chat", host=host, url=base)
        assert status == 200
        assert body.strip() == f"proto=http host={host} uri=/istota/chat"


def test_a_whole_address_in_the_request_line_does_not_bring_its_own_host(stack):
    """nginx picks the server by the request line, and the app goes by Host."""
    asked = _docker("exec", stack["client"], "curl", "-s", "--max-time", "10",
                    "--request-target", f"http://{PUBLIC}/istota/chat", "-H", "Host: localhost:8080",
                    f"{TUNNEL_SERVICE_URL}/")

    assert f"host={PUBLIC} " in asked.stdout
