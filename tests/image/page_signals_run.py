"""Run inside the browser image: what real Chrome reports as a document's HTTP status (#1421).

`browsing.page_signals` reads it from the navigation timing entry, which no
stub can witness. A loopback server answers a refusal, a redirect to one, an
ordinary page and a PDF; the last stdout line is a JSON report.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from patchright.sync_api import sync_playwright

import browsing

NOTICE = "<p>Your request was blocked</p>" + "<p>Automated access is not permitted.</p>" * 80
PAGES = {
    "/ok": (200, "text/html", "<p>An ordinary page</p>"),
    "/blocked": (403, "text/html", NOTICE),
    "/long": (403, "text/html", "<p>A long read, served whole.</p>" * 400),
    "/svg": (403, "image/svg+xml", '<svg xmlns="http://www.w3.org/2000/svg"/>'),
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/blocked")
            self.end_headers()
            return
        status, kind, body = PAGES.get(self.path, (404, "text/html", "<p>Not here</p>"))
        body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "max-age=600")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    report = {}

    def read(name):
        signals = browsing.page_signals(page)
        report[name] = [signals.get("http_status"), signals.get("looks_blocked", False)]

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome", headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        read("blank")
        for name in ("ok", "blocked", "moved", "long", "svg", "missing"):
            page.goto(f"{base}/{name}")
            read(name)
        page.goto(f"{base}/blocked")
        page.goto(f"{base}/ok")
        page.evaluate("history.pushState({}, '', '/blocked')")
        read("in_page")
        page.go_back()
        page.go_back()
        read("back")
        browser.close()
    server.shutdown()
    print(json.dumps(report))


if __name__ == "__main__":
    run()
