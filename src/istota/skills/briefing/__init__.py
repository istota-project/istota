"""Briefing skill — prompt builder, config loader, and post-processing.

Consolidates briefing logic that was previously split across:
- istota.briefing (prompt builder, data fetchers)
- istota.briefing_loader (config reading; the workspace BRIEFINGS.md half is
  retired — see istota.user_briefings)
- istota.scheduler (strip_briefing_preamble, strip_markdown)
"""

import html
import json
import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from ...config import BriefingConfig, Config
from ...mail.html_template import open_tag, wrap_document

if TYPE_CHECKING:
    from ..calendar import CalendarEvent

logger = logging.getLogger("istota.briefing")


# ---------------------------------------------------------------------------
# Post-processing (from scheduler.py)
# ---------------------------------------------------------------------------

# An emoji at the start of a line is a strong "this is a section header" signal —
# used by _is_preamble_line as one signal, NOT as the sole content anchor (block
# titles may be plain text like "Calendar" / "**Markets**").
_BRIEFING_SECTION_RE = re.compile(
    r"^[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B50]",  # Emoji at start of line
    re.MULTILINE,
)


# Conversational lead-ins the model sometimes emits before the real content.
# Used as one preamble signal alongside sentence-final punctuation.
_PREAMBLE_OPENER = re.compile(
    r"^(let me\b|let's\b|let’s\b|here's\b|here’s\b|here is\b|"
    r"here are\b|i'?ll\b|i’ll\b|i will\b|i've\b|i’ve\b|i have\b|"
    r"now\b|okay\b|ok\b|alright\b|sure\b|based on\b|looking at\b|below\b|"
    r"first,|to summarize\b|got it\b|compiling\b|composing\b|generating\b)",
    re.IGNORECASE,
)

# Prose sentence enders. A leading line ending in one of these reads as chatter,
# not a section title (block titles never end in these). Colon is deliberately
# excluded — a header could plausibly end in ':'; colon-ended lead-ins are caught
# by the opener check instead.
_PROSE_ENDERS = (".", "!", "?")


def _is_preamble_line(line: str) -> bool:
    """Whether a leading line reads as model chatter rather than a section header."""
    s = line.strip()
    if not s:
        return False  # blank lines are handled by the caller (skipped, not "preamble")
    if _BRIEFING_SECTION_RE.match(s):
        return False  # emoji-led line is a header start, never preamble
    core = s.rstrip("*_ ")  # ignore trailing markdown emphasis when checking enders
    if core.endswith(_PROSE_ENDERS):
        return True
    if _PREAMBLE_OPENER.match(s):
        return True
    return False


def strip_briefing_preamble(text: str) -> str:
    """Strip conversational preamble the model may emit before the first section.

    Only reached on the non-JSON fallback path — a well-formed briefing is
    returned as ``{subject, body}`` (parsed by ``parse_briefing_json``) and never
    passes through here. Section titles are block-driven and may or may not carry
    an emoji, so this no longer anchors on an emoji header: it drops leading blank
    + preamble lines until the first line that reads like a section header (or any
    non-chatter content) and keeps everything from there. Fail-safe: if that would
    consume all content (e.g. the model emitted only prose), the original text is
    returned unchanged.
    """
    if not text.strip():
        return text
    lines = text.split("\n")
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or _is_preamble_line(lines[idx])):
        idx += 1
    if idx == 0 or idx >= len(lines):
        # Nothing to strip, or everything looked like preamble — keep the original.
        return text
    logger.debug("Stripped %d preamble line(s) from briefing", idx)
    return "\n".join(lines[idx:])


def strip_markdown(text: str, *, preserve_links: bool = False) -> str:
    """Strip Markdown, optionally retaining complete destinations in plain text."""
    restore = None
    if preserve_links:
        # Protect entire links before emphasis can change URL paths or labels.
        def keep_link(match: re.Match) -> str:
            raw_label, url = match.group(1), match.group(2)
            label = url if raw_label == url else strip_markdown(raw_label)
            return f"{label} ({url})" if url and label != url else label

        text, restore = _hold_links(text, keep_link)
        text = re.sub(r"(?m)^([ \t]*)[*+]\s+", r"\1- ", text)
    # ATX headings (## Foo) — strip the leading marker, keep the text. Structured
    # briefing sources can emit these verbatim; without this they leak literally
    # into plain-text email (bold/italic get stripped below, headings didn't).
    text = re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)  # **bold**
    text = re.sub(r"\*(.+?)\*", r"\1", text)       # *italic*
    text = _HTML_UNDER_ITALIC_RE.sub(r"\1", text)   # _italic_, not snake_case
    text = re.sub(r"==(.+?)==", r"\1", text)         # ==highlight==
    text = _HTML_LINK_RE.sub(r"\1", text)  # [text](url)
    if restore is not None:
        text = restore(text)
    return text


