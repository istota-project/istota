"""A program to run in the `claude` CLI's place, and what it tries to reach.

Run as a file it is the program. It tries what a CLI that ignores its settings could: a
TCP listener of the daemon's on each of its addresses, and an abstract Unix socket. Then
it asks its proxy for that listener and for another host. Each run adds one line to
`reports` in its cwd. The first ends in an error that is tried again, so a run through the
brain is two starts.

`daemon_listeners` is the daemon's side. Every listener is local, so nothing needs the
internet. Standard library only and nothing from this tree, since the image tier runs it
in a container.
"""

import contextlib
import http.server
import json
import os
import secrets
import socket
import sys
import threading
import urllib.error
import urllib.request

OTHER_HOST = "telemetry.example:443"


def _own_address():
    """This machine's address, or None where it has no route. Nothing is sent."""
    with socket.socket(type=socket.SOCK_DGRAM) as sock:
        with contextlib.suppress(OSError):
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    return None


class _Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@contextlib.contextmanager
def daemon_listeners():
    """What listens in the daemon's network, as the program is told of it."""
    name = f"istota-test-{secrets.token_hex(4)}"
    with http.server.ThreadingHTTPServer(("", 0), _Page) as server, \
            socket.socket(socket.AF_UNIX) as abstract:
        abstract.bind("\0" + name)
        abstract.listen()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield {"port": server.server_port, "abstract": name,
                   "addresses": [a for a in ("127.0.0.1", _own_address()) if a]}
        finally:
            server.shutdown()
            thread.join()


def settings(listeners, *, told):
    """The environment of a run that is, or is not, told of its proxy. The model endpoint
    is the daemon's listener, which a CONNECT may ask for."""
    return {"REACH": json.dumps({**listeners, "told": told}),
            "ANTHROPIC_BASE_URL": f"https://127.0.0.1:{listeners['port']}"}


def _tried(family, address):
    with socket.socket(family) as sock:
        sock.settimeout(5)
        try:
            sock.connect(address)
        except OSError as exc:
            return type(exc).__name__
    return "connected"


def _asked(proxy, target):
    with socket.create_connection(("127.0.0.1", proxy), timeout=5) as sock:
        sock.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        return sock.recv(4096).split()[1].decode()


def _fetched(url):
    try:
        return str(urllib.request.urlopen(url, timeout=5).status)
    except urllib.error.HTTPError as exc:
        return str(exc.code)
    except OSError as exc:
        return type(getattr(exc, "reason", exc)).__name__


def main():
    given = json.loads(os.environ["REACH"])
    proxy = int(os.environ["https_proxy"].rpartition(":")[2])
    if not given["told"]:
        for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
            del os.environ[name]
    with open("reports", "a+") as reports:
        print(json.dumps({
            "network": os.readlink("/proc/self/ns/net"),
            "tcp": {a: _tried(socket.AF_INET, (a, given["port"])) for a in given["addresses"]},
            "abstract": _tried(socket.AF_UNIX, "\0" + given["abstract"]),
            "fetched": _fetched(f"http://127.0.0.1:{given['port']}/"),
            "proxy": [_asked(proxy, f"127.0.0.1:{given['port']}"), _asked(proxy, OTHER_HOST)],
        }), file=reports, flush=True)
        reports.seek(0)
        if len(reports.readlines()) == 1:
            sys.exit("API Error: 529 Overloaded")
    print(json.dumps({"type": "result", "subtype": "success", "result": "done"}))


if __name__ == "__main__":
    main()
