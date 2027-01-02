"""FastAPI router for the native feeds backend.

Mounted by the host application at ``/istota/api/feeds``. Reads/writes the
per-user workspace SQLite populated by the native poller.

Auth, CSRF, and per-user resolution mirror :mod:`istota.money.routes`: the
host overrides ``require_auth`` and ``verify_origin`` via
``app.dependency_overrides`` and the istota config is read off
``request.app.state.istota_config``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from istota import db
from istota.feeds import account_access, alias_mail, gmail_access, sources
from istota.feeds import db as feeds_db
from istota.feeds._loader import UserNotFoundError, resolve_for_user
from istota.feeds._migrate import ensure_initialised
from istota.feeds.image_dedupe import (
    DEFAULT_WINDOW_DAYS,
    PageEntry,
    entry_seen_ts,
    plan_suppression,
)
from istota.feeds.image_urls import image_identity
from istota.feeds.models import (
    GMAIL_SOURCE_SCHEME,
    GROUP_BY_SENDER,
    IMAP_SOURCE_SCHEME,
    FeedsContext,
    MailFeedRecord,
    SourceRecord,
    default_poll_interval_for,
    detect_source_type,
    http_image_url,
    imap_label_id,
    is_mail_feed_url,
    is_source_url,
    normalize_feed_url,
    parse_imap_label_id,
    parse_imap_source,
)
from istota.feeds.retention import resolve_max_entries_per_feed
from istota.lib.date_parse import iso_utc
from istota.lib.web_url import safe_http_url
from istota.mail import accounts, aliases
from istota.mail.gmail_api import GmailError
from istota.reading.sanitize import sanitize_html
from istota.webui.request_guards import BodyError, read_bounded_upload
from istota.webui.router_stubs import (  # noqa: F401
    make_get_user_context,
    require_auth,  # re-exported: `webui/app.py` keys `dependency_overrides` on it
    verify_origin,
)
from istota.webui.settings_http import is_text, request_config


logger = logging.getLogger("istota.feeds.routes")


# ---------------------------------------------------------------------------
# Auth dependency — host app overrides via app.dependency_overrides
# ---------------------------------------------------------------------------


# `ensure_initialised` also runs the legacy-toml importer; it has its own
# cross-process sentinel so subsequent calls in other workers are O(1).
get_user_context = make_get_user_context(
    cache_attr="feeds_initialised_dbs",
    resolve=resolve_for_user,
    ensure=lambda ctx, cfg: ensure_initialised(ctx),
    not_found=UserNotFoundError,
)


# ---------------------------------------------------------------------------
# Mappers — DB rows → JSON wire-format consumed by the SvelteKit reader
# ---------------------------------------------------------------------------


def _map_feed(feed, cat_by_id: dict) -> dict:
    cat = cat_by_id.get(feed.category_id)
    return {
        "id": feed.id,
        "title": feed.title or feed.url,
        "site_url": safe_http_url(feed.site_url) or "",
        "category": {
            "id": cat.id if cat else 0,
            "title": cat.title if cat else "",
        },
    }


def _map_entry(
    entry, feed_by_id: dict, cat_by_id: dict, suppressed: set[str] | None = None,
) -> dict:
    feed = feed_by_id.get(entry.feed_id)
    cat = cat_by_id.get(feed.category_id) if feed else None
    hidden = suppressed or set()
    # Only http(s) images, for rows stored before ingestion checked (ISSUE-774).
    # Suppression is keyed on the stored spelling, so it is checked before a
    # protocol-relative URL is resolved.
    stored = [raw for raw in (entry.image_urls or []) if http_image_url(raw)]
    images = [http_image_url(raw) for raw in stored if raw not in hidden]
    # Who sent a mail, where the feed's own name does not say it: a feed for a
    # whole label, or a merged one.
    sender = (entry.author or "") if feed and feed.source_id is not None else ""
    if sender and sender.casefold() == (feed.title or "").casefold():
        sender = ""
    return {
        "id": entry.id,
        "title": entry.title or "",
        "sender": sender,
        "url": safe_http_url(entry.url) or "",
        # Stored bodies were sanitised under whatever rules held when they
        # were written, so they are sanitised again here (ISSUE-780).
        "content": sanitize_html(entry.content_html) or "",
        "images": images,
        # Images dropped because a newer entry already showed them. Reported
        # rather than silently omitted so the reader can still treat the entry
        # as an image post and say what it hid (ISSUE-162).
        "duplicate_image_count": len(stored) - len(images),
        # Set for playable media (an Are.na Embed block). The reader turns it
        # into an inline player; empty for everything else.
        "embed_url": safe_http_url(entry.embed_url) or "",
        # Set for an attached document (an Are.na Attachment — usually a PDF).
        # The reader opens it instead of lightboxing the cover page.
        "file_url": safe_http_url(entry.file_url) or "",
        # Set for a media file the reader plays inline with a native
        # <video>/<audio> — a Mastodon video attachment, a podcast enclosure.
        # This is the field that keeps such a URL out of `images`, where it
        # rendered as an <img> that never decodes (ISSUE-356).
        "media_url": safe_http_url(entry.media_url) or "",
        "media_type": (entry.media_type or "") if safe_http_url(entry.media_url) else "",
        "feed": {
            "id": feed.id if feed else 0,
            "title": (feed.title or feed.url) if feed else "",
            "site_url": (safe_http_url(feed.site_url) or "") if feed else "",
            "category": {
                "id": cat.id if cat else 0,
                "title": cat.title if cat else "",
            },
        },
        "status": entry.status,
        "starred": bool(entry.starred),
        "starred_at": entry.starred_at or "",
        "published_at": entry.published_at or "",
        "created_at": entry.fetched_at or "",
    }


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


router = APIRouter()


@router.get("")
async def api_feeds(
    ctx: FeedsContext = Depends(get_user_context),
    limit: int = Query(default=500, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    order: str = Query(default="published_at"),
    direction: str = Query(default="desc"),
    status: str = Query(default=""),
    category_id: int = Query(default=0),
    feed_id: int = Query(default=0),
    starred: int = Query(default=-1),
    before: int = Query(default=0, ge=0),
    after_value: str = Query(default="", max_length=64),
    after_id: int = Query(default=0, ge=0, le=2**63 - 1),
):
    """List feeds and entries.

    ``starred`` is ``-1`` (default, no filter), ``1`` (only starred), or ``0``
    (only unstarred). Independent of ``status`` so a starred unread entry
    appears in both views.

    ``after_value`` and ``after_id`` page from the last row shown, by its
    exact sort value and id, and come as a pair (ISSUE-1108).
    """
    if bool(after_value) != bool(after_id):
        return JSONResponse(
            {"error": "after_value and after_id go together"}, status_code=400,
        )
    starred_filter: bool | None
    if starred == 1:
        starred_filter = True
    elif starred == 0:
        starred_filter = False
    else:
        starred_filter = None

    def _query():
        with feeds_db.connect(ctx.db_path) as conn:
            cats = feeds_db.list_categories(conn)
            feeds = feeds_db.list_feeds(conn)
            entries = feeds_db.list_entries(
                conn,
                limit=limit,
                offset=offset,
                status=status or None,
                feed_id=feed_id or None,
                category_id=category_id or None,
                starred=starred_filter,
                before_published_ts=before or None,
                order=order,
                direction=direction,
                after_value=after_value or None,
                after_id=after_id or None,
            )
            total = feeds_db.count_entries(
                conn,
                status=status or None,
                feed_id=feed_id or None,
                category_id=category_id or None,
                starred=starred_filter,
            )
            suppressed = _plan_image_suppression(
                conn, entries,
                feed_id=feed_id or None,
                category_id=category_id or None,
                starred=starred_filter,
            )

        cat_by_id = {c.id: c for c in cats}
        feed_by_id = {f.id: f for f in feeds}
        # Mapped here, off the event loop: each body goes through nh3.
        return {
            "feeds": [_map_feed(f, cat_by_id) for f in feeds],
            "entries": [
                _map_entry(e, feed_by_id, cat_by_id, suppressed.get(e.id))
                for e in entries
            ],
            "total": total,
        }

    return await asyncio.to_thread(_query)


@router.get("/counts")
async def api_counts(ctx: FeedsContext = Depends(get_user_context)):
    """Totals behind the sidebar's Unread and Starred views, unfiltered by
    the current selection, plus each feed's unread count for its row."""

    def _query():
        with feeds_db.connect(ctx.db_path) as conn:
            unread = feeds_db.count_entries(conn, status="unread")
            starred = feeds_db.count_entries(conn, starred=True)
            by_feed = feeds_db.count_unread_by_feed(conn)
        return unread, starred, by_feed

    unread, starred, by_feed = await asyncio.to_thread(_query)
    return {
        "unread": unread,
        "starred": starred,
        "unread_by_feed": {str(k): v for k, v in by_feed.items()},
    }