# ---------------------------------------------------------------------------
# Markdown → HTML (briefing email delivery)
# ---------------------------------------------------------------------------
#
# A briefing body is markdown from a *constrained* subset the briefing skill
# defines (bold, italic, links, single-level bullets, `---`, emoji section
# labels). `render_briefing_html` converts exactly that subset so briefing email
# can be sent multipart/alternative with clickable links; `strip_markdown` stays
# the plain-text part.
#
# It is deliberately NOT a general markdown engine. Anything outside the subset
# is emitted as escaped literal text, which is also what makes it safe: the
# input is escaped *first*, so newsletter-derived `<script>` or a quote inside a
# URL can never become markup. Only http/https/mailto reach an `href`.
#
# The document and each block tag's style come from `mail.html_template`, the
# one HTML mail template; this module only decides which tags a line becomes.

# The destination may hold one level of balanced parentheses, as CommonMark
# allows (`/wiki/Mercury_(planet)`); the web reader's renderer keeps them too.
_HTML_LINK_RE = re.compile(r"\[([^\[\]]+)\]\(((?:[^()\s]|\([^()\s]*\))*)\)")


def _hold_links(text: str, render: Callable[[re.Match], str]) -> tuple[str, Callable[[str], str]]:
    """Swap each link for a placeholder; return the text and a function that
    puts ``render(match)`` back in each placeholder's place.

    Emphasis then runs over the whole line, so a pair enclosing a link still
    matches, while nothing inside a link's label or URL takes part in it.
    """
    marker = "\x00"
    while marker in text:
        marker += "\x00"
    held: list[str] = []

    def hold(match: re.Match) -> str:
        held.append(render(match))
        return f"{marker}{len(held) - 1}{marker}"

    placeholder = re.compile(re.escape(marker) + r"(\d+)" + re.escape(marker))

    def restore(out: str) -> str:
        return placeholder.sub(lambda m: held[int(m.group(1))], out)

    return _HTML_LINK_RE.sub(hold, text), restore


_HTML_SAFE_SCHEME_RE = re.compile(r"(?:https?|mailto):", re.IGNORECASE)
_HTML_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
# A `*` beside a space opens or closes nothing (CommonMark's flanking rule), so
# stray asterisks on either side of a held link do not pair into an `<em>`.
_HTML_STAR_ITALIC_RE = re.compile(r"\*(?=\S)([^*\n]*?\S)\*")
# Underscore emphasis only at word boundaries, so `snake_case_name` and an
# underscored URL path survive intact.
_HTML_UNDER_ITALIC_RE = re.compile(r"(?<![\w])_([^_\n]+)_(?![\w])")
_HTML_RULE_RE = re.compile(r"^(?:-{3,}|\*{3,}|_{3,})$")
_HTML_BULLET_RE = re.compile(r"^[-*+]\s+(.*)$")
# Headings are forbidden by the skill, but structured sources emit `## ` verbatim
# (the same leak `strip_markdown` guards against). Drop the marker and render the
# line as an ordinary paragraph rather than leaking `## ` into the mail.
_HTML_ATX_RE = re.compile(r"^#{1,6}[ \t]+")


def _render_emphasis(escaped: str) -> str:
    """Apply bold/italic markers to already-escaped, link-free text."""
    out = _HTML_BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    out = _HTML_STAR_ITALIC_RE.sub(r"<em>\1</em>", out)
    out = _HTML_UNDER_ITALIC_RE.sub(r"<em>\1</em>", out)
    return out


