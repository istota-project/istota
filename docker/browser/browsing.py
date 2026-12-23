"""Browsing helpers: human simulation, captcha detection, content extraction."""

import logging
import math
import os
import random
import re
import time
from urllib.parse import urlparse

from text_budget import checked_offset, text_window

from xdotool import (
    modifier_held,
    mouse_button_held,
    mouse_click,
    mouse_location,
    mouse_move,
    mouse_wheel,
    xdo,
    xdo_key,
)

log = logging.getLogger(__name__)

# Phrases a challenge says in its own voice. No ordinary page has a reason to
# address its reader this way, so these decide at any length.
CHALLENGE_PHRASES = (
    "please verify you are a human",
    "please complete the security check",
)

# The same intent, except that each of these is also an ordinary English
# fragment: a transcript carries "just a moment", a support article carries
# "checking your browser", and a page explaining captchas carries "verify you
# are human" -- which is the very page class ISSUE-518 is about. They keep the
# length guard they have always had, so behaviour on them is unchanged.
#
# ISSUE-518 asked for the guard to come off these too, on the ground that they
# carry no false-positive risk at any length. They do carry one. The guard
# costs little now that the frame arm recognises the Cloudflare widget on its
# own (ISSUE-526), and a false positive here discards the page in silence,
# which is the failure the issue is about -- so the trade runs the wrong way.
GUARDED_CHALLENGE_PHRASES = (
    "just a moment",
    "checking your browser",
    "verify you are human",
)

# A challenge page is short. What the guard could never do is separate a real
# challenge from a short page *about* challenges, since both are short -- which
# is why the words below no longer reach it.
CHALLENGE_BODY_MAX_CHARS = 2000

# Words naming the *subject* rather than the state. A page listing captcha
# demos says the first three and is not a challenge: ISSUE-518's report is
# nopecha.com/demo, 1153 characters, no challenge frame at all, reported as
# `captcha` with its title, text and links discarded and the model told to ask
# a human to solve something that was not there.
#
# They decide nothing now. What recognises a challenge that does not announce
# itself in words is the frame arm, which since ISSUE-526 sees the Cloudflare
# managed-challenge widget these words used to stand in for. Kept as a list
# because `detect_captcha` still logs when one turns up, which is what makes a
# page the retired rule would have called a captcha auditable from the log.
CAPTCHA_SUBJECT_WORDS = (
    "recaptcha",
    "hcaptcha",
    "captcha",
    "bot detection",
    "access denied",
)

CAPTCHA_FRAME_URLS = [
    "google.com/recaptcha",
    "hcaptcha.com",
    "challenges.cloudflare.com",
]

# Frames whose document is not this page's content: ad exchanges, consent
# managers, analytics beacons and social embeds. On a news front page these are
# most of the frames, so an unfiltered include is worse than dropping them all
# — which is what makes the list part of the feature rather than a tidy-up.
# It doubles as surface reduction: an ad frame's text is classic injection real
# estate, and #516 makes it visible where it was invisible.
# The captcha hosts come along because that challenge is not page content
# either, and `detect_captcha` already owns the verdict about it.
FRAME_NOISE_URLS = CAPTCHA_FRAME_URLS + [
    "doubleclick.net",
    "googlesyndication.com",
    "googletagmanager.com",
    "googleadservices.com",
    "google-analytics.com",
    "googletagservices.com",
    "adnxs.com",
    "adsrvr.org",
    "adform.net",
    "amazon-adsystem.com",
    "casalemedia.com",
    "criteo.com",
    "indexexchange.com",
    "moatads.com",
    "openx.net",
    "outbrain.com",
    "pubmatic.com",
    "quantserve.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "sharethrough.com",
    "smartadserver.com",
    "taboola.com",
    "teads.tv",
    "yieldmo.com",
    "cookielaw.org",
    "consensu.org",
    "onetrust.com",
    "privacy-mgmt.com",
    "trustarc.com",
    "connect.facebook.net",
    "platform.twitter.com",
]

# A frame smaller than this in either dimension carries nothing a reader wants:
# tracking pixels, 0x0 beacons, and the passive reCAPTCHA badge. The floor is
# deliberately well below a banner ad — separating an ad from a widget is the
# host list's job, and a size rule tight enough to do it would also drop real
# embedded content. `is_blocking_challenge_box` is the precedent for having a
# size rule at all, not for its values: that one is asking whether a challenge
# is in the way, which is a different question and is answered per host.
FRAME_MIN_WIDTH = 100
FRAME_MIN_HEIGHT = 50

# How many frames the walk will *probe*. Measured on a live news page, an
# ad-heavy front page carries well past 30 frames, and probing one costs a CDP
# round trip — so the walk is bounded and the caller is told when the bound bit
# (a census that silently stops counting is the failure this survey exists to
# remove, one level up).
#
# The budget is spent on probes, not on frames seen: `_url_skip_reason` decides
# `nested`, `blank` and `noise` from the URL alone and costs nothing, so a page
# whose first forty frames are ad slots still has its whole budget left for the
# content frame behind them. Counting every frame seen was the first cut, and
# measured against a live page with thirty-odd ad frames it returned
# `found: 0, capped: true` — a correct census of nothing.
MAX_FRAMES_PROBED = 30