def _plan_image_suppression(
    conn,
    entries: list,
    *,
    feed_id: int | None,
    category_id: int | None,
    starred: bool | None = None,
) -> dict[int, set[str]]:
    """Decide which image tiles this page should hide (ISSUE-162).

    A reblog wave repeats the same picture across nearby entries; the newest
    carrier keeps the tile and the rest drop it, bounded by the user's
    look-back window. Purely a read-time display decision — nothing is
    written, and entries are never dropped.

    Best-effort: any failure returns "suppress nothing" so a reader page can
    never fail on a cosmetic feature.
    """
    window_days = feeds_db.get_image_dedupe_window_days(conn)
    if window_days is None:
        window_days = DEFAULT_WINDOW_DAYS
    if window_days <= 0:
        return {}

    page = [
        PageEntry(
            entry_id=e.id,
            seen_ts=entry_seen_ts(e.published_at, e.fetched_at),
            image_urls=list(e.image_urls or []),
        )
        for e in entries
        if e.image_urls
    ]
    dated = [p for p in page if p.seen_ts is not None]
    if not dated:
        return {}

    keys = [image_identity(url) for p in dated for url in p.image_urls]
    window_seconds = window_days * 86400
    try:
        owners = feeds_db.image_key_owners(
            conn,
            keys,
            # Only owners newer than the oldest entry on the page can suppress
            # anything, and only up to one window past the newest.
            min_ts=min(p.seen_ts for p in dated),
            max_ts=max(p.seen_ts for p in dated) + window_seconds,
            feed_id=feed_id,
            category_id=category_id,
            starred=starred,
        )
    except sqlite3.Error as exc:  # pragma: no cover - defensive
        logger.warning("feeds image suppression skipped: %s", exc)
        return {}
    return plan_suppression(dated, owners, window_days=window_days)


@router.get("/entries/{entry_id}")
async def api_get_entry(
    entry_id: int,
    ctx: FeedsContext = Depends(get_user_context),
):
    def _query():
        with feeds_db.connect(ctx.db_path) as conn:
            entry = feeds_db.get_entry(conn, entry_id)
            if entry is None:
                return None
            feeds = {f.id: f for f in feeds_db.list_feeds(conn)}
            cats = {c.id: c for c in feeds_db.list_categories(conn)}
            return _map_entry(entry, feeds, cats)

    entry = await asyncio.to_thread(_query)
    if entry is None:
        return JSONResponse({"error": "Entry not found"}, status_code=404)
    return entry


