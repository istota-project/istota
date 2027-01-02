#!/usr/bin/env python3
"""Show a folder of mails as the reading engine renders them, on one page.

    uv run python scripts/reading_preview.py DIR OUT.html [--pictures]

Each `.eml` file in DIR gets a row with its three views side by side: Clean, Text
and Original. The switch at the top changes the whole page between the dark and
the light theme. A mail with a mailing list's headers is read as a newsletter and
any other as a letter, as `istota.reading.profiles` has them.

OUT.html is the only file written. It holds your mail, so it is readable by you
alone and is refused inside a checkout of this repository. Delete it when you are
done.

Opening the page loads nothing: pictures are blocked, except those a mail holds in
its own HTML as `data:`. With `--pictures` your browser loads the remote ones
straight from their senders, tracking pictures of the Original included, so the
senders see that you opened the mail. Pictures attached to a mail are then shown
too.

The page needs the web app's packages for the design system's stylesheets
(`npm ci` in `web/`).
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import sys
from collections.abc import Callable
from html import escape
from pathlib import Path
from urllib.parse import unquote

from istota.lib.image_sniff import sniff_raster
from istota.reading.original import ORIGINAL_SANDBOX, original_csp, original_document
from istota.reading.profiles import LETTER, NEWSLETTER
from istota.reading.render import Body, Options, Reading, render

REPO = Path(__file__).resolve().parents[1]
MINOT = REPO / "web/node_modules/@minot/ui/dist/styles"
APP = REPO / "web/src/lib/styles"

# `original_csp` names a picture route, and a file has none.
_ROUTE = "https://preview.invalid/istota/api/preview/"
# A frame ignores these two in a <meta>, and the browser says so in its console.
_HEADER_ONLY = ("frame-ancestors ", "sandbox ")
# Nothing here reads the document, so it gets no origin of ours either.
SANDBOX = ORIGINAL_SANDBOX.replace("allow-same-origin ", "")

_PAGE_CSS = """
body { display: block; height: auto; min-height: 100%; overflow: auto; padding: var(--space-4); }
.switch { position: sticky; top: 0; z-index: var(--z-sticky); display: flex; gap: var(--space-4);
  padding-block: var(--space-2); background: var(--surface-base); }
.mail { margin-top: var(--space-6); padding-top: var(--space-4); border-top: 1px solid var(--border-default); }
.mail > p { margin: var(--space-1) 0 0; }
.views { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--space-6);
  margin-top: var(--space-4); }
.view { min-width: 0; max-width: 40rem; color: var(--text-reading); }
.view > h3 { margin-bottom: var(--space-2); }
.view iframe { position: sticky; top: var(--space-8); display: block; width: 100%; height: 80vh;
  border: 0; border-radius: var(--radius-sm); }
.reading-quoted > summary { cursor: pointer; color: var(--text-muted); }
@media (max-width: 60rem) { .views { grid-template-columns: minmax(0, 1fr); } }
"""


class _Pictures:
    """Where the pictures of one mail are.

    `render` writes only addresses below `/istota/api/`, and that check stays as it
    is. So it is given one that stands for the picture, and `put_in` writes the real
    one into the finished HTML. The token keeps a mail from naming one itself.
    """

    def __init__(self, attached: dict[str, bytes]) -> None:
        self._attached = attached
        self._place = f"/istota/api/preview/{secrets.token_hex(16)}/"
        self._addresses: list[str] = []

    def image_url(self, address: str) -> str | None:
        if address.lower().startswith("cid:"):
            data = self._attached.get(unquote(address[4:]), b"")
            kind = sniff_raster(data)
            if kind is None:
                return None
            address = f"data:{kind};base64,{base64.b64encode(data).decode('ascii')}"
        self._addresses.append(address)
        return f"{self._place}{len(self._addresses) - 1}"

    def put_in(self, html: str) -> str:
        return re.sub(
            f'(?<= src="){re.escape(self._place)}([0-9]+)(?=")',
            lambda m: escape(self._addresses[int(m[1])]), html,
        )


def policy(pictures: bool) -> str:
    """The Original's policy, for a `<meta>`. The page has the same one."""
    written = original_csp(_ROUTE).replace(_ROUTE, "http: https:" if pictures else "")
    return "; ".join(
        " ".join(directive.split())
        for directive in written.split("; ") if not directive.startswith(_HEADER_ONLY)
    )


