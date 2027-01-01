"""The shipped browser image: its card fill contract and document render,
exercised by real Chromium, and its split into a base stage and a Chrome layer."""

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager
from itertools import groupby
from pathlib import Path

import pytest
from PIL import Image

from .conftest import (
    REPO, BuiltImage, _require_no_xdist, _tag_for, assert_ok, build_image, images,
    require_docker, run_in,
)

pytestmark = pytest.mark.image


@pytest.fixture(scope="session")
def browser_image(pytestconfig, platform):
    _require_no_xdist(pytestconfig)
    dockerfile = REPO / "docker" / "browser" / "Dockerfile"
    tag = os.environ.get("ISTOTA_BROWSER_IMAGE_TAG")
    if tag:
        require_docker()
        return BuiltImage(tag, dockerfile, platform)
    # Native by default, like the other images: the Dockerfile installs Chrome
    # for `dpkg --print-architecture`, and the Mac app ships the arm64 build.
    return build_image(dockerfile, dockerfile.parent,
                       platform=platform, prefix="browser")


@pytest.fixture(scope="session")
def render_bundles():
    """The built render bundles (`web/build-render`), as the istota image ships them.

    `ISTOTA_RENDER_BUNDLE_DIR` names a prebuilt directory instead, which is how
    the negative control hands over a bundle with its renderer unregistered.
    """
    override = os.environ.get("ISTOTA_RENDER_BUNDLE_DIR")
    if override:
        bundles = Path(override)
    else:
        if shutil.which("npm") is None:
            pytest.fail("npm is needed to build the render bundles", pytrace=False)
        result = subprocess.run(["npm", "--prefix", str(REPO / "web"), "run", "build:render"],
                                capture_output=True, text=True, timeout=900)
        assert result.returncode == 0, (result.stdout + result.stderr)[-4000:]
        bundles = REPO / "web" / "build-render"
    assert (bundles / "share-map.html").is_file(), f"no share-map bundle in {bundles}"
    return bundles


def test_document_render_draws_the_share_map_bundle(browser_image, render_bundles, tmp_path):
    """The real bundle sent as a document, the real MapLibre, the real guard: a 640 x 360 map."""
    out = tmp_path / "out"
    out.mkdir()
    out.chmod(0o777)
    script = Path(__file__).with_name("document_render_run.py").read_text()
    result = run_in(browser_image, ["-c", script], entrypoint="python", timeout=600,
                    volumes=[(render_bundles, "/bundle", "ro"), (out, "/out", "rw")])
    report = json.loads(assert_ok(result, "document render").strip().splitlines()[-1])

    assert report["drawn"] == [None, None], report
    assert report["blocked"] == "destination_blocked", report
    with Image.open(out / "map.png") as picture:
        assert picture.size == (640, 360)
        pixels = picture.convert("RGB").getcolors(maxcolors=640 * 360)
    tile = (214, 96, 40)
    tiled = sum(count for count, color in pixels
                if all(abs(a - b) <= 3 for a, b in zip(color, tile)))
    # Tiles cover most of the frame; the pin, the accuracy circle and the
    # footer's text are what make it more than one flat colour.
    assert tiled > 0.3 * 640 * 360, tiled
    assert len(pixels) > 50, len(pixels)


def test_a_pdf_in_chromes_viewer_is_read_as_text(browser_image):
    """#850: real Chrome's PDF viewer is seen, and the child's limits hold on Linux.

    Negative control: `PDF_TEXT_CONTROL=html` serves the PDF route as HTML,
    which turns the `pdf_probe` assertion red.
    """
    script = Path(__file__).with_name("pdf_text_run.py").read_text()
    control = os.environ.get("PDF_TEXT_CONTROL", "")
    result = run_in(browser_image, ["-c", script], entrypoint="python", timeout=300,
                    env={"PDF_TEXT_CONTROL": control} if control else None)
    report = json.loads(assert_ok(result, "pdf text").strip().splitlines()[-1])

    assert report["html_probe"] is None, report
    assert report["pdf_probe"] == "https://docs.example/programme.pdf", report
    assert report["read"] == "PdfText", report
    assert "Programme deadline 30 June" in report["text"], report
    assert report["cookie"] == "sid=tab-cookie", report
    assert "Locked for editing only" in report["locked"], report
    assert report["bomb"]["ok"] is False, report
    assert report["bomb"]["error"] in ("pdf_too_complex", "pdf_unreadable"), report
    assert report["unbombed"]["ok"] is True, report
    assert "Padded but readable" in report["unbombed"]["text"], report


def test_chrome_reports_the_documents_own_http_status(browser_image):
    """#1421: a refusal is known by its status, after a redirect, a push and a Back too."""
    script = Path(__file__).with_name("page_signals_run.py").read_text()
    result = run_in(browser_image, ["-c", script], entrypoint="python", timeout=300)
    report = json.loads(assert_ok(result, "page signals").strip().splitlines()[-1])

    assert report == {
        "blank": [None, False], "ok": [200, False], "blocked": [403, True], "moved": [403, True],
        "long": [403, False], "svg": [403, False], "missing": [404, False],
        "in_page": [200, False], "back": [403, True],
    }


def test_chrome_reaches_nothing_private_through_the_egress_proxy(browser_image):
    """#884: direct, redirected, subresource, WebSocket and WebRTC, on real Chrome, in
    the profile's kind of context and in one whose proxy is an exit's listener.

    The unguarded arm is the control, run in the same container: it must reach
    the same listeners, and the granted name proves the guarded path carries
    traffic, so a Chrome that merely failed to start cannot pass. An exit's
    listener has no grants, so there the granted name gets no request either.
    """
    script = Path(__file__).with_name("egress_guard_run.py").read_text()
    result = run_in(browser_image, ["-c", script], entrypoint="python", timeout=300)
    report = json.loads(assert_ok(result, "egress guard").strip().splitlines()[-1])

    unguarded, guarded = report["unguarded"], report["guarded"]
    for path in ("/direct", "/loopback", "/localhost", "/redirected",
                 "/subresource-private", "/subresource-loopback", "/fetch", "/websocket"):
        assert path in unguarded["hits"], report
    assert unguarded["udp"] > 0, report
    assert unguarded["quic"] > 0, report

    # Chrome asks the granted host for its favicon too.
    assert set(guarded["hits"]) - {"/favicon.ico"} == {"/granted"}, report
    assert guarded["udp"] == 0, report
    assert guarded["quic"] == 0, report
    assert guarded["visits"]["granted"] == "loaded", report
    assert "ERR_TUNNEL_CONNECTION_FAILED" in guarded["visits"]["https_refused"], report

    through_exit = report["through_exit"]
    assert (through_exit["hits"], through_exit["udp"], through_exit["quic"]) == ([], 0, 0), report
    assert "ERR_TUNNEL_CONNECTION_FAILED" in through_exit["visits"]["https_refused"], report


# --- the console socket -------------------------------------------------------
#
# The web container's console relay reaches each live instance's x11vnc
# through a Unix socket in the `browser-console` volume. A named volume, as
# compose mounts it, not a host bind: a socket on a Docker Desktop bind is not
# the shipped shape. The probe runs as uid and gid 10001 with no supplementary
# groups, which is what `istota-drop` makes the web process.

CONSOLE_DIR = "/run/istota-browser-console"
CONSOLE_USER = "console-check"

CONSOLE_PROBE = r"""
import json, os, socket, stat, sys
directory, name = sys.argv[1], sys.argv[2]
path = os.path.join(directory, name)
out = {}
try:
    os.listdir(directory)
    out["listdir"] = "allowed"
except OSError as exc:
    out["listdir"] = type(exc).__name__
try:
    st = os.lstat(path)
    out["mode"] = oct(stat.S_IMODE(st.st_mode))
    out["gid"] = st.st_gid
    out["socket"] = stat.S_ISSOCK(st.st_mode)
except OSError as exc:
    out["lstat"] = type(exc).__name__
conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
conn.settimeout(10)
try:
    conn.connect(path)
    out["banner"] = conn.recv(12).decode("ascii", "replace")
except OSError as exc:
    out["connect"] = type(exc).__name__
finally:
    conn.close()
print("PROBE=" + json.dumps(out))
"""


