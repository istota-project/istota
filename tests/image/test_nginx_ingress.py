"""The compose nginx's configuration, rendered and checked by nginx itself.

`docker/nginx/istota-ingress.sh` renders the server blocks for the stack's
ingress mode (`INGRESS` in host.env) around the one location template, and the
stock nginx image runs it before nginx starts. Nothing in the tree ran `nginx
-t` against either nginx template before this (the Ansible one says so); a
default-suite test reading the text cannot see a directive nginx refuses, an
include that resolves to nothing, or a variable envsubst ate.

So each case here runs the shipped script in the shipped compose file's nginx
image, against the shipped `docker/nginx/` directory, and then `nginx -t`:
every ingress mode, each with and without a certificate where that changes what
is rendered, and each with the two `root.conf` variants a stack can carry (the
shipped one, and the full test tier's Nextcloud fixture). The refusals are
cases too: a mode the script will not render must stop the container, since
the image's entrypoint stops on a failed configuration script.

Image tier rather than smoke: it needs Docker and the nginx image, not a stack.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from testbed import certs

pytestmark = pytest.mark.image

REPO = Path(__file__).resolve().parents[2]
NGINX_DIR = REPO / "docker" / "nginx"
SCRIPT = NGINX_DIR / "istota-ingress.sh"
NEXTCLOUD_LOCATIONS = REPO / "testbed" / "compose" / "nextcloud-locations.conf"
DOMAIN = "istota.example.test"
PUBLIC = "istota.example.com"

ROOT_VARIANTS = {
    "shipped": None,
    "nextcloud-fixture": NEXTCLOUD_LOCATIONS,
}


def _nginx_image() -> str:
    compose = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
    return compose["services"]["nginx"]["image"]


@pytest.fixture(scope="module")
def nginx_image():
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    image = _nginx_image()
    pulled = subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True, text=True, timeout=60,
    )
    if pulled.returncode != 0:
        result = subprocess.run(["docker", "pull", image], capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            pytest.skip(f"could not pull {image}: {result.stderr[-400:]}")
    return image


@pytest.fixture(scope="module")
def cert_pair(tmp_path_factory) -> tuple[Path, Path]:
    crt, key = certs.generate_self_signed(tmp_path_factory.mktemp("cert"), sans=(DOMAIN,))
    return crt, key


def _cert_dir(tmp_path: Path, cert_pair, layout: str) -> Path:
    """A certificates directory the way the VM lays it out for each source."""
    root = tmp_path / "certs"
    target = root / "live" / DOMAIN if layout == "acme" else root
    target.mkdir(parents=True, exist_ok=True)
    if layout != "none":
        shutil.copy(cert_pair[0], target / "fullchain.pem")
        shutil.copy(cert_pair[1], target / "privkey.pem")
    return root


def _render(nginx_image, tmp_path, *, env: dict[str, str], cert_layout: str,
            cert_pair, root: Path | None) -> subprocess.CompletedProcess:
    argv = [
        "docker", "run", "--rm",
        "-v", f"{NGINX_DIR}:/etc/istota-nginx:ro",
        "-v", f"{SCRIPT}:/docker-entrypoint.d/15-istota-ingress.sh:ro",
        "-v", f"{_cert_dir(tmp_path, cert_pair, cert_layout)}:/etc/nginx/certs:ro",
    ]
    if root is not None:
        argv += ["-v", f"{root}:/etc/istota-testbed/root-locations.conf:ro",
                 "-e", "ISTOTA_NGINX_ROOT_LOCATIONS=/etc/istota-testbed/root-locations.conf"]
    for name, value in env.items():
        argv += ["-e", f"{name}={value}"]
    argv += [
        "--entrypoint", "sh", nginx_image, "-c",
        "/docker-entrypoint.d/15-istota-ingress.sh && nginx -t 2>&1 && "
        "echo '=== conf.d' && cat /etc/nginx/conf.d/default.conf && "
        "echo '=== root' && cat /etc/nginx/istota/root.conf",
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def _ok(result: subprocess.CompletedProcess) -> str:
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "test is successful" in result.stdout, result.stdout
    return result.stdout


#: (case id, environment, certificate layout, what the rendered conf.d must
#: carry, what it must not).
MODES = [
    ("local", {"INGRESS": "local", "DOMAIN": "localhost:8080"}, "none",
     ["listen 80 default_server;", "server_name localhost;", "set $forwarded_proto $scheme;"],
     ["ssl", "allow ", "listen 8080"]),
    ("local-with-a-public-name",
     {"INGRESS": "local", "DOMAIN": "localhost:8080", "ISTOTA_PUBLIC_HOSTNAME": PUBLIC}, "none",
     ["listen 80 default_server;", "server_name localhost;", "listen 8080 default_server;",
      "listen 8080;", f"server_name {PUBLIC};", "set $forwarded_proto https;"],
     ["ssl", "Strict-Transport-Security", "${"]),
    ("proxied-plain",
     {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5,192.168.10.0/24"},
     "none",
     ["listen 80 default_server;", "allow 10.0.0.5;", "allow 192.168.10.0/24;", "deny all;",
      "set $forwarded_proto $istota_upstream_proto;"],
     ["ssl_certificate", "listen 443"]),
    ("proxied-files",
     {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5",
      "TLS_CERT_SOURCE": "files"},
     "files",
     ["listen 443 ssl default_server;", "allow 10.0.0.5;", "deny all;"],
     ["listen 80 "]),
    ("proxied-self-signed",
     {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5",
      "TLS_CERT_SOURCE": "self-signed"},
     "files",
     ["listen 443 ssl default_server;", "allow 10.0.0.5;", "deny all;"],
     ["listen 80 "]),
    ("direct-acme-before-the-first-certificate",
     {"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "acme"}, "none",
     ["listen 80 default_server;", "/.well-known/acme-challenge/", "return 301 https://"],
     ["listen 443"]),
    ("direct-acme",
     {"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "acme"}, "acme",
     ["listen 80 default_server;", "listen 443 ssl default_server;", "http2 on;",
      'Strict-Transport-Security "max-age=31536000"', "set $forwarded_proto https;"],
     ["includeSubDomains", "preload"]),
    ("direct-files",
     {"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "files"}, "files",
     ["listen 443 ssl default_server;", "/.well-known/acme-challenge/"],
     []),
]


@pytest.mark.parametrize("root_variant", sorted(ROOT_VARIANTS))
@pytest.mark.parametrize(
    "case, env, cert_layout, present, absent", MODES, ids=[mode[0] for mode in MODES],
)
def test_every_mode_renders_a_configuration_nginx_accepts(
    nginx_image, cert_pair, tmp_path, case, env, cert_layout, present, absent, root_variant,
):
    output = _ok(_render(
        nginx_image, tmp_path, env=env, cert_layout=cert_layout, cert_pair=cert_pair,
        root=ROOT_VARIANTS[root_variant],
    ))
    conf = output.split("=== conf.d", 1)[1].split("=== root", 1)[0]
    # The directives, not the comments that explain them.
    conf = "\n".join(line for line in conf.splitlines() if not line.strip().startswith("#"))

    for text in present:
        assert text in conf, f"{case}: {text!r} missing from\n{conf}"
    for text in absent:
        assert text not in conf, f"{case}: {text!r} present in\n{conf}"


CONSOLE_LOCATION = "location = /istota/api/admin/browsers/console {"
CONSOLE_DIRECTIVES = [
    "proxy_pass http://$upstream_web;",
    "proxy_http_version 1.1;",
    "proxy_set_header Upgrade $http_upgrade;",
    "proxy_set_header Connection $connection_upgrade;",
    "proxy_set_header X-Forwarded-Proto $forwarded_proto;",
    "proxy_buffering off;",
    "proxy_read_timeout 3600s;",
]
#: The one mode whose rendered server does not serve the app: port 80 only,
#: answering the ACME challenge and redirecting everything else.
NO_APP_MODES = {"direct-acme-before-the-first-certificate"}


LONGEST_NAME = ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 57, "com"])


def test_the_longest_dns_name_is_served(nginx_image, tmp_path, cert_pair):
    """nginx's own table takes a name of about 45 characters and refuses to start with a
    longer one, which takes `localhost` down with it."""
    assert len(LONGEST_NAME) == 253
    _ok(_render(
        nginx_image, tmp_path, env={"INGRESS": "local", "ISTOTA_PUBLIC_HOSTNAME": LONGEST_NAME},
        cert_layout="none", cert_pair=cert_pair, root=ROOT_VARIANTS["shipped"],
    ))


def _effective_config(nginx_image, tmp_path, *, env, cert_layout, cert_pair) -> str:
    """`nginx -T`: every file nginx actually loaded, after the script rendered them."""
    argv = [
        "docker", "run", "--rm",
        "-v", f"{NGINX_DIR}:/etc/istota-nginx:ro",
        "-v", f"{SCRIPT}:/docker-entrypoint.d/15-istota-ingress.sh:ro",
        "-v", f"{_cert_dir(tmp_path, cert_pair, cert_layout)}:/etc/nginx/certs:ro",
    ]
    for name, value in env.items():
        argv += ["-e", f"{name}={value}"]
    argv += ["--entrypoint", "sh", nginx_image, "-c",
             "/docker-entrypoint.d/15-istota-ingress.sh >/dev/null && nginx -T 2>&1"]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    assert "test is successful" in result.stdout, result.stdout
    return result.stdout


def _block(config: str, opener: str) -> str:
    """The text of the block `opener` starts, up to its matching brace."""
    start = config.index(opener) + len(opener)
    depth = 1
    for index in range(start, len(config)):
        if config[index] == "{":
            depth += 1
        elif config[index] == "}":
            depth -= 1
            if depth == 0:
                return config[start:index]
    raise AssertionError(f"unterminated block after {opener!r}")


@pytest.mark.parametrize(
    "case, env, cert_layout", [mode[:3] for mode in MODES], ids=[mode[0] for mode in MODES],
)
def test_every_mode_relays_the_browser_console_as_a_websocket(
    nginx_image, cert_pair, tmp_path, case, env, cert_layout,
):
    """The admin browser console's exact-match location, as nginx loaded it."""
    config = _effective_config(nginx_image, tmp_path, env=env, cert_layout=cert_layout,
                               cert_pair=cert_pair)
    directives = "\n".join(line for line in config.splitlines() if not line.strip().startswith("#"))

    if case in NO_APP_MODES:
        assert CONSOLE_LOCATION not in directives, f"{case}: served before the certificate"
        return
    assert directives.count(CONSOLE_LOCATION) == 1, f"{case}: no single console location"
    block = _block(directives, CONSOLE_LOCATION)
    for directive in CONSOLE_DIRECTIVES:
        assert directive in block, f"{case}: {directive!r} missing from\n{block}"
    # The upgrade header's value comes from the map istota-ingress.sh writes.
    assert "map $http_upgrade $connection_upgrade" in directives, case


