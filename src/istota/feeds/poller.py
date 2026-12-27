"""Polling engine — RSS/Atom + Tumblr/Are.na providers.

Public surface:

* :func:`poll_feed` — single feed, returns :class:`FetchResult`.
* :func:`poll_due_feeds` — scan SQLite for feeds whose ``next_poll_at`` is in
  the past, poll each, persist entries + fetch state.

Conditional GET (etag / last-modified) is honoured for RSS feeds. Errors
back off by doubling ``poll_interval_minutes`` up to ``backoff_max_minutes``.

An RSS fetch goes through ``sandbox.guarded_http.guarded_send`` (#838): the
URL is the user's and the request leaves from the daemon's own network, so a
non-public address is reached only for a host granted to ``feeds`` in
``[private_hosts]``, every redirect is checked again, and the body and the whole call are bounded. Plain
http stays allowed: the user chose the scheme, and the request carries nothing
the daemon adds. Tumblr and Are.na call fixed API hosts and are not guarded.

Rate limiting (ISSUE-347) is four separate things, and they are only useful
together:

* **Pacing.** :func:`poll_due_feeds` holds a minimum gap between two requests
  to the same host. It lives here rather than in a provider so one rule covers
  Are.na, Tumblr and whatever comes next; the key is the host, so RSS pays
  nothing for it.
* **``Retry-After``.** A 429 is answered on the server's own terms instead of
  the generic doubling, clamped at both ends.
* **A 429 is not an error.** It neither increments ``error_count`` nor writes
  ``last_error``, so a throttled channel stops reading as a broken one.
* **Jitter.** Every ``next_poll_at`` is spread, so a set that burst together
  disperses instead of re-forming one doubling later.

**Known gap: this budget does not span users.** The poll runs as a per-user
skill subprocess (``_module.feeds.run_scheduled``, one job per user), so on a
multi-user deployment two users' polls are two processes reaching one host from
one IP with no shared budget. Within-process pacing is still the large win —
the observed bursts are one user's channel set — but nothing here bounds the
cross-user case, and a limiter that did would need to live outside the process.
"""

from __future__ import annotations

import hashlib
import logging
import random
import sqlite3
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Callable, NamedTuple
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
import requests

from istota.feeds import db as feeds_db
from istota.feeds.models import (
    DEFAULT_BACKOFF_MAX_MINUTES,
    DEFAULT_HOST_GAP_SECONDS,
    DEFAULT_JITTER_FRACTION,
    DEFAULT_MAX_PACING_SECONDS,
    DEFAULT_MAX_RUN_SECONDS,
    DEFAULT_POLL_INTERVAL_MINUTES,
    DEFAULT_RATE_LIMIT_BACKOFF_MINUTES,
    MAX_RATE_LIMIT_BACKOFF_MINUTES,
    UNREACHABLE_HOSTS_BEFORE_STOP,
    EntryRecord,
    FeedRateLimited,
    FeedRecord,
    FetchedItem,
    FetchResult,
    detect_source_type,
    http_image_url,
    is_http_url,
    media_type_for_url,
    poll_host,
    retry_after_from_headers,
    safe_http_url,
    provider_identifier,
)
from istota.feeds.retention import plan_admission, resolve_max_entries_per_feed
from istota.feeds.providers import arena as arena_provider
from istota.feeds.providers import tumblr as tumblr_provider
from istota.feeds.sanitize import (
    dedupe_image_variants,
    extract_images,
    html_to_text,
    remove_images,
    sanitize_html,
)
from istota.lib.url_redact import redact_web_addresses
from istota.sandbox import guarded_http
from istota.sandbox.vpn_route import VpnRoute


logger = logging.getLogger("istota.feeds.poller")

FETCH_TIMEOUT_SECONDS = 30.0
FETCH_DEADLINE_SECONDS = 90.0
FETCH_MAX_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 5

#: What a refused fetch says in ``last_error``: fixed text per guard code, so
#: no URL or response text reaches the row.
_REFUSAL_MESSAGES = {
    "host_refused": "The feed's address is not an http or https URL on a public host.",
    "too_large": "The feed is larger than 16 MiB.",
    "redirect_refused": "The feed redirected too many times.",
    "connection_failed": "Could not connect to the feed's host.",
    "timeout": "The feed took too long to answer.",
    "vpn_unavailable": "Could not read the feed through the VPN.",
    "vpn_no_ipv4": "The feed's host has no IPv4 address, and the VPN carries IPv4 only.",
    "vpn_exit_unavailable": "The VPN exit this feed is read by is not set up.",
    "bad_encoding": "The feed was sent in a compression format that Istota does not read.",
}

