"""The viewer's document: the page around a relic's frame, and the ones that say why there is none.

The page itself is `web/src/relic-viewer/`, built into `viewer.js` and
`viewer.css` beside the render bundles (`webui/static_dir.resolve_render_dir`).
What is made here is only the shell those two fill: the title, and the view as
JSON in one attribute. Both are escaped, since the agent chose the title.
"""

from __future__ import annotations

import hashlib
import html
import json
from collections.abc import Mapping
from dataclasses import dataclass

from istota.webui.static_dir import resolve_render_dir

# What is left on screen where the script does not run at all.
NO_SCRIPT = "This page needs JavaScript and an up-to-date browser."


@dataclass(frozen=True)
class Asset:
    path: str
    content: bytes


@dataclass(frozen=True)
class Assets:
    script: Asset
    style: Asset


def assets() -> Assets | None:
    """The built bundle, or None when it is not there.

    Read on every page, so a rebuilt bundle is served without a restart, and
    named by its content, so a browser can keep each file for good.
    """
    folder = resolve_render_dir() / "relic-viewer"
    try:
        return Assets(*(_asset((folder / f"viewer.{kind}").read_bytes(), kind) for kind in ("js", "css")))
    except OSError:
        return None


def _asset(content: bytes, kind: str) -> Asset:
    return Asset(f"/istota/relics/viewer-{hashlib.sha256(content).hexdigest()[:16]}.{kind}", content)


def page(view: Mapping[str, object], title: str, files: Assets, *, manifest: str | None = None) -> str:
    """The document that shows ``view``, which `web/src/relic-viewer/view.ts` reads."""
    # Without `use-credentials` a browser asks for the manifest with no cookie, and is refused.
    link = f'<link rel="manifest" href="{manifest}" crossorigin="use-credentials">\n' if manifest else ""
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        # The script sets it to the theme. The iOS app takes its status bar's colour from it.
        '<meta name="theme-color" content="#1a1a1a">\n'
        f"<title>{html.escape(title)}</title>\n"
        f'<link rel="icon" href="/istota/favicon.png">\n{link}'
        f'<link rel="stylesheet" href="{files.style.path}">\n'
        f'<script type="module" src="{files.script.path}"></script>\n</head>\n'
        f'<body>\n<main data-view="{html.escape(json.dumps(view))}">{NO_SCRIPT}</main>\n</body>\n</html>\n'
    )
