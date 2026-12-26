"""A hostile relic in real Chrome: what the frame, the policies and the headers let out.

`tests/support/relic_probe` tries each way out twice, unprotected and as a
relic, against listeners of its own. The unprotected arm is the control inside
every run: a way out it never took is not counted as closed.

Negative control: `RELIC_PROBE_WITHOUT=Connection-Allowlist` leaves that header
off the relic, and `test_nothing_leaves_a_relic` goes red with `preconnect`,
`dnsprefetch`, `prerender` and WebRTC.
"""

import json
import os
from pathlib import Path

import pytest

from .conftest import REPO, assert_ok, run_in
from .test_browser_image import browser_image  # noqa: F401 - the fixture

pytestmark = pytest.mark.image

# The ways out the unprotected arm has to take, or the run proves nothing about them.
MUST_REACH = {
    "fetch", "xhr", "beacon", "websocket", "eventsource", "image", "css-background", "css-import", "stylesheet",
    "font", "script", "import", "video", "audio", "track", "object", "embed", "iframe", "svg-image", "prefetch",
    "preload", "modulepreload", "prerender", "ping", "form-in-frame", "worker-fetch", "worker-import",
    "srcdoc-fetch", "blank-fetch", "preconnect", "dnsprefetch", "rtc", "rtc-blank", "rtc-srcdoc", "opener",
    "nav-location", "nav-replace", "nav-refresh", "nav-link", "nav-form", "nav-form-get", "nav-blob", "nav-data",
    "nav-javascript", "nav-write", "nav-own-redirect", "nav-from-child", "nav-top", "nav-top-link", "nav-top-form",
}
INSIDE = {"cookie", "localStorage", "indexedDB", "caches", "parent-dom", "top-storage", "service-worker"}


@pytest.fixture(scope="module")
def report(browser_image, tmp_path_factory):  # noqa: F811
    probe = tmp_path_factory.mktemp("relic-probe")
    sources = [*(REPO / "tests" / "support" / "relic_probe").glob("*.js"),
               REPO / "tests" / "support" / "relic_probe" / "server.py", REPO / "src" / "istota" / "relics" / "policy.py"]
    for source in sources:
        (probe / source.name).write_bytes(source.read_bytes())
    script = Path(__file__).with_name("relic_sandbox_run.py").read_text()
    without = os.environ.get("RELIC_PROBE_WITHOUT", "").split()
    result = run_in(browser_image, ["-c", script, *without], entrypoint="python", timeout=400,
                    volumes=[(probe, "/probe", "ro")], docker_args=["--dns", "127.0.0.1"])
    return json.loads(assert_ok(result, "relic probe").strip().splitlines()[-1])


def _said(report, mode):
    return {entry["vector"]: entry.get("ok") for entry in report["said"] if entry["mode"] == mode and "vector" in entry}


def test_the_unprotected_page_gets_out_every_way(report):
    assert MUST_REACH - set(report["reached"]["c"]) == set()
    assert {name for name in INSIDE if not _said(report, "c").get(name)} == set()


def test_nothing_leaves_a_relic(report):
    assert report["reached"]["p"] == {}
    # The control's two calls carried the session; the relic's never arrived.
    calls = {request["path"].rsplit("-", 1)[1]: request["cookie"] for request in report["own_requests"]}
    assert calls == {"c": True}


def test_a_relic_has_no_origin_and_nothing_of_the_viewers(report):
    said = _said(report, "p")
    assert said["ready"] is True, "the probe did not run as a relic"
    assert {name for name in INSIDE if said.get(name) is not False} == set()


def test_what_a_relic_is_meant_to_do_works(report):
    works = {name: ok for name, ok in _said(report, "p").items() if name.startswith("works-")}
    assert len(works) == 10 and all(works.values()), works