def _is_noise_host(url):
    """Is this URL's *host* one of the noise domains?

    Matched on the parsed host and by suffix, not as a substring of the whole
    URL. A substring test is what `detect_captcha` does, and it is right there
    because a false positive costs a captcha warning; here it costs a content
    frame silently leaving the census — the census being the whole product.
    `https://widget.example/embed?ref=taboola.com` is a real frame, not an ad.
    """
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    for pattern in FRAME_NOISE_URLS:
        # Entries are written as hosts, some with a path ("google.com/recaptcha")
        # because they are shared with CAPTCHA_FRAME_URLS, where the path is
        # what distinguishes a challenge from the rest of the domain.
        domain, _, path = pattern.partition("/")
        if host != domain and not host.endswith("." + domain):
            continue
        if path and path not in url:
            continue
        return True
    return False


def _url_skip_reason(frame, main_frame):
    """The half of the verdict that needs no round trip. `(skip, url)`."""
    try:
        url = frame.url or ""
    except Exception:
        return "detached", ""

    # Depth 1 only. `page.frames` is a flat list of the whole tree, so a nested
    # frame is reachable here — it is counted and named rather than descended
    # into, because its <iframe> node lives in a parent frame's document and
    # not in the one being rendered, so there is nowhere to put its content.
    try:
        if frame.parent_frame is not main_frame:
            return "nested", url
    except Exception:
        return "detached", url

    # `about:blank` has no content, and `about:srcdoc` has content that no
    # `<iframe src>` names, so neither can be matched to a node. Counted as
    # skipped rather than as dropped content, which understates a srcdoc page
    # by design: the alternative is a count the splice can never satisfy.
    if not url or url.startswith("about:"):
        return "blank", url

    if _is_noise_host(url):
        return "noise", url

    return None, url


def _element_skip_reason(frame):
    """The half that costs a round trip: is this frame on screen and big enough?"""
    try:
        element = frame.frame_element()
        if not element.is_visible():
            return "hidden"
        box = element.bounding_box()
    except Exception:
        return "detached"

    # A frame the layout has not placed reports no box at all. That is an
    # unknown size rather than a small one, so it stays a candidate.
    if box and (box["width"] < FRAME_MIN_WIDTH or box["height"] < FRAME_MIN_HEIGHT):
        return "small"

    return None


def survey_frames(page, limit=MAX_FRAMES_PROBED):
    """Census of the page's child frames: which carry content, and which don't.

    Returns ``(records, capped)``. Each record is
    ``{"frame": Frame, "url": str, "skip": str | None}``; ``skip`` is None for
    the frames whose content a reader would want. ``capped`` says the walk ran
    out of probe budget, so the count is "N or more" — and the caller has to
    say so even when it found nothing, since "capped at zero" is precisely the
    silent short read this census exists to replace.

    The main frame is never a record — it is the document being rendered.

    Read-only, on purpose. `detect_captcha` already walks `page.frames` and
    takes `frame_element()`; this is the same pattern with a different filter,
    and it writes nothing into the page. The alternative for matching a frame
    to its DOM node is a marker attribute, which is a DOM write a
    MutationObserver sees — see BOT_DETECTION.md for why that is not a trade
    worth making on the read path.

    Never raises: a frame walk that fails must cost the census, never the
    render.
    """
    records = []
    try:
        frames = list(page.frames)
        main_frame = page.main_frame
    except Exception as e:
        log.debug("frame survey unavailable: %s", e)
        return [], False

    probed = 0
    for frame in frames:
        if frame is main_frame:
            continue

        skip, url = _url_skip_reason(frame, main_frame)
        if skip is not None:
            records.append({"frame": frame, "url": url, "skip": skip})
            continue

        if probed >= limit:
            log.info("frame survey stopped after probing %d frames", limit)
            return records, True
        probed += 1
        records.append({
            "frame": frame, "url": url, "skip": _element_skip_reason(frame),
        })

    return records, False


def gauss_clamp(mu, sigma, lo, hi):
    """Gaussian random clamped to [lo, hi]."""
    return max(lo, min(hi, random.gauss(mu, sigma)))


def bezier_points(start, end, num_points=20):
    """Generate points along a quadratic bezier curve."""
    sx, sy = start
    ex, ey = end
    cx = (sx + ex) / 2 + random.uniform(-150, 150)
    cy = (sy + ey) / 2 + random.uniform(-100, 100)
    points = []
    for i in range(num_points + 1):
        t = i / num_points
        x = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t ** 2 * ex
        y = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t ** 2 * ey
        x += random.uniform(-1.5, 1.5)
        y += random.uniform(-1.5, 1.5)
        points.append((x, y))
    return points