def _render_inline(line: str) -> str:
    """Render one line of briefing markdown to HTML.

    Escaping happens up front, so every subsequent substitution operates on
    text that cannot contain markup. Links are rendered and held out of the
    emphasis pass, so emphasis never runs over an emitted ``href`` (a URL with
    underscores would otherwise sprout an ``<em>``), yet bold around a link
    still wraps it.
    """
    def anchor(match: re.Match) -> str:
        label, url = match.group(1), match.group(2)
        if url and _HTML_SAFE_SCHEME_RE.match(url):
            return f'<a href="{url}">{_render_emphasis(label)}</a>'
        # Unsupported scheme (javascript:/data:) or an empty target: keep the
        # anchor text, drop the destination entirely.
        return _render_emphasis(label)

    held, restore = _hold_links(html.escape(line, quote=True), anchor)
    return restore(_render_emphasis(held))


def _render_blocks(lines: list[str]) -> list[str]:
    """Group briefing lines into ``<p>`` / ``<ul>`` / ``<hr>`` blocks.

    Line-oriented on purpose: a briefing section is a label line followed by
    content lines (markets quotes are one per line), so consecutive lines join
    with ``<br>`` inside one paragraph rather than collapsing to a space.
    """
    out: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def flush() -> None:
        if para:
            out.append(open_tag("p") + "<br>\n".join(para) + "</p>")
            para.clear()
        if items:
            li = open_tag("li")
            out.append(
                open_tag("ul") + "\n" + "\n".join(f"{li}{i}</li>" for i in items) + "\n</ul>"
            )
            items.clear()

    for raw in lines:
        line = raw.strip()
        if not line:
            flush()
            continue
        if _HTML_RULE_RE.match(line):
            flush()
            out.append(open_tag("hr"))
            continue
        bullet = _HTML_BULLET_RE.match(line)
        if bullet:
            if para:
                flush()
            items.append(_render_inline(bullet.group(1)))
            continue
        if items:
            flush()
        para.append(_render_inline(_HTML_ATX_RE.sub("", line)))

    flush()
    return out


def render_briefing_html(md: str) -> str:
    """Render a briefing markdown body as HTML for multipart email.

    Returns ``""`` for empty input or on any rendering failure — the caller
    then sends plain-text only, which is exactly the pre-feature behaviour. A
    briefing is never failed by a rendering error.
    """
    if not md or not md.strip():
        return ""
    try:
        blocks = _render_blocks(md.split("\n"))
    except Exception as e:  # noqa: BLE001 - never break delivery over markup
        logger.warning("render_briefing_html failed, falling back to plain: %s", e)
        return ""
    if not blocks:
        return ""
    return wrap_document("\n".join(blocks))


def render_briefing_document_html(document: dict) -> str:
    """Render complete ordered sections in the shared HTML mail template."""
    try:
        sections: list[str] = []
        for block in document["blocks"]:
            sections.append(open_tag("h2") + html.escape(block["title"], quote=True) + "</h2>")
            sections.extend(_render_blocks(block["body_md"].split("\n")))
        if not sections:
            return ""
        return wrap_document("\n".join(sections))
    except Exception:  # noqa: BLE001 - never break delivery over markup
        logger.warning("render_briefing_document_html failed, falling back to plain")
        return ""


def render_briefing_document_plain(document: dict) -> str:
    """Render full sections as literal labels and text with usable links."""
    sections: list[str] = []
    for block in document["blocks"]:
        label = block["title"]
        body = strip_markdown(block["body_md"], preserve_links=True)
        sections.append(label + "\n\n" + body)
    return "\n\n".join(sections)