#: What counts as no answer at all, for `FetchResult.unreachable`: the guard's
#: two codes, and the same two failures out of the Tumblr client (requests).
_UNREACHABLE_CODES = frozenset({"connection_failed", "timeout"})
_UNREACHABLE_ERRORS = (
    httpx.ConnectError,
    httpx.TimeoutException,
    requests.ConnectionError,
    requests.Timeout,
)
#: A listed host's failure, for `FetchResult.vpn_failed`.
_VPN_CODES = frozenset({"vpn_unavailable", "vpn_no_ipv4", "vpn_exit_unavailable"})
#: And what counts as the host answering, for `FetchResult.host_answered`.
_ANSWERED_CODES = frozenset({"too_large", "redirect_refused", "bad_encoding"})
_ANSWERED_ERRORS = (httpx.HTTPStatusError, requests.HTTPError)


def _guarded_get(url: str, *, headers: dict, private_hosts, vpn: VpnRoute) -> object:
    # The guard refuses userinfo in a URL; a private feed's `user:token@` is
    # sent as Basic auth instead, as httpx did, and dropped on a cross-origin hop.
    url, auth = _split_userinfo(url)
    with guarded_http.new_client(timeout=FETCH_TIMEOUT_SECONDS, vpn=vpn) as client:
        return guarded_http.guarded_send(
            client, "GET", url,
            private_hosts=private_hosts,
            max_bytes=FETCH_MAX_BYTES,
            timeout=FETCH_TIMEOUT_SECONDS,
            deadline_seconds=FETCH_DEADLINE_SECONDS,
            max_redirects=MAX_REDIRECTS,
            headers=headers,
            auth=auth,
            allow_plain_http=True,
            vpn=vpn,
        )


def _refusal_message(exc: guarded_http.GuardRefused) -> str:
    # The exit's name is the operator's, from the config.
    if exc.vpn_exit:
        return f"Could not read the feed through the VPN exit {exc.vpn_exit}."
    return _REFUSAL_MESSAGES[exc.code]


def _split_userinfo(url: str) -> tuple[str, tuple[str, str] | None]:
    try:
        parts = urlsplit(url)
        if parts.username is None and parts.password is None:
            return url, None
        netloc = parts.netloc.rpartition("@")[2]
    except ValueError:
        return url, None
    auth = (unquote(parts.username or ""), unquote(parts.password or ""))
    return urlunsplit(parts._replace(netloc=netloc)), auth


# -- single-feed polling ------------------------------------------------------


def poll_feed(
    feed: FeedRecord,
    *,
    tumblr_api_key: str = "",
    http_get: Callable | None = None,
    private_hosts=(),
    vpn: VpnRoute = VpnRoute(),
) -> FetchResult:
    """Fetch one feed, dispatching by source_type.

    ``http_get`` is the RSS-fetch hook — defaults to the guarded fetch, which
    reads ``private_hosts``. Tests inject a stub. The Tumblr and Are.na
    providers manage their own HTTP. All three read ``vpn``.
    """
    source = feed.source_type or detect_source_type(feed.url)
    try:
        if source == "tumblr":
            ident = provider_identifier(feed.url)
            items = tumblr_provider.fetch(ident, api_key=tumblr_api_key, vpn=vpn)
            return FetchResult(feed_url=feed.url, items=items)
        if source == "arena":
            ident = provider_identifier(feed.url)
            items = arena_provider.fetch(ident, vpn=vpn)
            return FetchResult(feed_url=feed.url, items=items)
        return _poll_rss(feed, http_get=http_get, private_hosts=private_hosts, vpn=vpn)
    except guarded_http.GuardRefused as exc:
        logger.info("poll_feed refused feed_id=%s code=%s", feed.id, exc.code)
        return FetchResult(
            feed_url=feed.url, error=_refusal_message(exc),
            unreachable=exc.code in _UNREACHABLE_CODES,
            host_answered=exc.code in _ANSWERED_CODES,
            vpn_failed=exc.code in _VPN_CODES,
        )
    except FeedRateLimited as exc:
        # Ahead of the generic handler below, and deliberately not folded into
        # it: a throttle is not a failure of the feed, so it carries no
        # ``error`` and the persist step leaves the error record alone.
        logger.info(
            "poll_feed rate_limited url=%s host=%s retry_after=%s",
            redact_web_addresses(feed.url), exc.host, exc.retry_after,
        )
        return FetchResult(
            feed_url=feed.url,
            rate_limited=True,
            retry_after_seconds=exc.retry_after,
        )
    except Exception as exc:  # noqa: BLE001 — captured into FetchResult
        logger.warning("poll_feed failed url=%s err=%s", redact_web_addresses(feed.url), exc)
        return FetchResult(
            feed_url=feed.url, error=str(exc),
            unreachable=isinstance(exc, _UNREACHABLE_ERRORS),
            host_answered=isinstance(exc, _ANSWERED_ERRORS),
        )