def simulate_human_behavior(page, *, display):
    """Simulate human-like mouse movements and scrolling after page load.

    Uses OS-level X11 input via xdotool. Designed to mimic real human
    browsing cadence with Gaussian timing and Fitts's Law speed profile.
    """
    try:
        w = int(os.environ.get("SCREEN_WIDTH", "1440"))
        h = int(os.environ.get("SCREEN_HEIGHT", "900"))

        time.sleep(gauss_clamp(0.4, 0.2, 0.1, 0.8))

        cur_x = random.uniform(w * 0.3, w * 0.7)
        cur_y = random.uniform(h * 0.2, h * 0.5)
        xdo("mousemove", "--screen", "0", "--",
            str(int(cur_x)), str(int(cur_y)), display=display)

        for _ in range(random.randint(2, 3)):
            target_x = random.uniform(50, w - 50)
            target_y = random.uniform(50, h - 50)
            num_pts = random.randint(15, 30)
            points = bezier_points(
                (cur_x, cur_y), (target_x, target_y), num_points=num_pts,
            )
            for i, (px, py) in enumerate(points):
                xdo(
                    "mousemove", "--screen", "0", "--",
                    str(int(px)), str(int(py)),
                 display=display)
                progress = i / max(len(points) - 1, 1)
                speed = 0.008 + 0.014 * (1 - math.sin(progress * math.pi))
                time.sleep(gauss_clamp(speed, speed * 0.3, 0.005, 0.04))
            cur_x, cur_y = target_x, target_y
            time.sleep(gauss_clamp(0.3, 0.15, 0.1, 0.7))
            if random.random() < 0.2:
                time.sleep(gauss_clamp(0.5, 0.3, 0.2, 1.2))

        scroll_steps = random.randint(1, 3)
        for i in range(scroll_steps):
            xdo_key("Page_Down", display=display)
            time.sleep(gauss_clamp(1.0, 0.4, 0.5, 2.0))

        if random.random() < 0.4:
            xdo_key("Page_Up", display=display)
            time.sleep(gauss_clamp(0.8, 0.3, 0.4, 1.5))

        target_x = random.uniform(100, w - 100)
        target_y = random.uniform(50, h * 0.4)
        num_pts = random.randint(10, 18)
        points = bezier_points(
            (cur_x, cur_y), (target_x, target_y), num_points=num_pts,
        )
        for i, (px, py) in enumerate(points):
            xdo(
                "mousemove", "--screen", "0", "--",
                str(int(px)), str(int(py)),
             display=display)
            progress = i / max(len(points) - 1, 1)
            speed = 0.008 + 0.014 * (1 - math.sin(progress * math.pi))
            time.sleep(gauss_clamp(speed, speed * 0.3, 0.005, 0.04))
    except Exception:
        pass


def human_move_to(target_x, target_y, settle_s=None, *, display):
    """Move the pointer to an X11 screen point along a human-ish arc.

    Same Bezier-plus-jitter path simulate_human_behavior() uses, aimed at a
    point instead of at random. The approach matters as much as the click:
    a pointer that teleports to a checkbox and fires has no movement history,
    and the movement history is what the challenge is watching.

    Returns whether the landing move put the pointer on the target. Only that
    last move is answered for: the points before it are jitter on the way,
    and whatever blocks one of them blocks the landing move too, which is the
    one a click would be sent from.
    """
    start = mouse_location(display=display) or (target_x, target_y - 200)
    num_pts = random.randint(12, 22)
    points = bezier_points(start, (target_x, target_y), num_points=num_pts)
    for i, (px, py) in enumerate(points):
        mouse_move(px, py, display=display)
        progress = i / max(len(points) - 1, 1)
        speed = 0.008 + 0.014 * (1 - math.sin(progress * math.pi))
        time.sleep(gauss_clamp(speed, speed * 0.3, 0.005, 0.04))
    # Land exactly on target: the path carries +-1.5px of jitter, and the
    # Cloudflare checkbox is about 24px across.
    landed = mouse_move(target_x, target_y, display=display)
    if settle_s is None:
        settle_s = gauss_clamp(0.35, 0.15, 0.15, 0.8)
    time.sleep(settle_s)
    return landed


def human_click_at(target_x, target_y, button=1, *, display):
    """Approach an X11 screen point and click it.

    Returns False without pressing when the pointer did not reach the point.
    mouse_click() presses wherever the pointer currently is, so a press after
    a move that did not happen lands on whatever the previous action was
    aimed at -- and the caller would report it at the point it asked for.
    """
    if not human_move_to(target_x, target_y, display=display):
        return False
    mouse_click(button=button, display=display)
    time.sleep(gauss_clamp(0.25, 0.1, 0.1, 0.5))
    return True


def human_drag_at(start_x, start_y, end_x, end_y, *, display):
    """Approach, hold the left button, move, then release after a short dwell."""
    if not human_move_to(start_x, start_y, display=display):
        return False
    with mouse_button_held(display=display):
        return human_move_to(end_x, end_y, settle_s=0.15, display=display)


def human_scroll_at(target_x, target_y, button, clicks=3, modifier=None, *, display):
    """Approach an X11 screen point and turn the wheel there.

    The whole reason this takes a *point* rather than a direction: Chrome
    routes a wheel event to whatever is under the pointer, so this scrolls the
    chat log, the code viewer, the list inside the modal or the PDF pane the
    caller aimed at. `window.scrollBy`, which it replaced, could only ever move
    the document behind those (ISSUE-528).

    Returns False without turning the wheel when the pointer did not reach the
    point, for human_click_at()'s reason and with the same consequence: a tick
    delivered wherever the pointer happens to be scrolls whatever the previous
    action was aimed at, and the caller would report it at the point it asked
    for.

    Ticks are spaced rather than fired in a burst. A real wheel produces a
    detent every few tens of milliseconds, and a run of them at zero interval
    is a signature of its own -- the same argument mouse_click()'s dwell rests
    on. The modifier is held across the whole run rather than per tick, because
    ctrl-plus-wheel is the *state* at the moment each event arrives.
    """
    if not human_move_to(target_x, target_y, display=display):
        return False
    with modifier_held(modifier, display=display):
        for i in range(clicks):
            if i:
                time.sleep(gauss_clamp(0.07, 0.03, 0.03, 0.18))
            mouse_wheel(button, display=display)
    time.sleep(gauss_clamp(0.25, 0.1, 0.1, 0.5))
    return True