def parse_briefing_json(text: str) -> dict | None:
    """Parse structured JSON output from a briefing task.

    Accept legacy body envelopes, versioned block output and canonical results.

    Handles common model quirks: markdown code fences, preamble text,
    and Unicode smart quotes. Returns None if no valid JSON found.
    """
    _SMART_QUOTE_MAP = {
        "\u201c": '"', "\u201d": '"',
        "\u2018": "'", "\u2019": "'",
    }

    def _envelope(data: object) -> dict | None:
        if not isinstance(data, dict):
            return None
        if "version" in data or "blocks" in data:
            return data
        if isinstance(data.get("body"), str):
            result = {"subject": data.get("subject"), "body": data["body"]}
            if "briefing_document" in data:
                result["briefing_document"] = data["briefing_document"]
            return result
        return None

    def _try_parse(s: str) -> dict | None:
        try:
            data = json.loads(s)
            return _envelope(data)
        except (json.JSONDecodeError, TypeError, KeyError):
            return None

    text = text.strip()

    # Try as-is
    result = _try_parse(text)
    if result:
        return result

    # Try stripping code fences
    if "```" in text:
        lines = text.split("\n")
        start = end = None
        for i, line in enumerate(lines):
            if line.strip().startswith("```") and start is None:
                start = i
            elif line.strip() == "```" and start is not None:
                end = i
                break
        if start is not None and end is not None:
            fenced = "\n".join(lines[start + 1:end]).strip()
            result = _try_parse(fenced)
            if result:
                return result

    # Try finding first valid JSON object using raw_decode (handles
    # cases where multiple JSON objects appear in the text — e.g. when
    # the model emits a draft + final, or restates after a CM boundary).
    first_brace = text.find("{")
    if first_brace != -1:
        try:
            decoder = json.JSONDecoder()
            data, _ = decoder.raw_decode(text, first_brace)
            result = _envelope(data)
            if result:
                return result
        except (json.JSONDecodeError, TypeError, KeyError):
            pass

        # Fallback: outermost braces with smart quote normalization
        last_brace = text.rfind("}")
        if last_brace > first_brace:
            candidate = text[first_brace:last_brace + 1]
            for smart, ascii_char in _SMART_QUOTE_MAP.items():
                candidate = candidate.replace(smart, ascii_char)
            result = _try_parse(candidate)
            if result:
                return result

    return None


# ---------------------------------------------------------------------------
# HTML stripping (from briefing.py)
# ---------------------------------------------------------------------------

def _strip_html(text: str) -> str:
    """
    Strip HTML tags and decode entities from text.

    Converts HTML to plain text by:
    - Adding newlines for block elements (p, div, br, li, tr)
    - Removing all HTML tags
    - Decoding HTML entities
    - Removing invisible Unicode characters (nbsp, zero-width spaces, etc.)
    - Normalizing whitespace
    """
    if not text:
        return text

    # Remove <style> tags and their contents
    text = re.sub(r'<style[^>]*>.*?</style>', '', text, flags=re.IGNORECASE | re.DOTALL)

    # Remove @media CSS blocks that appear as raw text (after partial stripping)
    text = re.sub(r'@media[^{]*\{(?:[^{}]*\{[^}]*\})*[^}]*\}', '', text, flags=re.DOTALL)

    # Remove tracking pixel images (zero-size or 1x1 images)
    text = re.sub(r'<img[^>]*(?:width\s*=\s*["\']?[01]["\']?|height\s*=\s*["\']?[01]["\']?)[^>]*/?\s*>', '', text, flags=re.IGNORECASE)

    # Add newlines before block elements to preserve structure
    text = re.sub(r'<(p|div|br|li|tr|h[1-6])[^>]*>', r'\n', text, flags=re.IGNORECASE)
    text = re.sub(r'</(p|div|li|tr|h[1-6])>', r'\n', text, flags=re.IGNORECASE)

    # Remove all HTML tags
    text = re.sub(r'<[^>]+>', '', text)

    # Decode HTML entities
    text = html.unescape(text)

    # Remove invisible Unicode characters commonly used in newsletters:
    # \u00a0 = non-breaking space (nbsp)
    # \u200b = zero-width space
    # \u200c = zero-width non-joiner
    # \u200d = zero-width joiner
    # \ufeff = byte order mark / zero-width no-break space
    # \u2060 = word joiner
    # \u00ad = soft hyphen
    # \u2007 = figure space
    # \u2008 = punctuation space
    # \u2009 = thin space
    # \u200a = hair space
    # \u202f = narrow no-break space
    invisible_chars = '\u00a0\u200b\u200c\u200d\ufeff\u2060\u00ad\u2007\u2008\u2009\u200a\u202f'
    text = re.sub(f'[{invisible_chars}]+', ' ', text)

    # Normalize whitespace: collapse multiple spaces/tabs but preserve newlines
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n[ \t]+', '\n', text)
    text = re.sub(r'[ \t]+\n', '\n', text)

    # Collapse multiple newlines
    text = re.sub(r'\n{3,}', '\n\n', text)

    return text.strip()


# ---------------------------------------------------------------------------
# Prompt builder (from briefing.py)
# ---------------------------------------------------------------------------

# The previous edition goes into every prompt of its briefing, so it is bounded.
# Well above an ordinary edition, whose last blocks a lower cap would drop.
PREVIOUS_EDITION_MAX_CHARS = 20_000