def _poll_rss(
    feed: FeedRecord, *, http_get: Callable | None, private_hosts, vpn: VpnRoute,
) -> FetchResult:
    """RSS/Atom poll via feedparser. Conditional GET honoured."""
    if http_get is None:
        def http_get(url, *, headers):
            return _guarded_get(url, headers=headers, private_hosts=private_hosts, vpn=vpn)

    headers: dict[str, str] = {
        "User-Agent": "istota-feeds/0.1 (+https://github.com/istota-project/istota)",
    }
    if feed.etag:
        headers["If-None-Match"] = feed.etag
    if feed.last_modified:
        headers["If-Modified-Since"] = feed.last_modified

    resp = http_get(feed.url, headers=headers)
    status = getattr(resp, "status_code", 0)
    if status == 304:
        return FetchResult(feed_url=feed.url, not_modified=True)
    if status == 429:
        # Raised rather than returned so the 429 shape is built in exactly one
        # place, shared with the two providers that raise it out of their own
        # HTTP client.
        raise FeedRateLimited(
            retry_after_from_headers(getattr(resp, "headers", {}) or {}),
            host=poll_host(feed.url, feed.source_type or ""),
        )
    if status >= 400:
        return FetchResult(
            feed_url=feed.url,
            error=f"HTTP {status} fetching feed",
            host_answered=True,
        )

    raw = getattr(resp, "content", None) or getattr(resp, "text", "")
    parsed = _feedparser_parse(raw)

    items: list[FetchedItem] = []
    for entry in parsed.get("entries", []):
        items.append(_rss_entry_to_item(entry))

    new_etag = None
    new_last_modified = None
    resp_headers = getattr(resp, "headers", {}) or {}
    if isinstance(resp_headers, dict):
        new_etag = resp_headers.get("ETag") or resp_headers.get("etag")
        new_last_modified = (
            resp_headers.get("Last-Modified") or resp_headers.get("last-modified")
        )
    else:
        # httpx Headers — case-insensitive get
        new_etag = resp_headers.get("etag")
        new_last_modified = resp_headers.get("last-modified")

    if not items and not (parsed.get("version") or ""):
        # A document that yielded nothing and is not a feed at all — an HTML
        # error page at HTTP 200 is the case, and it parses cleanly. Storing
        # its ETag answers every later request with a 304, so the feed stops
        # updating with `last_error` clear and nothing anywhere saying why,
        # until the publisher happens to change something.
        #
        # This is a liveness guard, not the completeness test this stage
        # removed: it asks only what the marker rule asks — did the response
        # return anything — plus whether the parser recognised a feed at all,
        # so a legitimately empty feed keeps its conditional GET.
        new_etag = None
        new_last_modified = None

    feed_meta = parsed.get("feed", {}) or {}
    return FetchResult(
        feed_url=feed.url,
        items=items,
        etag=new_etag,
        last_modified=new_last_modified,
        discovered_title=_plain_title(feed_meta, "title"),
        discovered_site_url=feed_meta.get("link"),
    )


def _feedparser_parse(raw):
    """Wrap feedparser so the import lives at call time (optional dep)."""
    try:
        import feedparser  # type: ignore
    except ImportError as e:
        raise RuntimeError(
            "feedparser is required for RSS polling — install the 'feeds' extra"
        ) from e
    return feedparser.parse(raw)


def _classify_attachment(
    url: str | None,
    mime: str | None,
    medium: str | None,
    images: list[str],
    playable: list[tuple[str, str]],
    *,
    untyped: str,
) -> None:
    """File one attachment as a hero image or as playable media (ISSUE-356).

    ``<enclosure>`` and ``<media:content>`` describe the same thing in two
    vocabularies, and this is the one place that reads either. Three pieces of
    evidence, consulted in order and **falling through** rather than
    short-circuiting: the MIME type, then ``medium``, then the file extension.

    Falling through is the part that has to be exact. An attachment carrying a
    type we do not recognise — ``application/octet-stream`` is a common CDN
    default, and MRSS's ``medium`` legitimately takes values like ``document``
    — still gets the later questions asked of it, and if none of them answers,
    lands on ``untyped``. Short-circuiting the drop there is a hero silently
    lost to a fix about videos, since the old ``media:content`` loop took every
    URL it saw whatever its type said.

    ``untyped`` is what an attachment no evidence classified falls back to, and
    it differs per element because the historical defaults differed:
    ``media:content`` kept such a thing as an image, an ``<enclosure>`` was
    dropped unless it was typed ``image/``. Preserved rather than unified, so
    the fix neither gains nor loses a feed a hero.

    Appends in place. The caller's order is feed order, and the first playable
    attachment is the one the reader gets.
    """
    if not url:
        return
    url = url.strip()
    if not is_http_url(url):
        # The URL ends up in a `src` attribute, so the sanitizer's bar — http
        # and https only — applies on the way in. The stripped value is the one
        # that was checked, so it is also the one that gets stored.
        return

    mime = (mime or "").lower().strip()
    medium = (medium or "").lower().strip()

    # 1. The MIME type, where it says something we understand.
    if mime.startswith("image/"):
        images.append(url)
        return
    if mime.startswith(("video/", "audio/")):
        playable.append((url, mime))
        return

    # 2. `medium`, which an untyped or oddly-typed attachment may still carry.
    if medium == "image":
        images.append(url)
        return
    if medium in ("video", "audio"):
        # Name the concrete format from the extension where we can, since a
        # bare `video/*` is not a usable `type` hint.
        playable.append((url, media_type_for_url(url) or f"{medium}/*"))
        return

    # 3. The extension, then the per-element default.
    guessed = media_type_for_url(url)
    if guessed:
        playable.append((url, guessed))
    elif untyped == "image":
        images.append(url)