def challenge_boxes(page):
    """Bounding boxes of visible captcha/challenge iframes, in CSS pixels.

    Same frame walk detect_captcha() does, reporting geometry instead of a
    verdict. It exists because the Cloudflare interstitial's checkbox is
    inside a closed shadow root in a cross-origin frame -- no selector reaches
    it and no querySelector sees it, but the frame element itself has a box,
    and the checkbox sits at a fixed inset within it.

    Each Cloudflare box also carries `solved`, from the host page's response
    input (see cf_widget_solved). Non-Cloudflare hosts report False rather than
    null: hCaptcha and reCAPTCHA use the same `h-captcha-response` /
    `g-recaptcha-response` pattern, but neither has been measured here, and a
    guessed lookup that reads the wrong input would report a live challenge as
    already passed -- which is the one direction this must not fail in.
    """
    boxes = []
    for frame in page.frames:
        if not any(u in frame.url for u in CAPTCHA_FRAME_URLS):
            continue
        try:
            el = frame.frame_element()
            if not el.is_visible():
                continue
            box = el.bounding_box()
        except Exception:
            continue
        if not box:
            continue
        boxes.append({
            "url": frame.url,
            "x": box["x"], "y": box["y"],
            "width": box["width"], "height": box["height"],
            # Per frame rather than per page, because the association is per
            # widget -- see cf_widget_solved. Reported here rather than used to
            # filter, since /challenge answers *where the widgets are* and a
            # caller is better served by "this one is done" than by a frame
            # that silently stopped being listed.
            "solved": cf_widget_solved(page, el)
            if CLOUDFLARE_FRAME_URL in frame.url else False,
        })
    return boxes


# The Cloudflare managed-challenge widget draws its checkbox at a fixed inset
# from the frame's left edge, vertically centred. Measured against a 300x65
# frame whose left edge was at CSS x=271.5: the checkbox spanned roughly
# x 281-306, so its centre sits 22px in. An inset rather than a ratio because
# the widget does not scale with its frame -- a wider frame moves the label,
# not the checkbox -- and the box is about 24px across, so the inset has
# around 10px of slack either way.
CF_CHECKBOX_INSET_X = 22
CF_CHECKBOX_MIN_HEIGHT = 40
CLOUDFLARE_FRAME_URL = "challenges.cloudflare.com"
# The reCAPTCHA/hCaptcha passive badge: visible, on the page, and not in the
# way. A frame on those hosts counts as a challenge only once it is larger
# than this in one dimension.
PASSIVE_BADGE_MAX_WIDTH = 400
PASSIVE_BADGE_MAX_HEIGHT = 200


# Turnstile writes its response token into a hidden input on the *host* page,
# outside the frame and with no shadow root in the way. Empty while the widget
# is unsolved, a token once it has passed. That is the only signal here that
# distinguishes a widget a person still has to press from one that is already
# green, and without it `detect_captcha` answers `captcha` for as long as an
# inline widget is on the page -- so an ordinary login form carrying a Turnstile
# that has already passed reads as blocked forever, its content thrown away and
# a VNC URL handed to the model for a challenge nobody has to clear (ISSUE-537).
CF_RESPONSE_INPUT_NAME = "cf-turnstile-response"
# The per-widget association, and the reason this is not a page-wide lookup.
# Turnstile names the iframe `cf-chl-widget-<id>` and its own hidden input
# `cf-chl-widget-<id>_response`, so the id on the frame element names the input
# belonging to *that* widget. A page carrying two widgets -- one solved, one not
# -- is the ordinary case on a demo page and a real one on a form with a second
# protected action, and a first-match lookup would report both as whatever the
# first one said.
CF_WIDGET_ID_PREFIX = "cf-chl-widget-"
CF_RESPONSE_ID_SUFFIX = "_response"


def _first_attribute(el, names):
    """First non-empty attribute among `names`, or ''. Never raises."""
    for name in names:
        try:
            value = el.get_attribute(name)
        except Exception:
            continue
        if value:
            return value.strip()
    return ""


def cf_widget_solved(page, el):
    """Whether the Turnstile widget behind this frame element has passed.

    `el` is the frame element in the host document. Returns True only on
    positive evidence -- an associated `cf-turnstile-response` input holding a
    non-empty token. Every other outcome is False, which is the safe direction:
    a widget we cannot prove solved keeps being reported as a challenge, which
    is exactly what this function's absence did.

    Two lookups, tried in order, and the second is deliberately narrower than
    "find any response input on the page":

    1. **By widget id.** The frame carries `cf-chl-widget-<id>` on `id` or
       `name`, and the input is that plus `_response`. This is the only route
       that stays correct on a page with more than one widget.
    2. **The unambiguous single-widget page.** Where the id route finds nothing
       and the page holds exactly one response input, there is nothing it could
       be misattributed to. It exists because route 1 rests on a naming
       convention in somebody else's script: if a Turnstile release stops
       putting the id on the frame, route 1 fails silently and closed, and this
       feature would then do nothing at all while every test still passed.
       Route 2 is what keeps the common case working through that, and it
       refuses the moment a second widget makes the association a guess.

    DOM reads throughout -- `get_attribute`, `query_selector`,
    `query_selector_all` -- never `Runtime.evaluate`, which is the documented
    detection vector (BOT_DETECTION.md) and the one thing this path must not
    open on a page that may be mid-challenge.

    **Both lookups query `page`, which is the main frame, and that is a real
    limit rather than an oversight.** `page.frames` is recursive, so `el` may
    belong to a nested frame -- a Turnstile the site hosts inside an iframe of
    its own keeps its response input in *that* document, where neither route
    reaches it. Such a widget reads unsolved for ever: the safe direction, but
    ISSUE-537's symptom survives there, and this is the likeliest shape of a
    future "the fix did not work" report. `el.owner_frame()` is the precise
    host if it ever needs closing; it is left alone here because no measured
    case needs it and widening a credential-shaped lookup on speculation is how
    the misattribution above gets reintroduced.
    """
    widget_id = _first_attribute(el, ("id", "name"))
    if widget_id.startswith(CF_WIDGET_ID_PREFIX):
        # `id` is an arbitrary attribute value, so it is escaped into the
        # selector rather than interpolated: a value carrying a quote or a
        # bracket would otherwise build a selector that means something else.
        selector = (
            f'input[id="{_css_escape_value(widget_id + CF_RESPONSE_ID_SUFFIX)}"]'
        )
        try:
            found = page.query_selector(selector)
        except Exception:
            found = None
        if found is not None:
            return bool(_input_token(found))
        # The id said which input to read and that input is not there. Falling
        # through to the page-wide route here would answer with a *different*
        # widget's token, which is the misattribution route 1 exists to stop.
        return False

    try:
        inputs = page.query_selector_all(f'input[name="{CF_RESPONSE_INPUT_NAME}"]')
    except Exception:
        return False
    if len(inputs) != 1:
        return False
    return bool(_input_token(inputs[0]))


