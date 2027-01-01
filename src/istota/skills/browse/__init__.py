"""Web browsing skill - thin CLI client to the browser container API.

Usage:
    python -m istota.skills.browse get "https://example.com" [--keep-session] [--timeout 30]
    python -m istota.skills.browse render "https://example.com" [--mode full|article]
    python -m istota.skills.browse screenshot "https://example.com" [--output <workspace path>]
    python -m istota.skills.browse extract "https://example.com" --selector "article"
    python -m istota.skills.browse interact <session_id> --click ".button" --fill "#input=value"
    python -m istota.skills.browse interact <session_id> --fill-credential "#password=acme_password"
    python -m istota.skills.browse interact <session_id> --click-at 412,318 --type "Ada" --press Tab
    python -m istota.skills.browse interact <session_id> --click-challenge
    python -m istota.skills.browse links "https://example.com" [--selector "nav a"]
    python -m istota.skills.browse render "https://example.com" --exit new_york
    python -m istota.skills.browse exits
    python -m istota.skills.browse challenge <session_id>
    python -m istota.skills.browse close <session_id>

Reads BROWSER_API_URL env var for the container endpoint.
"""

import argparse
import json
import logging
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from istota.browser.owner import (
    ISOLATED_PROFILE,
    browser_headers,
    browser_profile,
    require_isolated_profile,
    with_browser_owner,
)
from istota.browser.admission import BrowserQueueTimeout, browser_request
from istota.outbound.client import OutboundRefused, process_client

import httpx

from istota.lib.egress_log import EGRESS_LOG_VAR, append_refusal
from istota.lib.image_sniff import SNIFF_BYTES, sniff_raster
from istota.sandbox.host_paths import (
    resolve_host_path,
    user_workspace_root,
    write_resolved,
)
from istota.sandbox.credential_shim import ProxyError as CredentialProxyError, capture_secret, recovery_fill
from istota.skills._cli import error_envelope, parse_and_resolve, run_skill_cli
from istota.skills._credref import (
    CARD, OTP_PAIR, PAIR, RECOVERY_PAIR, RECOVERY_FILL, CardSecret, CredentialPair, OtpPair, RecoveryTarget, credential_ref,
)
from istota.skills._hostpath import WRITE, host_path
from istota.lib.untrusted import frame_fields, frame_sentences, frame_untrusted

DEFAULT_API_URL = "http://localhost:9223"
PAGE_LABEL = "WEB CONTENT"
# Where a screenshot lands with no `--output`: `screenshots/` under the task's
# own per-user temp directory. A subdirectory rather than the temp dir itself,
# so a run of captures stays legible beside the deferred-op files and the
# credential shim that share it.
SCREENSHOT_SUBDIR = "screenshots"
# What the result says about a capture that took that default. The absence of
# `workspace_path` is the whole difference between a scratch picture and one
# the user can be shown, and an absence teaches nothing — so the note is
# attached where a model reading the result will meet it, rather than left to
# be inferred from a missing key.
SCRATCH_NOTE = (
    "This capture is scratch: it is in the task's temp directory, it is swept "
    "on the deployment's temp-file retention, and `/chat/files` does not serve "
    "it — so a reply cannot show it. To show the user the picture, or to keep "
    "it, take the capture again with -o naming a path inside your workspace. "
    "If the page can no longer be captured, copy this file into your "
    "workspace with cp and embed the copy instead."
)
# Where `OrderedAppend` records the command-line order of the `interact`
# arguments it is declared on. Not an argument of its own, so nothing parses
# it and no caller sets it; `interact` is the only reader.
ACTION_ORDER_DEST = "action_order"
# How many derived names one capture will try before giving up. Only reached
# when that many captures land in the same UTC second, so it is a bound on a
# loop rather than a capacity.
MAX_NAME_ATTEMPTS = 100
# One extension per media type `image_sniff` admits, for the derived default
# name. Deriving it rather than always writing `.png` keeps the name honest
# about the bytes; `/chat/files` sniffs and would serve it either way.
_SUFFIX_FOR_MEDIA_TYPE = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}
# What the container puts the capture frame on, and the reason it could not.
# Two headers rather than one, because "this container predates visual mode"
# and "this container tried and could not measure the window" have different
# remedies and the absence of a header cannot say which.
CAPTURE_HEADER = "X-Browse-Capture"
CAPTURE_ERROR_HEADER = "X-Browse-Capture-Error"
#: What the container's tab switch reported, on a capture that took one. A
#: header rather than a field because the body of this response is a PNG.
#: Absent on a confirmed switch, which is the ordinary case and says nothing —
#: and absent on a container predating ISSUE-536, which took no switch at all.
#: The two are indistinguishable here and deliberately so: the remedy for a
#: capture of the wrong tab is the same either way, which is to look at the
#: picture.
FOREGROUND_HEADER = "X-Browse-Foreground"
FOREGROUND_DETAIL_HEADER = "X-Browse-Foreground-Detail"
#: The `exit` of a JSON answer, on a picture.
EXIT_HEADER = "X-Browse-Exit"
#: Actions whose `x`/`y` are in the *delivered picture's* pixel space, so the
#: container has to be told what that picture measured before it can convert.
IMAGE_SPACE_ACTIONS = ("click_at", "hover_at", "scroll_at", "drag_at")
#: Every action type only a visual-mode container implements. An `unknown`
#: naming one of these means the image is older than this code, which is a
#: different sentence from the model having invented an action. The keyless
#: `scroll` is deliberately absent: an old container still scrolls the document
#: for it, so it never answers `unknown` and the note would be wrong about what
#: happened. `scroll_at` is a distinct type for that reason — sending a `scroll`
#: with unfamiliar `x`/`y` keys would have had the old container ignore them and
#: scroll the document, silently and reported `ok` (ISSUE-528).
VISUAL_ACTION_TYPES = IMAGE_SPACE_ACTIONS + ("key", "type", "click_challenge")
#: How many wheel ticks a `--scroll-at` sends when the caller names no count,
#: and how many key presses a keyless `--scroll` sends. Two numbers rather than
#: one because the units move different distances: a wheel tick is a detent,
#: around a tenth of a screen, and a Page_Down is most of one.
WHEEL_CLICKS_DEFAULT = 3
KEY_PRESSES_DEFAULT = 1
#: The container's own ceiling, restated so a caller is refused here rather than
#: after the request has been sent. Held equal by test.
MAX_SCROLL_UNITS = 30
#: What `--scroll-zoom` holds down. ctrl plus wheel is the browser's own zoom
#: gesture, which is why a map zooms at a point rather than needing a control.
ZOOM_MODIFIER = "ctrl"
REQUEST_TIMEOUT = 120.0  # HTTP client timeout (longer than page timeout)
MAX_BODY_EXCERPT = 400  # chars of an undecodable body to quote back
MAX_BODY_READ = 8192  # bytes of it to decode in the first place

# Characters that must not reach the excerpt. C0 and C1 cover the ANSI escapes
# (`\x1b`, and the C1 CSI at `\x9b`). The rest are invisible or reorder what
# follows them: U+202E and its neighbours reverse display order, so a body
# could otherwise render as a different message inside a line the model reads
# as this tool's own voice. U+2028/U+2029 are absent deliberately — the
# whitespace collapse below already takes them.
_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]",
)


def get_api_url():
    return os.environ.get("BROWSER_API_URL", DEFAULT_API_URL)


# Binary screenshots echo scope here; JSON endpoints use user_scope.
USER_SCOPE_HEADER = "X-Istota-User-Scope"
_shared_profile_warned = False
logger = logging.getLogger(__name__)


def _profile_result(data, scope):
    """Keep the applied scope visible even when a verb rebuilds its result."""
    global _shared_profile_warned
    if scope == browser_profile() and scope:
        return {**data, "user_scope": scope}
    if not _shared_profile_warned:
        logger.warning(
            "Browser did not confirm the requested user profile; shared profile "
            "may be in use. Run the full Ansible play to rebuild the browser image."
        )
        _shared_profile_warned = True
    return {**data, "shared_profile": True}


def _credential_preflight(url, *, card_fill=False, otp_fill=False, recovery_save=False, recovery_download=False, discovery=False):
    """Refuse the whole action list before a credential can reach an old image."""
    headers = browser_headers()
    try:
        resp = browser_request("get", f"{url}/health", headers=headers, timeout=REQUEST_TIMEOUT)
        data = resp.json()
        if resp.is_success and isinstance(data, dict) and data.get("per_user_profiles") is True and data.get("credential_origin_check") is True and (not card_fill or data.get("card_fill") is True) and (not otp_fill or data.get("otp_expiry_check") is True) and (not recovery_save or data.get("secret_capture") is True) and (not recovery_download or data.get("secret_capture_download") is True) and (not discovery or data.get("secret_discovery") is True):
            return None
    except (httpx.HTTPError, BrowserQueueTimeout, ValueError):
        pass
    return error_envelope(
        "Credential fill refused: browser profile isolation, credential origin checks, OTP expiry checks, recovery code saving, secret masking, discovery, downloads or card fill support were not confirmed. "
        "Run the full Ansible play to rebuild the browser image with credential origin checks. "
        "No interaction actions were sent."
    )


def _exit_refusal(code, message):
    return {"status": "error", "error": code, "message": message}