def load_previous_briefing_digest(
    user_id: str, config: Config, briefing_name: str,
) -> str | None:
    """The last edition of ``briefing_name`` for its next prompt, or None.

    Framed as untrusted: an edition quotes the mail and pages it was made from.
    """
    from ... import db
    from ...lib.untrusted import frame_untrusted
    from ...user_briefings import DIGEST_NAMESPACE

    try:
        with db.get_db(config.db_path) as conn:
            result = db.kv_get(conn, user_id, DIGEST_NAMESPACE, briefing_name)
        if result is None:
            return None
        data = json.loads(result["value"])
        text = data["text"]
        if len(text) > PREVIOUS_EDITION_MAX_CHARS:
            text = text[:PREVIOUS_EDITION_MAX_CHARS] + "\n[...truncated]"
        return f"Generated: {data['generated_at']}\n\n{frame_untrusted(text, 'CONTENT')}"
    except Exception as e:
        logger.warning("Failed to load briefing digest for %s: %s", user_id, e)
        return None


def save_briefing_digest(
    user_id: str, config: Config, briefing_result: str, briefing_name: str,
    *, task_id: int,
) -> None:
    """Keep an edition, so the next one of ``briefing_name`` does not repeat it.

    Nothing is kept when the briefing was deleted since ``task_id`` was made,
    also if there is a newer one of the same name. ``started_at`` would not do:
    a confirmed re-run starts again and still has the old edition in its prompt.
    """
    from ... import db
    from ...user_briefings import DIGEST_NAMESPACE

    now = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
    value = json.dumps({"generated_at": now, "text": briefing_result})
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute(
                "SELECT 1 FROM briefing_configs b JOIN tasks t ON t.id = ? "
                "WHERE b.user_id = ? AND b.name = ? "
                "AND COALESCE(b.created_at, '') <= t.created_at",
                (task_id, user_id, briefing_name),
            ).fetchone()
            if current is not None:
                db.kv_set(conn, user_id, DIGEST_NAMESPACE, briefing_name, value)
    except Exception as e:
        logger.warning("Failed to save briefing digest for %s: %s", user_id, e)


# ---------------------------------------------------------------------------
# Data fetchers (from briefing.py)
# ---------------------------------------------------------------------------

def _fetch_market_data(
    market_config: dict, session, *, reader_tz: str | None = None,
) -> str | None:
    """
    Pre-fetch market data for the NYSE phase ``session`` and format it.

    While the regular session is open: index levels labelled intraday, never as
    a close. Outside it (before the open, after the close, weekends and
    holidays): the last session's close, dated, then futures while Globex
    trades, with their change from the last 16:00 ET settlement.

    Args:
        market_config: Market configuration dict (``futures``, ``indices``)
        session: :class:`istota.skills.markets.session.MarketSession`
        reader_tz: The reader's IANA zone, for the as-of label only.

    Returns:
        Formatted market data string, or None if unavailable
    """
    try:
        from ..markets import (
            format_market_section, get_futures_quotes, get_index_quotes, get_session_closes,
        )
        from ..markets.session import (
            OPEN_PHASE, as_of_label, clock_label, last_settlement,
            session_date_label, settlement_label,
        )

        sections: list[str] = []
        if session.phase == OPEN_PHASE:
            quotes = get_index_quotes(market_config.get("indices"))
            if quotes:
                label = f"Intraday (as of {as_of_label(session, reader_tz)})"
                sections.append(format_market_section(label, quotes))
        else:
            closes = get_session_closes(market_config.get("indices"), session.last_close)
            if closes:
                label = f"Close ({session_date_label(session.last_close)})"
                sections.append(format_market_section(
                    label, closes, session_date=session.last_close,
                ))
            if session.futures_open:
                settled = last_settlement(session.now_et)
                futures = get_futures_quotes(
                    market_config.get("futures"), since=settled, now=session.now_et,
                )
                if futures:
                    stamps = [q.timestamp for q in futures if q.timestamp]
                    as_of = clock_label(min(stamps) if stamps else session.now_et, reader_tz)
                    label = f"Futures (as of {as_of}, change since {settlement_label(settled)})"
                    sections.append(format_market_section(label, futures))
        return "\n\n".join(sections) or None
    except ImportError:
        # yfinance not installed - silently skip
        return None
    except Exception:
        # Market data fetch failed - silently skip
        return None