def _plain_title(parsed, key: str) -> str | None:
    """A feedparser title as plain text.

    Atom feeds (e.g. The Atlantic) ship ``<title type="html">`` with inline
    markup, and feedparser types any RSS title holding a character reference
    as HTML too. The reader renders titles with escaping interpolation, so
    tags and references would show literally (ISSUE-957). A title typed
    ``text/plain`` is literal already and is only whitespace-collapsed.
    """
    value = parsed.get(key)
    detail = parsed.get(f"{key}_detail") or {}
    if detail.get("type") == "text/plain":
        return " ".join((value or "").split()) or None
    return html_to_text(value)


class BodyFields(NamedTuple):
    content_html: str | None
    content_text: str | None
    image_urls: list[str]


def body_fields(html: str | None, media_images: Sequence[str] = ()) -> BodyFields:
    """What is stored of an HTML body: sanitized, with its lead image taken out.

    Hero/gallery images are the lead image (the first one embedded in the body)
    plus ``media_images``, which a feed sends beside the body. We deliberately
    take only the *lead* body image, not every inline image, so images the
    author placed mid-article stay in the body. Resolution variants of one image
    (e.g. the Guardian's ?width=140/460/700) collapse to the widest.
    """
    cleaned_html = sanitize_html(html)
    body_images = extract_images(cleaned_html)

    # Only a lead image the hero can show is hoisted; any other (a `data:`
    # src the sanitizer admitted) stays in the body rather than vanishing.
    lead = http_image_url(body_images[0]) if body_images else None
    lead_body_image = [lead] if lead else []
    image_urls = dedupe_image_variants([*lead_body_image, *media_images])

    # Drop the hero image(s) from the body so the reader doesn't paint it twice
    # (once as the hero, once at the top of the excerpt). Only images promoted
    # to image_urls are removed; every other inline image is preserved.
    # The raw lead spelling goes in too: an extensionless `//` src keys on the
    # full URL, so its https form alone would not match the body copy.
    hoisted_raw = [body_images[0]] if lead else []
    cleaned_html = remove_images(cleaned_html, image_urls + hoisted_raw)
    return BodyFields(cleaned_html, html_to_text(cleaned_html), image_urls)


def _rss_entry_to_item(entry) -> FetchedItem:
    """Convert a ``feedparser`` entry dict to :class:`FetchedItem`."""
    guid = entry.get("id") or entry.get("guid") or entry.get("link")
    title = _plain_title(entry, "title")
    url = entry.get("link")
    author = entry.get("author")

    content_html = None
    content_list = entry.get("content") or []
    if content_list:
        content_html = content_list[0].get("value")
    if not content_html:
        content_html = entry.get("summary") or entry.get("description")

    media_images: list[str] = []
    playable: list[tuple[str, str]] = []
    for enc in entry.get("enclosures", []) or []:
        _classify_attachment(
            enc.get("href"), enc.get("type"), None, media_images, playable,
            untyped="drop",
        )
    for m in entry.get("media_content") or []:
        _classify_attachment(
            m.get("url"), m.get("type"), m.get("medium"), media_images, playable,
            untyped="image",
        )

    body = body_fields(content_html, media_images)

    published_at = _published_iso(entry)

    media_url, media_type = playable[0] if playable else (None, None)

    return FetchedItem(
        guid=str(guid) if guid else _content_guid(entry.get("title"), body.content_text),
        title=title,
        url=url,
        author=author,
        content_html=body.content_html,
        content_text=body.content_text,
        image_urls=body.image_urls,
        media_url=media_url,
        media_type=media_type,
        published_at=published_at,
        legacy_guid=None if guid else (entry.get("title") or None),
    )


