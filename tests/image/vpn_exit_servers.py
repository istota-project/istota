"""Run as root inside the browser service: the VPN's proxy, two relays and the sites behind them.

The test puts ``vpn``, the relays' names and the sites' into ``/etc/hosts``. The
sites have public addresses, so the egress proxy asks the VPN for them, and
nothing leaves the container. A site says which way it was read. Each CONNECT
is printed, and ``ready`` first. The certificate is trusted through Chrome's
managed policy, which Chrome reads when it starts, so this runs before the
first browse.

`/page` is a page with a script, a service worker and a WebSocket on hosts of
their own, which says what cookies it was sent and sets one. ``wiki.internal`` is
a site on this container's own network.
"""

import base64
import http.server
import ipaddress
import json
import socket
import ssl
import subprocess
import threading

PROXY = ("127.0.0.1", 8888)
RELAYS = ("10.124.0.102:1080", "10.124.0.104:1080")
# `http.example.com`, which has no https.
PLAIN_ONLY = "93.184.216.41"
PLAIN_PORTS = {"default": 18180, "relay": 18181}
TLS_PORTS = {"default": 18543, "relay": 18544}
OWN_PORT = 18182
SITES = ("exit.example", "plain.example", "script.example", "worker.example", "socket.example",
         "challenges.cloudflare.com", "both.example.com")
POLICY = "/etc/opt/chrome/policies/managed/test-ca.json"


PAGE = """<!doctype html><title>{said}</title><h1>{said}</h1><p>Cookies sent: {cookies}.</p>
<script src="https://script.example/part.js"></script>
<script>
(async () => {{
  const ended = (target, names) => new Promise(resolve => {{
    names.forEach(name => target.addEventListener(name, resolve)); setTimeout(resolve, 5000);
  }});
  await ended(new WebSocket('wss://socket.example/'), ['open', 'error']);
  const image = new Image();
  const refused = ended(image, ['load', 'error']);
  image.src = 'http://127.0.0.1:9400/asked-by-a-page';
  await refused;
  const worker = await navigator.serviceWorker.register('/worker.js').catch(error => String(error));
  await navigator.serviceWorker.ready;
  document.body.append(typeof worker === 'string' ? worker : ' Worker ready.');
  document.body.insertAdjacentHTML('beforeend', '<i id="done"></i>');
}})();
</script>"""
WORKER = """self.addEventListener('install', event => event.waitUntil(
  fetch('https://worker.example/asked', {mode: 'no-cors'}).catch(() => null)));"""


# A challenge as Cloudflare lays one out: its title, and a 300x65 frame of its
# host's with the checkbox at the left. A real press on the box clears it, or
# leads to another host, or changes nothing, by the page's name.
CHALLENGE = """<!doctype html><title>Just a moment...</title>
<body style="margin:0"><iframe src="https://challenges.cloudflare.com/widget" width="300" height="65"
  style="border:0;position:absolute;left:300px;top:200px"></iframe>
<script>
addEventListener('message', async event => {
  await fetch('/pressed');
  if (location.pathname === '/challenge-stays') return;
  if (location.pathname === '/challenge-moves') return location.assign('https://exit.example/');
  document.cookie = 'cleared=1; path=/';
  location.reload();
});
</script>"""
WIDGET = """<!doctype html><body style="margin:0">
<div id="box" style="position:absolute;left:10px;top:20px;width:24px;height:24px;border:1px solid"></div>
<script>box.addEventListener('mousedown', event => event.isTrusted && parent.postMessage('pressed', '*'));</script>"""
# The user's own page, which a press meant for another window would reach.
OWN_PAGE = """<!doctype html><title>The user's own page</title><body style="margin:0;height:100vh">Signed in.
<script>addEventListener('mousedown', () => fetch('/own-page-pressed'));</script>"""


