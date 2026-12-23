"""Run as root inside the browser service: hosts that fail in the ways a site can (#1440).

Every name is one the test granted, on the container's own address, so nothing
leaves it. The certificate is trusted through Chrome's managed policy, which
Chrome reads when it starts, so this runs before the first browse. Prints
``ready`` and serves until the container goes.
"""

import base64
import http.server
import json
import socket
import ssl
import subprocess
import threading
import time

REFUSED, SLOW, SITE = "refused.internal", "slow.internal", "site.internal"
CLOSED_PORT, SLOW_PORT, HTTPS_PORT, HTTP_PORT = 18090, 18091, 18443, 18080
POLICY = "/etc/opt/chrome/policies/managed/test-ca.json"


def own_address():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))
        return probe.getsockname()[0]
    finally:
        probe.close()


ADDRESS = own_address()


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        status, headers, body = 407, {}, b""
        if self.path == "/407-asking":
            headers = {"Proxy-Authenticate": 'Basic realm="site"'}
        elif self.path == "/frame":
            status = 200
            body = f"<h1>Page behind a frame</h1><iframe src='https://{REFUSED}:{CLOSED_PORT}/'></iframe>".encode()
        elif self.path == "/moved":
            status, headers = 302, {"Location": f"https://{REFUSED}:{CLOSED_PORT}/next"}
        elif self.path in ("/script-moved", "/script-moved-slow"):
            target = f"{SLOW}:{SLOW_PORT}" if self.path.endswith("slow") else f"{REFUSED}:{CLOSED_PORT}"
            status = 200
            body = f"<script>location = 'https://{target}/next'</script>".encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def serve(port, context=None):
    server = http.server.ThreadingHTTPServer((ADDRESS, port), Site)
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    with open("/etc/hosts", "a") as hosts:
        hosts.writelines(f"{ADDRESS} {name}\n" for name in (REFUSED, SLOW, SITE))

    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-days", "2",
         "-nodes", "-subj", f"/CN={SITE}", "-addext", f"subjectAltName=DNS:{SITE}",
         "-keyout", "/tmp/site-key.pem", "-out", "/tmp/site-cert.pem"], check=True, capture_output=True)
    with open("/tmp/site-cert.pem") as pem:
        der = ssl.PEM_cert_to_DER_cert(pem.read())
    with open(POLICY, "w") as policy:
        json.dump({"CACertificates": [base64.b64encode(der).decode()]}, policy)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/tmp/site-cert.pem", "/tmp/site-key.pem")
    serve(HTTPS_PORT, context)
    serve(HTTP_PORT)

    # A full accept queue: Linux drops the next SYN, as a filtering firewall does.
    slow = socket.socket()
    slow.bind((ADDRESS, SLOW_PORT))
    slow.listen(0)
    queued = []
    for _ in range(4):
        sock = socket.socket()
        sock.setblocking(False)
        sock.connect_ex((ADDRESS, SLOW_PORT))
        queued.append(sock)

    print("ready", flush=True)
    while True:
        time.sleep(3600)


main()
