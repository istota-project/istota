"""What the shipped nginx does with a body, a crowd and a malformed request.

`tests/test_nginx_request_limits.py` reads the files; this runs the shipped
image against the shipped `docker/nginx/` with a stand-in `web` on the network,
an nginx that answers 401 to a request with no cookie, without reading its body,
and stores a `PUT` from one that has a cookie.

Three things can pass here for the wrong reason, so each has its control in this
file, run against a copy of `docker/nginx/` with the one directive taken out:
that nginx keeps no body, and that neither log names a refused request's address.
nginx unlinks a buffered body as soon as it opens it, so its directory always
lists as empty; what is measured is the space used on a tmpfs of its own.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import resource
import shutil
import socket
import ssl
import time
import uuid
from pathlib import Path

import pytest

from testbed import certs
from tests.image.test_nginx_ingress import NGINX_DIR, _nginx_image
from tests.image.test_nginx_starting_page import WEB_PORT, _docker, _start_nginx

pytestmark = pytest.mark.image

MIB = 1024 * 1024
COOKIE = "istota_session=signed-in"
TEMP = "/var/cache/nginx"
SENTINEL = "SENTINEL"
#: As listen-direct.conf has it.
PER_ADDRESS = 256


@pytest.fixture(scope="module")
def network():
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    name = f"istota-limits-{uuid.uuid4().hex[:8]}"
    _docker("network", "create", name)
    yield name
    _docker("network", "rm", name, check=False)


@pytest.fixture(scope="module")
def web(network):
    name = f"istota-limits-web-{uuid.uuid4().hex[:8]}"
    conf = (
        f"server {{ listen {WEB_PORT}; client_max_body_size 0; root /srv/up; "
        'if ($http_cookie = "") { return 401; } '
        "location / { dav_methods PUT; create_full_put_path on; } }"
    )
    _docker(
        "run", "-d", "--name", name, "--network", network, "--network-alias", "web",
        "--tmpfs", TEMP, "--entrypoint", "sh", _nginx_image(), "-c",
        f"mkdir -p /srv/up && chown nginx /srv/up && printf '%s' '{conf}' > /etc/nginx/conf.d/default.conf "
        "&& exec nginx -g 'daemon off;'",
    )
    try:
        _until(lambda: _docker("exec", name, "curl", "-s", "-o", "/dev/null",
                               f"http://localhost:{WEB_PORT}/", check=False).returncode == 0,
               "the stand-in web did not start")
        yield name
    finally:
        _docker("rm", "-f", name, check=False)


def _until(condition, says: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(says)
        time.sleep(0.2)


@contextlib.contextmanager
def _nginx(network, *extra, **options):
    """A running nginx, its temp files on a tmpfs, its ports published."""
    name = _start_nginx(network, "--tmpfs", TEMP, "-p", "127.0.0.1::80", "-p", "127.0.0.1::443",
                        *extra, **options)
    try:
        yield name
    finally:
        _docker("rm", "-f", name, check=False)


@pytest.fixture(scope="module")
def local(network, web):
    with _nginx(network) as name:
        yield name


@pytest.fixture(scope="module")
def cert_dir(tmp_path_factory) -> Path:
    crt, key = certs.generate_self_signed(tmp_path_factory.mktemp("pair"), sans=("localhost",))
    out = tmp_path_factory.mktemp("certs")
    shutil.copy(crt, out / "fullchain.pem")
    shutil.copy(key, out / "privkey.pem")
    return out


@pytest.fixture(scope="module")
def direct(network, web, cert_dir):
    with _nginx(network, "-v", f"{cert_dir}:/etc/nginx/certs:ro", "-e", "TLS_CERT_SOURCE=files",
                ingress="direct") as name:
        yield name


def _without(tmp_path: Path, line: str, replacement: str = "") -> Path:
    """`docker/nginx/` with every ``line`` in the location template replaced."""
    copy = tmp_path / "nginx"
    shutil.copytree(NGINX_DIR, copy)
    template = copy / "istota.conf.template"
    text = template.read_text()
    assert line in text
    template.write_text(text.replace(line, replacement))
    return copy


def _connect(container: str, *, tls: bool = False) -> socket.socket:
    published = _docker("port", container, "443/tcp" if tls else "80/tcp").stdout.splitlines()[0]
    return _open(int(published.rsplit(":", 1)[1]), tls)


def _open(port: int, tls: bool) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=20)
    if tls:
        context = ssl._create_unverified_context()
        context.set_alpn_protocols(["http/1.1"])
        sock = context.wrap_socket(sock, server_hostname="localhost")
    return sock


def _head(method: str, path: str, length: int | None = None, cookie: str = "") -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: localhost", "Connection: close"]
    if length is not None:
        lines.append(f"Content-Length: {length}")
    if cookie:
        lines.append(f"Cookie: {cookie}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def _answer(sock: socket.socket) -> bytes:
    """Everything up to the close, or what came before a reset."""
    out = b""
    with contextlib.suppress(OSError):
        while chunk := sock.recv(65536):
            out += chunk
    return out


def _status(answer: bytes) -> int | None:
    return int(answer.split(b" ", 2)[1]) if answer.startswith(b"HTTP/1.1 ") else None


def _send_slowly(sock: socket.socket, at_most: int) -> tuple[int, bytes]:
    """Send up to ``at_most`` bytes, stopping at an answer: (bytes sent, answer)."""
    sent = 0
    while sent < at_most:
        try:
            sock.settimeout(20)
            sock.sendall(b"x" * 16384)
            sent += 16384
            sock.settimeout(0.05)
            first = sock.recv(65536)
        except TimeoutError:
            continue
        except OSError:
            return sent, b""
        sock.settimeout(20)
        return sent, first + _answer(sock)
    return sent, b""


# --- a body is passed on, not kept -------------------------------------------


@pytest.mark.parametrize("path, declared", [
    ("/istota/api/chat/attachments", 100 * MIB),
    ("/istota/api/workspace/upload", 100 * MIB),
    ("/istota/", 100 * MIB),
    ("/webhooks/location", 2 * MIB),
])
def test_an_upload_with_no_session_is_answered_before_it_has_arrived(local, path, declared):
    with _connect(local) as sock:
        sock.sendall(_head("POST", path, declared))
        sent, answer = _send_slowly(sock, MIB)

    assert _status(answer) == 401, f"{path}: {answer[:200]!r} after {sent} bytes"
    assert sent < MIB


#: The app's own server and middleware in front of a refusal that reads nothing.
#: The stand-in above is an nginx, which reads on after an early answer by itself.
REFUSING_APP = """
import uvicorn
from istota.webui.request_guards import DrainRefusedBody
async def refuse(scope, receive, send):
    await send({'type': 'http.response.start', 'status': 401, 'headers': [(b'content-length', b'4')]})
    await send({'type': 'http.response.body', 'body': b'nope'})