def make_pdf(line):
    stream = f"BT /F1 12 Tf 72 720 Td ({line}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def content(path, host, way, cookies):
    """``(content type, body)`` for a path."""
    said = f"{host} read by the {way}"
    if path.endswith(".pdf"):
        return "application/pdf", make_pdf(said)
    if path == "/part.js":
        return "text/javascript", f"document.body.append('Script by the {way}.')".encode()
    if path == "/worker.js":
        return "text/javascript", WORKER.encode()
    if path == "/widget":
        return "text/html", WIDGET.encode()
    if path == "/own-page":
        return "text/html", OWN_PAGE.encode()
    if path in ("/challenge-stays", "/challenge-moves") or (
            path == "/challenge" and "cleared=1" not in (cookies or "")):
        return "text/html", CHALLENGE.encode()
    if path == "/page":
        return "text/html", PAGE.format(said=said, cookies=cookies or "none").encode()
    return "text/html", f"<h1>{said}</h1>".encode()


def serve_site(way, port, context=None, address="127.0.0.1"):
    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            host = self.headers["Host"].split(":")[0]
            if self.path.endswith("pressed"):
                print("PRESS", self.path, way, flush=True)
            kind, body = content(self.path, host, way, self.headers["Cookie"])
            self.send_response(200)
            self.send_header("Content-Type", kind)
            if self.path == "/page":
                self.send_header("Set-Cookie", f"read_by={way}; Max-Age=3600; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer((address, port), Site)
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def exactly(client, count):
    data = b""
    while len(data) < count:
        more = client.recv(count - len(data))
        if not more:
            raise ConnectionError
        data += more
    return data


def pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def tunnel(client, way, port):
    ports = TLS_PORTS if port == 443 else PLAIN_PORTS
    site = socket.create_connection(("127.0.0.1", ports[way]))
    threading.Thread(target=pump, args=(client, site), daemon=True).start()
    pump(site, client)


def answer(client):
    try:
        # gluetun closes a connection that has said nothing for a second.
        client.settimeout(1)
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            head += exactly(client, 1)
        client.settimeout(None)
        target = head.split(b" ", 2)[1].decode()
        print("CONNECT", target, flush=True)
        host, _, port = target.rpartition(":")
        if host.startswith("10.") and target not in RELAYS:
            client.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            client.close()
            return
        if target == f"{PLAIN_ONLY}:443":
            client.close()
            return
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        if target not in RELAYS:
            tunnel(client, "default", int(port))
            return
        assert exactly(client, 3) == b"\x05\x01\x00"
        client.sendall(b"\x05\x00")
        assert exactly(client, 4) == b"\x05\x01\x00\x01"
        site, port = ipaddress.ip_address(exactly(client, 4)), int.from_bytes(exactly(client, 2), "big")
        print("RELAY", f"{site}:{port}", flush=True)
        if (str(site), port) == (PLAIN_ONLY, 443):
            client.sendall(b"\x05\x05\x00\x01" + bytes(6))
            client.close()
            return
        client.sendall(b"\x05\x00\x00\x01" + bytes(6))
        tunnel(client, "relay", port)
    except (OSError, AssertionError):
        client.close()


def main():
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-days", "2",
         "-nodes", "-subj", "/CN=exit.example",
         "-addext", "subjectAltName=" + ",".join(f"DNS:{name}" for name in SITES),
         "-keyout", "/tmp/site-key.pem", "-out", "/tmp/site-cert.pem"], check=True, capture_output=True)
    with open("/tmp/site-cert.pem") as pem:
        der = ssl.PEM_cert_to_DER_cert(pem.read())
    with open(POLICY, "w") as policy:
        json.dump({"CACertificates": [base64.b64encode(der).decode()]}, policy)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/tmp/site-cert.pem", "/tmp/site-key.pem")
    for way in ("default", "relay"):
        serve_site(way, PLAIN_PORTS[way])
        serve_site(way, TLS_PORTS[way], context)

    own = socket.gethostbyname(socket.gethostname())
    with open("/etc/hosts", "a") as hosts:
        hosts.write(f"{own} wiki.internal\n")
    serve_site("own network", OWN_PORT, address=own)

    proxy = socket.create_server(PROXY)
    print("ready", flush=True)
    while True:
        client, _ = proxy.accept()
        threading.Thread(target=answer, args=(client,), daemon=True).start()


main()