#: The key exchange groups tls.conf pins, in preference order: the hybrid
#: ML-KEM group first, then the classical ones for clients without it.
KEY_EXCHANGE_GROUPS = "X25519MLKEM768:X25519:prime256v1:secp384r1"


def _tls_conf_override() -> list[str]:
    """A tls.conf bound over the shipped one, for the negative control only.

    `scripts/test-image-negative-control.sh tls-groups` sets it to a copy whose
    groups are classical, and the handshake tests below must then go red.
    """
    override = os.environ.get("ISTOTA_TEST_NGINX_TLS_CONF")
    if not override:
        return []
    return ["-v", f"{Path(override).resolve()}:/etc/istota-nginx/tls.conf:ro"]


def _direct_tls_argv(nginx_image, cert_pair, tmp_path, script: str) -> list[str]:
    """`docker run` of the direct mode with a certificate, running `script`."""
    return [
        "docker", "run", "--rm",
        "-v", f"{NGINX_DIR}:/etc/istota-nginx:ro",
        *_tls_conf_override(),
        "-v", f"{SCRIPT}:/docker-entrypoint.d/15-istota-ingress.sh:ro",
        "-v", f"{_cert_dir(tmp_path, cert_pair, 'files')}:/etc/nginx/certs:ro",
        "-e", "INGRESS=direct", "-e", f"DOMAIN={DOMAIN}", "-e", "TLS_CERT_SOURCE=files",
        "--entrypoint", "sh", nginx_image, "-c", script,
    ]