def _meta(pictures: bool) -> str:
    return (
        f'<meta http-equiv="Content-Security-Policy" content="{escape(policy(pictures))}">'
        '<meta name="referrer" content="no-referrer">'
    )


def _body_part(reading: Reading, view: str) -> str:
    classes = "reading-body prose" + (" text-view" if view == "text" else "")
    if reading.blocked_images:
        classes += " blocked-pictures"
    shown = f'<div class="{classes}">{reading.html or "<p>(empty)</p>"}</div>'
    if reading.quoted_html:
        shown += (
            '<details class="reading-quoted"><summary>Show quoted text</summary>'
            f'<div class="{classes}">{reading.quoted_html}</div></details>'
        )
    return shown


def _original_part(html: str | None, image_url: Callable, put_in: Callable, pictures: bool) -> tuple[str, str]:
    """The frame, and a remark for the line above the views."""
    if not html:
        return '<p class="muted">No HTML part, so there is no Original.</p>', ""
    original = original_document(html, image_url=image_url)
    if original.fell_back:
        return '<p class="muted">Too large or unreadable, so there is no Original.</p>', "no Original"
    # First in the head: a policy holds for what comes after it.
    document = put_in(original.html).replace("<head>", "<head>" + _meta(pictures), 1)
    frame = f'<iframe title="Original" sandbox="{SANDBOX}" srcdoc="{escape(document)}"></iframe>'
    blocked = original.blocked_images
    return frame, f"blocked in the Original: {blocked}" if blocked else ""


def mail_part(raw: bytes, name: str, *, pictures: bool) -> str:
    """One mail as a row of the page."""
    from istota.skills.email import MailMessage, _msg_to_email

    message = MailMessage.from_bytes(raw)
    email = _msg_to_email(message)
    profile = NEWSLETTER if email.marks.bulk else LETTER
    plain = next((
        part for part in message.obj.walk()
        if part.get_content_type() == "text/plain" and not part.get_filename()
    ), None)
    body = Body(
        email.body_html or None, email.body_text or None,
        plain_flowed=_parameter(plain, "format") == "flowed",
        plain_delsp=_parameter(plain, "delsp") == "yes",
    )
    found = _Pictures({a.content_id: a.payload for a in message.attachments if a.content_id})
    image_url = found.image_url if pictures else lambda address: None
    delivered_to = message.obj.get("Delivered-To")
    options = dict(
        subject=message.subject,
        own_address=str(delivered_to or (email.to[0] if len(email.to) == 1 else "")).strip(),
        list_post=str(message.obj.get("List-Post") or "") or None,
        image_url=image_url,
    )
    clean = render(body, Options(profile, **options))
    text = render(body, Options(profile, view="text", **options))
    original, remark = _original_part(body.html, image_url, found.put_in, pictures)
    remarks = [
        profile.name,
        "the plain part is shown, the HTML could not be read" if clean.fell_back else "",
        "quoted text folded" if clean.quoted_html else "",
        f"pictures blocked: {clean.blocked_images}" if clean.blocked_images else "",
        remark,
    ]
    sender = email.display_names.get(email.sender.lower(), "")
    return _row(
        email.subject,
        f"{sender} <{email.sender}>" if sender else email.sender,
        " · ".join(filter(None, [email.date, name])),
        " · ".join(filter(None, remarks)),
        (
            '<div class="views">'
            f'<section class="view"><h3 class="micro-label">Clean</h3>{found.put_in(_body_part(clean, "clean"))}</section>'
            f'<section class="view"><h3 class="micro-label">Text</h3>{_body_part(text, "text")}</section>'
            f'<section class="view"><h3 class="micro-label">Original</h3>{original}</section>'
            "</div>"
        ),
    )


