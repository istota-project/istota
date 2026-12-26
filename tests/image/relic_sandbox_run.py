"""Run inside the browser image: the relic probe in real Chrome, with a DNS server that listens.

`/probe` holds `tests/support/relic_probe` and `policy.py`. The last stdout line
is the probe's report. An argument is a header to leave off both documents. The opener case needs a click, so it is driven here.
The image's Chrome policy is taken away first: it turns WebRTC's UDP off, which
a reader's own browser does not.
"""

import importlib.util
import json
import shutil
import sys
import time
from pathlib import Path

from patchright.sync_api import sync_playwright

FLAGS = ["--no-sandbox"]


def run():
    shutil.rmtree("/etc/opt/chrome/policies")
    spec = importlib.util.spec_from_file_location("relic_probe_server", "/probe/server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    probe = server.Probe(server.load_policy(Path("/probe/policy.py")), lan=server.lan_address(),
                         zone=".probe.example", main_wait=6000,
                         without=tuple(sys.argv[1:]))
    probe.serve_dns()
    with sync_playwright() as playwright:
        # A profile on disk, as a reader has: Chrome's predictor is off without one.
        browser = playwright.chromium.launch_persistent_context(
            "/tmp/relic-probe-profile", executable_path="/usr/bin/google-chrome", headless=True, args=FLAGS,
            # Playwright turns off the predictor, which is what `preconnect` and `dns-prefetch` use.
            ignore_default_args=["--disable-background-networking"])
        page = browser.new_page()
        page.goto(f"{probe.own}/start?label=image")
        page.wait_for_url("**/results", timeout=240_000)
        for mode in server.MODES:
            page.goto(f"{probe.sink_url}/opener?{mode}")
            page.click("button")
            time.sleep(3)
        browser.close()
    print(json.dumps(probe.results()))


if __name__ == "__main__":
    run()
