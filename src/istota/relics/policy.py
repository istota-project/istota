"""What confines a relic's code in the browser: the frame's sandbox and both documents' headers.

A relic is served from the install's own origin and its code is treated as
hostile. Two documents carry it: the viewer, our page, and the relic, framed by
it with no origin of its own. `tests/support/relic_probe` attacks the pair in a
real browser and uses these functions, so what it measures is what is served.

Never add `allow-same-origin`: beside `allow-scripts` the frame could remove its
own sandbox.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# `allow-modals` is for `window.print()`.
FRAME_SANDBOX = "allow-scripts allow-modals"

_DOCUMENT_POLICY = (
    f"sandbox {FRAME_SANDBOX}",
    "default-src 'none'",
    "script-src 'unsafe-inline' 'wasm-unsafe-eval' blob:",
    "style-src 'unsafe-inline'",
    "img-src data: blob:",
    "media-src data: blob:",
    "font-src data:",
    "connect-src data: blob:",
    "worker-src blob:",
    "frame-src 'none'",
    "object-src 'none'",
    "form-action 'none'",
    "base-uri 'none'",
    "frame-ancestors 'self'",
    "webrtc 'block'",
)

# Both end up inside a policy, where a space, `;` or `,` starts something new.
_ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]+")
_PATH = re.compile(r"(?:/[A-Za-z0-9_\-]+)+")


def document_headers() -> dict[str, str]:
    """The headers of the relic's own HTML.

    `Connection-Allowlist` with an empty list closes four ways out that the
    content policy leaves open: `preconnect`, `dns-prefetch`, `rel=prerender`
    and WebRTC. Only Chromium has it (measured in 158 and 159). No browser measured so far obeys
    the policy's own `webrtc` directive.
    """
    return {
        "Content-Security-Policy": "; ".join(_DOCUMENT_POLICY),
        "Connection-Allowlist": "()",
        "X-DNS-Prefetch-Control": "off",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def viewer_headers(origin: str, document_path: str) -> dict[str, str]:
    """The headers of the page around the frame.

    `frame-src` names the one document, which is what stops the frame from
    taking its data to another address by navigating there.
    `Cross-Origin-Opener-Policy` cuts the viewer off from a page that opened
    it: `top.opener.postMessage` works from a sandboxed frame.
    """
    if not _ORIGIN.fullmatch(origin):
        raise ValueError("not an origin")
    if not _PATH.fullmatch(document_path):
        raise ValueError("not a document path")
    return _page_headers(f"frame-src {origin}{document_path}")


def source_headers() -> dict[str, str]:
    """The headers of a relic's HTML shown as text: nothing in it runs or loads, whatever a browser makes of it."""
    return {
        "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def message_headers() -> dict[str, str]:
    """The viewer's headers for a page with nothing to frame: a refusal, or why a relic does not open."""
    return _page_headers()


def _page_headers(*frames: str) -> dict[str, str]:
    policy = (
        "default-src 'none'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self'",
        "connect-src 'self'",
        "manifest-src 'self'",
        *frames,
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    )
    return {
        "Content-Security-Policy": "; ".join(policy),
        "Cross-Origin-Opener-Policy": "same-origin",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


def document_request_refusal(headers: Mapping[str, str]) -> str | None:
    """Why a request for the relic's HTML is refused, or None to serve it.

    Only the viewer's frame may load it. Opened by its address the document
    has its sandbox and no `frame-src` around it. A browser that sends neither
    header is refused, because it cannot be told from one opening the address.
    """
    sent: dict[str, list[str]] = {"sec-fetch-dest": [], "sec-fetch-site": []}
    for name, value in headers.items():
        if name.lower() in sent:
            sent[name.lower()].append(value)
    if not all(sent.values()):
        return "no_fetch_metadata"
    # Lists, so a header sent twice is refused rather than one of the two believed.
    if sent["sec-fetch-dest"] != ["iframe"]:
        return "not_a_frame"
    if sent["sec-fetch-site"] != ["same-origin"]:
        return "not_same_origin"
    return None