def _content_guid(title: str | None, content_text: str | None) -> str:
    """An identity for an RSS item that names none (ISSUE-1087).

    RSS 2.0 requires only a title or a description, and feedparser makes up no
    id for an item without `<guid>` or `<link>`. Keyed by its title, items
    sharing one collapsed into a single row, a later one rewriting an earlier
    one in place, and a description-only item was never stored. A hash of
    what the item says keeps each distinct item distinct and the same item
    the same across polls. The text as read, so a change of markup alone is
    not a new item; and no date, because a feed that stamps every item with
    the request time would otherwise add a new unread row on every poll. The
    cost is that two items saying exactly the same thing are one entry, and
    an item whose text is edited is a new one.
    """
    material = f"{title or ''}\x00{content_text or ''}"
    digest = hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()
    return f"sha256:{digest[:32]}"


def _published_iso(entry) -> str | None:
    """Pull a UTC ISO 8601 timestamp out of a feedparser entry."""
    for key in ("published_parsed", "updated_parsed"):
        struct = entry.get(key)
        if struct:
            try:
                # struct_time has no tz; assume UTC (feedparser normalises).
                dt = datetime(*struct[:6], tzinfo=timezone.utc)
                return dt.isoformat()
            except (TypeError, ValueError):
                continue
    return entry.get("published") or entry.get("updated")


# -- batch polling ------------------------------------------------------------