def _fetch_finviz_market_data(
    api_url: str | None = None, user_id: str | None = None, db_path=None,
) -> str | None:
    """
    Fetch and format FinViz market data for evening briefings.

    Returns pre-formatted text block with headlines, movers, futures,
    forex/bonds, economic data, and earnings calendar.

    Returns:
        Formatted FinViz data string, or None if unavailable.
    """
    try:
        from ..markets.finviz import fetch_finviz_data, format_finviz_briefing

        data = fetch_finviz_data(api_url=api_url, user_id=user_id, db_path=db_path)
        if data is None:
            return None

        formatted = format_finviz_briefing(data)
        if not formatted or "unavailable" in formatted.lower():
            return None

        # Bold label, not a markdown heading — this block is copied verbatim
        # into the (heading-forbidding) markets section, so `## ` would leak.
        return f"**FinViz Market Data:**\n\n{formatted}"
    except Exception as e:
        logger.warning("FinViz market data fetch failed: %s", e)
        return None


def _connected_calendar_events(
    config: "Config", user_id: str, is_morning: bool, user_timezone: str,
) -> tuple[list[tuple[str, "CalendarEvent"]], bool]:
    """The day's ``(calendar name, event)`` pairs over CalDAV, and whether every calendar was read.

    A calendar whose owner cannot be read may be the user's, so it counts as
    not read. No CalDAV account and no calendar of the user's are not failures.
    """
    if not config.caldav_url or not config.caldav_username or not config.caldav_password:
        return [], True

    from ..calendar import (
        get_caldav_client,
        get_calendars_for_user,
        get_today_events,
        get_tomorrow_events,
    )

    found = []
    complete = True
    fetch_fn = get_today_events if is_morning else get_tomorrow_events
    try:
        # ISSUE-101: close DAVClient so its pooled connections are released.
        with get_caldav_client(
            config.caldav_url, config.caldav_username, config.caldav_password,
        ) as client:
            unreadable: list[str] = []
            calendars = get_calendars_for_user(client, user_id, unreadable=unreadable)
            complete = not unreadable
            for cal_name, cal_url, _writable in calendars:
                try:
                    events = fetch_fn(client, cal_url, tz=user_timezone)
                except Exception as e:
                    logger.warning("Failed to fetch events from calendar %s: %s", cal_name, e)
                    complete = False
                    continue
                found.extend((cal_name, event) for event in events)
    except Exception as e:
        logger.warning("Calendar pre-fetch failed: %s", e)
        complete = False
    return found, complete


def _istota_calendar_events(
    conn, user_id: str, is_morning: bool, user_timezone: str,
) -> tuple[list["CalendarEvent"], set[str]]:
    """The day's events on Istota's own calendar for ``user_id``, and the UID of
    every event of theirs on it, cancelled ones and other days' included."""
    from istota.sharing.events import events_for_user

    from ..calendar import CalendarEvent, istota_events_between, local_day

    start, end = local_day(user_timezone, offset=0 if is_morning else 1)
    events = [
        CalendarEvent(
            uid=row["uid"], summary=row["summary"], location=row["location"],
            start=datetime.fromisoformat(row["start"]), end=datetime.fromisoformat(row["end"]),
            all_day=row["all_day"], timezone=row["timezone"],
        )
        for row in istota_events_between(conn, user_id, start, end, user_timezone)
    ]
    uids = {event.uid for event in events_for_user(conn, user_id, include_cancelled=True)}
    return events, uids


