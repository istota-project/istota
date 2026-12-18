"""The pages a signed-out reader sees never zoom in the iOS app (ISSUE-821).

Every such page is the web app's now, and the app locks the viewport before
first paint in `web/src/app.html` (ISSUE-818), and in the iOS sign-in sheet
through `PublicPage.svelte` and `zoomPin.lockViewportZoom` (its vitest). What is
left here is the one page the app does not serve: nginx's starting page, whose
pre-paint script `tests/test_nginx_starting_page.py` holds to app.html's.
Running that script under an app and a browser UA is
`web/src/lib/authPageZoom.test.ts`. In a browser these pages lose only
double-tap zoom; pinch-zoom stays.
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ZOOM_PIN = REPO / "web" / "src" / "lib" / "zoomPin.ts"
APP_HTML = REPO / "web" / "src" / "app.html"
STARTING = REPO / "docker" / "nginx" / "starting.html"


def _locked() -> str:
    found = re.search(r"export const VIEWPORT_LOCKED =\s*'([^']+)';", ZOOM_PIN.read_text())
    assert found, "VIEWPORT_LOCKED not found in zoomPin.ts"
    return found[1]


def test_the_app_locks_to_zoom_pins_viewport():
    assert f"'{_locked()}'" in APP_HTML.read_text()


def test_the_starting_page_takes_no_double_tap_zoom():
    assert re.search(r"^\* \{[^}]*touch-action: manipulation;", STARTING.read_text(), re.M)


def test_the_starting_page_is_locked_before_first_paint():
    head = STARTING.read_text().split("</head>", 1)[0]
    viewport = head.index('name="viewport"')
    script = head.index("<script>")
    assert viewport < script
    assert "IstotaApp" in head[script:]
    assert f"'{_locked()}'" in head[script:]