def _rendered_tls_conf(nginx_image, cert_pair, tmp_path) -> str:
    result = subprocess.run(
        _direct_tls_argv(
            nginx_image, cert_pair, tmp_path,
            "/docker-entrypoint.d/15-istota-ingress.sh >/dev/null && cat /etc/nginx/istota/tls.conf",
        ),
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return "\n".join(line for line in result.stdout.splitlines() if not line.strip().startswith("#"))


def test_the_tls_floor_is_tls_1_2(nginx_image, cert_pair, tmp_path):
    conf = _rendered_tls_conf(nginx_image, cert_pair, tmp_path)

    assert "ssl_protocols TLSv1.2 TLSv1.3;" in conf
    assert "ssl_certificate /etc/nginx/certs/fullchain.pem;" in conf


def test_the_key_exchange_groups_are_pinned(nginx_image, cert_pair, tmp_path):
    # Pinned rather than left to OpenSSL's default, so a base image that drops
    # or reorders the hybrid group fails here instead of downgrading quietly.
    conf = _rendered_tls_conf(nginx_image, cert_pair, tmp_path)

    assert f"ssl_ecdh_curve {KEY_EXCHANGE_GROUPS};" in conf


#: What each client offers, as curl arguments, and the group the handshake
#: must settle on. The image's curl links the same OpenSSL 3.5 as its nginx,
#: and its verbose line names the negotiated group.
OFFERS = {
    "default": ([], "X25519MLKEM768"),
    "hybrid-only": (["--curves", "X25519MLKEM768"], "X25519MLKEM768"),
    "x25519-only": (["--curves", "X25519"], "x25519"),
    # OpenSSL's name for the group tls.conf calls prime256v1.
    "p256-tls12": (["--curves", "P-256", "--tls-max", "1.2"], "secp256r1"),
}


@pytest.fixture(scope="module")
def handshakes(nginx_image, cert_pair, tmp_path_factory) -> dict[str, tuple[int, str | None, str]]:
    """One running nginx, one curl per offer: `{offer: (exit, group, output)}`.

    The client is the nginx image's own curl, so the tier pulls nothing more.
    `nginx` returns once its listening sockets are bound, so no wait is needed.
    """
    lines = ["/docker-entrypoint.d/15-istota-ingress.sh >/dev/null || exit 90",
             "nginx -e stderr 2>/dev/null || exit 91"]
    for name, (args, _expected) in OFFERS.items():
        lines.append(f"echo '=== {name}'")
        lines.append(
            "curl -sSkv --max-time 10 " + " ".join(args)
            + f" --resolve {DOMAIN}:443:127.0.0.1 -o /dev/null https://{DOMAIN}/ 2>&1"
        )
        lines.append("echo \"=== exit $?\"")
    result = subprocess.run(
        _direct_tls_argv(nginx_image, cert_pair, tmp_path_factory.mktemp("tls"), "\n".join(lines)),
        capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"

    found: dict[str, tuple[int, str | None, str]] = {}
    sections = re.finditer(r"^=== (\S+)\n(.*?)^=== exit (\d+)$", result.stdout, re.S | re.M)
    for match in sections:
        name, body, status = match.group(1), match.group(2), int(match.group(3))
        group = None
        for line in body.splitlines():
            # "* SSL connection using TLSv1.3 / TLS_AES_256_GCM_SHA384 / X25519MLKEM768 / id-ecPublicKey"
            if "SSL connection using" in line:
                group = line.split(" / ")[2].strip()
        found[name] = (status, group, body)
    assert set(found) == set(OFFERS), result.stdout
    return found


def test_a_client_offering_only_the_hybrid_group_is_served_with_it(handshakes):
    status, group, output = handshakes["hybrid-only"]

    assert status == 0, output
    assert group == "X25519MLKEM768", output


def test_a_default_client_negotiates_the_hybrid_group(handshakes):
    status, group, output = handshakes["default"]

    assert status == 0, output
    assert group == "X25519MLKEM768", output


@pytest.mark.parametrize("offer", ["x25519-only", "p256-tls12"])
def test_a_classical_client_is_still_served(handshakes, offer):
    status, group, output = handshakes[offer]

    assert status == 0, output
    assert group == OFFERS[offer][1], output


#: The oldest nginx the pin may name on each release line still supported.
NGINX_FLOORS = {(1, 30): (1, 30, 9), (1, 31): (1, 31, 11)}


def test_the_pinned_nginx_is_at_or_over_the_floor(nginx_image):
    result = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "nginx", nginx_image, "-v"],
        capture_output=True, text=True, timeout=60,
    )
    found = re.search(r"nginx/(\d+)\.(\d+)\.(\d+)", result.stderr + result.stdout)
    assert found, result.stderr
    version = tuple(int(part) for part in found.groups())

    assert version >= NGINX_FLOORS.get(version[:2], max(NGINX_FLOORS.values())), version