def poll_due_feeds(
    conn: sqlite3.Connection,
    *,
    tumblr_api_key: str = "",
    backoff_max_minutes: int = DEFAULT_BACKOFF_MAX_MINUTES,
    now: datetime | None = None,
    http_get: Callable | None = None,
    limit: int | None = None,
    host_gap_seconds: float = DEFAULT_HOST_GAP_SECONDS,
    max_pacing_seconds: float = DEFAULT_MAX_PACING_SECONDS,
    jitter_fraction: float = DEFAULT_JITTER_FRACTION,
    rng: random.Random | None = None,
    sleep: Callable[[float], None] | None = None,
    private_hosts=(),
    vpn: VpnRoute = VpnRoute(),
    max_run_seconds: float = DEFAULT_MAX_RUN_SECONDS,
) -> list[tuple[FeedRecord, FetchResult, int]]:
    """Poll every feed whose ``next_poll_at`` is in the past.

    Returns a list of ``(feed, result, new_entry_count)`` tuples for callers
    who want to log or surface progress.

    ``host_gap_seconds`` is the minimum spacing between two requests to one
    host; ``0`` disables pacing. ``max_pacing_seconds`` bounds the total time
    one run may spend asleep — when it is exhausted the run *stops*, leaving
    the feeds it did not reach still due for the next tick, rather than
    carrying on unpaced. ``sleep`` and ``rng`` are injection points for the
    tests — a pacing test that really slept would be the slowest thing in the
    suite and would prove less than asserting on the gaps requested.

    Three more things end a run early, and the feeds a run did not try keep
    their error state (#971). A feed whose host was unreachable earlier in the
    run is skipped, and moved back to just ahead of the feed that found the
    host down, or each dead host would head the next run's list once per feed
    it carries (ISSUE-1086). A host that answered earlier in the run moves
    nothing. The two stops below leave the feeds they did not reach due. A run
    in which
    ``UNREACHABLE_HOSTS_BEFORE_STOP`` hosts were unreachable and none answered
    stops, since that is a run with no network. A host the VPN could not reach is
    skipped and moved back the same way and never counts toward that stop, since a
    dead tunnel says nothing about the feeds read directly. And no fetch starts once the
    run is ``max_run_seconds`` old; ``0`` disables that bound.
    """
    now = now or datetime.now(timezone.utc)
    # Every timestamp this run writes is compared lexically against another ISO
    # string — the poll claim across processes, and `last_seen_at` against the
    # feed's observation marker — so a caller's non-UTC clock is converted once
    # here rather than at each of the four writes.
    if now.tzinfo is None:
        # Refused here rather than left to `claim_feed_for_poll`, which already
        # raises on one, so the message names the entry point the caller
        # actually used. A naive stamp is not merely unconverted: it sorts
        # *below* every `+00:00` string in the same column, so a poll would
        # write entries whose `last_seen_at` reads as older than the marker it
        # wrote in the same transaction — its own entries, age-deletable.
        raise ValueError("poll_due_feeds requires a timezone-aware `now`")
    now = now.astimezone(timezone.utc)
    sleep = sleep or time.sleep
    rng = rng or random.Random()
    due = feeds_db.feeds_due_for_poll(conn, now=now)
    feeds = due[:limit] if limit is not None else due

    started = time.monotonic()
    last_request_at: dict[str, float] = {}
    paced_seconds = 0.0
    unreachable_hosts: set[str] = set()
    vpn_failed_hosts: set[str] = set()
    answered_hosts: set[str] = set()
    answered = False

    out: list[tuple[FeedRecord, FetchResult, int]] = []
    for feed in feeds:
        if max_run_seconds > 0 and time.monotonic() - started >= max_run_seconds:
            logger.info(
                "poll_due_feeds run budget spent after %d feed(s); "
                "%d left due for the next run",
                len(out), len(feeds) - len(out),
            )
            break
        host = poll_host(feed.url, feed.source_type or "")
        if host in unreachable_hosts or host in vpn_failed_hosts:
            continue
        if host_gap_seconds > 0:
            previous = last_request_at.get(host)
            if previous is not None:
                wait = host_gap_seconds - (time.monotonic() - previous)
                if wait > 0:
                    if paced_seconds + wait > max_pacing_seconds:
                        logger.info(
                            "poll_due_feeds pacing budget spent after %d feed(s); "
                            "%d left due for the next run",
                            len(out), len(feeds) - len(out),
                        )
                        break
                    paced_seconds += wait
                    sleep(wait)

        # Claim the feed immediately before its fetch and after any pacing
        # sleep — a claim taken before the sleep, or before the budget break
        # above, would hold a feed nobody went on to fetch (ISSUE-388). The
        # due list already excluded a claimed feed; this closes the interval
        # between that SELECT and this request, which is where a manual poll
        # and the scheduled one actually collide. A refusal is an ordinary
        # skip: the other process is fetching it, and its result is the one
        # that should decide the feed's observation state.
        claim_now = now + timedelta(seconds=time.monotonic() - started)
        if not feeds_db.claim_feed_for_poll(conn, feed.id, now=claim_now):
            logger.info(
                "poll_due_feeds feed_id=%s skipped: claimed by another poll",
                feed.id,
            )
            continue
        # Recorded after the claim, so a skipped feed does not pace the run
        # against a request that was never issued.
        last_request_at[host] = time.monotonic()

        result = poll_feed(
            feed, tumblr_api_key=tumblr_api_key, http_get=http_get,
            private_hosts=private_hosts, vpn=vpn,
        )
        # Pacing means the loop can run for minutes, so the schedule is
        # computed against the clock as it is now rather than against the
        # instant the batch started — otherwise the tail of a paced run is
        # scheduled from a base already well in the past.
        poll_now = now + timedelta(seconds=time.monotonic() - started)
        new_count = _persist_poll(conn, feed, result, now=poll_now,
                                  backoff_max_minutes=backoff_max_minutes,
                                  jitter_fraction=jitter_fraction, rng=rng)
        out.append((feed, result, new_count))
        if result.error is None or result.host_answered:
            answered = True
            answered_hosts.add(host)
        if not (result.unreachable or result.vpn_failed):
            continue
        (vpn_failed_hosts if result.vpn_failed else unreachable_hosts).add(host)
        # A host that answered earlier in this run is up and one feed on it
        # is broken; its siblings keep their own schedules.
        if host not in answered_hosts:
            tried = {f.id for f, _, _ in out}
            feeds_db.defer_feeds_ahead_of(
                conn,
                [f.id for f in due
                 if f.id not in tried and poll_host(f.url, f.source_type or "") == host],
                feed_id=feed.id,
            )
        if not answered and len(unreachable_hosts) >= UNREACHABLE_HOSTS_BEFORE_STOP:
            logger.warning(
                "poll_due_feeds stopped: %d host(s) unreachable and none answered; "
                "%d feed(s) left due for the next run",
                len(unreachable_hosts), len(feeds) - len(out),
            )
            break
    return out


def _rekey_legacy_rows(conn: sqlite3.Connection, feed_id: int, items: list) -> None:
    """Move the row an item's bare title keyed before ISSUE-1087 to its new guid.

    Only where nothing is stored under the new guid, a row is stored under
    the title, that row says the same thing, and no earlier item in the
    response took it: a different item sharing the title is a new entry,
    which is the defect the content guid fixes. Without this, every such item
    already stored would arrive once more, unread, under its new guid. The
    row is re-keyed in place, once, rather than the item pointed at the title
    on every poll, so a title row stops being a target as soon as it is seen.
    """
    candidates = [item for item in items if item.legacy_guid]
    if not candidates:
        return
    stored = feeds_db.stored_content_text(
        conn, feed_id,
        [guid for item in candidates for guid in (item.guid, item.legacy_guid)],
    )
    taken: set[str] = set()
    for item in candidates:
        legacy = item.legacy_guid
        if item.guid in stored or legacy not in stored or legacy in taken:
            continue
        if stored[legacy] == item.content_text:
            feeds_db.rekey_entry(conn, feed_id, legacy, item.guid)
            taken.add(legacy)


