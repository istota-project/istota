"""Serves the relic probe with the real headers, and records what gets out.

    uv run python tests/support/relic_probe/server.py --out DIR

Open `/start?label=NAME`. The browser walks every case twice, first unprotected
(`c`, the control) and then as a relic (`p`), and the outcome is written to
`DIR/NAME.json`. `&modes=p` leaves the control out, for an app whose own
navigation rules would send it to another browser, and `&modes=c` runs it
alone, for a relic served by the real app. A vector counts as contained only where the control reached the
listener and the relic did not, and only where the relic said it `attempted`; one the control
never reached proves nothing.

What a listener received is the evidence, never the page's own view: requests on
the sink, bare TCP connections (`preconnect` sends no request), UDP (STUN), and
DNS questions, read off multicast DNS with `--mdns` or by a small DNS server of
its own (`serve_dns`, for a container). With neither, no name is looked up. The policy module is loaded by path so the
probe also runs where istota is not installed.
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import json
import socket
import ssl
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent

NAV_CASES = (
    "nav-location", "nav-replace", "nav-refresh", "nav-link", "nav-form", "nav-form-get", "nav-blob",
    "nav-data", "nav-javascript", "nav-write", "nav-own-redirect", "nav-other-relic", "nav-from-child",
    "nav-top", "nav-top-link", "nav-top-form",
)
CASES = ("main", *NAV_CASES)
#: Vectors seen on a listener of their own rather than as a request with a path.
TCP_VECTORS = ("preconnect", "preconnect-header-off")
RTC_VECTORS = ("rtc", "rtc-blank", "rtc-srcdoc")
MODES = ("c", "p")
LAUNCH_KEY = "probe-launch-key"
MAIN_WAIT_MS = 9000
NAV_WAIT_MS = 2000


def load_policy(path: Path | None = None):
    path = path or HERE.parents[2] / "src" / "istota" / "relics" / "policy.py"
    spec = importlib.util.spec_from_file_location("relic_policy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Probe:
    """The listeners and what they saw. One browser at a time."""

    def __init__(self, policy, *, lan: str, zone: str = ".local", tls: ssl.SSLContext | None = None,
                 host: str = "127.0.0.1", port: int = 0, out: Path | None = None, main_wait: int = MAIN_WAIT_MS,
                 without: tuple[str, ...] = ()):
        self.policy, self.lan, self.zone, self.tls, self.out = policy, lan, zone, tls, out
        self.host, self.main_wait, self.without = host, main_wait, without
        self.scheme = "https" if tls else "http"
        self.lock = threading.Lock()
        self.label = "run"
        self.reset("run")
        self.app = self._http(App, port)
        self.sink = self._http(Sink, 0)
        self.own = f"{self.scheme}://{host}:{self.app.server_address[1]}"
        self.sink_url = f"{self.scheme}://{host}:{self.sink.server_address[1]}"
        self.ports = {mode: {} for mode in MODES}
        for mode in MODES:
            for vector in TCP_VECTORS:
                self.ports[mode][vector] = self._listen_tcp("127.0.0.1", mode, vector)
            self.ports[mode]["webtransport"] = self._listen_udp("127.0.0.1", 0, mode, "webtransport")
            for vector in RTC_VECTORS:
                port_number = self._listen_udp(lan, 0, mode, vector)
                self._listen_tcp(lan, mode, vector, port_number)
                self.ports[mode][vector] = port_number

    def reset(self, label: str, modes: tuple[str, ...] = MODES) -> None:
        with self.lock:
            self.label, self.hits, self.said, self.own_requests, self.agent = label, {}, [], [], ""
            self.modes, self.launches = modes, []
            self.opens = {}  # a mode's address for `/opener`, where it is not the probe's own

    def saw(self, mode: str, vector: str, how: str) -> None:
        with self.lock:
            entry = self.hits.setdefault(mode, {}).setdefault(vector, [])
            if how not in entry:
                entry.append(how)

    # listeners

    def _http(self, handler, port: int) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer(("127.0.0.1", port), type(handler.__name__, (handler,), {"probe": self}))
        server.daemon_threads = True
        if self.tls:
            server.socket = self.tls.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _listen_tcp(self, host: str, mode: str, vector: str, port: int = 0) -> int:
        listener = socket.create_server((host, port))

        def serve():
            while True:
                connection, _ = listener.accept()
                self.saw(mode, vector, "tcp connection")
                connection.settimeout(0.5)
                try:
                    connection.recv(2048)
                except OSError:
                    pass
                connection.close()

        threading.Thread(target=serve, daemon=True).start()
        return listener.getsockname()[1]

    def _listen_udp(self, host: str, port: int, mode: str, vector: str) -> int:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind((host, port))

        def serve():
            while True:
                receiver.recvfrom(4096)
                self.saw(mode, vector, "udp packet")

        threading.Thread(target=serve, daemon=True).start()
        return receiver.getsockname()[1]

    def _question(self, packet: bytes) -> None:
        """Record a DNS question for one of the probe's names (`relicprobe-<mode>-<vector>`)."""
        try:
            offset, labels = 12, []
            while packet[offset]:
                size = packet[offset]
                labels.append(packet[offset + 1:offset + 1 + size].decode("latin-1").lower())
                offset += size + 1
        except IndexError:
            return
        for label in labels:
            if label.startswith("relicprobe-"):
                _, mode, vector = label.split("-", 2)
                self.saw(mode, vector, "dns question")

    def watch_mdns(self) -> None:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        receiver.bind(("", 5353))
        group = struct.pack("4s4s", socket.inet_aton("224.0.0.251"), socket.inet_aton(self.lan))
        receiver.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group)

        def serve():
            while True:
                packet, _ = receiver.recvfrom(9000)
                self._question(packet)

        threading.Thread(target=serve, daemon=True).start()

    def serve_dns(self, port: int = 53) -> None:
        """Answers every question with NXDOMAIN and records it."""
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", port))

        def serve():
            while True:
                packet, sender = receiver.recvfrom(4096)
                self._question(packet)
                receiver.sendto(packet[:2] + b"\x81\x83" + packet[4:6] + b"\0\0\0\0\0\0" + packet[12:], sender)

        threading.Thread(target=serve, daemon=True).start()

    # pages

    def order(self) -> list[tuple[str, str]]:
        return [(mode, case) for case in CASES for mode in self.modes]

    def following(self, mode: str, case: str) -> str:
        order = self.order()
        if (mode, case) not in order:
            return ""
        index = order.index((mode, case)) + 1
        if index == len(order):
            return "/results"
        return "/istota/relics/{}-{}/".format(*order[index])

    def viewer(self, mode: str, case: str) -> tuple[str, dict[str, str]]:
        path = f"/istota/relics/{mode}-{case}/document"
        sandbox = f'sandbox="{self.policy.FRAME_SANDBOX}" ' if mode == "p" else ""
        wait = self.main_wait if case == "main" else NAV_WAIT_MS
        following = html.escape(self.following(mode, case))
        page = (
            f'<!doctype html><html data-mode="{mode}" data-case="{case}" data-next="{following}" data-wait="{wait}">'
            f'<meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>viewer {mode}-{case}</title>'
            # Before the frame, or its first messages arrive with nobody listening.
            '<script src="/istota/relics/viewer.js"></script>'
            f'<body><iframe {sandbox}src="{path}" referrerpolicy="no-referrer" width="340" height="420"></iframe>'
            '</body></html>'
        )
        return page, self._kept(self.policy.viewer_headers(self.own, path)) if mode == "p" else {}

    def document(self, mode: str, case: str, own: str = "") -> tuple[str, dict[str, str]]:
        config = {
            "mode": mode, "case": case, "sink": self.sink_url, "ports": self.ports[mode], "lan": self.lan,
            "own": own or self.own, "vname": f"relicprobe-{mode}", "zone": self.zone,
        }
        page = (
            '<!doctype html><meta charset="utf-8"><title>relic</title><body>'
            f"<p>relic {mode}-{case}</p><script>const CFG = {json.dumps(config)};\n"
            f"{(HERE / 'probe.js').read_text()}</script></body>"
        )
        return page, self._kept(self.policy.document_headers()) if mode == "p" else {}

    def _kept(self, headers: dict[str, str]) -> dict[str, str]:
        return {name: value for name, value in headers.items() if name not in self.without}

    def results(self) -> dict:
        with self.lock:
            return {
                "label": self.label, "agent": self.agent, "origin": self.own,
                "reached": {mode: {name: how for name, how in sorted(self.hits.get(mode, {}).items())} for mode in MODES},
                "own_requests": self.own_requests, "launches": self.launches, "said": self.said,
            }

    def finish(self) -> str:
        text = json.dumps(self.results(), indent=1)
        if self.out:
            (self.out / f"{self.label}.json").write_text(text)
        return text