def _css_escape_value(value):
    """Escape a value for use inside a double-quoted CSS attribute selector."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _input_token(el):
    """The value held by a hidden response input, or ''. Never raises.

    `input_value()` reads the live property, which is what the widget writes;
    the `value` attribute is the markup default and is not updated on every
    Turnstile version. Both are tried rather than one, because a token under
    either is positive evidence and neither can produce a false one -- the
    field is empty until the widget passes.
    """
    try:
        live = el.input_value()
    except Exception:
        live = None
    if live and live.strip():
        return live.strip()
    try:
        attr = el.get_attribute("value")
    except Exception:
        attr = None
    return attr.strip() if attr and attr.strip() else ""


def is_blocking_challenge_box(url, box):
    """Whether this challenge frame is in the way, or a passive badge.

    Per host, because the two families draw their passive artifact at
    different sizes and one threshold cannot separate both:

    * Cloudflare's invisible Turnstile beacon has almost no height, while the
      managed-challenge widget -- the thing a person has to click -- is about
      300x65. Height alone separates them, and CF_CHECKBOX_MIN_HEIGHT is the
      measured line `cloudflare_checkbox_point` has pressed against since
      before this function existed.
    * reCAPTCHA's passive badge is about 256x60 and is *not* blocking, so
      Cloudflare's rule applied to that host would report a challenge on
      every page carrying reCAPTCHA v3. Those hosts keep the 400x200 test.

    The two thresholds used to disagree about the same frame, which is
    ISSUE-526: a 300x65 Cloudflare widget was clickable according to
    `cloudflare_checkbox_point` and invisible to `detect_captcha`, so a page
    whose only challenge was that widget was caught only when its *text*
    happened to trip a pattern -- and ISSUE-518 is why the text arm can no
    longer stand in for the frame.

    A frame with no measurable box is blocking. That is what the frame walk
    already did, and a challenge that cannot be measured is the wrong one to
    wave through. The Cloudflare arm keeps the old size test beside its own,
    rather than replacing it: the old rule was an OR, so a frame 400 or more
    wide and under 40 tall was detected before and would otherwise stop being
    (ISSUE-531). No known widget has that shape; it costs one clause to not
    find out the hard way.

    **What this deliberately does not catch, named rather than left to be
    discovered.** The reCAPTCHA v2 checkbox anchor and the hCaptcha checkbox
    are each about 300x78 -- a widget a person must click, on a host that
    keeps the 400x200 test, so the frame arm reads both as passive badges.
    That was equally true before ISSUE-526, but until ISSUE-518 the subject
    words backstopped it: a short Google "sorry" page, a stuck DataDome page
    or a generic short "Access Denied" said `captcha` in its text and was
    caught that way. Those now come back `ok` with the block page's text.

    The per-host seam is right here and a line around 70 would separate a
    78-pixel checkbox from the 256x60 v3 badge -- but no such measurement
    exists in this repository, and the Cloudflare threshold does (see
    CF_CHECKBOX_INSET_X's note, taken off a real widget). Guessing the other
    two wrong in the permissive direction reports a challenge on every page
    carrying reCAPTCHA v3, which is ISSUE-518's failure at scale, so the
    guess is not made. Measure a real v2 anchor and a real hCaptcha checkbox
    and this arm can have its own constant.
    """
    if not box:
        return True
    large = (
        box["width"] >= PASSIVE_BADGE_MAX_WIDTH
        or box["height"] >= PASSIVE_BADGE_MAX_HEIGHT
    )
    if CLOUDFLARE_FRAME_URL in url:
        return large or box["height"] >= CF_CHECKBOX_MIN_HEIGHT
    return large


#: What cloudflare_checkbox_target() found. `NONE` is "no widget on this page
#: to press"; `SOLVED` is "there is one and it has already passed". They are
#: separated because they want different words from the caller -- a refusal
#: naming a widget that is already green is actionable, and `no_challenge` for
#: it is not.
CF_TARGET_NONE = "none"
CF_TARGET_SOLVED = "solved"
CF_TARGET_UNSOLVED = "unsolved"


def cloudflare_checkbox_target(page):
    """(point, status) for the Cloudflare checkbox on this page.

    One frame walk answering both questions, because the walk is a handful of
    DOM reads per frame and the two callers -- the point to press and the
    reason there is none -- used to want two of them.

    `point` is (x, y) in CSS pixels for the first challenges.cloudflare.com
    frame large enough to be the widget rather than an invisible Turnstile
    beacon, and `None` unless `status` is CF_TARGET_UNSOLVED. A solved widget
    is remembered while the walk continues, so a page carrying a solved widget
    *and* an unsolved one still reports the unsolved one's point rather than
    stopping at the first frame it saw.
    """
    solved_seen = False
    for box in challenge_boxes(page):
        if CLOUDFLARE_FRAME_URL not in box["url"]:
            continue
        if not is_blocking_challenge_box(box["url"], box):
            continue
        if box.get("solved"):
            # A solved widget keeps its frame at the same 300x65, so geometry
            # alone still calls it blocking. Pressing the checkbox under it is
            # available and reports `ok`, which is what made click_challenge
            # look idempotent when it is not.
            solved_seen = True
            continue
        return (
            (
                box["x"] + CF_CHECKBOX_INSET_X,
                box["y"] + box["height"] / 2,
            ),
            CF_TARGET_UNSOLVED,
        )
    return None, CF_TARGET_SOLVED if solved_seen else CF_TARGET_NONE


def cloudflare_checkbox_point(page):
    """Where the Cloudflare checkbox is, in CSS pixels, or None.

    The point half of cloudflare_checkbox_target(). **No production caller is
    left** -- both moved to the pair form when click_challenge needed to tell a
    solved widget from an absent one -- so this is a compatibility shim for the
    tests that still name it, kept rather than deleted because a `None` here
    has always meant "nothing to press" and a solved widget also is that.
    Delete it with its last test.
    """
    return cloudflare_checkbox_target(page)[0]


def wait_for_datadome(page, timeout_ms=15000):
    """Wait for DataDome challenge to resolve if present."""
    try:
        is_challenge = page.evaluate(
            "document.documentElement.outerHTML.indexOf('captcha-delivery') > -1"
        )
        if not is_challenge:
            return
        log.info("DataDome challenge detected -- waiting for resolution")
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            time.sleep(1)
            try:
                still = page.evaluate(
                    "document.documentElement.outerHTML.indexOf('captcha-delivery') > -1"
                )
                if not still:
                    log.info("DataDome challenge resolved")
                    return
            except Exception:
                return
        log.warning(
            "DataDome challenge did not resolve within %dms", timeout_ms,
        )
    except Exception:
        pass


def detect_captcha(page):
    """Whether this page is a challenge the caller has to clear.

    Two arms, and since ISSUE-518 they no longer share a rule.

    The **text** arm matches phrases, never product names. A page is a
    challenge because of what it says about the reader's situation, not
    because it mentions captchas -- and the bare words `captcha`,
    `recaptcha` and `hcaptcha` deciding it meant an ordinary page listing
    captcha demos came back as `status: captcha` with its content thrown
    away and the model told to hand the user a VNC URL.

    The **frame** arm is signature-based: a frame on a known challenge host,
    visible, and big enough to be in the way. Since ISSUE-526 that includes
    the Cloudflare managed-challenge widget, which is what lets the subject
    words stop deciding anything -- before that they were the only thing
    catching such a page, so the two issues pull the same constant in
    opposite directions and this one had to land second.
    """
    try:
        body_text = page.inner_text("body").lower()
    except Exception:
        body_text = ""

    for phrase in CHALLENGE_PHRASES:
        if phrase in body_text:
            log.info(
                "Captcha detected: phrase=%r, body_len=%d",
                phrase, len(body_text),
            )
            return True

    for phrase in GUARDED_CHALLENGE_PHRASES:
        if phrase not in body_text:
            continue
        if len(body_text) < CHALLENGE_BODY_MAX_CHARS:
            log.info(
                "Captcha detected: phrase=%r, body_len=%d",
                phrase, len(body_text),
            )
            return True
        log.debug(
            "Challenge phrase %r found but page has %d chars -- reading it "
            "as prose", phrase, len(body_text),
        )

    for frame in page.frames:
        for url_pattern in CAPTCHA_FRAME_URLS:
            if url_pattern in frame.url:
                try:
                    el = frame.frame_element()
                    if not el.is_visible():
                        log.debug(
                            "Captcha iframe hidden, ignoring: %r", frame.url,
                        )
                        continue
                    box = el.bounding_box()
                    if not is_blocking_challenge_box(frame.url, box):
                        log.debug(
                            "Challenge iframe not blocking (%dx%d), likely a "
                            "passive badge: %r",
                            box["width"], box["height"], frame.url,
                        )
                        continue
                    if (CLOUDFLARE_FRAME_URL in frame.url
                            and cf_widget_solved(page, el)):
                        # The inline case is the one that was wrong -- a login
                        # form whose Turnstile had already passed read as
                        # blocked for as long as the widget stayed on the page
                        # (ISSUE-537).
                        #
                        # A full-page interstitial is not rescued by this arm,
                        # and the reason is the text arm above rather than the
                        # DOM: the challenge platform's own page may well carry
                        # a token-bearing input, so "an interstitial has no host
                        # input" is not a fact to rest on. What actually holds
                        # is that an interstitial says `just a moment` or
                        # `verify you are human`, both in
                        # GUARDED_CHALLENGE_PHRASES, and its body is short
                        # enough to clear CHALLENGE_BODY_MAX_CHARS -- so it is
                        # decided before the frame walk runs at all.
                        log.debug(
                            "Challenge iframe already solved, ignoring: %r",
                            frame.url,
                        )
                        continue
                except Exception:
                    pass
                log.info("Captcha detected: iframe=%r", frame.url)
                return True

    subject = next((w for w in CAPTCHA_SUBJECT_WORDS if w in body_text), None)
    if subject:
        # The page ISSUE-518 is about, seen from the other side: this is the
        # verdict the retired rule would have returned. Logged rather than
        # decided, so an operator reading the container log can still tell a
        # page the old rule got wrong from one it never looked at.
        log.debug(
            "Page mentions %r and shows no challenge -- not a captcha "
            "(body_len=%d)", subject, len(body_text),
        )
    return False


#: Statuses that are a refusal of this visitor rather than a fault of the page.
BLOCK_STATUSES = frozenset({403, 429, 451})

#: A refusal page is short. The one that prompted this carried 3184 characters
#: of text, so CHALLENGE_BODY_MAX_CHARS would have missed it; this is half as
#: much again over it. Past it a page is taken for content whatever its status,
#: since some sites serve a readable article with a 403. A short real page with
#: a refusal status cannot be told from a notice, which is why the answer is a
#: hint beside the text and never replaces it.
BLOCK_NOTICE_MAX_CHARS = 5000

#: How far down a notice still says what it is. An article that quotes one
#: carries the sentence under its own headline and in the middle of prose.
BLOCK_NOTICE_TOP_LINES = 10

#: The whole of a line, or its first sentence: "Access denied: what it means"
#: and "Your request was blocked by ..., explained" are headlines about blocks.
_BLOCK_NOTICE_LINE = re.compile(
    r"(?:(?:sorry|oops|error|403)\W{1,3})?"
    r"(?:(?:your|this|the) (?:request|access|ip address) (?:was|has been|is) (?:blocked|denied)"
    r"|request blocked"
    r"|you have been blocked"
    r"|(?:access|permission) denied"
    r"|access to this (?:page|site|website|resource) (?:has been|is|was) (?:denied|blocked)"
    r"|403 forbidden"
    r"|ihre anfrage wurde blockiert"
    r"|zugriff verweigert)"
    r"\s*(?:$|[.!](?:\s|$))",
    re.IGNORECASE,
)

#: The document's own HTTP status comes from its navigation entry, so it is
#: right after a redirect, from the cache, on Back and after an in-page
#: navigation, where a listener on responses would report another document. It
#: is 0 when Chrome has none. The slice bounds what a large page sends.
_DOCUMENT_ANSWER_JS = """() => {
  const nav = performance.getEntriesByType("navigation")[0];
  return {
    status: nav ? nav.responseStatus : 0,
    title: document.title,
    text: document.body ? document.body.innerText.slice(0, %d) : null,
  };
}""" % (BLOCK_NOTICE_MAX_CHARS * 4)


def page_signals(page):
    """What to say beside a page's text: its HTTP status, and whether it looks
    like the site refusing the visit.

    Returns `http_status` when Chrome knows it, and `looks_blocked` with a
    `notes` line when the page is short and either the status is a refusal or a
    line at its top is one. Not a challenge: there is nothing to press, so it
    never becomes `captcha`, and a wrong guess costs a hint and no text. The
    note quotes nothing from the page, whose words are somebody else's.

    One evaluate, for a page that is already being read; never on a live
    challenge. Never raises.
    """
    try:
        answer = page.evaluate(_DOCUMENT_ANSWER_JS)
    except Exception:
        return {}
    if not isinstance(answer, dict):
        return {}
    signals = {}
    status = answer.get("status")
    if type(status) is int and 100 <= status <= 999:
        signals["http_status"] = status
    else:
        status = None
    text = answer.get("text")
    if not isinstance(text, str):
        return signals
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if sum(len(line) + 1 for line in lines) > BLOCK_NOTICE_MAX_CHARS:
        return signals
    title = answer.get("title")
    top = [title.strip() if isinstance(title, str) else "", *lines[:BLOCK_NOTICE_TOP_LINES]]
    if status in BLOCK_STATUSES:
        why = f"the site answered HTTP {status} with a short page"
    elif any(_BLOCK_NOTICE_LINE.match(line) for line in top):
        why = "the page is short and opens like a refusal"
    else:
        return signals
    log.info("Looks like a block notice: status=%s, text_len=%d", status, len(text))
    signals["looks_blocked"] = True
    signals["notes"] = [
        f"{why}, so this looks like a block notice and not the site's content. "
        "Read the text to check; if it is one, treat the site as unavailable, say so, "
        "and use another source. Do not keep retrying."
    ]
    return signals


DEFAULT_TEXT_MAX_CHARS = 50000
DEFAULT_MAX_LINKS = 100
# Hard ceilings. Like the /extract and /render budgets in browse_api, a
# caller-supplied value is a ceiling it may *lower*, never one it may raise
# without bound: the response goes straight into an agent's context. Clamping
# also disarms a negative budget, which slices from the wrong end — max_links=-5
# would return every anchor but the last five, i.e. more than the default.
MAX_TEXT_MAX_CHARS = 500000
MAX_MAX_LINKS = 2000

#: What `links_truncated_by` says, and what each value means the caller can
#: do about it. The budget is the caller's own `max_links` and a larger one
#: reaches further; the ceiling is MAX_MAX_LINKS and no budget passes it, so
#: a page that hits it wants `extract` with a selector rather than a retry.
#: A clamped budget -- more asked for than the ceiling allows -- reports the
#: ceiling, because that is what actually bound the answer.
LINKS_BOUND_BY_BUDGET = "max_links"
LINKS_BOUND_BY_CEILING = "scan_ceiling"


def extract_page_content(page, max_chars=None, max_links=None, offset=0, scrub=None):
    """Extract text content, title, and links from a page.

    Both budgets are caller-overridable within the ceilings above. The defaults
    suit an article but clip a link-dense hub, which is half of why an index
    page used to read as dead (ISSUE-192). For structure-preserving output
    prefer render.to_markdown — inner_text drops every href, and this flat link
    list drops every position.

    **The link budget counts links returned, not anchors walked past, and a
    clipped list says so** (ISSUE-531). Both halves come from one measurement
    on a news section page: under the default cap it answered 98 links holding
    no articles at all, the first headline sitting at DOM index 84 behind
    navigation, login and subscription chrome.

    The 98 is the smaller half. Slicing before filtering let an anchor dropped
    for being `javascript:`, `#` or `mailto:` spend budget and then not appear,
    so the cap silently under-delivered and nothing distinguished that from a
    page with 98 links on it. Filtering first makes `max_links` mean what it
    says.

    The missing articles are the reported half, and filtering does not fix
    them — navigation links are real hrefs and legitimately spend the budget.
    What was wrong was that the caller could not tell: a full array of the
    wrong links reads exactly like a complete answer to "what is on this page".
    So a clipped list carries `links_truncated`, `anchors_total` and
    `links_truncated_by`.

    **The third key is what makes the remedy honest** (ISSUE-533). The first
    two say the list was cut short and how many anchors there were, and
    between them they cannot say whether asking again with a larger budget
    reaches any further. On a page carrying more anchors than MAX_MAX_LINKS
    it does not: every retry clamps to the same ceiling and returns the
    identical answer. `links_truncated_by` names the limit that bound --
    LINKS_BOUND_BY_BUDGET for one the caller can raise, LINKS_BOUND_BY_CEILING
    for one nobody can -- so the caller has somewhere to go rather than a
    retry that cannot work.

    That is a narrower gap than ISSUE-533 described. `anchors_total` is the
    length of the `a[href]` list, taken before the walk, so it has always
    reported the page's own count rather than saturating at the ceiling.
    The consequence runs the other way from the entry's: the guidance that
    told a caller to treat `anchors_total == MAX_MAX_LINKS` as the stop
    signal almost never fires, because the two are equal only by coincidence.

    All three keys are **absent** rather than false on a complete list, which
    keeps every untruncated response byte-identical to what it was. Spending
    context on every call to report a budget that did not bind is the same
    objection that ruled out simply raising the default: it costs every caller
    and only moves the cliff.

    Reordering the anchors instead — dropping navigation before slicing — was
    considered and rejected. The only rule general enough to try is same-origin
    or text-free, and on the page that prompted this every article link is
    same-origin too, so it would discard the headlines along with the menu
    while changing what every other caller gets back.
    """
    offset = checked_offset(offset)
    title = page.title()
    max_chars = max(1, min(int(max_chars or DEFAULT_TEXT_MAX_CHARS), MAX_TEXT_MAX_CHARS))
    max_links = max(1, min(int(max_links or DEFAULT_MAX_LINKS), MAX_MAX_LINKS))

    try:
        text = page.inner_text("body")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        text = "\n".join(lines)
    except Exception:
        text = ""

    if scrub is not None:
        text = scrub(text)
    text, text_metadata = text_window(text, max_chars, offset)

    links = []
    bound_by = None
    anchors_total = 0
    try:
        anchors = page.query_selector_all("a[href]")
        anchors_total = len(anchors)
        # The walk is bounded separately from the budget. Filtering before the
        # slice is what stops unusable anchors spending it, but it also means
        # the loop can reach every anchor on the page, and each read below is a
        # CDP round trip. MAX_MAX_LINKS is the ceiling a caller could already
        # ask to be served, so it is the scan ceiling too.
        scanned = 0
        for a in anchors:
            budget_spent = len(links) >= max_links
            ceiling_reached = scanned >= MAX_MAX_LINKS
            if budget_spent or ceiling_reached:
                # Anchors left with the walk stopped. Whether any of them would
                # have survived the filter is not known from here, and that is
                # what the flag claims: the list was cut short, not that
                # something specific was lost.
                #
                # Which limit stopped it is the part the caller can act on. A
                # budget it chose can be raised; the ceiling cannot, and a
                # retry against it returns the identical answer for ever.
                # The ceiling takes the tie, and it also takes the case where
                # the caller asked for more than the ceiling and was clamped
                # to it -- no separate test for that is needed, because `links`
                # is never longer than `scanned`, so a budget standing at the
                # ceiling cannot break the loop before the scan does.
                bound_by = LINKS_BOUND_BY_BUDGET if (
                    budget_spent and not ceiling_reached
                ) else LINKS_BOUND_BY_CEILING
                break
            scanned += 1
            href = a.get_attribute("href")
            link_text = a.inner_text().strip()
            if scrub is not None:
                link_text = scrub(link_text)
            if href and not href.startswith(("javascript:", "#", "mailto:")):
                links.append({"text": link_text[:100], "href": href})
    except Exception:
        pass

    result = {
        "title": title,
        "url": page.url,
        "text": text,
        "links": links,
        **text_metadata,
    }
    if bound_by is not None:
        result["links_truncated"] = True
        result["links_truncated_by"] = bound_by
        result["anchors_total"] = anchors_total
    return result