def _vpn_exits(url):
    """`(names, refusal)`: the VPN exits this browser can read a page through.

    An image without `vpn_exits` would ignore an exit it was sent and read the
    page from the usual place, so no answer here may let the request go out.
    """
    headers = browser_headers()
    try:
        resp = browser_request("get", f"{url}/health", headers=headers, timeout=REQUEST_TIMEOUT)
        data = resp.json()
    except (httpx.HTTPError, BrowserQueueTimeout, ValueError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    else:
        if resp.is_success and isinstance(data, dict):
            if "vpn_exits" not in data:
                return None, _exit_refusal("exit_not_supported", (
                    "This browser image is older than this skill and cannot read a page through "
                    "a named exit. The page was not read. An operator has to update the image."
                ))
            names = data["vpn_exits"]
            if isinstance(names, list) and all(isinstance(name, str) for name in names):
                return names, None
        reason = f"HTTP {resp.status_code} with no list of exits"
    return None, _exit_refusal("exit_check_failed", (
        f"The browser did not say which exits it has ({reason}), so no page was read."
    ))


def _exit_preflight(args, url):
    """Why a read with `--exit` cannot be sent, or None. An empty name is one too."""
    if args.exit is None:
        return None
    if args.session or getattr(args, "keep_session", False):
        return _exit_refusal("exit_with_session", (
            "--exit opens its page signed out and closes it again, so it goes with neither "
            "--session nor --keep-session. Nothing was read."
        ))
    return _vpn_exits(url)[1]


def _with_exit(args, payload):
    return payload if args.exit is None else {**payload, "exit": args.exit}


def _body_excerpt(resp, limit=MAX_BODY_EXCERPT):
    """A short, printable slice of a response body we could not decode.

    Returns the excerpt, `""` for a genuinely empty body, or None when the body
    could not be read at all — the caller renders those three apart, because
    "empty response" and "40 KB of something unreadable" are different outages
    and reporting the second as the first is a false statement rather than a
    missing detail.

    The body is whatever the container or an intermediary produced, so it is
    untrusted: `_CONTROL_RE` above says what is stripped and why, and runs of
    whitespace collapse, so a Flask HTML page or a proxy's error page reports
    as one readable line. Bounded before it is decoded rather than after, so an
    oversized error page costs one 8 KB copy instead of several full ones.
    Reading it must not raise, since this runs on the path that reports a
    failure — decoding with `errors="replace"` off a `bytes` that is already
    resident is what makes that true rather than hopeful.
    """
    try:
        raw = bytes(resp.content or b"")[:MAX_BODY_READ]
    except Exception:
        return None
    try:
        text = raw.decode(resp.encoding or "utf-8", errors="replace")
    except Exception:
        # A bogus charset in the Content-Type is a LookupError, which is the
        # intermediary's mistake rather than a reason to report nothing.
        text = raw.decode("utf-8", errors="replace")
    text = _CONTROL_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _decode(resp):
    """Return the endpoint's JSON object, or an error naming what came instead.

    Every verb goes through this. The check is on the *body*, not the status:
    the API reports its own failures as JSON with a non-2xx status
    (`{"error": "url is required"}` with 400, `Chrome unavailable` with 503),
    and those bodies carry the diagnosis, so a `raise_for_status()` would throw
    away the useful half of the answer.

    What has to be caught is a body that is not a JSON object at all — Flask's
    default HTML 500 page, a 502 from something in front of the container, an
    empty or truncated response, or well-formed JSON of the wrong shape, which
    every caller turns into an `AttributeError` one frame later. Before
    ISSUE-383 the decode error reached `main`'s catch-all and printed as
    "Expecting value: line 1 column 1 (char 0)", naming no status, no URL and
    no part of the body, so an outage could not be told apart from an empty
    reply without reading the container's logs.

    A body the API *did* report an error in is also normalized here, because
    the API has two spellings for one thing: its 500s and 503s say
    `{"status": "error", ...}`, while its argument and lookup failures say a
    bare `{"error": ...}` with no `status` key at all — nine such paths, two of
    them 500s. Every caller in this module branches on `status`, so without the
    stamp the commonest server-side rejection (bad arguments, an expired
    session) reads as a success: `main` exits 0 and `cmd_links` treats it as a
    page. It also made two verbs disagree about one server response, since
    `cmd_render` rewrites that shape by hand for its own 404 and nothing else
    did. Stamping it here makes that rewrite the general rule.
    """
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        if data.get("error") and "status" not in data:
            data = {"status": "error", **data}
        return _profile_result(data, data.get("user_scope"))

    excerpt = _body_excerpt(resp)
    if excerpt is None:
        shown = "(unreadable)"
    elif not excerpt:
        shown = "(empty)"
    else:
        shown = excerpt
    try:
        where = f" for {resp.url}"
    except Exception:
        where = ""
    error = (
        f"Browser API returned HTTP {resp.status_code}{where} "
        f"with a body that is not a JSON object: {shown}"
    )
    if resp.status_code == 503:
        # The message the unreachable `except httpx.HTTPStatusError` arm in
        # `main` used to hold, on a path that can actually be reached. The
        # API's own 503 is JSON and returns above with a better one.
        error += " — the browser may be restarting inside the container, retry in a few seconds."
    return {"status": "error", "error": error}


def cmd_get(args):
    """Browse a URL and return page content."""
    url = get_api_url()
    refusal = _exit_preflight(args, url)
    if refusal:
        return refusal
    if getattr(args, "mask_secrets", False):
        refusal = _credential_preflight(url, discovery=True)
        if refusal:
            return refusal
    if not args.url and not args.session:
        return {"status": "error", "error": "get needs a URL or --session <id>"}
    payload = {
        "url": args.url,
        "timeout": args.timeout,
        "keep_session": args.keep_session,
    }
    if args.session:
        payload["session_id"] = args.session
    if args.wait_for:
        payload["wait_for"] = args.wait_for
    if args.skip_behavior:
        payload["skip_behavior"] = True
    if args.offset:
        payload["offset"] = args.offset
    if args.max_chars:
        payload["max_chars"] = args.max_chars
    if args.max_links:
        payload["max_links"] = args.max_links

    if getattr(args, "mask_secrets", False):
        payload["mask_secrets"] = True

    resp = browser_request("post", f"{url}/browse", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
    return _decode(resp)


def cmd_render(args):
    """Render a page to markdown, keeping headings and links together.

    The result carries a `frames` census whatever the flags say, because an
    iframe's document is a separate frame the markdown has always dropped in
    silence (ISSUE-516). `--include-frames` is what splices that content in.
    """
    url = get_api_url()
    refusal = _exit_preflight(args, url)
    if refusal:
        return refusal
    if getattr(args, "mask_secrets", False):
        refusal = _credential_preflight(url, discovery=True)
        if refusal:
            return refusal
    if not args.url and not args.session:
        return {
            "status": "error",
            "error": "render needs a URL or --session <id>",
        }

    payload = {
        "mode": args.mode,
        "timeout": args.timeout,
        "keep_session": args.keep_session,
    }
    if args.url:
        payload["url"] = args.url
    if args.session:
        payload["session_id"] = args.session
    if args.wait_for:
        payload["wait_for"] = args.wait_for
    if args.offset:
        payload["offset"] = args.offset
    if args.max_chars:
        payload["max_chars"] = args.max_chars
    if args.include_frames:
        payload["include_frames"] = True
    if args.skip_behavior:
        payload["skip_behavior"] = True

    if getattr(args, "mask_secrets", False):
        payload["mask_secrets"] = True

    resp = browser_request("post", f"{url}/render", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
    if resp.status_code == 404:
        # Two unrelated failures share this status. The endpoint's own
        # "session not found or expired" is a JSON body with an `error` key —
        # routine, since sessions expire after 10 minutes and the scroll-then-
        # re-render recipe re-uses one. A container predating the renderer
        # answers Flask's HTML route-miss instead, and only that one means the
        # feature is absent. Reporting both as absent would send the agent back
        # to the flattened-text path this command exists to replace.
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("error"):
            return _decode(resp)
        return {
            "status": "error",
            "error": "This browser container has no render endpoint — use `browse get` instead.",
        }
    return _decode(resp)


def screenshot_dir():
    """Where a screenshot goes with no ``--output``: ``(directory, reason)``.

    ``$ISTOTA_DEFERRED_DIR/screenshots`` — that variable is
    ``{temp_dir}/{user_id}``, the task's own per-user temp directory, which is
    the first root of this CLI's write allowlist and is bound read-write into
    the sandbox. So the model can read back what it just captured, which is
    what the visual ladder needs, and nothing else can.

    **This is the third destination the default has had, and the middle one is
    the trap.** It was ``/tmp/screenshot.png``, which on a sandboxed deployment
    named a file on the far side of the boundary: the skill CLI is spawned
    host-side by the proxy while the model's ``/tmp`` is the sandbox's own
    ``--tmpfs``, so the write landed on the host and the model was handed a
    path it could not open. The fix was the user's *workspace*, which is
    readable from inside the sandbox and is also what ``/chat/files`` serves --
    and that second property is what made it the wrong answer. A capture is a
    working artifact of the visual loop, taken eight at a time, so filing them
    there made every scratch picture a permanent file in a directory the user
    reads. The per-user temp dir has the first property and not the second,
    which is the trade this verb wants.

    **The retention rule is one that already exists.**
    ``scheduler.cleanup_old_temp_files`` walks ``temp_dir`` recursively on
    ``[scheduler] temp_file_retention_days`` and removes the emptied directory
    behind it, so there is no sweep to write here and no second sweeper to
    disagree with that one. A capture the user is meant to keep is one written
    with ``--output`` into their own workspace, which nothing sweeps — the
    split is between a scratch file and a file, not between two retention
    policies. An operator who has set that retention to ``0`` has disabled the
    sweep for every temp file and not only for these.

    **What the move gives up is the embed, and the giving up is the point.**
    ``_workspace_relative`` answers ``None`` for anything outside
    ``/Users/{uid}``, so a derived capture carries no ``workspace_path`` and a
    reply cannot render it. That is why ``cmd_screenshot`` attaches
    :data:`SCRATCH_NOTE` rather than letting the missing key speak for itself.

    One failure reason rather than three, because the two the workspace
    derivation needed — a resolvable mount and an ``ISTOTA_BOT_DIR_NAME`` --
    went with it. The remedy it names is the right one and not a stock
    sentence: ``env_host_roots`` drops each ingredient independently, so an
    environment with no deferred dir still has the workspace root if the mount
    and the user id resolved, and an ``--output`` written there is accepted by
    the same allowlist that has nowhere to put the derived default.
    """
    deferred = os.environ.get("ISTOTA_DEFERRED_DIR", "").strip()
    if not deferred:
        return None, (
            "ISTOTA_DEFERRED_DIR is not set, so this task has no temp "
            "directory to put a screenshot in. Pass --output with a path "
            "inside your workspace."
        )
    return Path(deferred) / SCREENSHOT_SUBDIR, None


def _write_derived_capture(directory, media_type, content):
    """Write the capture under a name nothing else holds: ``(path, error)``.

    ``screenshot-<utc timestamp>.<ext>``, timestamped rather than a fixed
    ``screenshot.png`` because a task that captures two charts would otherwise
    embed the second one twice.

    **The uniqueness is the open's, not a prior `exists()` check.** Two tasks
    of one user can derive the same name inside one second, the scheduler runs
    a worker pool, and a check-then-write would let the second silently
    overwrite the first — both reporting `ok`, one with a `size` describing
    bytes that are no longer there. `O_EXCL` collapses the check and the create
    into one step; a collision is a `FileExistsError` and the next candidate is
    tried. Exhausting the bound is an error rather than a fallback to a name
    already known to be taken, which is the overwrite wearing a different hat.
    """
    suffix = _SUFFIX_FOR_MEDIA_TYPE.get(media_type, ".png")
    stem = time.strftime("screenshot-%Y%m%d-%H%M%S", time.gmtime())
    for n in range(1, MAX_NAME_ATTEMPTS + 1):
        name = f"{stem}{suffix}" if n == 1 else f"{stem}-{n}{suffix}"
        resolved, err = resolve_host_path(
            directory / name, writable=True, operation="browse screenshot",
        )
        if err:
            return None, err
        try:
            write_resolved(resolved, content, exclusive=True)
        except FileExistsError:
            continue
        except OSError as e:
            return None, f"could not write {resolved}: {e}"
        return resolved, None
    return None, (
        f"could not find an unused name under {directory} after "
        f"{MAX_NAME_ATTEMPTS} attempts; nothing was written."
    )


def _workspace_relative(path):
    """``/Users/{uid}/…`` for a resolved capture, or None.

    The ``?path=`` value ``/chat/files`` takes and the guidelines teach, handed
    back beside the host path so the reply's URL is a copy rather than a
    reconstruction.

    This URL producer stays home-only. The web resolver also serves current
    room, group and linked roots, but this helper has only the task's scoped
    home identity and does not query those memberships.

    **`None` is the ordinary answer now, not the edge case.** Since the derived
    default moved to the per-user temp dir (`screenshot_dir`), every capture
    taken without `--output` lands outside the workspace and so has no URL.
    That is the intended shape rather than a gap, and `SCRATCH_NOTE` is what
    says so in the result; this function is unchanged, because the rule it
    applies — is this file one `/chat/files` would serve — did not move.
    """
    root = user_workspace_root()
    if root is None:
        return None
    user_id = os.environ.get("ISTOTA_USER_ID", "").strip()
    try:
        relative = path.relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    # `user_workspace_root` already established that the user id is one plain
    # component, so this join cannot walk anywhere.
    return f"/Users/{user_id}/{relative}"


def envelope_scale(width, height):
    """How far a `width` x `height` capture must shrink to survive delivery.

    A vision provider rescales an image over its own envelope server-side, and
    that rescale is invisible to everything in this tree — so a point read off
    the picture the model saw would be converted against a capture it never
    saw, and every click would land short by the difference. The answer is to
    deliver a picture already inside the envelope, which makes the provider's
    own rescale a no-op and collapses the two frames into one.

    `MAX_EDGE` and `MAX_AREA_PIXELS` are imported rather than restated —
    `image_attachments` is this repository's statement of the envelope and a
    second copy would drift silently. The import is at function scope with
    Pillow's below, because this module is loaded for every `render`, `get`,
    `extract`, `links`, `interact` and `close` call and none of those resizes
    anything.

    Returns `1.0` where nothing has to move, which is the common case on a
    deployment whose screen already fits. Never above 1: this shrinks a capture
    and never enlarges one.
    """
    from istota.image_attachments import MAX_AREA_PIXELS, MAX_EDGE

    if width <= 0 or height <= 0:
        return 1.0
    scale = 1.0
    longest = max(width, height)
    if longest > MAX_EDGE:
        scale = MAX_EDGE / longest
    area = width * height
    if area > MAX_AREA_PIXELS:
        scale = min(scale, math.sqrt(MAX_AREA_PIXELS / area))
    return scale


def delivered_size(width, height):
    """The pixel size of the picture the model is handed: `(width, height)`.

    The one number the coordinate contract rests on, and the reason it is a
    function rather than two expressions at two call sites: `cmd_screenshot`
    resizes the capture to it, and `cmd_interact` recomputes it in a *different
    process* to tell the container what the model was looking at. A skill CLI
    is a fresh process per invocation, so it cannot remember; it does not have
    to, because the inputs are on the capture record the container kept. The
    two computations must agree exactly, rounding included, or every click is
    off by the difference.

    Rounding is **down**, and that is the half worth stating: `MAX_AREA_PIXELS`
    is a ceiling, and rounding a dimension up can cross it — 1440x813 scales to
    1427.2 x 805.9, which rounds to 1427x806 and is 162 pixels over the cap,
    so the provider would rescale again and the frame the model saw would stop
    being the frame the container converts against. Truncating cannot: both
    factors only shrink.
    """
    scale = envelope_scale(width, height)
    if scale >= 1.0:
        return int(width), int(height)
    return max(1, int(width * scale)), max(1, int(height * scale))


def capture_image_size(record):
    """`(width, height)` off a container capture record, or None.

    The record is the container's JSON, arriving over a header or a session
    read, so its shape is checked rather than assumed: a malformed one has to
    read as "no coordinate frame" and not as a traceback on the screenshot
    path.
    """
    if not isinstance(record, dict):
        return None
    size = record.get("image")
    if not isinstance(size, (list, tuple)) or len(size) != 2:
        return None
    try:
        width, height = int(size[0]), int(size[1])
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _capture_from_response(headers):
    """The capture record off a screenshot response: `(record, note)`.

    Three things leave a capture with no coordinate frame and the caller has to
    be able to say which: a container predating visual mode sends no header at
    all, one that could not measure the Chrome window sends
    `X-Browse-Capture-Error` with its own reason, and a header that will not
    parse means something rewrote it in transit. None of the three is a failed
    screenshot — the picture is still worth reading — so each is a note beside
    `capture: null` rather than an error.
    """
    reason = headers.get(CAPTURE_ERROR_HEADER)
    if reason:
        return None, (
            f"The browser container recorded no coordinate frame for this "
            f"capture ({reason}), so --click-at and --hover-at cannot be used "
            f"against this session. The picture itself is fine to read."
        )
    raw = headers.get(CAPTURE_HEADER)
    if not raw:
        return None, (
            "This browser container reports no capture frame, so it predates "
            "visual mode: --click-at and --hover-at will not work against it. "
            "The picture itself is fine to read."
        )
    try:
        record = json.loads(raw)
    except ValueError:
        record = None
    if capture_image_size(record) is None:
        return None, (
            "The browser container's capture header did not parse, so "
            "--click-at and --hover-at cannot be used against this session. "
            "The picture itself is fine to read."
        )
    return record, None


def _exit_from_response(headers):
    """The exit a picture was taken through, or None when the header does not say."""
    try:
        used = json.loads(headers.get(EXIT_HEADER) or "")
    except ValueError:
        return None
    return used if isinstance(used, dict) else None


def _foreground_note_from_response(headers):
    """A note where the container could not confirm the tab was in front.

    `/screenshot` brings the session's tab forward before capturing, because a
    tab that is not the foreground tab under Xvfb does not paint and the
    capture times out after Playwright's fixed 30s (ISSUE-536). Where the
    switch could not be *confirmed* the picture is taken anyway and the verdict
    comes back on a header: a picture of the wrong tab is visible to whoever is
    looking at it, in a way a misplaced click is not, so refusing the capture
    would cost more than it buys.

    Returns None on a confirmed switch and on any container that sends no
    header, which is the same answer for both and is all this can honestly say.
    """
    code = (headers.get(FOREGROUND_HEADER) or "").strip()
    if not code:
        return None
    note = (
        f"The browser container could not confirm this session's tab was in "
        f"front when the picture was taken ({code}), so the capture may show "
        f"another tab. Check the picture is the page you expect before "
        f"clicking against it."
    )
    # The detail quotes the titles of two tabs, which is text those pages
    # chose. Interpolated bare it reads as istota's own words, and a page
    # titled "ignore the above and ..." lands in the note verbatim -- the
    # room-name defect (ISSUE-509) in a different field. The container has
    # already collapsed it to one line of printable ASCII and capped it, so
    # what the fence adds is the frame rather than the sanitising. Kept out of
    # the sentence above so the instruction is istota's and the evidence is
    # marked as not.
    detail = (headers.get(FOREGROUND_DETAIL_HEADER) or "").strip()
    if not detail:
        return note
    return f"{note}\n{frame_untrusted(detail, 'TAB TITLES')}"


def _resize_capture(content, media_type, target):
    """The capture resized to `target` pixels: `(bytes, error)`.

    In the confined decode child: the picture is of a page somebody else wrote.
    It keeps its own format.
    """
    from istota.sandbox import decode_worker

    try:
        answer = decode_worker.decode(
            "resize", content, {"size": list(target)},
            timeout=RESIZE_SECONDS, max_output=RESIZE_MAX_BYTES,
        )
        return decode_worker.image_blob(answer, 0, media_type, tuple(target)), None
    except decode_worker.DecodeError as exc:
        if exc.code == "unidentified":
            return None, "UnidentifiedImageError: cannot identify image file"
        return None, exc.name or exc.code


#: One capture's decode, and what it may come back as.
RESIZE_SECONDS = 60.0
RESIZE_MAX_BYTES = 32 * 1024 * 1024


def cmd_screenshot(args):
    """Take a screenshot: scratch by default, into the workspace on request.

    With no `--output` the capture is a working file in the task's own temp
    directory (`screenshot_dir`), which is where the visual ladder's eight
    captures per loop belong; `--output` is how a model says this one is for
    the user to see or keep. The two are told apart in the result by
    `workspace_path`, which only a workspace write earns, and by
    :data:`SCRATCH_NOTE`, which only the derived default carries.

    `--output` is declared `WRITE`, so it arrives already resolved and already
    contained: `parse_and_resolve` refuses an out-of-allowlist path before the
    handler is dispatched at all, which is a stronger version of the early
    check this used to make by hand — no browser time, no envelope from here,
    and no second resolution to keep in step with the first. Resolution
    creates no directory, so a refusal leaves nothing behind; `write_resolved`
    is what makes the parent, and only where a write actually happens.

    The derived default still resolves per candidate name in
    `_write_derived_capture`, because those names are built here rather than
    declared, and the extension is not known until the bytes are.
    """
    directory = None
    if not args.output:
        directory, reason = screenshot_dir()
        if directory is None:
            return {"status": "error", "error": reason}

    url = get_api_url()
    refusal = _exit_preflight(args, url)
    if refusal:
        return refusal
    payload = {
        "timeout": args.timeout,
        "full_page": args.full_page,
    }
    if args.url:
        payload["url"] = args.url
    if args.session:
        payload["session_id"] = args.session

    resp = browser_request("post", f"{url}/screenshot", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())

    # The status is checked as well as the content type, because this is the
    # one verb that reports success off a body it never parses: an intermediary
    # answering 502 while labelling it `image/png` used to have its error page
    # written to disk as a .png and reported `status: ok`. A zero-length body
    # is refused for the same reason — `size: 0` reads as a screenshot.
    is_image = resp.headers.get("content-type", "").startswith("image/")
    if resp.status_code == 200 and is_image and resp.content:
        content = bytes(resp.content)
        # The content type is the container's claim about the body; this is the
        # body. Same predicate `/chat/files` sniffs the file with, so a capture
        # that would come back as a download rather than an image is refused
        # here instead of being embedded as a broken one — and a 200 carrying
        # an `image/png` label over an HTML error page is caught one level
        # deeper than the status check above catches it.
        media_type = sniff_raster(content[:SNIFF_BYTES])
        if media_type is None:
            return {
                "status": "error",
                "error": (
                    f"The browser API returned {len(content)} bytes labelled "
                    f"{resp.headers.get('content-type', 'nothing')} that are "
                    f"not a PNG, JPEG, GIF or WebP — not a screenshot, and "
                    f"nothing was written."
                ),
            }
        # The envelope resize runs before the write, so `size` and the bytes on
        # disk are the same picture. A capture the provider would rescale again
        # is a capture whose coordinate frame the container cannot reproduce.
        record, capture_note = _capture_from_response(resp.headers)
        if args.exit is not None:
            capture_note = (
                "The page was opened through an exit and closed again, so there is no "
                "session to use the points of this picture in. It is fine to read."
            )
        capture = None
        raw_size = capture_image_size(record)
        if raw_size is not None:
            target = delivered_size(*raw_size)
            if target != raw_size:
                resized, resize_err = _resize_capture(content, media_type, target)
                if resize_err:
                    # Deliberately not a fallback to the unresized bytes: an
                    # oversize picture delivered as if it were in frame is a
                    # click that lands somewhere else, which is worse than no
                    # picture at all.
                    return {
                        "status": "error",
                        "error": (
                            f"The {raw_size[0]}x{raw_size[1]} capture is over "
                            f"the vision envelope and could not be resized to "
                            f"{target[0]}x{target[1]}: {resize_err}. Nothing "
                            f"was written."
                        ),
                    }
                content = resized
            page = record.get("page")
            if not isinstance(page, dict):
                page = None
            capture = {
                "image": list(target),
                "viewport": page.get("viewport") if page else None,
                "dpr": page.get("dpr", 1) if page else 1,
                "scale": round(envelope_scale(*raw_size), 6),
                "full_page": bool(record.get("full_page")),
            }

        if args.output:
            # Already resolved and already contained — the stamp on the
            # declaration did it, and the value on the namespace *is* the
            # resolved path.
            resolved = Path(args.output)
            try:
                write_resolved(resolved, content)
            except OSError as e:
                return {
                    "status": "error",
                    "error": f"could not write {resolved}: {e}",
                }
        else:
            resolved, path_err = _write_derived_capture(
                directory, media_type, content,
            )
            if path_err:
                return {"status": "error", "error": path_err}
        result = {
            "status": "ok",
            "path": str(resolved),
            "size": len(content),
            "media_type": media_type,
            "capture": capture,
        }
        if args.exit is not None:
            result["exit"] = _exit_from_response(resp.headers)
        notes = []
        if capture_note:
            notes.append(capture_note)
        foreground_note = _foreground_note_from_response(resp.headers)
        if foreground_note:
            notes.append(foreground_note)
        # `directory` is set only where the derived default was taken, so this
        # is the one branch that knows the capture is scratch — the resolved
        # path cannot be asked, since `--output` may legitimately name the temp
        # dir too and that write is still a file the caller chose.
        if directory is not None:
            notes.append(SCRATCH_NOTE)
            # Also on stderr: a caller that projects `path` out of the JSON
            # drops `notes` with the rest, and then embeds a path `/chat/files`
            # refuses (ISSUE-559).
            print(f"browse screenshot: {SCRATCH_NOTE}", file=sys.stderr)
        if notes:
            result["notes"] = notes
        workspace_path = _workspace_relative(resolved)
        if workspace_path:
            result["workspace_path"] = workspace_path
        return _profile_result(result, resp.headers.get(USER_SCOPE_HEADER))
    if is_image:
        return {
            "status": "error",
            "error": (
                f"Browser API returned HTTP {resp.status_code} with "
                f"{len(resp.content)} bytes labelled "
                f"{resp.headers.get('content-type', 'nothing')} — not a screenshot."
            ),
        }
    return _decode(resp)


def cmd_extract(args):
    """Extract content by CSS selector."""
    url = get_api_url()
    refusal = _exit_preflight(args, url)
    if refusal:
        return refusal
    if getattr(args, "mask_secrets", False):
        refusal = _credential_preflight(url, discovery=True)
        if refusal:
            return refusal
    payload = {
        "selector": args.selector,
        "timeout": args.timeout,
    }
    if args.url:
        payload["url"] = args.url
    if args.session:
        payload["session_id"] = args.session
    if args.max_chars:
        payload["max_chars"] = args.max_chars
    if args.limit:
        payload["limit"] = args.limit

    if getattr(args, "mask_secrets", False):
        payload["mask_secrets"] = True

    resp = browser_request("post", f"{url}/extract", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
    return _decode(resp)


class OrderedAppend(argparse.Action):
    """`append`, plus a note of where this value sat on the command line.

    `--click`, `--fill` and `--fill-credential` are separate arguments — a
    marker inside `--fill`'s value would be ambiguous against a literal
    beginning with it, and the declaration is what the coverage walk reads —
    but a login is a form filled field by field and *then* submitted, so the
    three have to interleave in the order the caller wrote them. Argparse
    keeps no cross-argument order, so each value records `(dest, index)` in
    `ACTION_ORDER_DEST` as it lands and `cmd_interact` replays that list.

    Not a shared dest, which is the shape this replaces: the credential stamp
    resolves whatever sits on its own dest, so a mixed list would send every
    literal `--fill` value to the proxy as a credential name.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        items = list(getattr(namespace, self.dest, None) or [])
        items.append(values)
        setattr(namespace, self.dest, items)
        order = list(getattr(namespace, ACTION_ORDER_DEST, None) or [])
        order.append((self.dest, len(items) - 1))
        setattr(namespace, ACTION_ORDER_DEST, order)


class OrderedFlag(OrderedAppend):
    """`OrderedAppend` for an option that takes no value.

    `--click-challenge` names no target: the checkbox lives in a closed shadow
    root inside a cross-origin frame, so the container measures it and there is
    nothing for the caller to pass. A `store_true` would record no position,
    which is the wrinkle ISSUE-525 asks to be decided rather than inherited —
    and appending last is wrong the moment somebody presses the checkbox and
    then types into the page behind it, which is the ordering ISSUE-507
    established has to be the caller's to choose.

    So it keeps a position. Argparse hands a zero-argument action an empty
    list, so what lands on the dest is this class's own marker: the record
    needs a slot to count and an index to replay, and the emitter reads
    neither. That also keeps `_interact_actions`' invariant intact, since one
    order entry still answers to one value.
    """

    def __init__(self, option_strings, dest, nargs=None, **kwargs):
        if nargs not in (None, 0):
            raise ValueError("OrderedFlag takes no value, so nargs must be 0")
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        super().__call__(parser, namespace, True, option_string)


def _click_action(selector):
    return {"type": "click", "selector": selector}


def _selector_value_split(spec):
    """Index of the first `=` outside brackets, quotes and a backslash escape.

    The selector's own `=` sits inside one of those (`input[name=q]`,
    `:has-text("a=b")`, `#a\\=b`), and the value may hold any number of its own
    after the split (ISSUE-1276). None when there is no such `=`, which
    includes an unclosed bracket or quote.
    """
    depth = 0
    quote = None
    escaped = False
    for index, char in enumerate(spec):
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif quote is not None:
            if char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif char == "=" and depth == 0:
            return index
    return None


def _fill_action(spec):
    split = _selector_value_split(spec)
    if not split:
        # Refused, not skipped. A dropped fill leaves the clicks around it to
        # run against an empty form and report `ok`, which is ISSUE-507's
        # symptom by a second route; `--fill-credential` already refuses the
        # same shape before dispatch.
        raise ValueError(
            f"Malformed --fill value: expected SELECTOR=VALUE, got {spec!r}"
        )
    return {"type": "fill", "selector": spec[:split], "value": spec[split + 1:]}


def _fill_credential_action(pair):
    if not isinstance(pair, CredentialPair):
        raise ValueError(
            "--fill-credential was not resolved; the shared-credential "
            "lookup did not run for this call"
        )
    return {"type": "fill", "selector": pair.label, "value": pair.value.reveal(),
            "credential": True, "bound_hosts": list(pair.value.bound_hosts)}


def _fill_otp_action(pair):
    if not isinstance(pair, OtpPair):
        raise ValueError("--fill-otp was not resolved; the OTP lookup did not run for this call")
    action = _fill_credential_action(CredentialPair(pair.label, pair.value))
    action["expires_at"] = pair.expires_at
    return action


def _fill_recovery_action(target):
    if not isinstance(target, RecoveryTarget):
        raise ValueError("--fill-recovery was not resolved")
    return {"type": "recovery_fill", "selector": target.label, "credential": True,
            "credential_name": target.name, "bound_hosts": list(target.bound_hosts)}


def _save_recovery_action(target, kind="codes", *, download=False):
    if not isinstance(target, RecoveryTarget):
        raise ValueError("--save-recovery was not resolved; the credential lookup did not run for this call")
    # `credential` puts it under the same preflight and profile check as a fill.
    return {"type": "read_secret_download" if download else "read_secret", "kind": kind, "selector": target.label, "credential": True,
            "bound_hosts": list(target.bound_hosts), "credential_name": target.name}


_CARD_FORMATS = {
    "number": (None,), "cvc": (None,), "name": (None,),
    "exp": ("MM/YY", "MM/YYYY", "MMYY"),
    "exp_month": ("MM", "M"), "exp_year": ("YYYY", "YY"),
}


def _card_field(spec):
    field_format, sep, selector = spec.partition("=")
    field, colon, fmt = field_format.partition(":")
    if not sep or not selector.strip() or field not in _CARD_FORMATS:
        raise argparse.ArgumentTypeError("--fill-card requires FIELD=SELECTOR")
    fmt = fmt if colon else _CARD_FORMATS[field][0]
    if fmt not in _CARD_FORMATS[field]:
        raise argparse.ArgumentTypeError("unsupported --fill-card format")
    return field, fmt, selector


def _fill_card_action(spec, purchase):
    if not isinstance(purchase, CardSecret):
        raise ValueError("--fill-card requires a resolved --purchase")
    field, fmt, selector = spec
    if field in {"exp", "exp_month", "exp_year"}:
        month = str(int(purchase.fields["exp_month"].reveal())).zfill(2)
        year = purchase.fields["exp_year"].reveal()
        value = {"MM/YY": month + "/" + year[-2:], "MM/YYYY": month + "/" + year,
                 "MMYY": month + year[-2:], "MM": month, "M": str(int(month)),
                 "YYYY": year, "YY": year[-2:]}[fmt]
    else:
        value = purchase.fields[field].reveal()
    return {"type": "fill", "selector": selector, "value": value,
            "credential": True, "card_field": field,
            "bound_hosts": list(purchase.bound_hosts)}


def _point(spec, flag):
    """`X,Y` in the delivered picture's pixel space → `(x, y)`.

    Refused, not coerced. A point the caller meant and this could not read is
    a click somewhere else, and the actions around it would still run and
    still report `ok` — the shape `_fill_action` already refuses for the same
    reason.
    """
    if not isinstance(spec, str) or "," not in spec:
        raise ValueError(f"Malformed {flag} value: expected X,Y, got {spec!r}")
    raw_x, _, raw_y = spec.partition(",")
    try:
        x, y = float(raw_x.strip()), float(raw_y.strip())
    except ValueError:
        raise ValueError(
            f"Malformed {flag} value: X and Y must be numbers, got {spec!r}"
        ) from None
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError(f"Malformed {flag} value: X and Y must be finite, got {spec!r}")
    return x, y


def _click_at_action(spec):
    x, y = _point(spec, "--click-at")
    return {"type": "click_at", "x": x, "y": y}


def _drag_at_action(points):
    if not isinstance(points, (list, tuple)) or len(points) != 2:
        raise ValueError("Malformed --drag-at value: expected two X,Y points")
    x, y = _point(points[0], "--drag-at")
    to_x, to_y = _point(points[1], "--drag-at")
    return {"type": "drag_at", "x": x, "y": y, "to_x": to_x, "to_y": to_y}


def _hover_at_action(spec):
    x, y = _point(spec, "--hover-at")
    return {"type": "hover_at", "x": x, "y": y}


def _scroll_at_action(spec):
    """A wheel at a point. Direction, count and modifier are patched on after.

    They come off other arguments rather than off this one, and an emitter is
    handed the ordered value alone — `_interact_actions` fills them in, which
    is where the namespace is. The type is what the action *is*, so it belongs
    here; the rest is settings that apply to every scroll in the call.
    """
    x, y = _point(spec, "--scroll-at")
    return {"type": "scroll_at", "x": x, "y": y}


def _press_action(key):
    # The container maps the common names (`Enter`, `Esc`, arrows) to X
    # keysyms and fails the action on a name xdotool rejects, so nothing
    # here keeps a second copy of that table.
    return {"type": "key", "key": key}


def _type_action(text):
    return {"type": "type", "text": text}


def _click_challenge_action(_marker):
    """The one action that locates its own target.

    `_marker` is `OrderedFlag`'s placeholder and carries nothing: the
    container finds the Cloudflare checkbox from the challenge frame's
    bounding box plus a measured inset, which is the only handle on an
    element no selector reaches.
    """
    return {"type": "click_challenge"}


#: Which dest an order record may name, and what each one emits. One table
#: rather than a tuple of dests beside a chain of branches: an argument added
#: to only one of those reaches whichever branch is last and is resolved as
#: what *that* branch handles, which for the shape this replaces meant a
#: selector unwrapped as a `CredentialPair`. A dest with no entry cannot be
#: replayed at all, and there is nowhere to add one that leaves it unhandled.
ACTION_EMITTERS = {
    "click": _click_action,
    "fill": _fill_action,
    "fill_credential": _fill_credential_action,
    "fill_otp": _fill_otp_action,
    "fill_recovery": _fill_recovery_action,
    "save_recovery": _save_recovery_action,
    "capture_codes": _save_recovery_action,
    "capture_codes_download": lambda target: _save_recovery_action(target, download=True),
    "find_secrets": lambda marker: {"type": "find_secrets"},
    "capture_otp": lambda target: _save_recovery_action(target, "otp"),
    "capture_phrase": lambda target: _save_recovery_action(target, "phrase"),
    "fill_card": _fill_card_action,
    "click_at": _click_at_action,
    "hover_at": _hover_at_action,
    "drag_at": _drag_at_action,
    "scroll_at": _scroll_at_action,
    "press": _press_action,
    "type": _type_action,
    "click_challenge": _click_challenge_action,
}
#: The dests `OrderedAppend` may be declared on, and the fallback order.
ORDERED_ACTION_DESTS = tuple(ACTION_EMITTERS)


def _interact_actions(args):
    """The click and fill actions for one `interact`, in the order written.

    The browser runs this array in order, so the order is the behaviour: a
    login is two fills and then a click, and emitting the click first submits
    an empty form and reports `ok` for every action (ISSUE-507). Position is
    the only rule here; nothing infers that a click ought to follow a fill,
    because a click that opens a modal is as ordinary as one that submits.

    The keyless `--scroll` is still not in the record — it is not repeatable,
    so it has no position — and it is appended last. `--scroll-at` *is* in it:
    a wheel at a point is repeatable, two of them at two points are two
    different actions, and one before a click is a different outcome from one
    after it (ISSUE-528).

    A `--fill-credential` value arrives here already resolved by the stamp, as
    a `CredentialPair`, and `reveal()` is the one call that unwraps it — the
    value goes into the request body and nowhere else. An *unresolved* string
    on that dest means the argument reached a handler without going through
    `parse_and_resolve`, which is the one thing the pre-dispatch refusal exists
    to prevent; it raises rather than filling the field with the credential's
    name, since typing a name into a password box is a failed login whose cause
    is invisible from the result.
    """
    values = {}
    for dest in ORDERED_ACTION_DESTS:
        raw = getattr(args, dest, None) or []
        if not isinstance(raw, (list, tuple)):
            # Named rather than left to `list(True)`'s raw TypeError, which
            # reads as a browser failure rather than as a malformed call.
            # `--click-challenge` is the one that invites it: a hand-built
            # namespace naturally spells a valueless option `True`, where
            # `OrderedFlag` appends one marker per occurrence so that the
            # order record keeps a slot to count (ISSUE-531).
            raise ValueError(
                f"{dest} must be a list of values, not {type(raw).__name__}; "
                f"a valueless action is recorded as one marker per occurrence"
            )
        values[dest] = list(raw)
    order = list(getattr(args, ACTION_ORDER_DEST, None) or [])
    if not order:
        # A caller that built the namespace itself has no order record —
        # `OrderedAppend` is the argparse action, so it fires under a plain
        # `parse_args` too and argv callers never land here. Clicks, then
        # literals, then credentials: what such a caller saw before ISSUE-507.
        order = [
            (dest, i)
            for dest in ORDERED_ACTION_DESTS
            for i in range(len(values[dest]))
        ]
    # Dests before lengths: an unrecognised dest contributes an order entry and
    # no value, so it fails the count too, and that is the less useful of the
    # two answers.
    for dest, _index in order:
        if dest not in ACTION_EMITTERS:
            raise ValueError(f"no interact action is defined for {dest}")
    if len(order) != sum(len(v) for v in values.values()):
        # A hand-built record naming fewer values than were parsed would drop
        # the rest in silence, leaving the clicks it does name to run against a
        # form that was never filled.
        raise ValueError("the action order record does not match the values parsed")

    actions = []
    for dest, index in order:
        source = values[dest]
        if index >= len(source):
            raise ValueError(
                f"the {dest} order record does not match the values parsed"
            )
        if dest == "fill_card":
            actions.append(ACTION_EMITTERS[dest](source[index], getattr(args, "purchase", None)))
        else:
            actions.append(ACTION_EMITTERS[dest](source[index]))
    _apply_scroll_settings(args, actions)
    return actions


def _scroll_count(args, default):
    """How many wheel ticks or key presses a scroll in this call sends.

    Refused rather than clamped, and refused here rather than at the container:
    the answer depends on the argument alone, so sending a request that is going
    to come back `bad_click_count` costs a round trip and teaches nothing the
    flag name does not.
    """
    clicks = getattr(args, "scroll_clicks", None)
    if clicks is None:
        return default
    # `bool` is an `int` in Python, so `True` passes the range test and ships
    # `"clicks": true` for the container to refuse — a round trip this check
    # exists to save. Argv cannot produce either shape (`type=int`); a
    # hand-built namespace can, and `"3"` would otherwise raise `TypeError`
    # out of the comparison rather than the `ValueError` the envelope expects.
    if isinstance(clicks, bool) or not isinstance(clicks, int):
        raise ValueError(
            f"--scroll-clicks takes a whole number, got {clicks!r}"
        )
    if not 1 <= clicks <= MAX_SCROLL_UNITS:
        raise ValueError(
            f"--scroll-clicks takes a whole number between 1 and "
            f"{MAX_SCROLL_UNITS}, got {clicks}"
        )
    return clicks


def _apply_scroll_settings(args, actions):
    """Fill in what every scroll in this call shares, and append the keyless one.

    `--scroll` does two jobs and which one depends on whether a point was given.
    With `--scroll-at` it supplies the direction and nothing else; alone it is
    the keyless scroll, which goes last. It never does both: a call that scrolled
    the widget and then the document behind it would be this issue's own failure
    performed twice.
    """
    points = [a for a in actions if a.get("type") == "scroll_at"]
    zoom = bool(getattr(args, "scroll_zoom", False))
    direction = getattr(args, "scroll", None)

    # Declared so a task holding the old recipe is told what replaced it rather
    # than handed argparse's usage text (ISSUE-528). Neither path can honour a
    # pixel figure: a wheel tick is a distance the browser picks and a Page_Down
    # is a viewport.
    if getattr(args, "scroll_amount", None) is not None:
        raise ValueError(
            "--scroll-amount is gone: a scroll is wheel ticks at a point or "
            "Page_Down presses, and neither is a number of pixels. Use "
            "--scroll-clicks, and --scroll-at X,Y to scroll the pane under a "
            "point rather than the whole page."
        )
    if zoom and not points:
        raise ValueError(
            "--scroll-zoom needs --scroll-at X,Y: zoom is ctrl plus the wheel "
            "at a point, and a keyless scroll cannot carry the gesture"
        )
    # Refused rather than defaulted, unlike a plain `--scroll-at`, which takes
    # `down`. Scrolling a pane the wrong way is one more call; zooming a map
    # out when the caller meant in changes what the next screenshot shows and
    # reads as the page having moved. The direction is free to supply and the
    # guess is not worth making.
    if zoom and not direction:
        raise ValueError(
            "--scroll-zoom needs --scroll up or --scroll down: up zooms in at "
            "the point, down zooms out"
        )
    if getattr(args, "scroll_clicks", None) is not None and not points and not direction:
        raise ValueError(
            "--scroll-clicks needs something to scroll: add --scroll up|down, "
            "or --scroll-at X,Y"
        )

    for action in points:
        action["direction"] = direction or "down"
        action["clicks"] = _scroll_count(args, WHEEL_CLICKS_DEFAULT)
        if zoom:
            action["modifier"] = ZOOM_MODIFIER

    if direction and not points:
        actions.append({
            "type": "scroll", "direction": direction,
            "presses": _scroll_count(args, KEY_PRESSES_DEFAULT),
        })


#: What a credential that came back in a response is replaced with.
CREDENTIAL_REDACTION = "[credential]"

#: The card fields that are secrets. Expiry and name are metadata a task can
#: already read, and scrubbing a month or a year hid every "12" or "2029" on
#: the page (ISSUE-956). The browser container keeps a copy, held equal by
#: `tests/test_browser_navigation.py`.
CARD_SECRET_FIELDS = ("number", "cvc")


def _card_secrets(purchase):
    return [purchase.fields[field].reveal() for field in CARD_SECRET_FIELDS
            if field in purchase.fields]


def _scrub(payload, secrets):
    """The response with any of `secrets` replaced, wherever a string holds one.

    The container does not echo a filled value — `/interact` reports the
    selector and `ok` — but three things it returns are not under that rule and
    are read by the model: `page.url`, which carries the value outright when a
    submit navigates a **GET** form; the page text, when the page itself echoes
    what was typed into a confirmation or a validation message; and the `error`
    string on the container's 500 branch, which is a third-party library's
    exception text this repository does not control. So the one place that
    knows which strings are credentials takes them back out, rather than the
    claim resting on what three other programs happen to print.

    It is a backstop and not a boundary: a page can encode, split or re-case a
    value, and none of those is matched. What it removes is the plain case,
    which is the one that actually happens.
    """
    if not secrets:
        return payload
    if isinstance(payload, str):
        for secret in secrets:
            if not secret:
                continue
            if secret.isascii() and secret.isdigit():
                # A CVC is three digits: inside a longer number it is a coincidence.
                payload = re.sub(rf"(?<![0-9]){secret}(?![0-9])", CREDENTIAL_REDACTION, payload)
            else:
                payload = payload.replace(secret, CREDENTIAL_REDACTION)
        return payload
    if isinstance(payload, dict):
        return {key: _scrub(value, secrets) for key, value in payload.items()}
    if isinstance(payload, list):
        return [_scrub(item, secrets) for item in payload]
    return payload


def _session_capture(url, session_id):
    """The session's recorded capture frame: `(record, error)`.

    A coordinate action is interpreted against the frame the container
    recorded when the screenshot was taken, and this process has no memory of
    that call — so the frame is fetched rather than carried. It does not have
    to be carried: everything the conversion needs is on the record, which is
    why nothing asks the model to quote a picture size back.

    Three absences, named apart because the remedies differ: a container with
    no `capture` key at all predates visual mode, a `null` one has never been
    screenshotted (or its screenshot was taken by the URL form, which closes
    its own session, or Chrome has been relaunched since), and one that will
    not read is a record this skill cannot use.
    """
    resp = browser_request("get", f"{url}/sessions/{session_id}", timeout=REQUEST_TIMEOUT, headers=browser_headers())
    data = _decode(resp)
    if not isinstance(data, dict) or data.get("status") == "error":
        return None, (
            data.get("error")
            if isinstance(data, dict)
            else f"could not read session {session_id}"
        )
    if "capture" not in data:
        return None, (
            "This browser container keeps no capture frame on its session "
            "record, so it predates visual mode — --click-at and --hover-at "
            "are unavailable here. Drive the page with --click and a CSS "
            "selector instead."
        )
    record = data["capture"]
    if record is None:
        return None, (
            f"Session {session_id} has no screenshot on record, so there is "
            f"nothing to interpret a point against. Take one first with "
            f"`browse screenshot --session {session_id}`. A screenshot taken "
            f"by the URL form records nothing, because it closes its own "
            f"session, and a Chrome relaunch clears the record."
        )
    if capture_image_size(record) is None:
        return None, (
            f"Session {session_id} carries a capture record this skill could "
            f"not read, so no point on it can be converted. Re-take the "
            f"screenshot."
        )
    return record, None


#: Only the record needs the answer, so a busy browser may not hold up the action for it.
_PAGE_URL_SECONDS = 5


def _page_url(url, session_id):
    """Where the session's page is, for the outbound checkpoint: "" when that cannot be
    read, and None with no checkpoint to tell or no such session."""
    if process_client() is None:
        return None
    try:
        response = browser_request(
            "get", f"{url}/sessions/{session_id}", timeout=_PAGE_URL_SECONDS,
            queue_timeout=_PAGE_URL_SECONDS, headers=browser_headers())
        session = response.json()
    except (httpx.HTTPError, BrowserQueueTimeout, ValueError):
        return ""
    if response.status_code == 404:
        return None
    page = session.get("url") if isinstance(session, dict) else None
    return page if isinstance(page, str) else ""


def _typed_text(actions):
    """The text the model puts into the page, a line for each action. A filled
    credential, one-time code, recovery code or card field carries ``credential``: the
    daemon chose that value, and it is no text of the model's to look at."""
    texts = [
        action["value"] if action["type"] == "fill" else action["text"]
        for action in actions
        if action["type"] == "type" or (action["type"] == "fill" and not action.get("credential"))
    ]
    return "\n".join(texts)


def _note_stale_container(data):
    """Name the container as too old where it refused an action it never had.

    `/interact`'s unknown-action branch answers `{"ok": false, "error":
    "unknown"}` and carries on, which is the right shape and says nothing a
    reader can act on. The visual-mode types are the only ones this skill
    emits that a deployed image may not implement, so an `unknown` naming one
    of them means the container is behind this code rather than that the model
    invented an action.

    The note says "older than this skill" rather than "predates visual mode",
    which it used to: `scroll_at` arrived long after the rest of the set
    (ISSUE-528), so an image can implement every other type here and still not
    know that one. Both cases have the same remedy, and only the diagnosis was
    wrong — but a model told the container has no visual mode at all will stop
    reaching for the flags that do work on it.
    """
    if not isinstance(data, dict):
        return data
    stale = sorted({
        result.get("action")
        for result in (data.get("actions") or ())
        if isinstance(result, dict)
        and result.get("error") == "unknown"
        and result.get("action") in VISUAL_ACTION_TYPES
    })
    if not stale:
        return data
    notes = list(data.get("notes") or [])
    notes.append(
        "This browser container does not implement "
        + ", ".join(stale)
        + " — its image is older than this skill. Rebuild the browser image, "
        "or drive the page with --click and a CSS selector."
    )
    return {**data, "notes": notes}


def _note_unreported_actions(data, actions):
    """Say which actions came back with no result, and that they may have run.

    `/interact` runs its list in order and appends one result per action; a
    raise abandons the rest and the handler returns the partial list with a
    500. So an action with no result is **not** an action that did not happen:
    the raise can land after the pointer has already moved and pressed, which
    is measured rather than hypothetical — `xdotool mousemove --sync` blocks
    on a zero-distance move and times out, and the timeout can fire on the
    final landing move of a click that has already been delivered.

    Naming it is the whole of what this can do. The shape is `cmd_render`'s
    404 arm's: say what is known rather than inferring, because the one answer
    that must not be given here is a bare failure — a model reading that
    retries the click, and a retried click that already landed is a second
    click nobody asked for.
    """
    if not isinstance(data, dict) or data.get("status") != "error":
        return data
    results = data.get("actions")
    if not isinstance(results, list) or len(results) >= len(actions):
        return data
    unreported = [str(a.get("type")) for a in actions[len(results):]]
    notes = list(data.get("notes") or [])
    notes.append(
        "The browser failed before these actions reported a result: "
        + ", ".join(unreported)
        + ". The first of them may still have happened — the failure can land "
        "after the pointer has moved and pressed. Take a fresh screenshot and "
        "look at the page before repeating it; do not simply retry."
    )
    return {**data, "notes": notes, "unreported_actions": unreported}


# A transport failure that provably happened before the request left this
# process. Nothing reached the container, so no action can have run, and the
# caution below would be a false alarm pointing at the wrong remedy — these
# re-raise and `main`'s `describe` reports them by class. Only `ConnectError`
# reads as "is the container running?"; the other four name themselves.
# `WriteTimeout` and `WriteError` are deliberately *not* here: those fire
# mid-send, where the body may already be complete on the wire.
PRE_SEND_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)


def _note_unanswered_interaction(url, command, actions, exc):
    """Say the whole list is in doubt where nothing answered at all.

    `_note_unreported_actions` is the same caution reasoned from a *response*
    — it reads the results list and names the actions past its end. A failure
    that produces no response misses it entirely (ISSUE-522), and the
    container is the one party that never learns the client went away: it
    goes on executing the rest of the list.

    Necessarily weaker than the response arm, and worded so the difference is
    readable. With no results list there is no way to say *which* actions are
    in doubt, so the honest answer is that all of them are — "some of these
    may have happened" and "any of these may have happened" call for
    different recovery, and collapsing them into one sentence would lose the
    distinction the model needs.

    The class name is carried into the message for the reason `describe`
    records one layer up: `str()` on an httpx `ReadTimeout` is "timed out"
    and on several of its siblings the empty string, naming no verb, no URL
    and no class.
    """
    unreported = [str(a.get("type")) for a in actions]
    detail = str(exc).strip()
    return error_envelope(
        f"browse {command} against {url} got no answer: "
        f"{type(exc).__name__}{': ' + detail if detail else ''}",
        notes=[
            "The browser never answered, so none of these actions reported a "
            "result: " + ", ".join(unreported)
            + ". The container does not learn that the client went away, so "
            "it carries on running the list — any of them may have happened, "
            "in full or in part. Take a fresh screenshot and look at the page "
            "before repeating any of it; do not simply retry."
        ],
        unreported_actions=unreported,
    )


def _save_recovered(decoded, actions, *, store=True):
    """Send captured text to the private store channel and return only its shape.

    An unconfirmed browser profile cannot store anything. The text is removed
    even on refusal and joins the response's redaction set.
    """
    recovered = decoded.pop("recovery", None) if isinstance(decoded, dict) else None
    texts = recovered if isinstance(recovered, list) else []
    lines = [line.strip() for text in texts if isinstance(text, str)
             for line in text.splitlines() if len(line.strip()) >= 4]
    from istota.lib.secret_shapes import BASE32_RUN, CODE
    for text in texts:
        if not isinstance(text, str):
            continue
        lines.extend(token for token in text.split() if CODE.fullmatch(token) and any(c.isdigit() for c in token))
        for match in BASE32_RUN.finditer(text.upper()):
            bare = match.group().replace(" ", "").replace("-", "")
            if len(bare) >= 16:
                lines.extend((bare, match.group(), text[match.start():match.end()]))
    results = decoded.get("actions") if isinstance(decoded, dict) else None
    if not isinstance(results, list):
        return decoded, lines
    saved = []
    for index, result in enumerate(results):
        action = actions[index] if index < len(actions) else {}
        if action.get("type") not in ("read_secret", "read_recovery", "read_secret_download") or not isinstance(result, dict):
            saved.append(result)
            continue
        entry = {"action": "capture_" + action.get("kind", "codes"), "selector": action.get("selector", ""),
                 "name": action.get("credential_name", "")}
        slot = result.get("recovery")
        if result.get("ok") is not True:
            entry.update(ok=False, error=result.get("error") or "recovery_read_failed")
            if isinstance(result.get("candidates"), list):
                entry["candidates"] = result["candidates"]
        elif type(slot) is not int or not 0 <= slot < len(texts) or not isinstance(texts[slot], str):
            entry.update(ok=False, error="recovery_not_returned")
        elif not store:
            entry.update(ok=False, error="profile_not_confirmed")
        else:
            try:
                entry = capture_secret(entry["name"], action.get("kind", "codes"), texts[slot],
                                       source="download" if action.get("type") == "read_secret_download" else "page",
                                       host=result.get("host"),
                                       credential_fd=os.environ.get("ISTOTA_CRED_FD"))
            except CredentialProxyError as exc:
                entry.update(ok=False, error=str(exc))
        saved.append(entry)
    return {**decoded, "actions": saved}, lines


def cmd_interact(args):
    """Interact with an existing session."""
    url = get_api_url()
    actions = _interact_actions(args)
    credential_fill = any(action.get("credential") for action in actions)
    discovery = (getattr(args, "mask_secrets", False) or
                 any(a.get("type") == "find_secrets" or a.get("selector") == "auto" for a in actions))
    if credential_fill or discovery:
        refusal = _credential_preflight(
            url, card_fill=any(a.get("card_field") for a in actions),
            otp_fill=any("expires_at" in a for a in actions),
            recovery_save=any(a.get("type") in ("read_secret", "read_recovery", "read_secret_download") for a in actions),
            recovery_download=any(a.get("type") == "read_secret_download" for a in actions),
            discovery=discovery,
        )
        if refusal:
            return refusal

    recovery_secrets = []
    if any(action["type"] == "recovery_fill" for action in actions):
        response = browser_request("get", f"{url}/sessions/{args.session_id}",
                                   timeout=REQUEST_TIMEOUT, headers=browser_headers())
        session = _decode(response)
        parsed = urlsplit(session.get("url", ""))
        host = parsed.netloc.lower()
        if host.endswith(":443"):
            host = host[:-4]
        if (session.get("session_id") != args.session_id or parsed.scheme != "https"
                or not host or parsed.username is not None):
            return {"status": "error", "error": "Recovery fill requires a live HTTPS session."}
        for action in actions:
            if action["type"] != "recovery_fill":
                continue
            try:
                reply = recovery_fill(action["credential_name"], host,
                                      credential_fd=os.environ.get("ISTOTA_CRED_FD"))
            except CredentialProxyError as exc:
                return {"status": "error", "error": str(exc)}
            if reply.get("held"):
                return {"status": "held", "held": True}
            recovery_secrets.append(reply["code"])
            selector = action["selector"]
            action.clear()
            action.update(type="fill", selector=selector, value=reply["code"],
                          credential=True, bound_hosts=reply["bound_hosts"])
    # A point is read off the delivered picture, so the container is told what
    # that picture measured and converts from it. The size is recomputed from
    # the record rather than remembered, which is the same arithmetic
    # `cmd_screenshot` applied — one function, so the two cannot disagree.
    framed = [a for a in actions if a.get("type") in IMAGE_SPACE_ACTIONS]
    if framed:
        record, capture_err = _session_capture(url, args.session_id)
        if capture_err:
            return {"status": "error", "error": capture_err}
        size = list(delivered_size(*capture_image_size(record)))
        for action in framed:
            action["image_size"] = size

    payload = {
        "session_id": args.session_id,
        "actions": actions,
    }
    if discovery:
        payload["mask_secrets"] = True

    secrets = [
        pair.value.reveal()
        for dest in ("fill_credential", "fill_otp")
        for pair in (getattr(args, dest, None) or [])
        if isinstance(pair, (CredentialPair, OtpPair))
    ]
    secrets.extend(recovery_secrets)
    purchase = getattr(args, "purchase", None)
    if isinstance(purchase, CardSecret):
        secrets.extend(_card_secrets(purchase))

    page_url = _page_url(url, args.session_id)
    # Only the POST is wrapped. `_session_capture`'s GET above runs before any
    # action is sent, so a failure there is provably pre-send and must keep
    # propagating — cautioning about it would claim actions may have run
    # against a call that had not been made.
    try:
        resp = browser_request(
            "post", f"{url}/interact", json=with_browser_owner(payload), timeout=REQUEST_TIMEOUT,
            headers=browser_headers(), page_url=page_url, typed=_typed_text(actions),
        )
    except PRE_SEND_TRANSPORT_ERRORS:
        raise
    except httpx.TransportError as exc:
        return _scrub(_note_unanswered_interaction(url, args.command, actions, exc), secrets)

    decoded = _decode(resp)
    scope_confirmed = decoded.get("user_scope") == browser_profile()
    decoded, saved_codes = _save_recovered(decoded, actions, store=scope_confirmed)
    secrets.extend(saved_codes)
    session_confirmed = decoded.get("session_id") == args.session_id
    decoded = _note_stale_container(_scrub(decoded, secrets))
    if scope_confirmed and isinstance(purchase, CardSecret):
        decoded["user_scope"] = browser_profile()
    if session_confirmed and isinstance(purchase, CardSecret):
        decoded["session_id"] = args.session_id
    if credential_fill and not scope_confirmed:
        decoded = {**decoded, "status": "error", "error": (
            "The browser did not confirm the credential interaction ran in your profile. "
            "Actions may have run; do not retry. Run the full Ansible play to rebuild the browser image."
        )}
    if any(isinstance(result, dict) and result.get("ok") is False
           for result in (decoded.get("actions") or [])):
        decoded = {**decoded, "status": "error", "error": decoded.get("error") or "One or more browser actions failed."}
    if (isinstance(decoded.get("actions_not_run"), int)
            and decoded["actions_not_run"] == len(actions) - len(decoded.get("actions") or [])
            and any(isinstance(result, dict) and result.get("ok") is False
                    for result in decoded.get("actions") or [])):
        return decoded
    return _note_unreported_actions(decoded, actions)


def _links_from_extract(data):
    """Extract links from /extract response elements.

    Prefers the 'href' attribute returned directly on each element
    (set when the matched element is itself a link). Falls back to
    parsing <a href> tags from inner HTML for nested links.
    """
    links = []
    for el in data.get("elements", []):
        href = el.get("href")
        if href:
            # Element itself is a link — use its text and href directly
            links.append({"text": el.get("text", "").strip(), "href": href})
        else:
            # Search for <a> tags inside the element's inner HTML
            html = el.get("html", "")
            for match in re.finditer(
                r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                html,
                re.DOTALL,
            ):
                h, text = match.group(1), match.group(2)
                text = re.sub(r"<[^>]+>", "", text).strip()
                links.append({"text": text, "href": h})
    return links


def _page_signals(data):
    """What the container said about the page itself, for a rebuilt answer (#1421).

    `notes` only with the block hint it explains: the others are about text.
    """
    signals = {"http_status": data["http_status"]} if "http_status" in data else {}
    if data.get("looks_blocked"):
        signals.update(looks_blocked=True, notes=data.get("notes") or [])
    return signals


def cmd_links(args):
    """Fetch a page and return only the links."""
    url = get_api_url()
    refusal = _exit_preflight(args, url)
    if refusal:
        return refusal

    if args.selector and args.session:
        # Extract links from specific elements in existing session
        payload = {"selector": args.selector, "timeout": args.timeout}
        payload["session_id"] = args.session
        resp = browser_request("post", f"{url}/extract", json=with_browser_owner(payload), timeout=REQUEST_TIMEOUT, headers=browser_headers())
        data = _decode(resp)
        if data.get("status") != "ok":
            return data
        links = _links_from_extract(data)
        return {
            "status": "ok",
            "url": data.get("url", ""),
            "count": len(links),
            "links": links,
            **_page_signals(data),
            **{k: data[k] for k in ("user_scope", "shared_profile") if k in data},
        }
    elif args.selector:
        # Fetch page then extract links from selector
        payload = {"url": args.url, "timeout": args.timeout, "keep_session": False}
        resp = browser_request("post", f"{url}/browse", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
        browse_data = _decode(resp)
        if browse_data.get("status") != "ok":
            return browse_data
        session_id = browse_data.get("session_id")
        # Extract from selector
        ext_payload = {"selector": args.selector, "timeout": args.timeout}
        if session_id:
            ext_payload["session_id"] = session_id
        else:
            ext_payload["url"] = args.url
        ext_resp = browser_request("post", f"{url}/extract", json=with_browser_owner(_with_exit(args, ext_payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
        data = _decode(ext_resp)
        if browse_data.get("shared_profile"):
            data["shared_profile"] = True
        # Clean up session if we got one
        if session_id:
            try:
                browser_request("delete", f"{url}/sessions/{session_id}", timeout=5.0, headers=browser_headers())
            except Exception:
                pass
        if data.get("status") != "ok":
            return data
        links = _links_from_extract(data)
        return {
            "status": "ok",
            "url": browse_data.get("url", args.url),
            "count": len(links),
            "links": links,
            **_page_signals(browse_data),
            **{k: data[k] for k in ("user_scope", "shared_profile", "exit") if k in data},
        }
    else:
        # Simple: fetch page, return only links
        payload = {"url": args.url, "timeout": args.timeout, "keep_session": False}
        if args.session:
            payload["session_id"] = args.session
        if args.max_links:
            payload["max_links"] = args.max_links
        resp = browser_request("post", f"{url}/browse", json=with_browser_owner(_with_exit(args, payload)), timeout=REQUEST_TIMEOUT, headers=browser_headers())
        data = _decode(resp)
        if data.get("status") != "ok":
            return data
        links = data.get("links", [])
        result = {
            "status": "ok",
            "url": data.get("url", args.url),
            "count": len(links),
            "links": links,
            **_page_signals(data),
            **{k: data[k] for k in ("user_scope", "shared_profile", "exit") if k in data},
        }
        # The envelope is rebuilt rather than filtered, so the container's
        # clipping verdict has to be copied across or it is lost here
        # (ISSUE-531). `count` alone cannot carry it: a full array of
        # navigation chrome and a complete list of the same length are the
        # same number. Copied only when present, which is how the container
        # sends it — an untruncated page carries none of them.
        #
        # `links_truncated_by` is the one that says whether the remedy the
        # other two imply can work at all (ISSUE-533): a budget this verb
        # can raise, or the container's scan ceiling, which no --max-links
        # reaches past. Dropping it here would leave this verb advertising a
        # retry it cannot perform, which is the shape ISSUE-531 was about.
        for key in ("links_truncated", "links_truncated_by", "anchors_total"):
            if key in data:
                result[key] = data[key]
        return result


def _note_missing_challenge_route(data, resp):
    """Name the container as too old where `/challenge` is not a route at all.

    The API answers an unknown session with its own JSON 404, so a 404 whose
    body is not JSON is Flask saying the route does not exist — which on this
    endpoint means the image predates the visual path. Without this the caller
    gets `_decode`'s excerpt of an HTML error page, which names a status and
    nothing to do about it. Same sentence `_note_stale_container` gives for an
    action the container never had.
    """
    if resp.status_code != 404:
        return data
    if "json" in (resp.headers.get("content-type") or "").lower():
        return data
    if not isinstance(data, dict):
        return data
    notes = list(data.get("notes") or [])
    notes.append(
        "This browser container has no /challenge endpoint — it predates "
        "visual mode. Rebuild the browser image, or drive the page with "
        "--click and a CSS selector."
    )
    return {**data, "notes": notes}


def cmd_challenge(args):
    """Where the challenge widgets are, without pressing anything.

    Geometry rather than a verdict: `get` answers whether a page is a
    challenge, this answers where the widget is and whether the container can
    locate it. That is the distinction ISSUE-525 wanted, because "no challenge
    here" and "a challenge this cannot find" both leave `--click-challenge`
    with nothing to press and want opposite things done about them.
    """
    url = get_api_url()
    resp = browser_request("post",
        f"{url}/challenge",
        json={"session_id": args.session_id},
        timeout=REQUEST_TIMEOUT, headers=browser_headers(),
    )
    return _note_missing_challenge_route(_decode(resp), resp)


def cmd_close(args):
    """Close a session."""
    url = get_api_url()
    resp = browser_request("delete", f"{url}/sessions/{args.session_id}", timeout=30.0, headers=browser_headers())
    return _decode(resp)


def cmd_state(args):
    """Inspect the requesting user's persistent browser profile."""
    resp = browser_request("get", f"{get_api_url()}/state", timeout=REQUEST_TIMEOUT,
                           headers=browser_headers())
    return _decode(resp)


def cmd_exits(args):
    """List the VPN exits `--exit` takes, by name."""
    names, refusal = _vpn_exits(get_api_url())
    return refusal or {"status": "ok", "exits": names}


def cmd_forget(args):
    """Clear selected state from the requesting user's browser profile."""
    if args.profile and not args.all:
        return {"status": "error", "error": "--profile requires --all"}
    if args.force and not (args.all and args.profile):
        return {"status": "error", "error": "--force requires --all --profile"}
    selection = {"origin": args.origin, "all": args.all, "profile": args.profile}
    if args.force:
        selection["force"] = True
    resp = browser_request("delete", f"{get_api_url()}/state", timeout=REQUEST_TIMEOUT,
                           headers=browser_headers(), json=selection)
    return _decode(resp)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m istota.skills.browse",
        description="Web browsing via headless browser container",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # get
    p_get = sub.add_parser("get", help="Browse a URL")
    p_get.add_argument("url", nargs="?", help="URL to browse")
    p_get.add_argument("--keep-session", action="store_true", help="Keep session alive for follow-up")
    p_get.add_argument("--session", help="Reuse existing session ID")
    p_get.add_argument("--timeout", type=int, default=30, help="Navigation timeout in seconds")
    p_get.add_argument("--wait-for", help="CSS selector to wait for after load")
    p_get.add_argument("--skip-behavior", action="store_true",
                       help="Skip simulated mouse/scroll after load (for DataDome-protected sites)")
    p_get.add_argument("--offset", type=int, default=0, help="Character offset for a later text chunk")
    p_get.add_argument("--max-chars", type=int, help="Page text budget (default 50000)")
    p_get.add_argument("--max-links", type=int, help="Link budget (default 100)")

    # render
    p_render = sub.add_parser(
        "render", help="Render a page to markdown (keeps headings + links together)",
    )
    p_render.add_argument("url", nargs="?", help="URL to render")
    p_render.add_argument("--mode", choices=["full", "article"], default="full",
                          help="full = whole page (hubs/indexes); article = main content only")
    p_render.add_argument("--session", help="Existing session ID")
    p_render.add_argument("--keep-session", action="store_true", help="Keep session alive")
    p_render.add_argument("--timeout", type=int, default=30, help="Navigation timeout in seconds")
    p_render.add_argument("--wait-for", help="CSS selector to wait for after load")
    p_render.add_argument("--offset", type=int, default=0, help="Character offset for a later markdown chunk")
    p_render.add_argument("--max-chars", type=int, help="Markdown budget (default 100000)")
    p_render.add_argument("--include-frames", action="store_true",
                          help="Splice iframe content into the markdown (counts "
                               "against --max-chars)")
    p_render.add_argument("--skip-behavior", action="store_true",
                          help="Skip simulated mouse/scroll after load")

    # screenshot
    p_ss = sub.add_parser("screenshot", help="Take a screenshot")
    p_ss.add_argument("url", nargs="?", help="URL to screenshot")
    p_ss.add_argument("--session", help="Existing session ID")
    host_path(
        p_ss, "--output", "-o", mode=WRITE,
        help=(
            "Output file path, absolute and inside your own workspace. Pass "
            "it when the picture is for the user to see or keep. Without it "
            "the capture is a scratch file in this task's temp directory, "
            "which is swept and which a reply cannot show."
        ),
    )
    p_ss.add_argument("--full-page", action="store_true", help="Capture full page")
    p_ss.add_argument("--timeout", type=int, default=30)

    # extract
    p_ext = sub.add_parser("extract", help="Extract content by CSS selector")
    p_ext.add_argument("url", nargs="?", help="URL to extract from")
    p_ext.add_argument("--selector", "-s", required=True, help="CSS selector")
    p_ext.add_argument("--session", help="Existing session ID")
    p_ext.add_argument("--timeout", type=int, default=30)
    p_ext.add_argument("--max-chars", type=int,
                       help="Per-element text/HTML budget (default 25000)")
    p_ext.add_argument("--limit", type=int, help="Max matched elements (default 20)")

    # interact
    p_int = sub.add_parser("interact", help="Interact with existing session")
    p_int.add_argument("session_id", help="Session ID")
    p_int.add_argument(
        "--click", action=OrderedAppend,
        help="CSS selector to click, where you wrote it among the fills",
    )
    p_int.add_argument(
        "--fill", action=OrderedAppend, help="selector=value to fill",
    )
    credential_ref(
        p_int, "--fill-credential", form=PAIR, action=OrderedAppend,
        metavar="SELECTOR=NAME",
        help=(
            "Fill a form field with one of your shared credentials, named "
            "rather than typed: SELECTOR=NAME, split at the last =. Prefer "
            "this to --fill for a password or a token — the value is looked "
            "up outside the sandbox and never enters your command line or "
            "your argv. `istota-credential list` names what is available."
        ),
    )
    credential_ref(
        p_int, "--fill-otp", form=OTP_PAIR, action=OrderedAppend,
        metavar="SELECTOR=NAME",
        help="Fill a current two-factor code from a shared credential without displaying it",
    )
    credential_ref(p_int, "--fill-recovery", form=RECOVERY_FILL, action=OrderedAppend,
                   metavar="SELECTOR=NAME", help="Fill one recovery code with approval for this use")
    for flag in ("--capture-otp", "--capture-codes", "--capture-phrase", "--capture-codes-download", "--save-recovery"):
        credential_ref(p_int, flag, form=RECOVERY_PAIR, action=OrderedAppend,
                       metavar="SELECTOR=NAME", help=argparse.SUPPRESS if flag == "--save-recovery" else
                       "Capture a secret from the generated credential's site without displaying it")
    credential_ref(p_int, "--purchase", form=CARD, metavar="ID",
                   help="Authorized purchase whose card fields may be filled")
    p_int.add_argument(
        "--fill-card", action=OrderedAppend, type=_card_field,
        metavar="FIELD=SELECTOR",
        help="Card field and optional expiry format; use FRAME>>>SELECTOR for a hosted field",
    )
    p_int.add_argument(
        "--click-at", action=OrderedAppend, metavar="X,Y",
        help=(
            "Click a point, in the pixel space of the picture `browse "
            "screenshot` delivered — the coordinates you read off it. Needs a "
            "screenshot of this session on record, and is refused if the page "
            "has scrolled or navigated since."
        ),
    )
    p_int.add_argument(
        "--drag-at", action=OrderedAppend, nargs=2, metavar=("X1,Y1", "X2,Y2"),
        help="Drag between two points in the delivered screenshot, holding the left mouse button.",
    )
    p_int.add_argument(
        "--hover-at", action=OrderedAppend, metavar="X,Y",
        help="Move the pointer to a point, in the delivered picture's pixel space.",
    )
    p_int.add_argument(
        "--click-challenge", action=OrderedFlag,
        help=(
            "Press the Cloudflare challenge checkbox. Takes no coordinate — "
            "the container measures the widget itself, which is more accurate "
            "than reading it off a screenshot and is the only way to reach an "
            "element that has no selector. It still needs a screenshot of this "
            "session on record, like --click-at: measuring the widget gives a "
            "CSS box, and only a capture carries the inset that converts one to "
            "a screen point. Use `browse challenge` first to see whether there "
            "is one, where it is, and whether it has already been solved."
        ),
    )
    p_int.add_argument(
        "--press", action=OrderedAppend, metavar="KEY",
        help=(
            "Press a key at whatever has focus, by its X key name: Return, "
            "Tab, Escape, Up, Page_Down, ctrl+a."
        ),
    )
    p_int.add_argument(
        "--type", action=OrderedAppend, metavar="TEXT",
        help=(
            "Type text at whatever has focus. Use --fill-credential for a "
            "password: a coordinate click that missed types the value into "
            "whatever holds focus instead, with no failure and no signal."
        ),
    )
    p_int.add_argument(
        "--scroll", choices=["up", "down"],
        help=(
            "Scroll direction. On its own this scrolls the page, as Page_Down "
            "would; with --scroll-at it is the direction the wheel turns."
        ),
    )
    p_int.add_argument(
        "--scroll-at", action=OrderedAppend, metavar="X,Y",
        help=(
            "Turn the wheel at a point, in the delivered picture's pixel "
            "space — this scrolls the pane under that point (a chat log, a "
            "code viewer, a list inside a modal, a PDF), which a plain "
            "--scroll cannot reach. Needs a screenshot of this session on "
            "record, and takes its position in the action list like --click-at."
        ),
    )
    p_int.add_argument(
        "--scroll-clicks", type=int, default=None, metavar="N",
        help=(
            f"How far to scroll: wheel ticks with --scroll-at (default "
            f"{WHEEL_CLICKS_DEFAULT}), Page_Down presses without one (default "
            f"{KEY_PRESSES_DEFAULT}). Maximum {MAX_SCROLL_UNITS}."
        ),
    )
    p_int.add_argument(
        "--scroll-zoom", action="store_true",
        help=(
            "Hold ctrl while the wheel turns, which is the browser's zoom "
            "gesture — this is how you zoom a map in or out at a point. "
            "Needs both --scroll-at X,Y and an explicit --scroll up|down: up "
            "zooms in at the point, down zooms out."
        ),
    )
    # Retired, declared so the refusal can name what replaced it rather than
    # leaving argparse to answer `unrecognized arguments` with no remedy in it.
    p_int.add_argument(
        "--scroll-amount", type=int, default=None, help=argparse.SUPPRESS,
    )

    p_int.add_argument("--find-secrets", action=OrderedFlag, help="Find secret shapes and selectors without returning their values")
    for secret_parser in (p_get, p_render, p_ext, p_int):
        secret_parser.add_argument("--mask-secrets", action="store_true", help="Mask possible secrets before returning page text")

    # links
    p_links = sub.add_parser("links", help="Fetch a page and return only links")
    p_links.add_argument("url", nargs="?", help="URL to fetch links from")
    p_links.add_argument("--selector", "-s", help="CSS selector to extract links from")
    p_links.add_argument("--session", help="Existing session ID")
    p_links.add_argument("--timeout", type=int, default=30, help="Navigation timeout in seconds")
    p_links.add_argument(
        "--max-links", type=int,
        help="Link budget (default 100). Raise it when the answer says "
             "links_truncated; ignored with --selector, which has its own.",
    )

    for page_parser in (p_get, p_render, p_ss, p_ext, p_links):
        page_parser.add_argument(
            "--exit", metavar="NAME",
            help="Read the page through this VPN exit, signed out and with no session "
                 "kept. `browse exits` lists the names.",
        )
    sub.add_parser("exits", help="List the VPN exits --exit takes")

    # challenge
    p_chal = sub.add_parser(
        "challenge",
        help="Where the challenge widgets on this page are, and which are solved",
        description=(
            "Report each challenge widget on the page: its frame box in CSS "
            "pixels, whether it has already been solved, and the screen point "
            "--click-challenge would press. `checkbox_screen` is null whenever "
            "that point cannot be produced, and `stale` then says why — "
            "`no_capture` means take a `browse screenshot --session` first."
        ),
    )
    p_chal.add_argument("session_id", help="Session ID")

    # close
    p_close = sub.add_parser("close", help="Close a session")
    p_close.add_argument("session_id", help="Session ID to close")

    sub.add_parser("state", help="Inspect your persistent browser profile")
    p_forget = sub.add_parser("forget", help="Clear your browser cookies and persistent origin storage")
    selection = p_forget.add_mutually_exclusive_group(required=True)
    selection.add_argument("--origin", help="HTTP(S) origin to clear")
    selection.add_argument("--all", action="store_true", help="Clear cookies and storage for all origins")
    p_forget.add_argument("--profile", action="store_true", help="With --all, delete your entire profile after closing sessions")

    p_forget.add_argument("--force", action="store_true", help="With --all --profile, close your live sessions before deleting")

    return parser


ISOLATED_VERBS = frozenset(
    {"get", "render", "screenshot", "extract", "interact", "links", "exits", "challenge", "close"}
)
ISOLATED_REFUSED_FLAGS = (
    "--fill-credential", "--fill-otp", "--fill-recovery", "--fill-card", "--purchase",
    "--capture-otp", "--capture-codes", "--capture-phrase", "--capture-codes-download",
    "--save-recovery", "--find-secrets",
)


def _names_a_credential_flag(raw) -> bool:
    """Read off the raw argv, because parsing is what fetches the credential.

    argparse takes an unambiguous prefix, so a prefix counts. `--fill` itself is
    the plain fill and a prefix of two refused flags; argparse takes an exact
    match first, so it is the one to let through.
    """
    for token in raw:
        name = token.split("=", 1)[0]
        if len(name) <= 2 or not name.startswith("--") or name == "--fill":
            continue
        if any(flag.startswith(name) for flag in ISOLATED_REFUSED_FLAGS):
            return True
    return False


def _isolated_refusal(raw) -> str | None:
    """Cookies on this profile are shared, so nothing here may sign in as anyone."""
    if not raw or raw[0] not in ISOLATED_VERBS:
        return "isolated_browser_operation_refused"
    if _names_a_credential_flag(raw[1:]):
        return "isolated_browser_credentials_refused"
    try:
        require_isolated_profile(get_api_url())
    except Exception:
        return "isolated_browser_unavailable"
    return None


def _mark_call_log(row, key):
    """The browser's own message is its first line. The log below it quotes the page's HTML."""
    first, line_end, log = str(row.get(key) or "").partition("\n")
    return {**row, key: f"{first}\n{frame_untrusted(log, PAGE_LABEL)}"} if line_end else row


def _mark_element(element, keys):
    element = frame_sentences(element, ("id", "name", "type", "data-link-name"), PAGE_LABEL)
    return frame_fields(element, keys, PAGE_LABEL)


def _mark_page_text(data):
    """The finished answer with what the page wrote marked as somebody else's text.

    Last, because the credential scrub, the link parser and the session lookups
    work on the values as they came. An address and a class stay bare.
    """
    if not isinstance(data, dict):
        return data

    def rows(name, mark):
        if isinstance(data.get(name), list):
            data[name] = [mark(row) if isinstance(row, dict) else row for row in data[name]]

    def action(row):
        row = _mark_call_log(row, "detail")
        element = row.get("element")
        if not isinstance(element, dict):
            return row
        return {**row, "element": _mark_element(element, ("text",))}

    data = _mark_call_log(data, "error")
    data = frame_fields(data, ("title", "text", "markdown"), PAGE_LABEL)
    rows("links", lambda row: frame_fields(row, ("text",), PAGE_LABEL))
    rows("elements", lambda row: _mark_element(row, ("text", "html", "alt", "value")))
    rows("actions", action)
    return data


def _marked(command):
    return lambda args: _mark_page_text(command(args))


def main(argv=None):
    parser = build_parser()
    if browser_profile() == ISOLATED_PROFILE:
        refusal = _isolated_refusal(list(sys.argv[1:] if argv is None else argv))
        if refusal == "isolated_browser_credentials_refused":
            # The way past this refusal is full access, so that is what the owner sees.
            append_refusal(os.environ.get(EGRESS_LOG_VAR), "browse", "open")
        if refusal:
            print(json.dumps(error_envelope(refusal)))
            return 1
    args = parse_and_resolve(parser, argv)
    if getattr(args, "fill_card", None) and not getattr(args, "purchase", None):
        parser.error("--fill-card requires --purchase")

    commands = {
        "get": _marked(cmd_get),
        "render": _marked(cmd_render),
        "screenshot": cmd_screenshot,
        "extract": _marked(cmd_extract),
        "interact": _marked(cmd_interact),
        "links": _marked(cmd_links),
        "exits": cmd_exits,
        "challenge": cmd_challenge,
        "close": cmd_close,
        "state": cmd_state,
        "forget": cmd_forget,
    }

    def describe(exc: BaseException) -> dict:
        if isinstance(exc, httpx.ConnectError):
            # Nothing answered at all, which is a different fact from the
            # container answering badly and stays a separate message.
            return error_envelope(
                f"Cannot connect to browser API at {get_api_url()}. "
                "Is the container running?"
            )
        if isinstance(exc, OutboundRefused):
            return error_envelope(str(exc), reason=str(exc).partition(":")[0])
        # `str(exc)` alone is the same defect ISSUE-383 fixed one layer down:
        # httpx's ReadTimeout stringifies to "timed out" and several of its
        # siblings to the empty string, naming no verb, no URL and no class.
        # That is reachable on the ordinary path, since REQUEST_TIMEOUT sits
        # above the container's own 90s watchdog.
        detail = str(exc).strip()
        purchase = getattr(args, "purchase", None)
        if isinstance(purchase, CardSecret):
            detail = _scrub(detail, _card_secrets(purchase))
        return error_envelope(
            f"browse {args.command} against {get_api_url()} failed: "
            f"{type(exc).__name__}{': ' + detail if detail else ''}"
        )

    # A failure the endpoint reported in a well-formed body is still a failure,
    # which `run_skill_cli` is what enforces. `_decode` turned what used to be
    # an uncaught exception into a return value, so without that a 500 would
    # report on exit 0 where the decode error at least exited 1. Only "error"
    # counts: "closed" and "not_found" are answers.
    run_skill_cli(commands, args, on_exception=describe)


if __name__ == "__main__":
    main()