def _parameter(part, name: str) -> str:
    return str(part.get_param(name) or "").strip().lower() if part is not None else ""


def _row(title: str, sender: str, where: str, remarks: str, views: str) -> str:
    lines = "".join(f'<p class="caption">{escape(line)}</p>' for line in (sender, where, remarks) if line)
    return f'<article class="mail"><h2 class="title-section">{escape(title)}</h2>{lines}{views}</article>\n'


def _styles() -> str:
    sheets = [
        MINOT / "tokens.css", APP / "app-tokens.css",
        MINOT / "primitives.css",
        APP / "markdown.css",  # Links in a post and a mail.
        APP / "reading.css",
    ]
    css = "\n".join(sheet.read_text(encoding="utf-8") for sheet in sheets) + _PAGE_CSS
    # No script runs on the page, so the switch is a radio button.
    return css.replace(":root[data-theme='light']", ":root:has(#light:checked)")


def page(files: list[Path], *, pictures: bool) -> tuple[str, int]:
    """The page for `files`, and how many of them could not be read."""
    rows: list[str] = []
    failed = 0
    for path in files:
        try:
            rows.append(mail_part(path.read_bytes(), path.name, pictures=pictures))
        except Exception as e:  # noqa: BLE001 — one file must not cost the others
            failed += 1
            print(f"{path.name}: could not be read ({type(e).__name__})", file=sys.stderr)
            rows.append(_row(path.name, "", "", f"Could not be read ({type(e).__name__}).", ""))
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8">{_meta(pictures)}'
        # Chromium looks up the host of each link on a page served over http.
        '<meta http-equiv="x-dns-prefetch-control" content="off">'
        '<meta name="viewport" content="width=device-width"><base target="_blank">'
        f"<title>Reading preview</title><style>{_styles()}</style></head><body>"
        '<h1 class="title-page">Reading preview</h1>'
        '<div class="switch" role="radiogroup" aria-label="Theme">'
        '<label><input type="radio" name="theme" checked> Dark</label>'
        '<label><input type="radio" name="theme" id="light"> Light</label></div>\n'
        f"{''.join(rows)}</body></html>\n"
    ), failed


def _refusal(folder: Path, out: Path) -> str | None:
    if not folder.is_dir():
        return f"{folder} is not a folder"
    if out.suffix.lower() not in (".html", ".htm"):
        return "OUT must end in .html"
    if not out.parent.is_dir():
        return f"{out.parent} is not a folder"
    # Any checkout, since a worktree can be inside another one.
    if any((parent / "src/istota").is_dir() for parent in out.resolve().parents):
        return "OUT is inside a checkout of this repository, where your mail could be committed"
    if not (MINOT / "tokens.css").is_file():
        return "the design system is not installed: run `npm ci` in web/"
    return None


def _write_private(out: Path, text: str) -> None:
    descriptor = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        # Before the mail is in it: the file may be there from before.
        os.fchmod(file.fileno(), 0o600)
        file.truncate()
        # A header may hold a lone surrogate, which has no UTF-8.
        file.write(text.encode("utf-8", "replace"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("folder", metavar="DIR", type=Path, help="the folder with the .eml files")
    parser.add_argument("out", metavar="OUT.html", type=Path, help="the page to write")
    parser.add_argument(
        "--pictures", action="store_true",
        help="show pictures, which loads the remote ones from their senders when the page is opened",
    )
    asked = parser.parse_args(argv)
    if refusal := _refusal(asked.folder, asked.out):
        parser.error(refusal)
    files = sorted(path for path in asked.folder.iterdir() if path.suffix.lower() == ".eml")
    if not files:
        parser.error(f"no .eml file in {asked.folder}")
    html, failed = page(files, pictures=asked.pictures)
    _write_private(asked.out, html)
    print(f"{asked.out}: {len(files) - failed} of {len(files)} mails. It holds your mail, so delete it when done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