def _persist_poll(
    conn: sqlite3.Connection,
    feed: FeedRecord,
    result: FetchResult,
    *,
    now: datetime,
    backoff_max_minutes: int,
    jitter_fraction: float = DEFAULT_JITTER_FRACTION,
    rng: random.Random | None = None,
) -> int:
    """Write fetched entries and update fetch state for one poll outcome."""
    rng = rng or random.Random()
    fetched_iso = now.isoformat()
    new_count = 0

    if result.rate_limited:
        # A throttled feed is healthy, so `error_count` and `last_error` are
        # written back **unchanged** rather than cleared: the 429 says nothing
        # about whether a previous real failure is fixed. Not incrementing is
        # also what stops a throttle carrying a doubled interval forward once
        # it clears — the doubling reads `error_count`, which never moved.
        next_interval = _rate_limit_interval(
            feed.poll_interval_minutes, result.retry_after_seconds,
        )
        next_poll = _schedule(now, next_interval, jitter_fraction, rng)
        feeds_db.update_feed_fetch_state(
            conn, feed.id,
            etag=feeds_db.UNCHANGED,
            last_modified=feeds_db.UNCHANGED,
            # `last_fetched_at` is written back unchanged too, for the same
            # reason as the three above it: nothing was fetched. Advancing it
            # would have the feed assert a successful fetch that did not
            # happen, which is the failure this branch exists to avoid, merely
            # pointed the other way.
            last_fetched_at=feed.last_fetched_at,
            last_error=feed.last_error,
            error_count=feed.error_count,
            next_poll_at=next_poll,
            # The one place a throttle is recorded. `last_error` deliberately
            # does not carry it — a throttled channel is healthy — but that
            # left it recorded nowhere, so a run turned away on every feed
            # reported a clean poll that happened to find nothing.
            last_throttled_at=fetched_iso,
            # `last_items_seen_at` is deliberately not named: a throttle
            # returned no items, so the last observation stands and every
            # stored entry keeps its protection.
            poll_claimed_until=None,
        )
        conn.commit()
        return 0

    if result.error:
        next_interval = _backoff_interval(
            feed.poll_interval_minutes, feed.error_count + 1, backoff_max_minutes,
        )
        next_poll = _schedule(now, next_interval, jitter_fraction, rng)
        feeds_db.update_feed_fetch_state(
            conn, feed.id,
            etag=feeds_db.UNCHANGED,
            last_modified=feeds_db.UNCHANGED,
            last_fetched_at=fetched_iso,
            last_error=result.error,
            error_count=feed.error_count + 1,
            next_poll_at=next_poll,
            # Preserved: an error says nothing about whether the throttle that
            # preceded it has cleared.
            last_throttled_at=feed.last_throttled_at,
            # Same as above: an error returned no items, so the observation
            # marker is left alone and only the claim is released.
            poll_claimed_until=None,
        )
        conn.commit()
        return 0

    if result.not_modified:
        returned: list[FetchedItem] = []
        admitted: list[FetchedItem] = []
    else:
        # Identifiable items, first occurrence of a duplicated guid only. This
        # is what the marker rule reads: whether the response returned
        # anything, which `plan_admission`'s own output cannot answer — a feed
        # whose stars fill its maximum admits nothing from a response that
        # returned plenty.
        _rekey_legacy_rows(conn, feed.id, result.items)
        seen: set[str] = set()
        returned = []
        for item in result.items:
            if not item.guid or item.guid in seen:
                continue
            seen.add(item.guid)
            returned.append(item)
        # Admission is about the maximum and nothing else — nothing is refused
        # on age, because age deletion is already churn-proof through the
        # most-recent-response clause. It runs on any response carrying items,
        # since it is not a judgement about the document.
        admitted = plan_admission(
            conn, feed.id, returned,
            max_entries_per_feed=resolve_max_entries_per_feed(conn),
        )

    if admitted:
        # Every provider's URLs pass the same scheme check here, at the one
        # seam they all reach, so a `javascript:` link from a hostile feed is
        # never stored (ISSUE-774).
        records = [
            EntryRecord(
                id=0,
                feed_id=feed.id,
                guid=item.guid,
                title=item.title,
                url=safe_http_url(item.url),
                author=item.author,
                content_html=item.content_html,
                content_text=item.content_text,
                image_urls=[
                    url for url in map(http_image_url, item.image_urls) if url
                ],
                embed_url=safe_http_url(item.embed_url),
                file_url=safe_http_url(item.file_url),
                media_url=safe_http_url(item.media_url),
                media_type=item.media_type if safe_http_url(item.media_url) else None,
                published_at=feeds_db.normalize_published_at(
                    item.published_at, fetched_iso,
                ),
                fetched_at=fetched_iso,
                status="unread",
            )
            for item in admitted
        ]
        new_count = feeds_db.insert_entries(conn, feed.id, records)

    # Everything the response returned was observed, whether or not admission
    # had room to store it. Admission is a decision about the per-feed maximum;
    # `last_seen_at` is a record of what the source is still handing over, and
    # conflating the two would leave a returned-but-unadmitted entry looking
    # like history — age-deleted, which frees budget, which lets the next
    # response re-admit it as unread. That is the churn the design forbids.
    if returned:
        admitted_guids = {item.guid for item in admitted}
        feeds_db.mark_entries_seen(
            conn, feed.id,
            [item.guid for item in returned if item.guid not in admitted_guids],
            seen_at=fetched_iso,
        )

    interval = max(feed.poll_interval_minutes, DEFAULT_POLL_INTERVAL_MINUTES)
    next_poll = _schedule(now, interval, jitter_fraction, rng)
    # The marker moves only for a response that returned at least one
    # identifiable item, and it is exactly the timestamp those entries were
    # stamped with — that identity is what protects them from the age pass. A
    # 304, or a body that parsed to nothing (an HTML error page does), returned
    # no item, so it leaves the marker where it was and every stored entry
    # stays protected.
    marker_at: object = feeds_db.UNCHANGED
    if returned:
        marker_at = fetched_iso
    feeds_db.update_feed_fetch_state(
        conn, feed.id,
        # A 304 leaves them as stored, not as read when the run started: a
        # settings save may have cleared them since, to have a full body read.
        etag=feeds_db.UNCHANGED if result.not_modified else result.etag,
        last_modified=(
            feeds_db.UNCHANGED if result.not_modified else result.last_modified
        ),
        last_fetched_at=fetched_iso,
        last_error=None,
        error_count=0,
        next_poll_at=next_poll,
        discovered_title=result.discovered_title,
        discovered_site_url=safe_http_url(result.discovered_site_url),
        # Cleared: a fetch that got through is the throttle having lifted, so
        # the column means "throttled now" rather than "throttled once".
        last_throttled_at=None,
        last_items_seen_at=marker_at,
        poll_claimed_until=None,
    )
    conn.commit()
    return new_count