def _fetch_calendar_events(
    config: "Config", user_id: str, is_morning: bool, user_timezone: str, conn,
) -> tuple[str | None, list[str]]:
    """The day's events from the user's connected calendars and Istota's own.

    ``user_id`` is the briefing's owner and the only id either read uses.
    ``conn`` is a framework connection; without one Istota's calendar counts
    as not read. Events are today's for a morning run, else tomorrow's.

    Returns ``(text, unread)``. ``unread`` names what could not be read; the
    text is None when something could not and nothing else had an event, so a
    failure never reads as an empty day.
    """
    from ..calendar import format_event_for_display, in_zone

    unread = []
    found, complete = _connected_calendar_events(config, user_id, is_morning, user_timezone)
    if not complete:
        unread.append("connected calendars")

    own_name = f"{config.bot_name}'s calendar"
    try:
        if conn is None:
            raise RuntimeError("no framework database")
        own, own_uids = _istota_calendar_events(conn, user_id, is_morning, user_timezone)
    except Exception as e:
        logger.warning("Istota calendar pre-fetch failed: %s", e)
        unread.append(own_name)
    else:
        # A mailed invitation leaves a copy in a connected calendar. Istota is
        # the organizer, so its row says when the event is, or that it is off.
        found = [(name, event) for name, event in found if event.uid not in own_uids]
        found.extend((own_name, event) for event in own)

    if unread and not found:
        return None, unread

    day_label = "Today" if is_morning else "Tomorrow"
    if not found:
        return f"**{day_label}'s Calendar:**\nNo events scheduled.", unread

    # Shown and sorted as the user's clock reads them (ISSUE-1101).
    try:
        user_zone = ZoneInfo(user_timezone or "UTC")
    except (ValueError, KeyError):
        user_zone = ZoneInfo("UTC")
    shown = [(name, in_zone(event, user_zone)) for name, event in found]
    shown.sort(key=lambda pair: pair[1].start)
    lines = [f"**{day_label}'s Calendar:**"]
    for name, event in shown:
        lines.append(f"- {format_event_for_display(event)} [{name}]")
    return "\n".join(lines), unread


def _parse_reminders(content: str) -> list[str]:
    """
    Parse reminders from file content.

    Splits on blank lines into blocks. Attribution lines (starting with --)
    are merged with the preceding block. Blocks containing numbered lists
    are split into individual items.

    Args:
        content: File content string

    Returns:
        List of reminder strings (may be multi-line)
    """
    raw_blocks = re.split(r"\n\s*\n", content.strip())
    # First pass: collect blocks, merging attribution lines with preceding block
    blocks = []
    for block in raw_blocks:
        block = block.strip()
        if not block:
            continue
        # Skip headers-only blocks and horizontal rules
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if all(line.startswith("#") or line in ("---", "***", "___") for line in lines):
            continue
        # Drop leading header lines within a block
        while lines and lines[0].startswith("#"):
            lines.pop(0)
        if not lines:
            continue
        text = "\n".join(lines)
        # Attribution line (e.g. "--Author Name" or "– Author") → append to previous
        # Require -- (double dash) or unicode dash to avoid matching bullet points (- item)
        if blocks and re.match(r"^(--|[–—])\s*\S", text):
            blocks[-1] = blocks[-1] + "\n" + text
        else:
            blocks.append(text)

    # Second pass: split blocks with multiple list items into individual reminders
    reminders = []
    for block in blocks:
        # Numbered list (multiple "N. " lines)
        numbered = re.findall(r"^\d+\.\s+.+", block, re.MULTILINE)
        if len(numbered) > 1:
            for item in numbered:
                reminders.append(item.strip())
            continue
        # Bullet list (multiple "- " lines)
        bullets = re.split(r"(?m)^(?=[-*+] )", block)
        bullets = [b.strip() for b in bullets if b.strip()]
        if len(bullets) > 1:
            for item in bullets:
                reminders.append(item)
            continue
        reminders.append(block)

    # Strip list prefixes (- item, * item, 1. item) from single-line reminders
    cleaned = []
    for r in reminders:
        r = re.sub(r"^[-*+]\s+", "", r)
        r = re.sub(r"^\d+\.\s+", "", r)
        cleaned.append(r)

    return cleaned


# ---------------------------------------------------------------------------
# Config loader (from briefing_loader.py)
# ---------------------------------------------------------------------------

def get_briefings_for_user(config: Config, user_id: str) -> list[BriefingConfig]:
    """
    Get a user's briefings from the loaded config.

    ``UserConfig.briefings`` is built from ``briefing_configs`` rows alone
    (``config._apply_user_briefings``): every enabled row, held ones included,
    since ``db.create_task`` refuses a held or deleted briefing. The retired
    ``[users.X.briefings]`` TOML only contributes blocks to the row of the
    same name, until they are seeded.

    Workspace ``BRIEFINGS.md`` used to be applied over that result and is
    retired — it beat the row the settings page had just written and showed
    back as authoritative. ``user_briefings.import_from_workspace_files``
    carries what the file held into the table once, at boot.

    Briefings are returned verbatim — content is assembled from blocks by the
    briefings module; the legacy boolean-component expansion is retired.
    """
    user_config = config.users.get(user_id)
    return list(user_config.briefings) if user_config else []