#: What the compose stack's secret file carries, passed as the variable the
#: entrypoint falls back to, since these containers run with no compose file.
API_TOKEN = "image-tier-browser-token"
API_AUTH = f"Authorization: Bearer {API_TOKEN}"


#: The compose file's `security_opt` for this service. Chrome's sandbox needs the
#: seccomp grant, so a container started without it cannot launch Chrome.
RUN_CONTRACT = [
    "--security-opt", f"seccomp={REPO / 'docker' / 'istota' / 'seccomp-istota.json'}",
    "--security-opt", "no-new-privileges:true",
]


def _docker(*argv: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *argv], capture_output=True, text=True, timeout=timeout)


def test_the_web_uid_reads_x11vnc_through_the_console_socket(browser_image):
    """The entrypoint's directory, x11vnc's `-unixsock` and the pool's chmod, together.

    Negative control: `scripts/test-image-negative-control.sh browser-console`
    runs this against `docker/test/Dockerfile.browser-no-console-socket`, the
    image with the `-unixsock` argument removed, and requires it red.
    """
    from istota.lib.browser_console import console_socket_name

    volume = f"istota-test-console-{uuid.uuid4().hex[:10]}"
    platform = ["--platform", browser_image.platform] if browser_image.platform else []
    assert _docker("volume", "create", volume).returncode == 0
    started = _docker(
        "run", "-d", "--rm", "--init", "--shm-size", "1g", *platform, *RUN_CONTRACT,
        "-e", f"ISTOTA_BROWSER_API_TOKEN={API_TOKEN}",
        "-v", f"{volume}:{CONSOLE_DIR}", browser_image.tag,
    )
    try:
        assert started.returncode == 0, started.stderr
        container = started.stdout.strip()

        deadline = time.monotonic() + 180
        live = None
        while time.monotonic() < deadline:
            live = _docker("exec", container, "curl", "-sf", "http://localhost:9224/live", timeout=30)
            if live.returncode == 0:
                break
            time.sleep(2)
        assert live is not None and live.returncode == 0, _docker("logs", container).stderr[-3000:]

        # Any page request starts the user's instance; the page itself is not the point.
        browsed = _docker(
            "exec", container, "curl", "-s", "-X", "POST", "http://localhost:9223/browse",
            "-H", "Content-Type: application/json", "-H", f"X-Istota-User: {CONSOLE_USER}",
            "-H", API_AUTH,
            "-d", json.dumps({"url": "http://localhost:9224/live", "timeout": 60}),
            timeout=300,
        )
        listed = _docker("exec", container, "curl", "-sf", "-H", API_AUTH, "http://localhost:9223/instances")
        users = [row.get("user") for row in json.loads(listed.stdout or "{}").get("instances", [])]
        assert CONSOLE_USER in users, (
            f"no live instance for {CONSOLE_USER}: {listed.stdout}\nbrowse: {browsed.stdout[-2000:]}"
            f"\n{_docker('logs', container).stderr[-3000:]}"
        )

        probed = _docker(
            "run", "--rm", *platform, "--user", "10001:10001",
            "-v", f"{volume}:{CONSOLE_DIR}", "--entrypoint", "python", browser_image.tag,
            "-c", CONSOLE_PROBE, CONSOLE_DIR, console_socket_name(CONSOLE_USER),
            timeout=180,
        )
        line = next((row for row in probed.stdout.splitlines() if row.startswith("PROBE=")), "")
        assert line, f"exit {probed.returncode}\n{probed.stdout}\n{probed.stderr}"
        report = json.loads(line[len("PROBE="):])

        assert report.get("banner", "").startswith("RFB 003.0"), report
        assert report["socket"] is True, report
        assert report["mode"] == "0o660", report
        assert report["gid"] == 10001, report
        assert report["listdir"] == "PermissionError", report
    finally:
        if started.returncode == 0:
            _docker("rm", "-f", started.stdout.strip())
        _docker("volume", "rm", "-f", volume)


# --- what Chrome's user can reach (#902) ---------------------------------------
#
# As compose runs it: the run contract, and the token in a file only uid 10001
# may read, which a bind from Docker Desktop cannot show, so in a volume. The
# probe runs as the browser user. Root in `docker exec` has no CAP_SYS_PTRACE
# and reads no environ, which is how an earlier check here was vacuous.

SECRETS_DIR = "/run/secrets"


def _wait_live(container: str) -> None:
    deadline = time.monotonic() + 180
    live = None
    while time.monotonic() < deadline:
        live = _docker("exec", container, "curl", "-sf", "http://localhost:9224/live", timeout=30)
        if live.returncode == 0:
            return
        time.sleep(2)
    assert live is not None and live.returncode == 0, _docker("logs", container).stderr[-3000:]


@pytest.fixture(scope="session")
def native_browser_image(pytestconfig):
    """Always native, whatever `--platform` asks of `browser_image`: emulation has
    no say in what a sandbox can do."""
    _require_no_xdist(pytestconfig)
    dockerfile = REPO / "docker" / "browser" / "Dockerfile"
    tag = os.environ.get("ISTOTA_BROWSER_NATIVE_IMAGE_TAG")
    if tag:
        require_docker()
        return BuiltImage(tag, dockerfile, "")
    return build_image(dockerfile, dockerfile.parent, prefix="browser-native")


@contextmanager
def _browser_service(image: str, env: dict[str, str] | None = None, vnc_password: str = "",
                     run_args: tuple[str, ...] = ()):
    """``vnc_password`` goes in the secret file the stack generates (#1245)."""
    volume = f"istota-test-browser-secret-{uuid.uuid4().hex[:10]}"
    env_flags = [flag for name, value in (env or {}).items() for flag in ("-e", f"{name}={value}")]
    files = {"istota_browser_api_token": API_TOKEN}
    if vnc_password:
        files["istota_browser_vnc_password"] = vnc_password
    seed = " && ".join(
        f"printf %s {value} > {SECRETS_DIR}/{name} && chown 10001:10001 {SECRETS_DIR}/{name}"
        f" && chmod 0400 {SECRETS_DIR}/{name}"
        for name, value in files.items()
    )
    assert _docker("volume", "create", volume).returncode == 0
    seeded = _docker(
        "run", "--rm", "--entrypoint", "sh", "-v", f"{volume}:{SECRETS_DIR}", image,
        "-c", seed, timeout=120,
    )
    assert seeded.returncode == 0, seeded.stderr
    started = _docker(
        "run", "-d", "--init", "--shm-size", "1g", *RUN_CONTRACT, *run_args, *env_flags,
        "-v", f"{volume}:{SECRETS_DIR}:ro", image,
    )
    try:
        assert started.returncode == 0, started.stderr
        container = started.stdout.strip()
        _wait_live(container)
        yield container
    finally:
        if started.returncode == 0:
            _docker("rm", "-f", started.stdout.strip())
        _docker("volume", "rm", "-f", volume)


def _browse(container: str, user: str) -> None:
    browsed = _docker(
        "exec", container, "curl", "-s", "-X", "POST", "http://localhost:9223/browse",
        "-H", "Content-Type: application/json", "-H", f"X-Istota-User: {user}", "-H", API_AUTH,
        "-d", json.dumps({"url": "http://localhost:9224/live", "timeout": 60}),
        timeout=300,
    )
    listed = _docker("exec", container, "curl", "-sf", "-H", API_AUTH, "http://localhost:9223/instances")
    users = [row.get("user") for row in json.loads(listed.stdout or "{}").get("instances", [])]
    assert user in users, (
        f"Chrome did not start for {user}: {browsed.stdout[-1000:]}\n{_docker('logs', container).stderr[-3000:]}")


