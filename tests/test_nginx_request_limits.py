"""What the stack's nginx takes in, and what it writes down, per location.

Two rules hold for every location, so a new one has to pick a side here. A
location that accepts a large body passes it on as it arrives, or a body the app
would refuse is first written to the nginx container's disk. And a location
names its own access log, since the server's own line has no address in it.

These read the files. `tests/image/test_nginx_request_limits.py` runs them.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from istota.config import Config
from istota.transport.sms.providers._types import MAX_WEBHOOK_BODY
from tests.test_nginx_starting_page import _locations
from tests.test_web_auth_deployment import nginx_size

REPO = Path(__file__).resolve().parent.parent
NGINX = REPO / "docker" / "nginx"
TEMPLATE = NGINX / "istota.conf.template"
SCRIPT = NGINX / "istota-ingress.sh"
COMPOSE = REPO / "docker" / "docker-compose.yml"

#: The most nginx may hold on disk for one request.
BUFFERED_AT_MOST = 512 * 1024
FULL_LOG = "access_log /var/log/nginx/access.log main;"
SERVER_LOG = "access_log /var/log/nginx/access.log istota_no_address;"


def _directives(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("#"))


def _template() -> str:
    return _directives(TEMPLATE.read_text())


def _server_level(text: str) -> str:
    return re.sub(r"^location\s.*?^\}", "", text, flags=re.M | re.S)


def _default_cap(path: Path) -> int:
    # Where nginx's own variable is set; the web container's /tmp reads it too.
    found = re.findall(r"NGINX_CLIENT_MAX_BODY_SIZE[:=] ?\"?\$\{NGINX_CLIENT_MAX_BODY_SIZE:-(\w+)\}", path.read_text())
    assert len(found) == 1, path
    return nginx_size(found[0])


def _cap(body: str) -> int:
    found = re.search(r"client_max_body_size\s+(\S+);", body)
    return nginx_size(found.group(1)) if found else _default_cap(SCRIPT)


def test_a_large_body_is_never_kept_by_nginx():
    proxied = {name: body for name, body in _locations(_template()).items() if "proxy_pass" in body}
    streamed = {name for name, body in proxied.items() if "proxy_request_buffering off;" in body}

    assert streamed == {name for name, body in proxied.items() if _cap(body) > BUFFERED_AT_MOST}
    assert {"/istota/", "/istota/api/chat/", "^~ /webhooks/location"} <= streamed


def test_the_default_cap_is_just_above_the_largest_upload():
    web = Config().web
    largest = max(web.workspace.max_upload_mb, web.chat.max_attachment_mb) * 1024 ** 2
    # The multipart envelope: boundaries, and the place and path fields.
    envelope = 64 * 1024

    for path in (SCRIPT, COMPOSE):
        assert largest + envelope <= _default_cap(path) <= largest + 2 * 1024 ** 2, path.name


def test_the_provider_callbacks_cap_is_just_above_the_apps():
    cap = _cap(_locations(_template())["/webhooks/"])
    assert MAX_WEBHOOK_BODY < cap <= 4 * MAX_WEBHOOK_BODY


def test_the_location_cap_is_the_receivers():
    from istota.webui.webhook_receiver import MAX_LOCATION_BODY

    assert _cap(_locations(_template())["^~ /webhooks/location"]) == MAX_LOCATION_BODY


def test_a_relics_address_is_logged_nowhere_and_its_saved_data_fits():
    from istota.relics.routes import MAX_BODY_BYTES

    body = _locations(_template())["^~ /istota/relics/"]
    assert "access_log off;" in body
    assert "error_log stderr crit;" in body
    # Over the app's cap the app answers, in the shape the viewer reads.
    assert MAX_BODY_BYTES < _cap(body) <= 2 * MAX_BODY_BYTES
    # nginx itself adds a missing last slash, and would name the wrong port.
    assert "absolute_redirect off;" in body


def test_a_shared_relics_address_is_logged_nowhere_and_takes_no_body():
    from tests.test_web_auth_deployment import nginx_location_for

    for address in (f"/r/{'x' * 43}", f"/r/{'x' * 43}/document"):
        body = _directives(nginx_location_for(TEMPLATE.read_text(), address))
        assert "access_log off;" in body
        assert "error_log stderr crit;" in body
        assert "proxy_pass http://$upstream_web;" in body
        assert _cap(body) <= 1024


def _location_blocks(path: Path) -> dict[str, str]:
    text = _directives(path.read_text())
    if path == TEMPLATE:
        return _locations(text)
    # direct-http.conf's are nested in its server block.
    return {m.group(1): m.group(2)
            for m in re.finditer(r"^ *location\s+([^{]+?)\s*\{([^{}]*)", text, re.M)}


@pytest.mark.parametrize("name", [
    "istota.conf.template", "root-locations.conf", "root-locations-site.conf", "direct-http.conf",
    "listen-public.conf"])
def test_every_location_says_what_it_logs(name):
    blocks = _location_blocks(NGINX / name)
    assert blocks
    for location, body in blocks.items():
        if location == r"~ /\.":  # nested in the site's `location /`, which it inherits from
            continue
        logs = re.findall(r"access_log [^;]+;", body)
        assert logs in (["access_log off;"], [FULL_LOG]), f"{name}: {location} logs {logs}"


def test_a_request_with_no_location_is_logged_without_its_address():
    assert SERVER_LOG in _server_level(_template())
    assert SERVER_LOG in _directives((NGINX / "direct-http.conf").read_text()).split("location", 1)[0]

    found = re.search(r"log_format istota_no_address '([^']*)';", SCRIPT.read_text())
    assert found
    assert set(re.findall(r"\$\w+", found.group(1))) == {
        "$remote_addr", "$time_local", "$request_method", "$status"}


def test_the_robots_value_does_not_wait_for_the_location():
    """nginx warns about an unset variable with the whole request line."""
    assert "map $host $istota_robots {" in SCRIPT.read_text()
    assert "set $istota_robots" not in _template()


def test_only_direct_ingress_limits_an_address():
    """Behind a proxy or a tunnel every visitor has the same address."""
    limited = {path.name for path in NGINX.iterdir()
               if path.is_file() and re.search(r"^\s*limit_conn", path.read_text(), re.M)}
    assert limited == {"listen-direct.conf"}

    direct = _directives((NGINX / "listen-direct.conf").read_text())
    zone = re.search(r"limit_conn_zone \$binary_remote_addr zone=(\w+):", direct)
    limit = re.search(r"limit_conn (\w+) (\d+);", direct)
    assert zone and limit and zone.group(1) == limit.group(1)
    # A proxied HTTP/1.1 request takes two of a worker's 1024 connections, and
    # one browser may have 128 HTTP/2 streams open.
    assert 128 < int(limit.group(2)) * 2 <= 512
    assert "client_header_timeout 15s;" in direct and "client_body_timeout 30s;" in direct