uvicorn.run(DrainRefusedBody(refuse), host='0.0.0.0', port=%s, lifespan='off')
""" % WEB_PORT


def test_a_fast_sender_gets_the_apps_refusal_and_not_a_failed_upstream(istota_image):
    alone = f"istota-limits-app-{uuid.uuid4().hex[:8]}"
    app = f"{alone}-web"
    _docker("network", "create", alone)
    try:
        platform = ["--platform", istota_image.platform] if istota_image.platform else []
        _docker("run", "-d", "--name", app, "--network", alone, "--network-alias", "web", *platform,
                "--entrypoint", "/app/.venv/bin/python", istota_image.tag, "-c", REFUSING_APP)
        with _nginx(alone) as name:
            # A GET is refused the same way, and says the app is up.
            _until(lambda: _docker("exec", name, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                                   "http://localhost/istota/", check=False).stdout == "401",
                   "the refusing app did not start", seconds=60)
            block = b"x" * MIB
            answers = []
            for number in range(50):
                path = ("/istota/api/workspace/upload", "/istota/api/chat/attachments")[number % 2]
                with _connect(name) as sock:
                    sock.sendall(_head("POST", path, 100 * MIB))
                    # nginx may stop reading once it has answered.
                    with contextlib.suppress(OSError):
                        for _ in range(100):
                            sock.sendall(block)
                    answers.append(_status(_answer(sock)))
    finally:
        _docker("rm", "-f", app, check=False)
        _docker("network", "rm", alone, check=False)

    # A sender that never reads until the end can lose the answer to a reset on
    # its own side (None). What nginx must not say is that the app failed.
    assert set(answers) <= {401, None}, answers
    assert answers.count(401) >= 25, answers


def _used(container: str) -> int:
    """Bytes in use on the container's temp tmpfs, unlinked open files included."""
    return int(_docker("exec", container, "df", "-Pk", TEMP).stdout.splitlines()[-1].split()[2]) * 1024