def _probe(container: str) -> dict:
    script = Path(__file__).with_name("browser_uid_probe.py").read_text()
    result = subprocess.run(
        ["docker", "exec", "-i", "-u", "browser", container, "python", "-"],
        input=script, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_a_page_that_did_not_load_says_why(native_browser_image):
    """#1440: what real Chrome reports for each way a host can fail, through the
    service's own proxy and API. The hosts are the container's own, and its
    resolver is an address nothing answers on, so no lookup leaves it."""
    names = "refused.internal,slow.internal,site.internal"
    refused, slow = "https://refused.internal:18090", "https://slow.internal:18091"
    tunnel = "ERR_TUNNEL_CONNECTION_FAILED"
    script = Path(__file__).with_name("navigation_failure_servers.py").read_text()
    own = "istota.internal"
    with _browser_service(native_browser_image.tag, {"BROWSER_PRIVATE_HOSTS": f"{names},{own}", "BROWSER_OWN_HOSTS": own},
                          run_args=("--dns", "127.0.0.1")) as container:
        servers = subprocess.Popen(["docker", "exec", container, "python", "-u", "-c", script],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            assert servers.stdout.readline().strip() == "ready"

            def browse(url, **more):
                done = _docker(
                    "exec", container, "curl", "-s", "-X", "POST", "http://localhost:9223/browse",
                    "-H", "Content-Type: application/json", "-H", "X-Istota-User: failure-witness",
                    "-H", API_AUTH, "-d", json.dumps({"url": url, "timeout": 30, **more}), timeout=240,
                )
                return json.loads(done.stdout)

            for url, failed_url, reason, net_error, http_status in [
                ("https://gone.internal/", None, "dns_failure", tunnel, None),
                # On plain http the proxy's answer reaches Chrome, as an empty 502.
                ("http://gone.internal/a?token=hunter2", None, "dns_failure", "ERR_HTTP_RESPONSE_CODE_FAILURE", None),
                (f"{refused}/", None, "connection_refused", tunnel, None),
                (f"{slow}/", None, "connect_timeout", tunnel, None),
                ("https://site.internal:18443/407", None, "http_error", "ERR_UNEXPECTED_PROXY_AUTH", 407),
                ("http://site.internal:18080/407", None, "http_error", "ERR_HTTP_RESPONSE_CODE_FAILURE", 407),
                ("https://site.internal:18443/407-asking", None, "http_error", "ERR_UNEXPECTED_PROXY_AUTH", 407),
                ("http://site.internal:18080/407-asking", None, "http_error", "ERR_INVALID_AUTH_CREDENTIALS", 407),
                ("https://site.internal:18443/moved", f"{refused}/next", "connection_refused", tunnel, None),
                ("https://site.internal:18443/script-moved", f"{refused}/next", "connection_refused", tunnel, None),
            ]:
                answer = browse(url)
                assert answer.pop("user_scope") == "failure-witness", answer
                expected = {
                    "status": "error", "error": "navigation_failed", "reason": reason, "requested": url,
                    "landed": "chrome-error://chromewebdata/", "url": failed_url or url, "net_error": net_error,
                }
                if http_status is not None:
                    expected["http_status"] = http_status
                assert answer == expected

            # The install's own name, granted here too: refused before a lookup, on any port.
            tunnelled = browse(f"https://{own}:8443/")
            assert (tunnelled["error"], tunnelled["reason"]) == ("navigation_failed", "own_address_refused"), tunnelled
            plain = browse(f"http://{own}/istota/")
            assert (plain["error"], plain["url"]) == ("own_address_refused", f"http://{own}/istota/"), plain

            # It loaded, and the address its script moved to fails while it is being read.
            late = browse("https://site.internal:18443/script-moved-slow", wait_for="#never")
            assert (late["error"], late["reason"]) == ("navigation_failed", "unknown"), late

            # A frame that cannot load is not the page's failure, and the site works.
            framed = browse("https://site.internal:18443/frame")
            assert (framed["status"], framed["text"]) == ("ok", "Page behind a frame"), framed

            logs = _docker("logs", container)
            log = logs.stdout + logs.stderr
        finally:
            servers.kill()
            servers.wait(10)
    for line in ("CONNECT gone.internal:443: dns_failure", "GET gone.internal:80: dns_failure",
                 "CONNECT refused.internal:18090: connection_refused",
                 "CONNECT slow.internal:18091: connect_timeout"):
        assert f"egress_proxy failed {line}" in log, log[-3000:]
    assert not [line for line in log.splitlines() if "egress_proxy" in line and "hunter2" in line]
    assert f"egress_proxy refused CONNECT {own}:8443, which is istota's own address" in log, log[-3000:]
    # None of these is worth waiting out twice.
    assert "Navigation failed on attempt 1" in log
    assert "Navigation failed on attempt 2" not in log


DEAD_RELAY, LIVE_RELAY, OTHER_RELAY = "pl-waw-wg-101", "pl-waw-wg-102", "se-mma-wg-101"
LATER_RELAY = "pl-waw-wg-103"  # live too, and after LIVE_RELAY by name
EXIT_ADDRESSES = {
    "vpn": "127.0.0.1", "exit.example": "93.184.216.34", "plain.example": "93.184.216.35",
    "dead.example": "93.184.216.36", "script.example": "93.184.216.37", "worker.example": "93.184.216.38",
    "socket.example": "93.184.216.39", "challenges.cloudflare.com": "93.184.216.40",
    # Chrome leaves names under no public suffix as they are, `.example` too.
    "http.example.com": "93.184.216.41", "both.example.com": "93.184.216.42",
    "pl-waw-wg-socks5-101.relays.mullvad.net": "10.124.0.101",
    "pl-waw-wg-socks5-102.relays.mullvad.net": "10.124.0.102",
    "se-mma-wg-socks5-101.relays.mullvad.net": "10.124.0.103",
    "pl-waw-wg-socks5-103.relays.mullvad.net": "10.124.0.104",
}


@contextmanager
def _exits_service(image: str, exits: str, env: dict[str, str] | None = None, run_args: tuple[str, ...] = ()):
    """The service with `VPN_EXITS`, beside a stand-in for gluetun, its relays and the sites.

    Yields ``(ask, container, asked)``: a POST to the API, answering its headers and
    body, and the list what the stand-in was asked for is in once the block ends.
    """
    hosts = [flag for name, address in EXIT_ADDRESSES.items() for flag in ("--add-host", f"{name}:{address}")]
    script = Path(__file__).with_name("vpn_exit_servers.py").read_text()
    env = {"VPN_HOSTS": "exit.example,plain.example,dead.example", "VPN_EXITS": exits, **(env or {})}
    asked = []
    with _browser_service(image, env, run_args=("--dns", "127.0.0.1", *hosts, *run_args)) as container:
        servers = subprocess.Popen(["docker", "exec", container, "python", "-u", "-c", script],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        def ask(verb, url, **more):
            done = subprocess.run(
                ["docker", "exec", container, "curl", "-s", "-i", "-X", "POST", f"http://localhost:9223/{verb}",
                 "-H", "Content-Type: application/json", "-H", "X-Istota-User: exit-witness",
                 "-H", API_AUTH, "-d", json.dumps({"url": url, "timeout": 30, **more})],
                capture_output=True, timeout=240)
            head, _, body = done.stdout.partition(b"\r\n\r\n")
            headers = dict(line.split(": ", 1) for line in head.decode().split("\r\n")[1:])
            return headers, json.loads(body) if headers["Content-Type"] == "application/json" else body

        try:
            ready = servers.stdout.readline().strip()
            assert ready == "ready", ready + servers.stdout.read()
            yield ask, container, asked
        finally:
            servers.kill()
            asked.extend(servers.communicate(timeout=10)[0].splitlines())


def _container_log(container: str) -> str:
    logs = _docker("logs", container)
    return logs.stdout + logs.stderr


def test_a_host_with_an_exit_of_its_own_is_read_by_its_relay(native_browser_image):
    """`VPN_EXITS` as compose passes it, through the service's own proxy, API and
    PDF reader, to a stand-in for gluetun and a relay in the same container.

    Negative control: `VPN_EXIT_CONTROL=empty` starts it with no exits. Every
    site is then read by the default exit, and the first assertion goes red.
    """
    exits = json.dumps({
        "exits": {"warsaw": [DEAD_RELAY, LIVE_RELAY], "malmo": [OTHER_RELAY]},
        "hosts": {"exit.example": "warsaw", "dead.example": "malmo"},
    })
    if os.environ.get("VPN_EXIT_CONTROL") == "empty":
        exits = ""
    with _exits_service(native_browser_image.tag, exits) as (ask, container, asked):
        _, by_exit = ask("browse", "https://exit.example/")
        assert by_exit.get("text") == "exit.example read by the relay", by_exit
        _, by_default = ask("browse", "https://plain.example/")
        assert by_default.get("text") == "plain.example read by the default", by_default
        _, pdf = ask("browse", "http://exit.example/a.pdf")
        assert "exit.example read by the relay" in pdf.get("text", ""), pdf

        _, failed = ask("browse", "https://dead.example/")
        assert (failed["error"], failed["reason"], failed["vpn_exit"]) == (
            "navigation_failed", "vpn_exit_unavailable", "malmo"), failed
        log = _container_log(container)
    # The site's address reached the proxy by the relay alone, which was asked after the dead one.
    assert "RELAY 93.184.216.34:443" in asked, asked
    # Chrome's own read of the PDF, and the reader's.
    assert asked.count("RELAY 93.184.216.34:80") >= 2, asked
    assert not [line for line in asked if line.startswith(("CONNECT 93.184.216.34:", "CONNECT 93.184.216.36:"))]
    assert not [line for line in asked if line.startswith("RELAY 93.184.216.35:")]
    assert asked[0] == "CONNECT 10.124.0.101:1080", asked
    assert "CONNECT 10.124.0.103:1080" in asked, asked
    # The log names the relay and the leg that failed.
    assert f"no answer from relay {DEAD_RELAY}" in log, log[-3000:]
    assert "egress_proxy failed CONNECT dead.example:443: vpn_exit_unavailable" in log, log[-3000:]


def test_a_page_asked_for_through_an_exit_is_read_by_its_relay(native_browser_image, tmp_path):
    """`exit` on the four page endpoints, whose hosts have no exit in the settings.

    Negative controls, by `VPN_EXIT_CONTROL`: `slot-port` gives the page's
    context the profile's own proxy. The page is then read by the default exit,
    and the first assertion on a page goes red. `https-first` leaves Chrome's own
    rule for http in a temporary context, and the reads of http sites go red.
    """
    exits = json.dumps({"exits": {"warsaw": [DEAD_RELAY, LIVE_RELAY], "malmo": [OTHER_RELAY]},
                        "hosts": {"exit.example": "warsaw"}})
    run_args = ()
    if os.environ.get("VPN_EXIT_CONTROL") == "slot-port":
        source = (REPO / "docker" / "browser" / "browse_api.py").read_text()
        broken = source.replace("egress_proxy.exit_port(inst.slot, name)", "egress_proxy.PROXY_PORT + inst.slot")
        assert broken != source
        (tmp_path / "browse_api.py").write_text(broken)
        run_args = ("-v", f"{tmp_path / 'browse_api.py'}:/app/browse_api.py:ro")
    if os.environ.get("VPN_EXIT_CONTROL") == "https-first":
        policy = json.loads((REPO / "docker" / "browser" / "chrome-policy.json").read_text())
        del policy["HttpsOnlyMode"], policy["HttpsUpgradesEnabled"]
        (tmp_path / "policy.json").write_text(json.dumps(policy))
        run_args = ("-v", f"{tmp_path / 'policy.json'}:/etc/opt/chrome/policies/managed/istota.json:ro")
    env = {"BROWSER_PRIVATE_HOSTS": "wiki.internal"}
    warsaw = {"name": "warsaw", "relay": LIVE_RELAY}
    page = "https://plain.example/page"

    with _exits_service(native_browser_image.tag, exits, env, run_args) as (ask, container, asked):
        # The profile's own visits, which leave it a cookie and send it back.
        assert "read by the default" in ask("browse", page, wait_for="#done")[1]["text"]
        assert "Cookies sent: read_by=default." in ask("browse", page, wait_for="#done")[1]["text"]

        for _ in range(2):
            _, read = ask("browse", page, exit="warsaw", wait_for="#done")
            for said in ("plain.example read by the relay", "Script by the relay.", "Worker ready.",
                         # Neither the profile's, nor the one the last read was given.
                         "Cookies sent: none."):
                assert said in read["text"], read
            assert read["exit"] == warsaw, read

        _, rendered = ask("render", page, exit="warsaw", wait_for="#done")
        assert "# plain.example read by the relay" in rendered["markdown"], rendered
        _, extracted = ask("extract", page, exit="warsaw", selector="h1")
        assert [entry["text"] for entry in extracted["elements"]] == ["plain.example read by the relay"], extracted
        headers, png = ask("screenshot", page, exit="warsaw")
        assert png.startswith(b"\x89PNG"), png[:500]
        assert json.loads(headers["X-Browse-Exit"]) == warsaw
        # Without the site, `browser.admission` refuses a picture while any site is blocked.
        assert json.loads(headers["X-Browse-Page-Site"]) == "https://plain.example"
        _, pdf = ask("browse", "http://plain.example/a.pdf", exit="warsaw")
        assert "plain.example read by the relay" in pdf.get("text", ""), pdf
        assert pdf["exit"] == warsaw

        # Asked for by http, a site is read by http: one without https, and one with both.
        for site in ("http.example.com", "both.example.com"):
            _, plain = ask("browse", f"http://{site}/", exit="warsaw")
            assert (plain.get("text"), plain["url"]) == (f"{site} read by the relay", f"http://{site}/"), plain

        # A host with an exit of its own, read by the tunnel's.
        _, own = ask("browse", "https://exit.example/", exit="default")
        assert (own["text"], own["exit"]) == (
            "exit.example read by the default", {"name": "default", "relay": None}), own
        _, failed = ask("browse", "https://plain.example/", exit="malmo")
        assert (failed["reason"], failed["vpn_exit"], failed["exit"]) == (
            "vpn_exit_unavailable", "malmo", {"name": "malmo", "relay": None}), failed

        # The grant works for the profile, and an exit has none.
        wiki = "http://wiki.internal:18182/"
        assert ask("browse", wiki)[1]["text"] == "wiki.internal read by the own network"
        for private in (wiki, "http://127.0.0.1:9400/"):
            _, refused = ask("browse", private, exit="warsaw")
            assert (refused["error"], refused["url"]) == ("private_address_refused", private), refused

        # The address bar still works, with the profile's cookies as they were.
        assert "Cookies sent: read_by=default." in ask("browse", page, wait_for="#done")[1]["text"]
        log = _container_log(container)

    assert "Navigation mismatch" not in log and "Navigation failed on attempt" not in log, log[-3000:]
    assert "egress_proxy refused GET 127.0.0.1:9400, which resolves to 127.0.0.1" in log, log[-3000:]
    # Chrome's own read of the PDF, and the reader's.
    assert asked.count("RELAY 93.184.216.35:80") >= 2, asked
    # What the page itself connected to went by the relay too.
    by_relay = {line for line in asked if line.startswith("RELAY")}
    for name in ("plain.example", "script.example", "worker.example", "socket.example"):
        assert f"RELAY {EXIT_ADDRESSES[name]}:443" in by_relay, (name, asked)


# Puts the profile's window over each exit read's while its challenge is waited
# out, as a person at the console can. Says so once the server shows it on top.
COVER_THE_EXIT = """
import sys, time
sys.path.insert(0, "/app")
import xdotool
D = ":100"
profile, = xdotool.chrome_windows(display=D)
print("watching", flush=True)
covered = set()
while True:
    for wid in set(xdotool.chrome_windows(display=D)) - {profile} - covered:
        time.sleep(4)
        xdotool.xdo("windowraise", profile, "windowfocus", "--sync", profile, display=D)
        covered.add(wid)
        print("covered" if xdotool.chrome_windows(display=D) == [wid, profile] else "not covered", flush=True)
    time.sleep(0.1)
"""
# (file, what is shipped, what the control puts there)
EXIT_CONTROLS = {
    # Chrome raises the window for `Page.bringToFront` as well, so both go.
    "no-raise": [("visual.py", "        page.bring_to_front()\n", "        pass\n"),
                 ("xdotool.py", "    deadline = time.time() + timeout_s\n    try:\n        subprocess.run(\n",
                  "    return True\n    try:\n        subprocess.run(\n")],
    "profile-window": [("browse_api.py", "xdotool.new_window(before, display=inst.display) if profile else None",
                        "profile")],
    "title-suffix": [("xdotool.py", ".removesuffix(CHROME_TITLE_SUFFIX)", "")],
    "relays-once": [("lib/istota_vpn_route.py", "def read_relays(", "@functools.lru_cache\ndef read_relays(")],
}


def _exit_control(tmp_path):
    """The mounts that put the control named by `VPN_EXIT_CONTROL` into the service."""
    run_args = ()
    for name, shipped, broken in EXIT_CONTROLS.get(os.environ.get("VPN_EXIT_CONTROL"), []):
        source = (REPO / "docker" / "browser" / name).read_text()
        assert source.count(shipped) == 1
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(source.replace(shipped, broken))
        run_args += ("-v", f"{tmp_path / name}:/app/{name}:ro")
    return run_args


def _egress_starts(container: str) -> list[str]:
    """When the container, and each process of its egress proxy, started."""
    started = _docker("inspect", "-f", "{{.State.StartedAt}} {{.RestartCount}}", container).stdout.split()
    processes = _docker("exec", container, "sh", "-c",
                        'for p in $(pgrep -f "[e]gress_proxy.py"); do cut -d" " -f1,2,22 "/proc/$p/stat"; done')
    assert "(python)" in processes.stdout, (processes.stdout, processes.stderr)
    return started + processes.stdout.splitlines()


def _publish_relays(image: str, volume: str, *owned: str) -> None:
    """A new `relays.json` from outside the browser's container, as `istota-stack`
    writes it: another name, then a rename."""
    relays = [[DEAD_RELAY, "Poland", "Warsaw", False], [OTHER_RELAY, "Sweden", "Malmö", True],
              *([name, "Poland", "Warsaw", True] for name in owned)]
    done = subprocess.run(
        ["docker", "run", "--rm", "-i", "--entrypoint", "sh", "-v", f"{volume}:/published", image, "-c",
         "cd /published && cat > .relays.new && chmod 0644 .relays.new && mv .relays.new relays.json"],
        input=json.dumps({"version": 1, "fetched_at": 1798300000, "relays": relays}),
        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr


def test_an_exit_that_is_a_place_follows_the_published_relay_list(native_browser_image, tmp_path):
    """The host replaces `relays.json` by a rename in the directory the stack binds,
    and the next read leaves by the relay that is now first, with nothing restarted.

    The new list still has the relay used before, which still works, so nothing but
    the list moves the exit. Each list has a rented relay that is first by name.

    The directory is a volume, so that the rename is made in the container's own
    kernel, as on a stack. Through Docker Desktop's mount of the Mac's files a
    renamed file can be missing for as long as it is asked for.

    Negative control: `VPN_EXIT_CONTROL=relays-once` keeps the first list read for
    as long as a process runs, and the first read after the rename goes red.
    """
    image, volume = native_browser_image.tag, f"istota-test-browser-relays-{uuid.uuid4().hex[:10]}"
    exits = json.dumps({"exits": {"warsaw": {"country": "Poland", "city": "Warsaw"}},
                        "hosts": {"exit.example": "warsaw"}, "owned_only": True})
    run_args = ("-v", f"{volume}:/run/istota-vpn:ro", *_exit_control(tmp_path))
    assert _docker("volume", "create", volume).returncode == 0
    try:
        _publish_relays(image, volume, LATER_RELAY)
        with _exits_service(image, exits, run_args=run_args) as (ask, container, asked):
            def read_by_the_exit():
                """By the exit asked for, which names its relay, then by the host's own."""
                _, chosen = ask("browse", "https://plain.example/", exit="warsaw")
                _, own = ask("browse", "https://exit.example/")
                assert chosen.get("text") == "plain.example read by the relay", chosen
                assert own.get("text") == "exit.example read by the relay", own
                return chosen["exit"]

            assert read_by_the_exit() == {"name": "warsaw", "relay": LATER_RELAY}
            starts = _egress_starts(container)
            _publish_relays(image, volume, LIVE_RELAY, LATER_RELAY)
            assert read_by_the_exit() == {"name": "warsaw", "relay": LIVE_RELAY}
            assert _egress_starts(container) == starts
    finally:
        _docker("volume", "rm", "-f", volume)

    # What the VPN's proxy was asked for: one relay until the rename, the other from then on.
    relays = [line for line in asked if line.startswith("CONNECT 10.")]
    assert [line for line, _ in groupby(relays)] == ["CONNECT 10.124.0.104:1080", "CONNECT 10.124.0.102:1080"], asked


def test_a_challenge_on_an_exit_read_is_pressed_in_its_own_window(native_browser_image, tmp_path):
    """The real X server, Chrome's own windows and a stand-in for Cloudflare's page.

    Negative controls, by `VPN_EXIT_CONTROL`: `no-raise` leaves the windows as
    they are and says the exit's is on top, so the press reaches the user's own
    page, and `profile-window` hands the solver the profile's, which is refused.
    """
    run_args = _exit_control(tmp_path)
    page, used = "https://plain.example/challenge", {"name": "warsaw", "relay": LIVE_RELAY}

    with _exits_service(native_browser_image.tag, json.dumps({"exits": {"warsaw": [LIVE_RELAY]}, "hosts": {}}),
                        {"VPN_HOSTS": "exit.example,plain.example,challenges.cloudflare.com"}, run_args) as (ask, container, asked):
        assert ask("browse", "https://plain.example/own-page", keep_session=True)[1]["text"] == "Signed in."
        cover = subprocess.Popen(["docker", "exec", container, "python", "-u", "-c", COVER_THE_EXIT],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            assert cover.stdout.readline().strip() == "watching"
            answers = {verb: ask(verb, page, exit="warsaw", **more) for verb, more in (
                ("browse", {}), ("render", {}), ("extract", {"selector": "h1"}), ("screenshot", {}))}
        finally:
            _docker("exec", container, "pkill", "-f", "covered = set")
            covers = cover.communicate(timeout=10)[0].split("\n")[:-1]
        # What was pressed until here, before the profile meets a challenge of its own.
        counted = json.loads(_docker("exec", container, "curl", "-s", "-H", API_AUTH,
                                     "http://localhost:9223/health").stdout)["challenge_presses"]
        after = ask("browse", "https://exit.example/")[1]
        by_profile = ask("browse", page)[1]
        log = _container_log(container)

    assert "PRESS /own-page-pressed default" not in asked, asked
    said = "plain.example read by the relay"
    assert answers["browse"][1].get("text") == said, (answers["browse"], asked, log[-3000:])
    assert said in answers["render"][1]["markdown"], answers["render"]
    assert [entry["text"] for entry in answers["extract"][1]["elements"]] == [said], answers["extract"]
    for verb in ("browse", "render", "extract"):
        assert (answers[verb][1]["challenge_solved"], answers[verb][1]["exit"]) == (True, used), answers[verb]
    headers, png = answers["screenshot"]
    assert png.startswith(b"\x89PNG") and json.loads(headers["X-Browse-Exit"]) == used, png[:500]

    assert covers == ["covered"] * 4, covers
    assert [line for line in asked if line.startswith("PRESS")] == [
        "PRESS /pressed relay"] * 4 + ["PRESS /pressed default"], asked
    assert (counted["cleared"], counted["failed"]) == (4, 0), counted
    assert f"RELAY {EXIT_ADDRESSES['challenges.cloudflare.com']}:443" in asked, asked

    # The profile's window takes a typed address again, and a press of its own.
    assert after["text"] == "exit.example read by the default", after
    assert (by_profile["text"], by_profile["challenge_solved"]) == (
        "plain.example read by the default", True), by_profile
    assert "Navigation mismatch" not in log and "Navigation failed on attempt" not in log, log[-3000:]


@pytest.mark.parametrize("read", [{}, {"exit": "warsaw"}], ids=["profile", "exit"])
def test_a_challenge_is_known_by_its_real_window_title(native_browser_image, tmp_path, read):
    """#1503: the title is read off the X server, where Chrome has put its suffix on it.

    Negative control: `VPN_EXIT_CONTROL=title-suffix` leaves the suffix on, and
    the challenge is then found only on the page, with no name in the answer.
    """
    with _exits_service(native_browser_image.tag, json.dumps({"exits": {"warsaw": [LIVE_RELAY]}, "hosts": {}}),
                        {"VPN_HOSTS": "exit.example,plain.example,challenges.cloudflare.com"},
                        _exit_control(tmp_path)) as (ask, container, asked):
        stays = ask("browse", "https://plain.example/challenge-stays", **read)[1]
        moves = ask("browse", "https://plain.example/challenge-moves", **read)[1]
        cleared = ask("browse", "https://plain.example/challenge", **read)[1]
        log = _container_log(container)

    assert (stays["status"], stays["challenge"], stays["challenge_press"]) == (
        "captcha", "just a moment", "still_challenged"), (stays, log[-3000:])
    assert (moves["error"], moves["landed"]) == ("navigation_mismatch", "https://exit.example/"), (moves, log[-3000:])
    assert (cleared["status"], cleared["challenge_solved"]) == ("ok", True), (cleared, log[-3000:])
    # Each was met by its title, and none on the page.
    assert log.count("Challenge did not resolve within 8s (title='Just a moment...')") == 3, log[-3000:]
    assert "Captcha detected" not in log, log[-3000:]


@pytest.fixture(scope="module")
def uid_report(native_browser_image):
    """One live service and one probe, read by a test per closure, so each goes red alone."""
    with _browser_service(native_browser_image.tag) as container:
        _browse(container, "uid-witness")
        yield _probe(container)


def test_the_read_works_on_a_stand_in_holding_a_token(uid_report):
    """The in-session control: the same read succeeds without the change."""
    assert uid_report["control_as_shipped_before"] == {"environ": "holds the token", "mem": "holds the token"}
    assert uid_report["control_non_dumpable"] == {"environ": "PermissionError", "mem": "PermissionError"}
    assert uid_report["chrome_environ_readable"] is True


@pytest.mark.parametrize("read", ["api_environ", "api_mem"])
def test_chromes_user_cannot_read_the_api_process(uid_report, read):
    """Negative control for this and the next three, and the sandbox and user-site
    tests: `scripts/test-image-negative-control.sh browser-uid`, against
    `docker/test/Dockerfile.browser-uid-unhardened`."""
    assert uid_report[read] == "PermissionError"


def test_no_process_shows_chromes_user_the_token(uid_report):
    assert uid_report["holders"] == []


def test_websockify_serves_chromes_user_no_link_out_of_its_web_root(uid_report):
    assert uid_report["websockify"]["plain_file"] == 200
    assert uid_report["websockify"]["link"] != 200


def test_chromes_user_cannot_edit_what_the_api_runs(uid_report):
    assert uid_report["api_source"] == "PermissionError"


def test_chromes_user_cannot_read_the_secret_file(uid_report):
    assert uid_report["secret_file"] == "PermissionError"


def test_every_renderer_is_in_chromes_sandbox(uid_report):
    """Chrome's own report, and the kernel's for each renderer."""
    assert "Layer 1 Sandbox\tNamespace" in uid_report["chrome_sandbox_page"]
    assert "Seccomp-BPF sandbox\tYes" in uid_report["chrome_sandbox_page"]
    assert "You are adequately sandboxed." in uid_report["chrome_sandbox_page"]
    assert uid_report["renderer_pid_namespaces"]
    assert min(uid_report["renderer_pid_namespaces"]) >= 2


def test_a_user_site_planted_by_chromes_user_does_not_run_at_the_next_start(native_browser_image):
    """A restart keeps the writable layer, and the restarted API reads the token."""
    with _browser_service(native_browser_image.tag) as container:
        plant = _docker(
            "exec", "-u", "browser", container, "sh", "-c",
            'site="$(python -m site --user-site)" && mkdir -p "$site" && '
            'echo "import os; open(\'/tmp/planted-ran\', \'w\').close()" > "$site/planted.pth" && '
            'python -c "import os; assert os.path.exists(\'/tmp/planted-ran\')" && rm /tmp/planted-ran',
        )
        assert plant.returncode == 0, plant.stderr
        assert _docker("restart", container, timeout=120).returncode == 0
        _wait_live(container)
        ran = _docker("exec", container, "test", "-e", "/tmp/planted-ran")
        assert ran.returncode == 1, "the API's interpreter ran a .pth from the browser user's home"


# --- the console's certificate and the VNC password ---------------------------
#
# websockify's certificate is made at every start into the container's tmpfs,
# P-256, and x11vnc reads the password from a file there rather than its argv,
# which `ps` shows to every uid in the container and on the host.

# Eight characters, as VNC reads; nothing like it is in any path on an argv.
VNC_PASSWORD = "Qz7-tier"
SHM_DIR = "/dev/shm/istota-browser"
OLD_CERT_DIR = "/data/browser-profile/ssl"

CONSOLE_SECRETS_PROBE = r"""
import json, os, socket, ssl, stat, subprocess, sys
# From the environment: on the argv it would be found in this probe's own.
password = os.environ.get("PROBE_PASSWORD", "").encode()
shm_dir, old_cert_dir = sys.argv[1], sys.argv[2]
out = {"cmdlines": 0, "holders": [], "x11vnc": []}

for pid in (name for name in os.listdir("/proc") if name.isdigit()):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read()
    except OSError:
        continue
    words = [word.decode("utf-8", "replace") for word in raw.split(b"\0") if word]
    if not words:
        continue
    out["cmdlines"] += 1
    if password and password in raw:
        out["holders"].append(os.path.basename(words[0]))
    if os.path.basename(words[0]) == "x11vnc":
        out["x11vnc"].append({
            "passwd": "-passwd" in words,
            "passwdfile": "-passwdfile" in words,
            "port": int(words[words.index("-rfbport") + 1]),
        })

def recv_exact(conn, size):
    data = b""
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise EOFError(len(data))
        data += chunk
    return data

def security_types(port):
    with socket.create_connection(("127.0.0.1", port), timeout=10) as conn:
        banner = recv_exact(conn, 12)
        conn.sendall(b"RFB 003.008\n")
        count = recv_exact(conn, 1)[0]
        return {"banner": banner.decode("ascii", "replace").strip(),
                "types": list(recv_exact(conn, count))}

out["rfb"] = [security_types(entry["port"]) for entry in out["x11vnc"]]

def run(*argv, data=None):
    done = subprocess.run(argv, input=data, capture_output=True)
    return done.returncode, done.stdout.decode("utf-8", "replace")

served = ssl.get_server_certificate(("127.0.0.1", 6080)).encode()
_, out["served_text"] = run("openssl", "x509", "-noout", "-text", data=served)
_, out["served_fingerprint"] = run("openssl", "x509", "-noout", "-fingerprint", "-sha256", data=served)
# 0 when the certificate is still valid 400 days from now.
out["valid_past_400_days"], _ = run("openssl", "x509", "-noout", "-checkend", str(400 * 86400), data=served)

def describe(path):
    try:
        st = os.lstat(path)
    except OSError as exc:
        return type(exc).__name__
    return {"mode": oct(stat.S_IMODE(st.st_mode)), "uid": st.st_uid}

out["shm_dir"] = describe(shm_dir)
out["shm_files"] = {name: describe(os.path.join(shm_dir, name))
                    for name in (os.listdir(shm_dir) if os.path.isdir(shm_dir) else [])}
_, out["shm_fstype"] = run("stat", "-f", "-c", "%T", shm_dir)
out["shm_fstype"] = out["shm_fstype"].strip()
out["browser_uid"] = int(run("id", "-u", "browser")[1].strip() or -1)
out["old_cert_dir"] = os.path.lexists(old_cert_dir)
print(json.dumps(out))
"""


def _console_probe(container: str, password: str = "") -> dict:
    result = subprocess.run(
        ["docker", "exec", "-i", "-e", f"PROBE_PASSWORD={password}", container,
         "python", "-", SHM_DIR, OLD_CERT_DIR],
        input=CONSOLE_SECRETS_PROBE, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def console_report(native_browser_image):
    """One service with a password in the secret file the stack generates, probed,
    then planted with the old certificate directory and restarted, then probed
    again; and one without a password, whose x11vnc offering no authentication is
    what shows the auth probe can tell."""
    report = {}
    with _browser_service(native_browser_image.tag, vnc_password=VNC_PASSWORD) as container:
        _browse(container, "console-witness")
        report["first"] = _console_probe(container, VNC_PASSWORD)
        planted = _docker(
            "exec", "-u", "browser", container, "sh", "-c",
            f"mkdir -p {OLD_CERT_DIR} && echo old > {OLD_CERT_DIR}/cert.pem",
        )
        assert planted.returncode == 0, planted.stderr
        assert _docker("restart", container, timeout=120).returncode == 0
        _wait_live(container)
        report["restarted"] = _console_probe(container, VNC_PASSWORD)
    with _browser_service(native_browser_image.tag) as container:
        _browse(container, "console-control")
        report["control"] = _console_probe(container)
    return report


def test_nothing_a_console_viewer_leaves_blocks_chrome(native_browser_image):
    """A held button or key, a menu and a dialog, on the real X server.

    A left-over of each kind kept every page on about:blank until the browser
    was restarted. The `holding`, `menu` and `dialog` readings are the control:
    they show the probe can see each state before it is cleared.
    """
    script = Path(__file__).with_name("browser_blocked_input_probe.py").read_text()
    with _browser_service(native_browser_image.tag) as container:
        _browse(container, "blocked-input")
        result = subprocess.run(
            ["docker", "exec", "-i", container, "python", "-"],
            input=script, capture_output=True, text=True, timeout=180,
        )
    assert result.returncode == 0, result.stderr[-3000:]
    assert json.loads(result.stdout.strip().splitlines()[-1]) == {
        "idle": [[[], False], 0, False],
        "holding": [1, True], "dropped": [[], False],
        "held_again": [[], True], "cleared": [[], False],
        "menu": True, "menu_kept": True, "menu_cleared": False,
        "dialog": 1, "dialog_cleared": 0,
        "print_dialog": 0,
    }


def test_the_console_certificate_is_p256_and_short_lived(console_report):
    served = console_report["first"]["served_text"]
    assert "Public Key Algorithm: id-ecPublicKey" in served, served
    assert "NIST CURVE: P-256" in served, served
    assert console_report["first"]["valid_past_400_days"] != 0, served


def test_the_console_certificate_is_made_at_every_start(console_report):
    first, restarted = console_report["first"], console_report["restarted"]
    assert first["served_fingerprint"] and restarted["served_fingerprint"]
    assert first["served_fingerprint"] != restarted["served_fingerprint"]
    assert restarted["old_cert_dir"] is False


def test_the_console_key_is_in_the_containers_tmpfs(console_report):
    report = console_report["first"]
    assert report["shm_fstype"] == "tmpfs", report
    assert report["shm_dir"] == {"mode": "0o700", "uid": report["browser_uid"]}, report
    assert report["shm_files"] == {"console.pem": {"mode": "0o600", "uid": report["browser_uid"]}}, report


def test_no_process_shows_the_vnc_password(console_report):
    report = console_report["first"]
    # Many readable command lines, x11vnc's among them, or the scan saw nothing.
    assert report["cmdlines"] > 10, report
    assert report["x11vnc"], report
    assert report["holders"] == [], report
    assert all(entry["passwdfile"] and not entry["passwd"] for entry in report["x11vnc"]), report


def test_x11vnc_asks_for_the_password(console_report):
    """VNC authentication (2) and not None (1); the control without one offers None."""
    with_password, control = console_report["first"]["rfb"], console_report["control"]["rfb"]
    assert with_password and all(2 in rfb["types"] and 1 not in rfb["types"]
                                 for rfb in with_password), with_password
    assert control and all(rfb["types"] == [1] for rfb in control), control


def test_browser_card_checkout(browser_image):
    script = Path(__file__).with_name("browser_checkout.py").read_text()
    result = run_in(browser_image, ["-c", script], entrypoint="python", timeout=180)
    assert_ok(result, "browser test checkout")


def test_browser_secret_capture_capability(browser_image):
    result = run_in(browser_image, ["-c", """
import browse_api
with browse_api.app.test_client() as client:
    response = client.get('/health')
    assert response.status_code == 200
    assert response.get_json()['secret_capture'] is True
    assert response.get_json()['secret_capture_download'] is True
    assert response.get_json()['secret_discovery'] is True
"""], entrypoint="python", timeout=60)
    assert_ok(result, "browser secret capture capability")


def test_the_isolated_profile_in_the_shipped_api(browser_image):
    """The name, the refusals and the old directory's removal, in the image's own modules."""
    result = run_in(browser_image, ["-c", """
import os, pathlib, tempfile
os.environ['BROWSER_PROFILE_DIR'] = tempfile.mkdtemp()
import browse_api, pool
from browse_api import ISOLATED_PROFILE
assert ISOLATED_PROFILE == '__isolated__'
users = pathlib.Path(os.environ['BROWSER_PROFILE_DIR']) / 'users'
(users / '__briefings__').mkdir(parents=True)
(users / 'kept').mkdir()
pool.remove_retired_profiles()
assert not (users / '__briefings__').exists() and (users / 'kept').is_dir()
headers = {'X-Istota-User': ISOLATED_PROFILE, 'X-Istota-Owner': 'task-1'}
credential = {'session_id': 's1', 'actions': [
    {'type': 'fill', 'selector': '#p', 'value': 'x', 'credential': True, 'bound_hosts': []}]}
with browse_api.app.test_client() as client:
    assert client.get('/health').get_json()['isolated_browser_profile'] is True
    refused = client.post('/interact', headers=headers, json=credential)
    assert refused.status_code == 403, refused.text
    assert refused.get_json()['error'] == 'isolated_browser_credentials_refused'
    assert client.get('/state', headers=headers).status_code == 403
    retired = {'X-Istota-User': '__briefings__', 'X-Istota-Owner': 'task-1'}
    assert client.post('/render', headers=retired, json={'url': 'https://example.com'}).status_code == 403
assert not (users / '__briefings__').exists()
"""], entrypoint="python", timeout=60)
    assert_ok(result, "the isolated profile")


# --- the base and Chrome stages ----------------------------------------------
#
# A release ships istota-browser-base, built with `--target base`, because
# Chrome may not be redistributed; the VM's `istota-stack local-layers` builds
# the chrome stage on it with BROWSER_BASE naming that image. Both natively:
# what is asserted is the split, not the architecture.

BROWSER_DOCKERFILE = REPO / "docker" / "browser" / "Dockerfile"


@pytest.fixture(scope="session")
def browser_base(pytestconfig):
    _require_no_xdist(pytestconfig)
    return build_image(BROWSER_DOCKERFILE, BROWSER_DOCKERFILE.parent,
                       prefix="browser-base", target="base")


@pytest.fixture(scope="session")
def chrome_pin() -> str:
    return re.search(r"^ARG CHROME_VERSION=(.+)$", BROWSER_DOCKERFILE.read_text(), re.MULTILINE).group(1)


@pytest.fixture(scope="session")
def browser_chrome_layer(browser_base):
    return build_image(BROWSER_DOCKERFILE, BROWSER_DOCKERFILE.parent, prefix="browser-chrome-layer",
                       target="chrome", build_args={"BROWSER_BASE": browser_base.tag})


def _layers(image: BuiltImage) -> list[str]:
    result = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .RootFS.Layers}}", image.tag],
        capture_output=True, text=True, timeout=60, check=True,
    )
    return json.loads(result.stdout)


def test_the_base_stage_carries_no_chrome(browser_base):
    result = run_in(browser_base, ["-c", """
set -e
if dpkg -s google-chrome-stable >/dev/null 2>&1; then echo "google-chrome-stable is installed"; exit 1; fi
for path in /opt/google /usr/bin/google-chrome /etc/apt/sources.list.d/google-chrome.list; do
    if [ -e "$path" ]; then echo "$path exists"; exit 1; fi
done
if ls /*.deb /tmp/*.deb 2>/dev/null; then echo "a .deb was left behind"; exit 1; fi
dpkg -s libnss3 libgbm1 >/dev/null
"""])
    assert_ok(result, "the browser base stage")


def test_the_chrome_layer_is_one_layer_on_the_base(browser_base, browser_chrome_layer):
    base, layered = _layers(browser_base), _layers(browser_chrome_layer)
    assert layered[:-1] == base
    assert len(layered) == len(base) + 1


def test_chrome_runs_in_the_layer(browser_chrome_layer, chrome_pin):
    result = run_in(browser_chrome_layer, ["-c", "google-chrome --version && apt-get check"])
    assert_ok(result, "Chrome in the local layer")
    assert "Google Chrome" in result.stdout
    assert result.stdout.split()[2] == chrome_pin
    label = subprocess.run(
        ["docker", "image", "inspect", "-f", '{{index .Config.Labels "org.istota.chrome-version"}}',
         browser_chrome_layer.tag], capture_output=True, text=True, timeout=60, check=True,
    )
    assert label.stdout.strip() == chrome_pin


def test_a_chrome_google_does_not_serve_fails_the_build(browser_base):
    """No fallback to the current one: a pin Google has dropped stops the build."""
    tag = _tag_for(BROWSER_DOCKERFILE, "", "browser-wrong-chrome")
    result = subprocess.run(
        ["docker", "build", "-f", str(BROWSER_DOCKERFILE), "--target", "chrome", "-t", tag,
         "--build-arg", f"BROWSER_BASE={browser_base.tag}", "--build-arg", "CHROME_VERSION=1.0.0.1",
         str(BROWSER_DOCKERFILE.parent)],
        capture_output=True, text=True, timeout=1800,
    )
    if result.returncode == 0:
        # The failure this test exists for leaves an image; a refused build leaves none.
        images.record(tag)
    assert result.returncode != 0
    assert "google-chrome-stable_1.0.0.1-1" in result.stdout + result.stderr


def test_the_browser_service_starts_on_the_layer(browser_chrome_layer, tmp_path):
    """The image's own entrypoint, as compose starts the browser service, with
    the token in a mounted secret file as compose provides it."""
    token_file = tmp_path / "istota_browser_api_token"
    token_file.write_text(API_TOKEN)
    token_file.chmod(0o444)
    started = subprocess.run(
        ["docker", "run", "-d", "--rm", "--init", "--shm-size", "1g", *RUN_CONTRACT,
         "-v", f"{token_file}:/run/secrets/istota_browser_api_token:ro", browser_chrome_layer.tag],
        capture_output=True, text=True, timeout=60,
    )
    assert started.returncode == 0, started.stderr
    container = started.stdout.strip()
    try:
        deadline = time.monotonic() + 90
        live = None
        while time.monotonic() < deadline:
            live = subprocess.run(
                ["docker", "exec", container, "curl", "-sf", "http://localhost:9224/live"],
                capture_output=True, text=True, timeout=30,
            )
            if live.returncode == 0:
                break
            time.sleep(2)
        assert live is not None and live.returncode == 0, subprocess.run(
            ["docker", "logs", container], capture_output=True, text=True, timeout=30,
        ).stdout[-3000:]
        # The entrypoint started the proxy Chrome is pointed at, and it refuses the API.
        refused = subprocess.run(
            ["docker", "exec", container, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
             "--proxy", "http://127.0.0.1:9225", "--retry", "5", "--retry-connrefused",
             "http://127.0.0.1:9223/health"],
            capture_output=True, text=True, timeout=60,
        )
        assert refused.stdout.strip() == "403", (refused.stdout, refused.stderr)
        # The real launch: `launch_chrome`, the omnibox, through the service's own API.
        browsed = subprocess.run(
            ["docker", "exec", container, "curl", "-s", "-X", "POST", "http://localhost:9223/browse",
             "-H", "Content-Type: application/json", "-H", "X-Istota-User: egress-witness",
             "-H", API_AUTH,
             "-d", json.dumps({"url": "http://localhost:9224/live", "timeout": 60})],
            capture_output=True, text=True, timeout=240,
        )
        answer = json.loads(browsed.stdout)
        assert answer["status"] == "error", browsed.stdout[-2000:]
        assert answer["error"] == "private_address_refused", browsed.stdout[-2000:]
        assert "text" not in answer, browsed.stdout[-2000:]

        def browse(url):
            done = subprocess.run(
                ["docker", "exec", container, "curl", "-s", "-X", "POST", "http://localhost:9223/browse",
                 "-H", "Content-Type: application/json", "-H", "X-Istota-User: egress-witness",
                 "-H", API_AUTH,
                 "-d", json.dumps({"url": url, "timeout": 10})],
                capture_output=True, text=True, timeout=240,
            )
            return json.loads(done.stdout)

        # Chrome rewrites this spelling to 127.0.0.1 before the request leaves it.
        decimal = browse("http://2130706433:9224/live")
        assert decimal["error"] == "private_address_refused", decimal
        assert decimal["url"].startswith("http://127.0.0.1:9224/"), decimal

        # Chrome keeps a refused CONNECT's response to itself, so on https the
        # API asks the proxy why (#1440).
        tunnelled = browse("https://localhost:9224/live")
        assert tunnelled["error"] == "navigation_failed", tunnelled
        assert tunnelled["reason"] == "private_address_refused", tunnelled
        assert "127.0.0.1" not in json.dumps(tunnelled), tunnelled

        # The closure test's forged header (#884), from a second container on
        # the service's own network: a peer, as the audit described.
        address = _docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", container)
        peer = (
            "import json, urllib.error, urllib.request\n"
            "def code(headers, path):\n"
            f"    req = urllib.request.Request('http://{address.stdout.strip()}:9223' + path, headers=headers)\n"
            "    try:\n"
            "        return urllib.request.urlopen(req, timeout=30).status\n"
            "    except urllib.error.HTTPError as err:\n"
            "        return err.code\n"
            "print(json.dumps([\n"
            "    code({'X-Istota-User': 'victim'}, '/state'),\n"
            "    code({'X-Istota-User': 'victim', 'Authorization': 'Bearer wrong'}, '/state'),\n"
            "    code({}, '/instances'),\n"
            f"    code({{'Authorization': 'Bearer {API_TOKEN}'}}, '/instances'),\n"
            "]))\n"
        )
        probed = _docker(
            "run", "--rm", "--entrypoint", "python", browser_chrome_layer.tag, "-c", peer, timeout=120,
        )
        assert json.loads(probed.stdout) == [401, 401, 401, 200], (probed.stdout, probed.stderr)
        # And no Chrome process holds it: the API popped it first. As the browser
        # user, since root here has no CAP_SYS_PTRACE and reads no environ, and
        # DISPLAY proves the read worked. By name, since `pgrep -f` matches this
        # shell's own command line.
        chrome_env = _docker(
            "exec", "-u", "browser", container, "sh", "-c",
            "for p in $(pgrep -x chrome); do tr '\\0' '\\n' < /proc/$p/environ; done > /tmp/chrome-env; "
            "grep -c '^DISPLAY=' /tmp/chrome-env; grep -c '^ISTOTA_BROWSER_API_TOKEN=' /tmp/chrome-env || true",
        )
        readable, holding = chrome_env.stdout.split()
        assert int(readable) > 0, (chrome_env.stdout, chrome_env.stderr)
        assert holding == "0", (chrome_env.stdout, chrome_env.stderr)
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=60)