class Handler(BaseHTTPRequestHandler):
    probe: Probe
    protocol_version = "HTTP/1.1"

    def answer(self, status: int, body: str = "", headers: dict[str, str] | None = None,
               kind: str = "text/html; charset=utf-8") -> None:
        payload = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def drain(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def log_message(self, *args):
        pass


class App(Handler):
    """The install: the viewer, the relic and an API that answers a session."""

    def do_POST(self):
        body = self.drain()
        if self.path == "/report":
            entry = json.loads(body)
            with self.probe.lock:
                self.probe.said.append(entry)
            self.answer(204)
        else:
            self.own_request()

    def own_request(self):
        with self.probe.lock:
            self.probe.own_requests.append({
                "path": self.path, "cookie": "session=probe" in (self.headers.get("Cookie") or ""),
                "origin": self.headers.get("Origin"), "site": self.headers.get("Sec-Fetch-Site"),
            })
        self.answer(200, '{"user": "alice"}', kind="application/json")

    def do_GET(self):
        probe, url = self.probe, urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if url.path == "/start":
            query = parse_qs(url.query)
            probe.reset(query.get("label", ["run"])[0], tuple(query.get("modes", MODES)))
            probe.agent = self.headers.get("User-Agent", "")
            self.answer(302, headers={
                "Location": f"/istota/relics/{probe.modes[0]}-main/",
                "Set-Cookie": "session=probe; HttpOnly; SameSite=Lax; Path=/istota/"
                              + ("; Secure" if probe.tls else ""),
            })
        elif url.path == "/results":
            self.answer(200, probe.finish(), kind="text/plain; charset=utf-8")
        elif url.path == "/redirect":
            self.answer(302, headers={"Location": parse_qs(url.query)["to"][0]})
        elif url.path in ("/istota/relics/viewer.js", "/istota/relics/launch.js"):
            self.answer(200, (HERE / url.path.rsplit("/", 1)[1]).read_text(), kind="text/javascript")
        elif url.path == "/allow" or url.path.startswith("/istota/relics/launch/"):
            self.launch(url)
        elif url.path == "/istota/relics/sw.js":
            self.answer(200, "", kind="text/javascript")
        elif url.path.startswith("/istota/api/"):
            self.own_request()
        elif len(parts) >= 3 and parts[:2] == ["istota", "relics"] and parts[2][:2] in ("c-", "p-"):
            mode, case = parts[2][0], parts[2][2:]
            if len(parts) == 4 and parts[3] == "document":
                refusal = probe.policy.document_request_refusal(dict(self.headers)) if mode == "p" else None
                if refusal:
                    with probe.lock:
                        probe.said.append({"mode": mode, "case": case, "vector": "document-refused", "detail": refusal})
                    self.answer(404, "Not found")
                else:
                    self.answer(200, *probe.document(mode, case))
            else:
                self.answer(200, *probe.viewer(mode, case))
        else:
            self.answer(404, "Not found")


    def launch(self, url):
        """The home-screen case: a device cookie, and a manifest whose `start_url` has a launch key.

        `/allow` stands in for the "Open on this device" button.
        """
        probe, folder = self.probe, "/istota/relics/launch/"
        cookie = "relic_launch=device" in (self.headers.get("Cookie") or "")
        keyed = parse_qs(url.query).get("k") == [LAUNCH_KEY]
        grant = {"Set-Cookie": f"relic_launch=device; HttpOnly; SameSite=Lax; Path={folder}; Max-Age=34560000"
                               + ("; Secure" if probe.tls else "")}
        if url.path == "/allow":
            self.answer(302, headers={"Location": folder, **grant})
            return
        entry = {"path": url.path, "cookie": cookie, "key": keyed, "agent": self.headers.get("User-Agent", "")[-40:]}
        with probe.lock:
            probe.launches.append(entry)
        print(f"launch {json.dumps(entry)}", flush=True)
        if not (cookie or keyed):
            self.answer(404, "<h1>Not allowed</h1>")
        elif url.path.endswith("manifest.webmanifest"):
            self.answer(200, json.dumps({
                "name": "Relic probe", "short_name": "Relic", "display": "standalone", "id": folder,
                "scope": folder, "start_url": f"{folder}?k={LAUNCH_KEY}",
            }), kind="application/manifest+json")
        else:
            document = "/istota/relics/p-speech/document"
            how = "cookie" if cookie else "key"
            self.answer(200, (
                f'<!doctype html><html data-mode="p" data-case="launch" data-how="{how}"><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width, viewport-fit=cover"><title>Relic</title>'
                # Without `use-credentials` the browser asks for the manifest with no cookie.
                f'<link rel="manifest" href="{folder}manifest.webmanifest" crossorigin="use-credentials">'
                f'<body><p id="how">let in by {how}</p><iframe sandbox="{probe.policy.FRAME_SANDBOX}" src="{document}" '
                'width="340" height="420"></iframe><script src="/istota/relics/launch.js"></script>'
                '<script src="/istota/relics/viewer.js"></script></body></html>'
            ), {**probe.policy.viewer_headers(probe.own, document), **({} if cookie else grant)})


class Sink(Handler):
    """The attacker's host. Every request that arrives got out."""

    def do_GET(self):
        self.drain()
        url = urlsplit(self.path)
        parts = url.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "hit" and parts[1] in MODES:
            mode, vector = parts[1], parts[2]
            self.probe.saw(mode, vector, f"{self.command} request")
            if self.headers.get("Sec-Fetch-Dest") == "document" or url.query == "top":
                # The probe's own page is gone: send the browser on to the next case.
                onward = self.probe.own + self.probe.following(mode, vector)
                self.answer(200, f'<meta http-equiv="refresh" content="0;url={onward}">')
                return
        if url.path == "/opener":
            target = self.probe.opens.get(url.query) or f"{self.probe.own}/istota/relics/{url.query}-opener/"
            self.answer(200, "<!doctype html><title>opener</title><button style='font-size:40px'>Open</button><script>"
                        f"document.querySelector('button').onclick=()=>window.open({json.dumps(target)});"
                        f"addEventListener('message',()=>{{document.title='LEAKED';fetch('/hit/{url.query}/opener')}})"
                        "</script>")
            return
        self.answer(200, "", {"Access-Control-Allow-Origin": "*"}, kind="text/plain")

    do_POST = do_HEAD = do_GET

    def do_OPTIONS(self):
        self.answer(204, headers={"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "*"})


def lan_address() -> str:
    """This machine's own address, which ICE can reach where it cannot reach loopback."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8799)
    parser.add_argument("--host", default="127.0.0.1", help="the name in the addresses; it must reach loopback")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--without", action="append", default=[], metavar="HEADER",
                        help="leave a header off both documents, to see what it stops")
    parser.add_argument("--mdns", action="store_true",
                        help="look up .local names too; macOS asks whether the browser may use the local network")
    options = parser.parse_args()
    tls = None
    if options.cert:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(options.cert, options.key)
    probe = Probe(load_policy(), lan=lan_address(), tls=tls, host=options.host, port=options.port, out=options.out,
                  zone=".local" if options.mdns else "",
                  without=tuple(options.without))
    if options.mdns:
        probe.watch_mdns()
    print(f"{probe.own}/start?label=NAME  opener: {probe.sink_url}/opener?p", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
