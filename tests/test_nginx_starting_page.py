"""The page the stack's nginx shows while the web service is restarting.

nginx serves `docker/nginx/starting.html` itself, so the page can reach nothing
the app serves: the sigil is inlined and the pre-paint script is a copy of the
web app's. These tests hold both copies to their sources; the colour tokens are
held to the app's in `web/src/lib/styles/startingPage.test.ts`, which reads the
installed `@minot/ui` sheet the way the app's own token tests do. What nginx
does with the page is `tests/image/test_nginx_starting_page.py`.
"""

from __future__ import annotations

import base64
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PAGE = REPO / "docker" / "nginx" / "starting.html"
APP_HTML = REPO / "web" / "src" / "app.html"
TEMPLATE = REPO / "docker" / "nginx" / "istota.conf.template"
SIGIL = REPO / "web" / "static" / "octopus-sigil.webp"


def _head_script(html: str) -> list[str]:
    """The first inline `<script>` in the head, one stripped line each, blanks dropped."""
    head = html.split("</head>", 1)[0]
    found = re.search(r"<script>(.*?)</script>", head, re.S)
    assert found, "no inline script in the head"
    return [line.strip() for line in found.group(1).splitlines() if line.strip()]


def _locations(conf: str) -> dict[str, str]:
    """Each `location` block's body, keyed by its match text."""
    blocks = {}
    for match in re.finditer(r"^location\s+([^{]+?)\s*\{(.*?)^\}", conf, re.M | re.S):
        blocks[match.group(1)] = match.group(2)
    return blocks


def test_the_inlined_sigil_is_the_apps_sigil():
    page = PAGE.read_text()
    found = re.search(r'src="data:image/webp;base64,([A-Za-z0-9+/=]+)"', page)
    assert found, "no inlined sigil"
    assert base64.b64decode(found.group(1)) == SIGIL.read_bytes()


def test_the_pre_paint_script_is_the_web_apps():
    # The theme, the text scale and the iOS app's viewport lock, as the app
    # itself applies them before its first paint.
    app_script = _head_script(APP_HTML.read_text())
    assert any("IstotaApp" in line for line in app_script)
    assert _head_script(PAGE.read_text()) == app_script


def test_the_page_loads_nothing_from_elsewhere():
    page = PAGE.read_text()
    assert not re.search(r'(?:src|href)="/', page)
    assert "<link" not in page


# The pages under /istota/auth/, carved out of /istota/ for their body cap
# (ISSUE-777), are still web UI pages, and the Mac app opens /istota/auth/local
# before `web` is up.
WEB_UI_LOCATIONS = {"/istota/", "/istota/auth/"}
# Under /istota/ but not pages: the chat stream and the browser console's
# websocket are APIs, and set-password's, a secret link's, the signed-out
# pages' calls, the calendar feed's and a relic's access logs are off, which an internal
# redirect to the page would undo.
NOT_WEB_UI_PAGES = {
    "/istota/api/chat/",
    "= /istota/api/admin/browsers/console",
    "= /istota/auth/set-password",
    "= /istota/secret",
    "^~ /istota/public/api/",
    "= /istota/public/api/credential-link",
    "^~ /istota/calendar/",
    "^~ /istota/relics/",
}


def test_only_the_web_ui_falls_back_to_the_page():
    locations = _locations(TEMPLATE.read_text())
    for name, body in locations.items():
        if name in WEB_UI_LOCATIONS:
            assert "error_page 502 =503 /_istota_starting;" in body, name
        else:
            assert "error_page" not in body, f"{name} must keep nginx's plain error"


def test_every_web_ui_location_keeps_the_page_and_relative_redirects():
    """A new carve-out of /istota/ must say which of the two lists it is on."""
    locations = _locations(TEMPLATE.read_text())
    under = {name for name, body in locations.items()
             if name.removeprefix("= ").removeprefix("^~ ").startswith("/istota/") and "proxy_pass http://$upstream_web;" in body}
    assert under == WEB_UI_LOCATIONS | NOT_WEB_UI_PAGES
    for name in WEB_UI_LOCATIONS:
        assert "error_page 502 =503 /_istota_starting;" in locations[name], name
        assert "absolute_redirect off;" in locations[name], name


def test_the_mac_apps_address_keeps_its_code_through_the_starting_page():
    """The Mac app opens /istota/auth/local#<code> while `web` may still be
    starting. nginx answers that address with this page, which reloads the
    same address once the app is up, so the fragment the code is in survives
    to the signed-out page that reads it."""
    from tests.test_web_auth_deployment import nginx_location_for

    block = nginx_location_for(TEMPLATE.read_text(), "/istota/auth/local")
    assert "error_page 502 =503 /_istota_starting;" in block
    page = PAGE.read_text()
    assert "location.reload()" in page
    assert "fetch(location.href" in page
    # Navigating anywhere by URL would drop the fragment.
    assert not re.search(r"location\.(?:href\s*=[^=]|assign\(|replace\()", page)


def test_the_page_location_is_internal_and_marks_its_answer():
    body = _locations(TEMPLATE.read_text())["= /_istota_starting"]
    assert "internal;" in body
    assert "alias /etc/istota-nginx/starting.html;" in body
    assert "X-Istota-Upstream" in body
    assert "Retry-After" in body
    # add_header here replaces the server level's, so the robots header is repeated.
    assert 'X-Robots-Tag "noindex, nofollow" always;' in body


def test_the_poll_reloads_on_the_marker_nginx_sets():
    assert "res.headers.get('X-Istota-Upstream')" in PAGE.read_text()
