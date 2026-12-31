"""The browser image's Chrome is pinned, and the pin has passed the live
challenge check (#1394).

Chrome 159 stopped clearing Cloudflare's checkbox, and every update installed
whatever was stable, so nobody chose it. `scripts/bump-chrome.sh` is the way to
move the pin: it writes the Dockerfile and `chrome-verified` together, after the
challenge was cleared, so a pin edited by hand fails here. The script's own
runs need Docker and the network, and are stubbed.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
BROWSER = REPO / "docker" / "browser"
PIN = re.compile(r"^ARG CHROME_VERSION=(.*)$", re.MULTILINE)

DOCKER_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_CALLS"
case "$1 $*" in
  *"/browse"*) printf '%s' "$STUB_ANSWER" ;;
  "logs "*) printf '%s\n' "$STUB_LOG" ;;
esac
"""


def _pin(browser: Path) -> str:
    pins = PIN.findall((browser / "Dockerfile").read_text())
    assert len(pins) == 1, pins
    return pins[0]


def test_the_pin_is_exact_and_is_the_version_that_was_verified():
    pin = _pin(BROWSER)
    assert re.fullmatch(r"\d+(\.\d+){3}", pin)
    verified = (BROWSER / "chrome-verified").read_text().split()[0]
    assert pin == verified, "move the pin with scripts/bump-chrome.sh, which tests it first"


def test_both_stages_install_the_pin_and_nothing_fetches_current():
    text = (BROWSER / "Dockerfile").read_text()
    assert len(re.findall(r"^ARG CHROME_VERSION$", text, re.MULTILINE)) == 2
    assert text.count("google-chrome-stable_${CHROME_VERSION}-1_${arch}.deb") == 2
    assert "stable_current" not in text


def test_the_image_has_none_of_the_fonts_only_playwright_installs():
    # Cloudflare turned the browser away with these (BOT_DETECTION.md, "Fonts").
    words = (BROWSER / "Dockerfile").read_text().split()
    playwright = {"fonts-unifont", "fonts-ipafont-gothic", "fonts-wqy-zenhei",
                  "fonts-tlwg-loma-otf", "fonts-freefont-ttf"}
    assert not playwright & set(words)
    assert "fonts-dejavu" in words


def test_the_api_logs_the_line_the_script_waits_for():
    source = (BROWSER / "browse_api.py").read_text()
    assert '"Challenge solve on %s: cleared %s"' in source and '"after a press" if did_press' in source
    assert "cleared after a press" in (REPO / "scripts" / "bump-chrome.sh").read_text()


def test_compose_cannot_override_the_pin():
    assert "CHROME_VERSION" not in (REPO / "docker" / "docker-compose.yml").read_text()


@pytest.fixture
def bump(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(REPO / "scripts" / "bump-chrome.sh", root / "scripts")
    (root / "docker" / "browser").mkdir(parents=True)
    for name in ("Dockerfile", "chrome-verified"):
        shutil.copy(BROWSER / name, root / "docker" / "browser")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("curl", "#!/bin/bash\nexit ${STUB_CURL_RC:-0}\n")):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)

    def run(arg, answer='{"status": "ok"}', log="Challenge solve on 1a2b: cleared after a press", **env):
        result = subprocess.run(
            ["bash", str(root / "scripts" / "bump-chrome.sh"), arg], capture_output=True, text=True, timeout=60,
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "STUB_CALLS": str(tmp_path / "calls"),
                 "STUB_ANSWER": answer, "STUB_LOG": log, **env},
        )
        browser = root / "docker" / "browser"
        return result, _pin(browser), (browser / "chrome-verified").read_text().split()[0]

    run.calls = tmp_path / "calls"
    return run


NEW = "999.0.1.2"


def test_a_version_that_clears_every_run_moves_the_pin_and_the_record(bump):
    result, pin, verified = bump(NEW)
    assert result.returncode == 0, result.stderr
    assert (pin, verified) == (NEW, NEW)
    calls = bump.calls.read_text()
    assert f"--build-arg CHROME_VERSION={NEW}" in calls
    assert calls.count("run -d") == 3


@pytest.mark.parametrize("answer, log, said", [
    ('{"status": "captcha", "challenge_press": "still_challenged"}', "Challenge detected", "still_challenged"),
    ("", "Challenge detected", "no answer"),
    ('{"status": "ok"}', "Challenge resolved", "pressed no challenge"),
    ('{"status": "ok"}', "Challenge solve on 1a2b: cleared without a press", "pressed no challenge"),
])
def test_anything_else_leaves_the_pin(bump, answer, log, said):
    result, pin, verified = bump(NEW, answer=answer, log=log)
    assert result.returncode == 1
    assert said in result.stderr
    assert pin == verified == _pin(BROWSER)


def test_a_version_google_does_not_serve_is_refused_before_a_build(bump):
    result, pin, _ = bump(NEW, STUB_CURL_RC="22")
    assert result.returncode == 1 and "does not serve" in result.stderr
    assert pin == _pin(BROWSER) and not bump.calls.exists()


@pytest.mark.parametrize("arg", ["159", "stable", "159.0.8154.112;id"])
def test_only_an_exact_version_is_taken(bump, arg):
    assert bump(arg)[0].returncode == 64


def test_check_tests_the_pinned_version(bump):
    result, pin, _ = bump("--check")
    assert result.returncode == 0, result.stderr
    assert pin == _pin(BROWSER) and f"CHROME_VERSION={pin}" in bump.calls.read_text()