def _where_half_an_upload_is(front: str, web: str) -> tuple[int, int]:
    """Bytes held by nginx and by `web` once 8 MiB of an unfinished 64 have arrived."""
    before = _used(front), _used(web)
    with _connect(front) as sock:
        sock.sendall(_head("PUT", f"/istota/api/half-{uuid.uuid4().hex}", 64 * MIB, COOKIE))
        sock.sendall(b"x" * (8 * MIB))
        held = [0, 0]

        def arrived() -> bool:
            held[:] = _used(front) - before[0], _used(web) - before[1]
            return sum(held) >= 7 * MIB

        _until(arrived, "8 MiB never arrived on either side")
        return held[0], held[1]


def test_nginx_keeps_none_of_an_unfinished_upload(local, web):
    front, behind = _where_half_an_upload_is(local, web)

    assert front < MIB
    assert behind >= 6 * MIB


def test_control_a_buffering_nginx_is_seen_to_keep_it(network, web, tmp_path):
    changed = _without(tmp_path, "proxy_request_buffering off;")
    with _nginx(network, nginx_dir=changed) as name:
        front, behind = _where_half_an_upload_is(name, web)

    assert front >= 7 * MIB
    assert behind < MIB


@pytest.mark.parametrize("path", ["/istota/api/large", "/istota/api/chat/large"])
def test_a_large_upload_arrives_whole(local, web, path):
    body = os.urandom(MIB) * 100
    target = f"{path}-{uuid.uuid4().hex}"
    with _connect(local) as sock:
        sock.settimeout(120)
        sock.sendall(_head("PUT", target, len(body), COOKIE) + body)
        answer = _answer(sock)

    assert _status(answer) == 201, answer[:200]
    stored = _docker("exec", web, "sha256sum", f"/srv/up{target}").stdout.split()[0]
    _docker("exec", web, "rm", f"/srv/up{target}")
    assert stored == hashlib.sha256(body).hexdigest()


def test_a_body_over_the_cap_is_refused_from_its_length(local):
    with _connect(local) as sock:
        sock.sendall(_head("POST", "/istota/api/workspace/upload", 101 * MIB + 1, COOKIE))
        assert _status(_answer(sock)) == 413


def test_the_starting_page_answers_in_the_middle_of_an_upload():
    """On a network of its own, with no `web` for nginx to reach."""
    if shutil.which("docker") is None:
        pytest.skip("no docker CLI")
    alone = f"istota-limits-alone-{uuid.uuid4().hex[:8]}"
    _docker("network", "create", alone)
    try:
        with _nginx(alone) as name, _connect(name) as sock:
            sock.sendall(_head("POST", "/istota/api/workspace/upload", 64 * MIB, COOKIE))
            _, answer = _send_slowly(sock, 16 * MIB)
    finally:
        _docker("network", "rm", alone, check=False)

    assert _status(answer) == 503, answer[:200]
    assert b"X-Istota-Upstream: unavailable" in answer
    assert b"<h1>Starting up</h1>" in answer


# --- direct ingress: one address, and a client that stops ---------------------