#: One request per mode that serves the app: (environment, certificate layout,
#: URL, the HTTP version curl must report). `/` is a `return`, which nginx
#: answers before it reads the allow list; the refusal has a test of its own.
REQUESTS = {
    "local": ({"INGRESS": "local", "DOMAIN": DOMAIN}, "none", f"http://{DOMAIN}/", "1.1"),
    "proxied-plain": (
        {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "127.0.0.1"},
        "none", f"http://{DOMAIN}/", "1.1"),
    "proxied-tls": (
        {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "127.0.0.1",
         "TLS_CERT_SOURCE": "files"},
        "files", f"https://{DOMAIN}/", "1.1"),
    "direct": (
        {"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "files"},
        "files", f"https://{DOMAIN}/", "2"),
}


def _request(nginx_image, cert_pair, tmp_path, env, cert_layout, url) -> list[str]:
    """`[status, HTTP version, redirect target]` of one GET from inside the container."""
    argv = [
        "docker", "run", "--rm",
        "-v", f"{NGINX_DIR}:/etc/istota-nginx:ro",
        "-v", f"{SCRIPT}:/docker-entrypoint.d/15-istota-ingress.sh:ro",
        "-v", f"{_cert_dir(tmp_path, cert_pair, cert_layout)}:/etc/nginx/certs:ro",
    ]
    for name, value in env.items():
        argv += ["-e", f"{name}={value}"]
    argv += [
        "--entrypoint", "sh", nginx_image, "-c",
        "/docker-entrypoint.d/15-istota-ingress.sh >/dev/null && "
        # Its access log is the container's stdout, where curl's line is read.
        "nginx -e stderr >/dev/null 2>&1 && "
        f"curl -sSk --max-time 10 --resolve {DOMAIN}:80:127.0.0.1 --resolve {DOMAIN}:443:127.0.0.1 "
        f"-o /dev/null -w '%{{http_code}} %{{http_version}} %{{redirect_url}}' {url}",
    ]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, f"exit {result.returncode}\n{result.stdout}\n{result.stderr}"
    return result.stdout.split()


@pytest.mark.parametrize("mode", sorted(REQUESTS))
def test_every_mode_answers_a_request(nginx_image, cert_pair, tmp_path, mode):
    env, cert_layout, url, http_version = REQUESTS[mode]

    status, version, target = _request(nginx_image, cert_pair, tmp_path, env, cert_layout, url)

    assert (status, version) == ("302", http_version)
    assert target.endswith("/istota/")


def test_proxied_refuses_an_address_outside_the_allow_list(nginx_image, cert_pair, tmp_path):
    env = {"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5"}

    answer = _request(nginx_image, cert_pair, tmp_path, env, "none", f"http://{DOMAIN}/istota/")

    assert answer[0] == "403"


def test_the_fixture_root_serves_nextcloud_and_the_shipped_one_does_not(
    nginx_image, cert_pair, tmp_path,
):
    env = {"INGRESS": "local", "DOMAIN": "localhost"}
    shipped = _ok(_render(nginx_image, tmp_path, env=env, cert_layout="none",
                          cert_pair=cert_pair, root=None))
    fixture = _ok(_render(nginx_image, tmp_path, env=env, cert_layout="none",
                          cert_pair=cert_pair, root=NEXTCLOUD_LOCATIONS))

    assert "nextcloud" not in shipped.split("=== root", 1)[1]
    assert "return 404;" in shipped.split("=== root", 1)[1]
    assert "nextcloud:80" in fixture.split("=== root", 1)[1]


@pytest.mark.parametrize(
    "env, cert_layout, says",
    [
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN}, "none", "needs UPSTREAM_PROXY"),
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "0.0.0.0/0"}, "none",
         "allows every address"),
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5; allow all"},
         "none", "is not an address"),
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5",
          "TLS_CERT_SOURCE": "acme"}, "acme", "files or none"),
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5",
          "TLS_CERT_SOURCE": "files"}, "none", "no fullchain.pem"),
        ({"INGRESS": "direct", "DOMAIN": DOMAIN}, "none", "needs TLS_CERT_SOURCE"),
        ({"INGRESS": "local", "DOMAIN": "bad;name"}, "none", "is not a hostname"),
        ({"INGRESS": "sideways"}, "none", "is not one of"),
        ({"INGRESS": "local", "ISTOTA_PUBLIC_HOSTNAME": "bad;name"}, "none", "is not a hostname"),
        ({"INGRESS": "proxied", "DOMAIN": DOMAIN, "UPSTREAM_PROXY": "10.0.0.5",
          "ISTOTA_PUBLIC_HOSTNAME": PUBLIC}, "none", "is for INGRESS=local"),
        ({"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "acme",
          "ISTOTA_PUBLIC_HOSTNAME": PUBLIC}, "acme", "is for INGRESS=local"),
        ({"INGRESS": "direct", "DOMAIN": DOMAIN, "TLS_CERT_SOURCE": "self-signed"}, "files",
         "only behind a reverse proxy"),
    ],
    ids=["proxied-no-upstream", "proxied-everyone", "proxied-injection", "proxied-acme",
         "proxied-files-missing", "direct-no-source", "bad-domain", "unknown-mode",
         "bad-public-name", "proxied-with-a-public-name", "direct-with-a-public-name", "direct-self-signed"],
)
def test_a_mode_it_will_not_render_stops_the_container(
    nginx_image, cert_pair, tmp_path, env, cert_layout, says,
):
    result = _render(nginx_image, tmp_path, env=env, cert_layout=cert_layout,
                     cert_pair=cert_pair, root=None)

    assert result.returncode != 0, result.stdout
    assert says in result.stderr, result.stderr
    assert "test is successful" not in result.stdout