def _backoff_interval(base_minutes: int, error_count: int, cap_minutes: int) -> int:
    """Exponential backoff: double on every consecutive error, capped."""
    base = max(base_minutes, 1)
    interval = base * (2 ** max(error_count - 1, 0))
    return min(interval, cap_minutes)


def _rate_limit_interval(base_minutes: int, retry_after_seconds: int | None) -> float:
    """How long to stand off after a 429, in minutes.

    Clamped at both ends, for different reasons.

    The floor is **the same quantity the success path uses**, and that identity
    is the point rather than a coincidence: the success path schedules
    ``max(poll_interval_minutes, DEFAULT_POLL_INTERVAL_MINUTES)``, so a floor of
    the raw ``poll_interval_minutes`` would let a 429 come back *sooner* than a
    successful poll on any feed configured under 30 minutes — increasing
    pressure on the host that just turned us away, which is the opposite of
    what this function is for. `DEFAULT_RATE_LIMIT_BACKOFF_MINUTES` is folded in
    on top so being throttled costs at least as much as an ordinary cadence and
    usually more. The invariant, stated so a future edit can be checked against
    it: a 429 never schedules earlier than a success would.

    The ceiling stops one unverified header taking a channel off the air for a
    week.

    ``None`` means the server named no time, which is why it is a separate
    branch from a small number rather than being defaulted earlier.
    """
    floor = float(max(
        base_minutes,
        DEFAULT_POLL_INTERVAL_MINUTES,
        DEFAULT_RATE_LIMIT_BACKOFF_MINUTES,
    ))
    if retry_after_seconds is None:
        return floor
    named = retry_after_seconds / 60.0
    return min(max(named, floor), float(MAX_RATE_LIMIT_BACKOFF_MINUTES))


def _schedule(
    now: datetime, minutes: float, jitter_fraction: float, rng: random.Random,
) -> str:
    """``now`` plus ``minutes``, spread by ``jitter_fraction``, as ISO 8601.

    Applied on the success path as well as the two failure paths: a set that is
    synchronised for any reason drifts apart from the next poll onwards rather
    than staying in lockstep for good. ``0`` is exact, which is what the tests
    asserting a particular interval depend on.
    """
    # Clamped below 1.0: at or above it the low end of the range is zero or
    # negative, so `next_poll_at` lands at or before `now` and the feed is
    # permanently due on every tick. Production only ever passes the 0.1
    # constant, but the parameter is public and documented as an override.
    fraction = min(max(jitter_fraction, 0.0), 0.99)
    spread = 1.0
    if fraction > 0:
        spread = rng.uniform(1.0 - fraction, 1.0 + fraction)
    return (now + timedelta(minutes=minutes * spread)).isoformat()