@pytest.fixture
def open_files():
    """Room for the sockets below; macOS starts a process at 256."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = 4 * PER_ADDRESS
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _get(port: int) -> int | None:
    with _open(port, tls=True) as sock:
        sock.sendall(_head("GET", "/istota/nothing-here", cookie=COOKIE))
        return _status(_answer(sock))


def test_direct_ingress_limits_one_address_and_serves_another(direct, web, open_files):
    port = int(_docker("port", direct, "443/tcp").stdout.splitlines()[0].rsplit(":", 1)[1])
    # `web` has no such file; 404 is its answer, so the request got there.
    assert _get(port) == 404

    held = []
    try:
        for number in range(PER_ADDRESS):
            sock = _open(port, tls=True)
            held.append(sock)
            sock.sendall(_head("PUT", f"/istota/api/held-{number}", MIB, COOKIE) + b"x")
        _until(lambda: _get(port) == 429, f"nothing was refused beside {PER_ADDRESS} open requests")

        # Another byte, inside the body timeout, and none of them was refused.
        refused = 0
        for sock in held:
            sock.sendall(b"x")
            sock.settimeout(0.01)
            try:
                refused += bool(sock.recv(1024))
            except (TimeoutError, ssl.SSLWantReadError):
                pass
        assert refused == 0

        other = _docker("exec", web, "curl", "-sk", "-o", "/dev/null", "-w", "%{http_code}",
                        "-H", f"Cookie: {COOKIE}", f"https://{direct}/istota/nothing-here").stdout
        assert other == "404"
    finally:
        for sock in held:
            sock.close()
    _until(lambda: _get(port) == 404, "the address stayed refused after its requests ended")


def test_direct_ingress_closes_an_upload_that_stops(direct):
    with _connect(direct, tls=True) as sock:
        sock.sendall(_head("PUT", "/istota/api/stalled", MIB, COOKIE) + b"x" * 1024)
        started = time.monotonic()
        sock.settimeout(50)  # below `web`'s own 60 s, so a close is nginx's
        with contextlib.suppress(ConnectionError, ssl.SSLError):
            answer = sock.recv(1024)
            assert not answer or _status(answer) == 408, answer
        assert 20 < time.monotonic() - started < 45


# --- a request refused before nginx picked its location -----------------------

ADDRESSES = [
    f"/istota/secret?token={SENTINEL}",
    f"/istota/auth/set-password?token={SENTINEL}",
    f"/istota/calendar/{SENTINEL}.ics",
    f"/webhooks/location?token={SENTINEL}",
    f"/istota/relics/0123456789abcdef/?k={SENTINEL}",
    f"/r/{SENTINEL}",
    f"/r/{SENTINEL}/document",
]


def _logs(container: str) -> str:
    result = _docker("logs", container)
    return result.stdout + result.stderr


def _refused_early(container: str, *, tls: bool = False) -> str:
    """Both logs after refused requests to the credential addresses, and one page."""
    for address in ADDRESSES:
        start = f"GET {address} HTTP/1.1\r\nHost: localhost\r\n".encode()
        with _connect(container, tls=tls) as sock:
            sock.sendall(start + b"not a header\r\n\r\n")
            assert _status(_answer(sock)) == 400
        with _connect(container, tls=tls) as sock:
            sock.sendall(f"GET {address} HTTP/9.9\r\nHost: localhost\r\n\r\n".encode())
            assert _status(_answer(sock)) == 505
        # Headers that never end: the client goes away in the middle of them.
        with _connect(container, tls=tls) as sock:
            sock.sendall(start)
    marker = f"ordinary-{uuid.uuid4().hex}"
    with _connect(container, tls=tls) as sock:
        sock.sendall(_head("GET", f"/istota/chat?{marker}", cookie=COOKIE))
        _answer(sock)

    logs = ""

    def written() -> bool:
        nonlocal logs
        logs = _logs(container)
        return f"GET /istota/chat?{marker} HTTP/1.1" in logs

    _until(written, f"the ordinary page's line is not in the log\n{logs}")
    return logs


@pytest.mark.parametrize("ingress", ["local", "direct"])
def test_a_refused_request_is_logged_without_its_address(request, ingress):
    logs = _refused_early(request.getfixturevalue(ingress), tls=ingress == "direct")

    # Logged, so the absence below is not the absence of a line.
    assert logs.count("GET 400") >= len(ADDRESSES), logs
    # nginx has no method yet for a request line it could not parse.
    assert logs.count("] - 505") >= len(ADDRESSES), logs
    assert SENTINEL not in logs


def test_headers_that_time_out_are_logged_without_their_address(direct):
    with _connect(direct, tls=True) as sock:
        sock.sendall(f"GET {ADDRESSES[0]} HTTP/1.1\r\nHost: localhost\r\n".encode())
        started = time.monotonic()
        sock.settimeout(40)
        _answer(sock)
        assert 10 < time.monotonic() - started < 30

    _until(lambda: "GET 408" in _logs(direct), "the timeout was not logged")
    assert SENTINEL not in _logs(direct)


def test_the_port_80_redirect_logs_no_address_either(direct):
    before = _logs(direct).count("GET 400")
    with _connect(direct) as sock:
        sock.sendall(f"GET {ADDRESSES[0]} HTTP/1.1\r\nHost: localhost\r\nnot a header\r\n\r\n".encode())
        assert _status(_answer(sock)) == 400

    _until(lambda: _logs(direct).count("GET 400") > before, "the refused request was not logged")
    assert SENTINEL not in _logs(direct)


@pytest.mark.parametrize("line, replacement, log_says", [
    ("access_log /var/log/nginx/access.log istota_no_address;", "", f"{SENTINEL} HTTP/1.1\" 400"),
    ("add_header X-Robots-Tag $istota_robots always;",
     'set $unset_early "x"; add_header X-Unset $unset_early always;', 'uninitialized "unset_early"'),
], ids=["access-log", "error-log"])
def test_control_the_address_is_seen_where_a_log_has_it(network, web, tmp_path, line, replacement, log_says):
    changed = _without(tmp_path, line, replacement)
    with _nginx(network, nginx_dir=changed) as name:
        logs = _refused_early(name)

    assert log_says in logs
    assert SENTINEL in logs