@router.put("/entries/batch")
async def api_update_entries_batch(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    body = await request.json()
    entry_ids = body.get("entry_ids", [])
    if not entry_ids or not isinstance(entry_ids, list):
        return JSONResponse(
            {"error": "entry_ids must be a non-empty list"}, status_code=400,
        )

    has_status = "status" in body
    has_starred = "starred" in body
    if not has_status and not has_starred:
        # Back-compat: older clients always send a status. Default-mark-read
        # so the existing batch behaviour stays unchanged.
        has_status = True
        body["status"] = "read"

    new_status = body.get("status")
    if has_status and new_status not in ("read", "unread", "removed"):
        return JSONResponse(
            {"error": "status must be one of: read, unread, removed"}, status_code=400,
        )

    new_starred = body.get("starred")
    if has_starred and not isinstance(new_starred, bool):
        return JSONResponse(
            {"error": "starred must be a boolean"}, status_code=400,
        )

    def _update():
        with feeds_db.connect(ctx.db_path) as conn:
            ids = list(entry_ids)
            count = 0
            if has_status:
                count = feeds_db.update_entry_status(conn, ids, new_status)
            if has_starred:
                star_count = feeds_db.update_entry_starred(conn, ids, new_starred)
                if not has_status:
                    count = star_count
            conn.commit()
        return count

    updated = await asyncio.to_thread(_update)
    return {"status": "ok", "updated": updated}


@router.put("/entries/{entry_id}")
async def api_update_entry(
    entry_id: int,
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    body = await request.json()
    has_status = "status" in body
    has_starred = "starred" in body
    if not has_status and not has_starred:
        # Back-compat: older clients send only `status`. Treat a body with
        # neither field as the legacy default of "mark read".
        has_status = True
        body["status"] = "read"

    new_status = body.get("status")
    if has_status and new_status not in ("read", "unread", "removed"):
        return JSONResponse(
            {"error": "status must be one of: read, unread, removed"}, status_code=400,
        )
    new_starred = body.get("starred")
    if has_starred and not isinstance(new_starred, bool):
        return JSONResponse(
            {"error": "starred must be a boolean"}, status_code=400,
        )

    def _update():
        with feeds_db.connect(ctx.db_path) as conn:
            count = 0
            if has_status:
                count = feeds_db.update_entry_status(conn, [entry_id], new_status)
            if has_starred:
                star_count = feeds_db.update_entry_starred(conn, [entry_id], new_starred)
                if not has_status:
                    count = star_count
            conn.commit()
        return count

    updated = await asyncio.to_thread(_update)
    return {"status": "ok", "updated": updated}


@router.post("/mark-as-read")
async def api_mark_as_read(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    """Bulk mark unread entries as read.

    Body: ``{"scope": "all|feed|category", "id": int?, "before_id": int?}``.
    ``scope=all`` ignores ``id``; the other scopes require it. ``before_id``
    caps the operation so concurrent infinite-scroll loads don't get clobbered.
    """
    body = await request.json()
    scope = body.get("scope")
    if scope not in ("all", "feed", "category"):
        return JSONResponse(
            {"error": "scope must be one of: all, feed, category"},
            status_code=400,
        )
    raw_id = body.get("id")
    if scope in ("feed", "category"):
        if not isinstance(raw_id, int) or raw_id <= 0:
            return JSONResponse(
                {"error": f"scope={scope} requires a positive integer 'id'"},
                status_code=400,
            )
    raw_before = body.get("before_id")
    if raw_before is not None and (not isinstance(raw_before, int) or raw_before <= 0):
        return JSONResponse(
            {"error": "before_id must be a positive integer"}, status_code=400,
        )

    def _update():
        with feeds_db.connect(ctx.db_path) as conn:
            n = feeds_db.mark_as_read(
                conn,
                scope=scope,
                scope_id=raw_id if scope != "all" else None,
                before_id=raw_before,
            )
            conn.commit()
        return n

    updated = await asyncio.to_thread(_update)
    return {"status": "ok", "updated": updated}


# ---------------------------------------------------------------------------
# Settings — DB-backed CRUD + OPML
# ---------------------------------------------------------------------------


@router.get("/config")
async def api_get_config(ctx: FeedsContext = Depends(get_user_context)):
    """Return the user's subscription config (built from the DB) plus
    runtime diagnostics. Wire shape mirrors what the SvelteKit settings
    page sends back on PUT."""

    def _read():
        with feeds_db.connect(ctx.db_path) as conn:
            # One snapshot: a revision newer than the rows beside it would let
            # the save delete a feed the page never showed.
            conn.execute("BEGIN")
            revision = _config_revision(conn)
            cats = feeds_db.list_categories(conn)
            feeds = feeds_db.list_feeds(conn)
            subscriptions = feeds_db.list_subscriptions(conn)
            default_interval = feeds_db.get_default_poll_interval(conn)
            image_dedupe_window = feeds_db.get_image_dedupe_window_days(conn)
            retention_days = feeds_db.get_entry_retention_days(conn)
            max_entries = feeds_db.get_max_entries_per_feed(conn)
            total_entries = feeds_db.count_entries(conn)
            unread = feeds_db.count_entries(conn, status="unread")
            polled = [*feeds, *sources.list_sources(conn)]
        cfg = _config_payload_from_db(
            cats,
            subscriptions,
            default_interval,
            image_dedupe_window,
            entry_retention_days=retention_days,
            max_entries_per_feed=max_entries,
        )
        diagnostics = {
            "total_feeds": len(feeds),
            "total_entries": total_entries,
            "unread_entries": unread,
            "error_feeds": sum(1 for f in feeds if f.error_count > 0),
            # Distinct from error_feeds on purpose: a throttled channel is
            # healthy, but it is not fetching either, and before this it showed
            # on no surface at all (ISSUE-347).
            "throttled_feeds": sum(1 for f in feeds if f.last_throttled_at),
            "last_poll_at": max(
                (p.last_fetched_at for p in polled if p.last_fetched_at),
                default=None,
            ),
        }
        feed_state = [
            {
                "url": f.url,
                "last_fetched_at": f.last_fetched_at,
                "last_error": f.last_error,
                "error_count": f.error_count,
                "last_throttled_at": f.last_throttled_at,
            }
            for f in subscriptions
        ]
        return cfg, revision, diagnostics, feed_state

    cfg, revision, diagnostics, feed_state = await asyncio.to_thread(_read)
    return {
        "config": cfg,
        "revision": revision,
        "diagnostics": diagnostics,
        "feed_state": feed_state,
    }


@router.put("/config")
async def api_put_config(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    """Replace the user's subscriptions with the request body. Wholesale-
    replace semantics: feeds and categories not in the payload are removed.
    The feeds a source made are outside it, and are neither read nor removed.

    ``revision`` is what the page's GET returned. A save without one, or with
    one the stored list has moved past, is refused before anything is written:
    the feeds it does not name may be ones it never saw (ISSUE-1401).
    """
    body = await request.json()
    config_payload = body.get("config")
    if not isinstance(config_payload, dict):
        return JSONResponse(
            {"error": "body must be {'config': {...}}"}, status_code=400,
        )

    err = _validate_feeds_config(config_payload)
    if err:
        return JSONResponse({"error": err}, status_code=400)

    revision = body.get("revision")
    if not isinstance(revision, str):
        return JSONResponse(
            {
                "error": "This page is out of date, so nothing was saved. "
                "Reload it before saving.",
                "code": "missing_revision",
            },
            status_code=400,
        )

    try:
        summary, new_revision = await asyncio.to_thread(
            _apply_config_to_db, ctx, config_payload, revision,
        )
    except ConfigChangedError:
        return JSONResponse(
            {
                "error": "Your subscriptions changed since this page read them, "
                "so nothing was saved.",
                "code": "conflict",
            },
            status_code=409,
        )
    return {"status": "ok", "sync": summary, "revision": new_revision}


@router.get("/export-opml", response_class=PlainTextResponse)
async def api_export_opml(ctx: FeedsContext = Depends(get_user_context)):
    from istota.feeds.opml import export_opml

    text = await asyncio.to_thread(export_opml, ctx)
    return PlainTextResponse(
        text,
        media_type="text/x-opml",
        headers={"Content-Disposition": 'attachment; filename="feeds.opml"'},
    )


@router.post("/refresh")
async def api_refresh(
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    """Mark every feed and source due now, except the feeds a source makes, which
    are not polled themselves. The scheduled job ``_module.feeds.run_scheduled``
    (cron ``*/5``) picks them up out-of-process — keeping the long sequential
    poll out of the web request lifecycle so shutdown is fast and one user's
    refresh can't tie up uvicorn workers.
    """

    def _reset() -> tuple[int, int]:
        with feeds_db.connect(ctx.db_path) as conn:
            cur = conn.execute("UPDATE feeds SET next_poll_at = NULL WHERE source_id IS NULL")
            labels = sources.make_due(conn, release_claim=False)
            conn.commit()
            return cur.rowcount or 0, len(labels)

    feeds_queued, sources_queued = await asyncio.to_thread(_reset)
    return {
        "status": "queued", "feeds_queued": feeds_queued, "sources_queued": sources_queued,
    }


OPML_IMPORT_MAX_BYTES = 5 * 1024 * 1024


@router.post("/import-opml")
async def api_import_opml(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
):
    from istota.feeds.opml import import_opml

    # Read under the cap rather than through `UploadFile`, which has the whole
    # body parsed and spooled before the handler can refuse it (ISSUE-1259).
    try:
        upload = await read_bounded_upload(
            request, OPML_IMPORT_MAX_BYTES,
            too_large=f"OPML too large (>{OPML_IMPORT_MAX_BYTES // (1024 * 1024)}MB)",
        )
    except BodyError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)
    raw = upload.data
    if not raw:
        return JSONResponse({"error": "empty upload"}, status_code=400)

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return JSONResponse({"error": "OPML must be UTF-8"}, status_code=400)

    try:
        result = await asyncio.to_thread(import_opml, ctx, text)
    except Exception as e:
        return JSONResponse({"error": f"OPML parse failed: {e}"}, status_code=400)

    return {
        "status": "ok",
        "feeds_added": result.feeds_added,
        "feeds_updated": result.feeds_updated,
        "feeds_skipped": result.feeds_skipped,
        "categories_added": result.categories_added,
        "rewritten_bridger_urls": result.rewritten_bridger_urls,
    }


# ---------------------------------------------------------------------------
# Sources — Gmail labels, addresses of Istota's, folders of a mail account
#
# These act at once and are not part of the save above. A change answers with
# the source as it then stands, in the shape the list has. The mailbox and a
# mail feed's identity are in no answer, since both are mail addresses, nor is
# the token that joins a source to its addresses.
# ---------------------------------------------------------------------------


# As many as SQLite can bind; more is an error in the driver.
_MAX_ID = 2**63 - 1
RowId = Annotated[int, Path(ge=1, le=_MAX_ID)]


class _NoGmail(Exception):
    """Gmail was not read. ``reason`` is a key of `gmail_access.ERROR_TEXTS`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _NoMailAccount(Exception):
    """A folder of this account cannot be read. ``reason`` is one of
    `account_access.ACCESS_REASONS`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# Why there is no new address, by `AliasRefused.reason`.
_NO_ADDRESS = {
    "catchall_off": "Addresses for mail are turned off on this server.",
    "limit": "You have as many addresses as this server allows. Turn one off first.",
}


@dataclass(frozen=True)
class _Linked:
    """What the framework database has to say of a user's sources."""

    aliases: list[aliases.Alias]
    held: dict[int, int]  # filed mails by alias id
    accounts: list[accounts.MailAccount]


def _linked(config, user_id: str) -> _Linked:
    with db.get_db(config.db_path) as conn:
        return _Linked(
            aliases=aliases.list_aliases(conn, user_id),
            held=aliases.count_messages(conn, user_id),
            accounts=accounts.list_accounts(conn, user_id),
        )


def _account_payload(account: accounts.MailAccount) -> dict:
    return {
        "id": account.id,
        "label": account.label or account.slug,
        "address": account.from_address or account.imap_username,
    }


def _account_choices(config, linked: _Linked) -> list[dict]:
    """The enabled accounts, with why a folder of one cannot be read."""
    choices = []
    for account in linked.accounts:
        if not account.enabled:
            continue
        refused = account_access.access_refusal(config, account)
        choices.append({
            **_account_payload(account),
            "default_folder": account.default_folder,
            "available": refused is None,
            "reason": account_access.ERROR_TEXTS[refused] if refused else "",
        })
    return choices


def _mail_feed_payload(mail_feed: MailFeedRecord, slugs: dict[int, str]) -> dict:
    return {
        "id": mail_feed.id,
        "feed_id": mail_feed.feed_id,
        "title": mail_feed.title,
        "category": slugs.get(mail_feed.category_id or 0),
        "match_text": mail_feed.match_text,
        "last_post_at": mail_feed.last_post_at,
        "removed": mail_feed.removed,
    }


def _source_payload(
    conn: sqlite3.Connection, source: SourceRecord, slugs: dict[int, str], linked: _Linked,
) -> dict:
    """One source, with the same keys for every ``kind``.

    ``label`` is the label, the address's name or the folder. ``label_id`` is
    Gmail's and for a label only. ``addresses`` has those turned off too, the
    newest first. ``account`` is None for a folder whose account is gone.
    """
    addresses, account, folder = [], None, None
    if source.provider == "alias":
        addresses = [
            {
                "id": alias.id,
                "address": alias.alias,
                "status": alias.status,
                "last_received_at": iso_utc(alias.last_received_at),
                "held": linked.held.get(alias.id, 0),
            }
            for alias in linked.aliases if alias.feed_ref == source.label_id
        ]
    if source.provider == "imap":
        named = parse_imap_label_id(source.label_id)
        folder = source.label_name
        account = next(
            (_account_payload(a) for a in linked.accounts if named and a.id == named[0]), None)
    return {
        "id": source.id,
        "kind": source.provider,
        "label": source.label_name,
        "label_id": source.label_id if source.provider == "gmail" else None,
        "account": account,
        "folder": folder,
        "addresses": addresses,
        "held": sum(address["held"] for address in addresses),
        "category": slugs.get(source.category_id or 0),
        "poll_interval_minutes": source.poll_interval_minutes,
        "group_by": source.group_by,
        "skip_auth": source.skip_auth,
        "skip_transactional": source.skip_transactional,
        "last_fetched_at": source.last_fetched_at,
        "last_throttled_at": source.last_throttled_at,
        "last_error": source.last_error,
        "last_error_reason": source.last_error_reason,
        "error_count": source.error_count,
        "skipped": {
            "transactional": source.skipped_transactional,
            "auth": source.skipped_auth,
            "unreadable": source.skipped_unreadable,
        },
        "feeds": [
            _mail_feed_payload(n, slugs) for n in sources.list_mail_feeds(conn, source.id)
        ],
    }


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise sources.SourceError("The request must be a JSON object.")
    return body


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not is_text(value):
        raise sources.SourceError(f"{key} must be text.", field=key)
    return value


def _source_settings(body: dict) -> dict:
    """The settings a request names, apart from the category, by type alone."""
    given: dict = {}
    if "poll_interval_minutes" in body:
        minutes = body["poll_interval_minutes"]
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            raise sources.SourceError("poll_interval_minutes must be a whole number.")
        given["poll_interval_minutes"] = minutes
    if "group_by" in body:
        given["group_by"] = _text(body, "group_by")
    for name in ("skip_auth", "skip_transactional"):
        if name in body:
            if not isinstance(body[name], bool):
                raise sources.SourceError(f"{name} must be true or false.")
            given[name] = body[name]
    return given


def _named_category(conn: sqlite3.Connection, body: dict) -> dict:
    """``{"category_id": …}`` when the request names a category, else ``{}``.

    ``null`` is no category. Only a saved one will do: the settings page's
    draft may hold others.
    """
    if "category" not in body:
        return {}
    if body["category"] is None:
        return {"category_id": None}
    category = feeds_db.get_category_by_slug(conn, _text(body, "category"))
    if category is None:
        raise sources.SourceError("There is no such category. Save it first, or pick another.")
    return {"category_id": category.id}


def _refused_source_change(error: Exception) -> JSONResponse:
    """The answer to a request for a source that did not go through."""
    if isinstance(error, _NoGmail):
        # 409 for what the user has to put right, 502 for what passes by itself.
        status = 409 if error.reason in gmail_access.ACCESS_REASONS else 502
        return JSONResponse(
            {"error": gmail_access.ERROR_TEXTS[error.reason], "code": error.reason},
            status_code=status,
        )
    if isinstance(error, _NoMailAccount):
        status = 404 if error.reason == "account_not_found" else 409
        return JSONResponse(
            {"error": account_access.ERROR_TEXTS[error.reason], "code": error.reason},
            status_code=status,
        )
    if isinstance(error, aliases.AliasRefused):
        text = _NO_ADDRESS.get(error.reason, "The address could not be made. Try again.")
        return JSONResponse({"error": text, "code": error.reason}, status_code=409)
    if isinstance(error, (LookupError, UserNotFoundError)):
        return JSONResponse(
            {"error": "This is no longer in your feeds. Reload the page."}, status_code=404,
        )
    answer = {"error": str(error)}
    if isinstance(error, sources.SourceError) and error.field:
        answer["field"] = error.field
    return JSONResponse(answer, status_code=400)


# What a change can be refused with. `AliasRefused` is a ValueError, as is
# `SourceError`, and any other ValueError is a fault.
_REFUSALS = (
    LookupError, UserNotFoundError, aliases.AliasRefused, sources.SourceError,
    _NoGmail, _NoMailAccount,
)


async def _changed(apply: Callable[[], dict], *, status: str = "ok") -> dict | JSONResponse:
    """The answer to a change that gives the source as it then stands."""
    try:
        payload = await asyncio.to_thread(apply)
    except _REFUSALS as e:
        return _refused_source_change(e)
    return {"status": status, "source": payload}


async def _change_source(
    ctx: FeedsContext, config, work: Callable[[sqlite3.Connection], int], *,
    status: str = "ok",
) -> dict | JSONResponse:
    """Run ``work``, which returns the source's id, in one transaction."""

    def _apply() -> dict:
        # Before the lock, so that none is held while the other database is read.
        linked = _linked(config, ctx.user_id)
        with feeds_db.connect(ctx.db_path) as conn:
            # The lock before the first read, so that a poll's message is stored
            # either before the change or after it.
            conn.execute("BEGIN IMMEDIATE")
            source = sources.get_source(conn, work(conn))
            if source is None:
                raise LookupError
            slugs = {c.id: c.slug for c in feeds_db.list_categories(conn)}
            payload = _source_payload(conn, source, slugs, linked)
            conn.commit()
        return payload

    return await _changed(_apply, status=status)


def _read_source(ctx: FeedsContext, config, source_id: int) -> dict:
    """A source after a change that `alias_mail` has committed."""
    linked = _linked(config, ctx.user_id)
    with feeds_db.connect(ctx.db_path) as conn:
        conn.execute("BEGIN")
        source = sources.get_source(conn, source_id)
        if source is None:
            raise LookupError
        slugs = {c.id: c.slug for c in feeds_db.list_categories(conn)}
        return _source_payload(conn, source, slugs, linked)


async def _change_mail_feed(
    ctx: FeedsContext, config, source_id: int, mail_feed_id: int,
    work: Callable[[sqlite3.Connection], object],
) -> dict | JSONResponse:
    """:func:`_change_source`, for a mail feed that is this source's own."""

    def _checked(conn: sqlite3.Connection) -> int:
        mail_feed = sources.get_mail_feed(conn, mail_feed_id)
        if mail_feed is None or mail_feed.source_id != source_id:
            raise LookupError
        work(conn)
        return source_id

    return await _change_source(ctx, config, _checked)


def _own_gmail_labels(config, user_id: str) -> list[dict]:
    """The user's labels as Gmail has them now. Raises :class:`_NoGmail`."""
    access = gmail_access.mint_read_token(config, user_id)
    if access.token is None:
        raise _NoGmail(access.refused or "token_error")
    try:
        return gmail_access.own_labels(access.token)
    except GmailError as e:
        raise _NoGmail(gmail_access.failure_reason(e)) from None


@router.get("/sources")
async def api_sources(
    ctx: FeedsContext = Depends(get_user_context), config=Depends(request_config),
):
    """The sources with their mail feeds, the saved categories, and what can be
    added: ``access`` for a label, ``aliases`` for an address, ``folders`` and
    ``mail_accounts`` for a folder. All by what is on record, since this is a page
    load: neither Google nor a mail server is asked."""

    def _read() -> dict:
        refused = gmail_access.access_refusal(config, ctx.user_id)
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("BEGIN")
            categories = feeds_db.list_categories(conn)
            slugs = {c.id: c.slug for c in categories}
            listed = sources.list_sources(conn)
            # After the sources, or one made meanwhile would show without its address.
            linked = _linked(config, ctx.user_id)
            found = [_source_payload(conn, s, slugs, linked) for s in listed]
        return {
            "access": refused or "ok",
            "aliases": "ok" if aliases.catchall_on(config) else "catchall_off",
            # Apart from the list, which is empty too for a user with no account.
            "folders": "ok" if config.mail_accounts.enabled else "mail_accounts_disabled",
            "mail_accounts": _account_choices(config, linked),
            "categories": [{"slug": c.slug, "title": c.title} for c in categories],
            "sources": found,
        }

    return await asyncio.to_thread(_read)


@router.get("/sources/gmail/labels")
async def api_gmail_labels(
    ctx: FeedsContext = Depends(get_user_context), config=Depends(request_config),
):
    try:
        labels = await asyncio.to_thread(_own_gmail_labels, config, ctx.user_id)
    except _NoGmail as e:
        return _refused_source_change(e)
    labels.sort(key=lambda label: label["name"].casefold())
    return {"labels": [{"id": label["id"], "name": label["name"]} for label in labels]}


@router.post("/sources")
async def api_add_source(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Add a label. Its name is the one Gmail gives for the id, never the page's."""
    try:
        body = await _json_object(request)
        label_id = _text(body, "label_id")
        given = _source_settings(body)
        labels = await asyncio.to_thread(_own_gmail_labels, config, ctx.user_id)
    except (_NoGmail, sources.SourceError) as e:
        return _refused_source_change(e)
    label = next((label for label in labels if label["id"] == label_id), None)
    if label is None:
        return JSONResponse(
            {
                "error": "This label is no longer in Gmail. Pick another.",
                "code": "label_not_found",
            },
            status_code=400,
        )

    def _add(conn: sqlite3.Connection) -> int:
        try:
            return sources.add_source(
                conn, f"{GMAIL_SOURCE_SCHEME}{label['name']}", label_id=label_id,
                **given, **_named_category(conn, body),
            ).id
        except ValueError as e:
            # A label named like an address is refused with a plain ValueError.
            raise sources.SourceError(str(e)) from None

    return await _change_source(ctx, config, _add)


@router.post("/sources/alias")
async def api_add_address_source(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Make an address of Istota's whose mail is read as feeds, under ``name``."""
    try:
        body = await _json_object(request)
        name = _text(body, "name")
        given = _source_settings(body)
    except sources.SourceError as e:
        return _refused_source_change(e)

    def _add() -> dict:
        with feeds_db.connect(ctx.db_path) as conn:
            category_id = _named_category(conn, body).get("category_id")
        try:
            source, _ = alias_mail.create_source(
                config, ctx.user_id, name=name, category_id=category_id,
                group_by=given.get("group_by", GROUP_BY_SENDER),
                skip_auth=given.get("skip_auth", True),
                skip_transactional=given.get("skip_transactional", True),
            )
        except (aliases.AliasRefused, sources.SourceError):
            raise
        except ValueError as e:
            raise sources.SourceError(str(e), field="name") from None
        return _read_source(ctx, config, source.id)

    return await _changed(_add)


@router.post("/sources/imap")
async def api_add_folder_source(
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Add a folder of one of the user's mail accounts.

    No mail server is asked here, so a folder that does not exist is found by the
    first poll, and told on the source.
    """
    try:
        body = await _json_object(request)
        account_id = body.get("account_id")
        if isinstance(account_id, bool) or not isinstance(account_id, int):
            raise sources.SourceError("account_id must be a whole number.", field="account_id")
        folder = _text(body, "folder")
        given = _source_settings(body)
        await asyncio.to_thread(_require_readable_account, config, ctx.user_id, account_id)
        try:
            named = parse_imap_source(f"{IMAP_SOURCE_SCHEME}{account_id}/{folder}")
        except ValueError as e:
            raise sources.SourceError(str(e), field="folder") from None
    except (_NoMailAccount, sources.SourceError) as e:
        return _refused_source_change(e)

    return await _change_source(ctx, config, lambda conn: sources.add_source(
        conn, f"{IMAP_SOURCE_SCHEME}{named[0]}/{named[1]}", label_id=imap_label_id(*named),
        **given, **_named_category(conn, body),
    ).id)


def _require_readable_account(config, user_id: str, account_id: int) -> None:
    """Raises :class:`_NoMailAccount`. Another user's account is one that is not there."""
    with db.get_db(config.db_path) as conn:
        account = accounts.get_account_by_id(conn, user_id, account_id) if (
            0 < account_id <= _MAX_ID) else None
    refused = account_access.access_refusal(config, account)
    if refused is not None:
        raise _NoMailAccount(refused)


@router.post("/sources/{source_id}/addresses")
async def api_add_address(
    source_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Make another address for an address source. Those it has go on working."""

    def _add() -> dict:
        alias_mail.add_address(config, ctx.user_id, source_id)
        return _read_source(ctx, config, source_id)

    return await _changed(_add)


@router.post("/sources/{source_id}/addresses/{alias_id}/revoke")
async def api_revoke_address(
    source_id: RowId,
    alias_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Turn one address of a source off. The feeds and their posts stay."""

    def _revoke() -> dict:
        alias_mail.revoke_address(config, ctx.user_id, source_id, alias_id)
        return _read_source(ctx, config, source_id)

    return await _changed(_revoke)


@router.patch("/sources/{source_id}")
async def api_update_source(
    source_id: RowId,
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Change the settings the body names: category, interval, grouping, what is
    left out or held, and the ``name`` of an address."""
    try:
        body = await _json_object(request)
        given: dict[str, Any] = _source_settings(body)
        if "name" in body:
            given["name"] = _text(body, "name")
    except sources.SourceError as e:
        return _refused_source_change(e)
    changed = await _change_source(ctx, config, lambda conn: sources.update_source(
        conn, source_id, **given, **_named_category(conn, body),
    ).id)
    if "name" in given and not isinstance(changed, JSONResponse):
        try:
            await asyncio.to_thread(
                alias_mail.rename_addresses, config, ctx.user_id, source_id)
        except (LookupError, UserNotFoundError) as e:
            return _refused_source_change(e)
    return changed


@router.delete("/sources/{source_id}")
async def api_delete_source(
    source_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Remove a source with its feeds and their entries. What was read from Gmail or
    a mail account is still there. An address is turned off first, and for good:
    its mail has no source to go to."""

    def _delete() -> None:
        with feeds_db.connect(ctx.db_path) as conn:
            source = sources.get_source(conn, source_id)
            if source is None:
                raise LookupError
            if source.provider != "alias":
                sources.delete_source(conn, source_id)
                conn.commit()
                return
        alias_mail.delete_source(config, ctx.user_id, source_id)

    try:
        await asyncio.to_thread(_delete)
    except (LookupError, UserNotFoundError) as e:
        return _refused_source_change(e)
    return {"status": "ok"}


@router.post("/sources/{source_id}/refresh")
async def api_refresh_source(
    source_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Have the next scheduled run read this source."""

    def _due(conn: sqlite3.Connection) -> int:
        sources.make_due(conn, source_id, release_claim=False)
        return source_id

    return await _change_source(ctx, config, _due, status="queued")


@router.patch("/sources/{source_id}/feeds/{mail_feed_id}")
async def api_update_mail_feed(
    source_id: RowId,
    mail_feed_id: RowId,
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Change a mail feed's title or category, whichever the body names."""
    try:
        body = await _json_object(request)
        given = {"title": _text(body, "title")} if "title" in body else {}
    except sources.SourceError as e:
        return _refused_source_change(e)
    return await _change_mail_feed(
        ctx, config, source_id, mail_feed_id,
        lambda conn: sources.update_mail_feed(
            conn, mail_feed_id, **given, **_named_category(conn, body),
        ),
    )


@router.post("/sources/{source_id}/feeds/{mail_feed_id}/remove")
async def api_remove_mail_feed(
    source_id: RowId,
    mail_feed_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    return await _change_mail_feed(
        ctx, config, source_id, mail_feed_id,
        lambda conn: sources.remove_mail_feed(
            conn, mail_feed_id, now=datetime.now(timezone.utc),
        ),
    )


@router.post("/sources/{source_id}/feeds/{mail_feed_id}/restore")
async def api_restore_mail_feed(
    source_id: RowId,
    mail_feed_id: RowId,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    return await _change_mail_feed(
        ctx, config, source_id, mail_feed_id,
        lambda conn: sources.restore_mail_feed(conn, mail_feed_id),
    )


@router.post("/sources/{source_id}/feeds/{mail_feed_id}/merge")
async def api_merge_mail_feed(
    source_id: RowId,
    mail_feed_id: RowId,
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Move the mail feed into the feed of ``into``, another one of this source."""
    try:
        into = (await _json_object(request)).get("into")
        if isinstance(into, bool) or not isinstance(into, int):
            raise sources.SourceError("into must be the id of another feed of this source.")
    except sources.SourceError as e:
        return _refused_source_change(e)
    if not 0 < into <= _MAX_ID:
        return _refused_source_change(LookupError())
    return await _change_mail_feed(
        ctx, config, source_id, mail_feed_id,
        lambda conn: sources.merge_mail_feed(conn, mail_feed_id, into=into),
    )


@router.post("/sources/{source_id}/feeds/{mail_feed_id}/split")
async def api_split_mail_feed(
    source_id: RowId,
    mail_feed_id: RowId,
    request: Request,
    _csrf: None = Depends(verify_origin),
    ctx: FeedsContext = Depends(get_user_context),
    config=Depends(request_config),
):
    """Send later mail that contains ``match_text`` to a new feed, ``title``."""
    try:
        body = await _json_object(request)
        match_text, title = _text(body, "match_text"), _text(body, "title")
    except sources.SourceError as e:
        return _refused_source_change(e)
    return await _change_mail_feed(
        ctx, config, source_id, mail_feed_id,
        lambda conn: sources.split_mail_feed(
            conn, mail_feed_id, match_text=match_text, title=title,
        ),
    )


# ---------------------------------------------------------------------------
# Helpers — config validation + DB sync (parallel to cli._sync_config_to_db)
# ---------------------------------------------------------------------------


def _validate_feeds_config(cfg: dict) -> str | None:
    """Return an error string if ``cfg`` is malformed; ``None`` if OK."""
    if "feeds" in cfg and not isinstance(cfg["feeds"], list):
        return "feeds must be a list"
    if "categories" in cfg and not isinstance(cfg["categories"], list):
        return "categories must be a list"
    for f in cfg.get("feeds") or []:
        if not isinstance(f, dict):
            return "each feed must be an object"
        raw_url = str(f.get("url") or "").strip()
        if not raw_url:
            return "every feed needs a non-empty url"
        if is_source_url(raw_url) or is_mail_feed_url(raw_url):
            return (
                "A label, an address or a folder is added on the Mail card, "
                "not as a subscription."
            )
        # A provider identifier that normalizes away — `arena:`, `arena:/` —
        # is refused here rather than skipped in the apply loop (ISSUE-432).
        # The save is wholesale-replace, so a skipped feed is also a *deleted*
        # feed: mistyping the URL of a subscription already on file would drop
        # it and its entries on a 200.
        if not normalize_feed_url(raw_url):
            return f"unusable feed url: {raw_url[:120]}"
    for c in cfg.get("categories") or []:
        if not isinstance(c, dict):
            return "each category must be an object"
        if not str(c.get("slug") or "").strip():
            return "every category needs a non-empty slug"
    raw_settings = cfg.get("settings")
    # Checked before the truthiness gate below, because a *falsy* non-dict —
    # `[]`, `0`, `""`, `false` — otherwise collapses to `{}` and skips
    # validation entirely, and `_apply_config_to_db` reads the payload the same
    # way and clears every stored setting on a 200. That silently turns an
    # `entry_retention_days` of 0 ("never prune") back into the 90-day default,
    # which is deletion switched on. `null` still means absent, as it did.
    if raw_settings is not None and not isinstance(raw_settings, dict):
        return "settings must be an object"
    settings = raw_settings or {}
    if settings:
        interval = settings.get("default_poll_interval_minutes")
        if interval is not None and not isinstance(interval, int):
            return "settings.default_poll_interval_minutes must be int"
        for key in (
            "image_dedupe_window_days",
            "entry_retention_days",
            "max_entries_per_feed",
        ):
            err = _non_negative_int(settings, key)
            if err:
                return err
    return None


# A thousand years of days, and far more entries than any feed holds. The
# ceiling is about what the code can express rather than what a user might
# want: above roughly 739,000 the age cutoff `now - timedelta(days=N)`
# overflows `datetime`, and a maximum at or above 2**63 cannot be bound as a
# SQLite integer. Either raises out of `prune_feeds` on *every* run, so the
# daily `_module.feeds.prune` job fails until it auto-disables after five
# consecutive failures — retention then stops for that user, permanently, with
# nothing on any surface saying why. Anyone wanting more than this means "no
# limit", which is what 0 already says.
MAX_RETENTION_SETTING = 365_000


def _non_negative_int(settings: dict, key: str) -> str | None:
    """Validate one optional non-negative integer setting.

    ``bool`` is an ``int`` subclass, so it is rejected explicitly: a stray
    ``true`` would otherwise be stored as ``1`` — a one-day retention window,
    or a one-entry-per-feed maximum, either of which deletes almost everything
    on the next prune. ``0`` is a real value on all three settings and is
    accepted.
    """
    value = settings.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        return f"settings.{key} must be int"
    if value < 0:
        return f"settings.{key} must be >= 0"
    if value > MAX_RETENTION_SETTING:
        return f"settings.{key} must be <= {MAX_RETENTION_SETTING}"
    return None


def _optional_count(settings: dict, key: str) -> int | None:
    """Read one optional count. Absent or blank clears it; ``0`` is a value.

    Clearing the stored row *is* how a setting returns to its constant, so the
    blank and unparseable branches below must never be reached by a value the
    user meant as a number. They are not: `_validate_feeds_config` answers 400
    to a blank string and to every non-int before this runs, which leaves only
    absent and `null` arriving here from the route. The branches stay for a
    direct caller, which has no validator in front of it.
    """
    raw = settings.get(key)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _config_payload_from_db(
    cats,
    feeds,
    default_interval,
    image_dedupe_window=None,
    *,
    entry_retention_days=None,
    max_entries_per_feed=None,
) -> dict:
    """Project DB rows to the wire shape the settings page expects."""
    cat_by_id = {c.id: c for c in cats}
    settings: dict = {}
    if default_interval is not None:
        settings["default_poll_interval_minutes"] = default_interval
    if image_dedupe_window is not None:
        settings["image_dedupe_window_days"] = image_dedupe_window
    # Omitted when unset, so the page shows its placeholder default rather
    # than a number the user never chose.
    if entry_retention_days is not None:
        settings["entry_retention_days"] = entry_retention_days
    if max_entries_per_feed is not None:
        settings["max_entries_per_feed"] = max_entries_per_feed
    feed_payload: list[dict] = []
    for f in feeds:
        entry: dict = {"url": f.url}
        if f.title:
            entry["title"] = f.title
        site_url = safe_http_url(f.site_url)
        if site_url:
            entry["site_url"] = site_url
        if f.category_id and f.category_id in cat_by_id:
            entry["category"] = cat_by_id[f.category_id].slug
        if f.poll_interval_minutes != default_poll_interval_for(f.source_type):
            entry["poll_interval_minutes"] = f.poll_interval_minutes
        feed_payload.append(entry)
    return {
        "settings": settings,
        "categories": [{"slug": c.slug, "title": c.title} for c in cats],
        "feeds": feed_payload,
    }


class ConfigChangedError(Exception):
    """The stored list is not the one the page read."""


def _config_revision(conn: sqlite3.Connection) -> str:
    """What the settings page read, for its save to be compared with.

    Covers every value the save replaces, but not an RSS feed's title or site:
    a poll fills an empty title and follows the feed's site, so counting them
    would refuse a save because a poll ran. A title changed elsewhere since
    the page was read is therefore written back as the page has it. Nor does
    it cover a source's feeds, which appear by themselves and are not saved.
    """
    feeds = conn.execute(
        """
        SELECT f.url, c.slug, f.poll_interval_minutes,
               CASE WHEN f.source_type = 'rss' THEN NULL ELSE f.title END,
               CASE WHEN f.source_type = 'rss' THEN NULL ELSE f.site_url END
        FROM feeds f LEFT JOIN feed_categories c ON c.id = f.category_id
        WHERE f.source_id IS NULL
        ORDER BY f.url
        """
    ).fetchall()
    categories = conn.execute(
        "SELECT slug, title FROM feed_categories ORDER BY slug"
    ).fetchall()
    state = [
        [tuple(row) for row in feeds],
        [tuple(row) for row in categories],
        feeds_db.get_default_poll_interval(conn),
        feeds_db.get_image_dedupe_window_days(conn),
        feeds_db.get_entry_retention_days(conn),
        feeds_db.get_max_entries_per_feed(conn),
    ]
    return hashlib.sha256(json.dumps(state).encode("utf-8")).hexdigest()


def _apply_config_to_db(
    ctx: FeedsContext, payload: dict, expected_revision: str,
) -> tuple[dict, str]:
    """Replace the user's feeds + categories with ``payload``.

    Returns the summary and the revision of what was stored. Raises
    :class:`ConfigChangedError`, with nothing written, when the stored list is
    not the one ``expected_revision`` names.

    Wholesale-replace semantics: feeds and categories that disappeared
    from the payload are removed from the DB. Without this, a feed
    deleted in the UI would keep showing in the sidebar because its row
    never went away.
    """
    cats_added = 0
    feeds_added = 0
    feeds_updated = 0
    feeds_removed = 0
    categories_removed = 0

    with feeds_db.connect(ctx.db_path) as conn:
        # The lock before the check, so no other writer can add a feed between
        # the comparison and the delete sweep below.
        conn.execute("BEGIN IMMEDIATE")
        if _config_revision(conn) != expected_revision:
            raise ConfigChangedError

        settings_payload = payload.get("settings") or {}
        # Read before anything is written: the comparison below is between the
        # maximum the feeds were last polled under and the one they will be
        # polled under next.
        old_max_entries = resolve_max_entries_per_feed(conn)

        slug_to_id: dict[str, int] = {}
        payload_slugs: set[str] = set()
        for c in payload.get("categories") or []:
            slug = str(c.get("slug") or "").strip()
            if not slug:
                continue
            raw_title = str(c.get("title") or "").strip()
            payload_slugs.add(slug)
            existing = feeds_db.get_category_by_slug(conn, slug)
            # This payload is the settings page's whole document, so it is
            # authoritative about the title where it carries the key at all —
            # including when the user cleared the field. `ensure_category` is
            # for the callers that only know a slug (the CLI's `--category`, an
            # OPML import with no title) and deliberately does not stomp a
            # title set elsewhere; taking that branch on a blank value made
            # clearing a title in the table a silent no-op, which read as the
            # save having been lost. A cleared title resets to the slug rather
            # than storing empty: the column is NOT NULL and the reader's
            # sidebar files a falsy title under "uncategorized".
            if raw_title:
                cat_id = feeds_db.upsert_category(conn, slug, raw_title)
            elif "title" in c:
                cat_id = feeds_db.upsert_category(conn, slug, slug)
            else:
                cat_id = feeds_db.ensure_category(conn, slug)
            slug_to_id[slug] = cat_id
            if existing is None:
                cats_added += 1

        explicit_default_raw = (payload.get("settings") or {}).get(
            "default_poll_interval_minutes"
        )
        try:
            explicit_default = (
                int(explicit_default_raw) if explicit_default_raw else None
            )
        except (TypeError, ValueError):
            explicit_default = None
        feeds_db.set_default_poll_interval(conn, explicit_default)

        # 0 is meaningful here ("never suppress"), so only an absent/blank
        # value clears the setting back to the default window.
        feeds_db.set_image_dedupe_window_days(
            conn, _optional_count(settings_payload, "image_dedupe_window_days"),
        )

        # Same rule for both retention settings: an absent key clears the
        # stored row back to the constant, and 0 is stored as "off".
        feeds_db.set_entry_retention_days(
            conn, _optional_count(settings_payload, "entry_retention_days"),
        )
        feeds_db.set_max_entries_per_feed(
            conn, _optional_count(settings_payload, "max_entries_per_feed"),
        )
        max_entries_changed = (
            resolve_max_entries_per_feed(conn) != old_max_entries
        )

        # The page renders each feed's *stored* URL and PUTs it back, so a row
        # added before ISSUE-432 arrives here spelled the old way. Canonicalize
        # it and this handler would upsert a second row and then delete the
        # original — with its entries, stars and read state, by cascade — on a
        # 200, and change the feed id every bookmark and `--id` refers to.
        # Writing to the spelling already on file is what keeps the row.
        variants = feeds_db.stored_url_variants(conn)

        payload_urls: set[str] = set()
        for f in payload.get("feeds") or []:
            # Canonical form before the existence check and before the delete
            # sweep below, so the two agree on what a feed's URL is
            # (ISSUE-432).
            url = normalize_feed_url(f.get("url"))
            if not url:
                continue
            url = variants.get(url, url)
            payload_urls.add(url)
            cat_slug = f.get("category")
            cat_id = slug_to_id.get(cat_slug) if cat_slug else None
            if cat_slug and cat_id is None:
                existing_cat = feeds_db.get_category_by_slug(conn, cat_slug)
                cat_id = feeds_db.ensure_category(conn, cat_slug)
                slug_to_id[cat_slug] = cat_id
                payload_slugs.add(cat_slug)
                if existing_cat is None:
                    cats_added += 1
            source_type = detect_source_type(url)
            per_feed = f.get("poll_interval_minutes")
            if per_feed:
                interval = int(per_feed)
            elif explicit_default is not None:
                interval = explicit_default
            else:
                interval = default_poll_interval_for(source_type)
            existing = feeds_db.get_feed_by_url(conn, url)
            title = feeds_db.given_title(f.get("title"), url)
            # Only where the key is there. A page read before the first poll
            # has none, and must not drop the title that poll stored.
            if "title" in f and title is None and existing and existing.title:
                feeds_db.clear_feed_title(conn, existing.id)
            feeds_db.upsert_feed(
                conn,
                url=url,
                title=title,
                site_url=f.get("site_url"),
                source_type=source_type,
                category_id=cat_id,
                poll_interval_minutes=interval,
            )
            if existing is None:
                feeds_added += 1
            else:
                feeds_updated += 1

        for feed in feeds_db.list_subscriptions(conn):
            if feed.url not in payload_urls:
                feeds_db.delete_feed(conn, feed.url)
                feeds_removed += 1

        for cat in feeds_db.list_categories(conn):
            if cat.slug not in payload_slugs:
                feeds_db.delete_category(conn, cat.slug)
                categories_removed += 1

        if max_entries_changed:
            # A new maximum only takes effect through a response carrying
            # items, and a conditional request answered 304 carries none — so
            # a raised maximum would sit unused until the feed happened to
            # publish. Clearing the validators with the schedule makes the
            # next poll fetch a full body once, which is what lets admission
            # fill the new budget. The age window needs no such reset: it
            # deletes on a stored clock and inserts nothing.
            #
            # The validators go on every feed, because clearing them costs a
            # throttled feed nothing: it only decides what the *next* request
            # asks for, whenever that turns out to be.
            #
            # The schedule does not. `next_poll_at` on a throttled or erroring
            # feed is a standoff that ISSUE-347 put there, and that issue's
            # stated invariant is that a 429 never schedules sooner than a
            # success would. A settings save is user-triggered and repeatable,
            # so clearing it there hands the user a way to stampede a host that
            # has just turned us away, one save at a time. Those feeds keep
            # their backoff and pick the new budget up at their own next poll,
            # which is late rather than wrong.
            #
            # `_migrate_v7_to_v8` clears the schedule unconditionally and is
            # right to: it runs once per upgrade, not once per click.
            conn.execute("UPDATE feeds SET etag = NULL, last_modified = NULL")
            conn.execute(
                "UPDATE feeds SET next_poll_at = NULL "
                "WHERE last_throttled_at IS NULL AND error_count = 0"
            )

        new_revision = _config_revision(conn)
        conn.commit()

    summary = {
        "categories_added": cats_added,
        "categories_removed": categories_removed,
        "feeds_added": feeds_added,
        "feeds_updated": feeds_updated,
        "feeds_removed": feeds_removed,
    }
    return summary, new_revision
