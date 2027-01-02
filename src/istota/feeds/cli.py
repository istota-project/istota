"""Click CLI for the native feeds module.

Operates against a single resolved :class:`FeedsContext`. The skill facade
builds the context up front (via :func:`istota.feeds.resolve_for_user`) and
injects it through ``CliRunner.invoke(obj=...)``; standalone invocation
falls back to ``synthesize_feeds_context`` rooted at ``$FEEDS_WORKSPACE``
or the current working directory.

Output is JSON on stdout, with ``status: ok | error``.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

import click

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds._migrate import ensure_initialised
from istota.feeds.models import (
    SOURCE_GROUPINGS,
    default_poll_interval_for,
    FeedsContext,
    detect_source_type,
    http_image_url,
    is_mail_feed_url,
    is_source_url,
    normalize_feed_url,
)
from istota.feeds.workspace import synthesize_feeds_context
from istota.lib.sqlite_util import connect_read_only
from istota.lib.web_url import safe_http_url

logger = logging.getLogger("istota.feeds.cli")


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------


def _output(result) -> None:
    click.echo(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    if isinstance(result, dict) and result.get("status") == "error":
        sys.exit(1)


def _ok(**kwargs) -> dict:
    return {"status": "ok", **kwargs}


def _err(message: str, **kwargs) -> dict:
    return {"status": "error", "error": message, **kwargs}


# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------


pass_ctx = click.make_pass_decorator(FeedsContext, ensure=False)


def _resolve_default_context(user_id: str | None) -> FeedsContext:
    """Build a FeedsContext for standalone CLI use (no skill-side injection)."""
    user_id = user_id or os.environ.get("FEEDS_USER", "") or "default"
    workspace = Path(os.environ.get("FEEDS_WORKSPACE", "")) or Path.cwd()
    if not workspace.is_absolute():
        workspace = workspace.resolve()
    tumblr_key = os.environ.get("TUMBLR_API_KEY", "")
    return synthesize_feeds_context(
        user_id, workspace, tumblr_api_key=tumblr_key,
    )


@click.group()
@click.option("--user", "-u", "user_key", help="User key (defaults to $FEEDS_USER)")
@click.pass_context
def cli(ctx: click.Context, user_key: str | None) -> None:
    """Native feeds — subscriptions, polling, OPML."""
    if isinstance(ctx.obj, FeedsContext):
        ensure_initialised(ctx.obj)
        return
    fctx = _resolve_default_context(user_key)
    ctx.obj = fctx
    ensure_initialised(fctx)


# ---------------------------------------------------------------------------
# Interval resolution
# ---------------------------------------------------------------------------


def _resolve_interval(
    conn, source_type: str, override: int | None,
) -> int:
    """Per-feed override > user-set default > per-source-type default."""
    if override is not None:
        return int(override)
    user_default = feeds_db.get_default_poll_interval(conn)
    if user_default is not None:
        return user_default
    return default_poll_interval_for(source_type)


# ---------------------------------------------------------------------------
# list / categories / entries
# ---------------------------------------------------------------------------


def _category_fields(cats: dict, category_id: int | None) -> dict:
    cat = cats.get(category_id)
    return {
        "category": cat.title if cat else None,
        "category_slug": cat.slug if cat else None,
    }


@cli.command("list")
@pass_ctx
def cmd_list(ctx: FeedsContext) -> None:
    """List subscribed feeds and Gmail labels.

    A mail feed carries ``source``, the label it came from. Whether it
    is being read, and any error, is on that label under ``sources``.
    """
    with feeds_db.connect(ctx.db_path) as conn:
        cats = {c.id: c for c in feeds_db.list_categories(conn)}
        feeds = feeds_db.list_feeds(conn)
        labels = sources.list_sources(conn)
    label_urls = {s.id: s.url for s in labels}
    rows = [
        {
            "id": f.id,
            "url": f.url,
            "title": f.title,
            "site_url": safe_http_url(f.site_url),
            "source_type": f.source_type,
            **_category_fields(cats, f.category_id),
            "poll_interval_minutes": f.poll_interval_minutes,
            "last_fetched_at": f.last_fetched_at,
            "last_error": f.last_error,
            "error_count": f.error_count,
            "next_poll_at": f.next_poll_at,
            **({"source": label_urls[f.source_id]} if f.source_id is not None else {}),
        }
        for f in feeds
    ]
    source_rows = [
        {
            "id": s.id,
            "url": s.url,
            "label": s.label_name,
            **_category_fields(cats, s.category_id),
            "poll_interval_minutes": s.poll_interval_minutes,
            "last_read_at": s.last_read_at,
            "last_error": s.last_error,
            "last_error_reason": s.last_error_reason,
            "error_count": s.error_count,
            "next_poll_at": s.next_poll_at,
            "skipped_transactional": s.skipped_transactional,
            "skipped_auth": s.skipped_auth,
            "skipped_unreadable": s.skipped_unreadable,
        }
        for s in labels
    ]
    _output({"status": "ok", "count": len(rows), "feeds": rows, "sources": source_rows})


@cli.command("categories")
@pass_ctx
def cmd_categories(ctx: FeedsContext) -> None:
    """List categories."""
    with feeds_db.connect(ctx.db_path) as conn:
        cats = feeds_db.list_categories(conn)
    rows = [{"id": c.id, "slug": c.slug, "title": c.title} for c in cats]
    _output({"status": "ok", "count": len(rows), "categories": rows})


@cli.command("entries")
@click.option("--status", type=click.Choice(["unread", "read", "removed"]), help="Filter by status")
@click.option("--feed-id", type=int, help="Filter by feed id")
@click.option("--category-id", type=int, help="Filter by category id")
@click.option("--category", help="Filter by category slug")
@click.option("--limit", type=int, default=25, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--before", type=int, help="Only entries with published_at < this Unix ts")
@click.option("--after-value", help="Page from this entry: its published_at, or fetched_at for --order created_at")
@click.option("--after-id", type=int, help="Page from this entry: its id (with --after-value)")
@click.option("--order", type=click.Choice(["published_at", "created_at", "id"]), default="published_at", show_default=True)
@click.option("--direction", type=click.Choice(["asc", "desc"]), default="desc", show_default=True)
@pass_ctx
def cmd_entries(
    ctx: FeedsContext, status, feed_id, category_id, category, limit, offset,
    before, after_value, after_id, order, direction,
) -> None:
    """List entries with the same filter knobs as the HTTP API.

    ``--after-value`` and ``--after-id`` page from the last entry shown. Paging
    by ``--before``, a whole second, stops at a run of more than ``--limit``
    entries sharing one second, which one poll stamps on everything it
    stores (ISSUE-1108).
    """
    if (after_value is None) != (after_id is None):
        raise click.UsageError("--after-value and --after-id go together")
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        if category and category_id is None:
            cat = feeds_db.get_category_by_slug(conn, category)
            if cat is not None:
                category_id = cat.id
        entries = feeds_db.list_entries(
            conn,
            limit=limit,
            offset=offset,
            status=status,
            feed_id=feed_id,
            category_id=category_id,
            before_published_ts=before,
            order=order,
            direction=direction,
            after_value=after_value,
            after_id=after_id,
        )
        total = feeds_db.count_entries(
            conn, status=status, feed_id=feed_id, category_id=category_id,
        )

    rows = [
        {
            "id": e.id,
            "feed_id": e.feed_id,
            "guid": e.guid,
            "title": e.title,
            "url": safe_http_url(e.url),
            "author": e.author,
            "image_urls": [
                url for url in map(http_image_url, e.image_urls or []) if url
            ],
            # An mp4 attachment used to appear here as an image_url. Naming it
            # for what it is keeps the model's view of an entry honest, and it
            # is the only place a video shows at all now (ISSUE-356).
            "media_url": safe_http_url(e.media_url),
            "media_type": e.media_type if safe_http_url(e.media_url) else None,
            "published_at": e.published_at,
            "fetched_at": e.fetched_at,
            "status": e.status,
            "starred": e.starred,
            "starred_at": e.starred_at,
        }
        for e in entries
    ]
    _output({"status": "ok", "total": total, "count": len(rows), "entries": rows})


# ---------------------------------------------------------------------------
# starring + bulk mark-read
# ---------------------------------------------------------------------------


def _parse_id_list(raw: str) -> list[int]:
    """Turn ``"1,2,3"`` into ``[1, 2, 3]``. Raises on non-integer tokens."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return [int(p) for p in parts]


@cli.command("star")
@click.option("--id", "entry_id", type=int, help="Single entry id to star")
@click.option("--ids", help="Comma-separated entry ids (alternative to --id)")
@click.option("--unstar", is_flag=True, help="Unstar instead of star")
@pass_ctx
def cmd_star(ctx: FeedsContext, entry_id, ids, unstar) -> None:
    """Toggle the star flag on one or more entries."""
    feeds_db.init_db(ctx.db_path)
    entry_ids: list[int] = []
    if entry_id:
        entry_ids.append(entry_id)
    if ids:
        try:
            entry_ids.extend(_parse_id_list(ids))
        except ValueError:
            _output(_err("--ids must be a comma-separated list of integers"))
            return
    if not entry_ids:
        _output(_err("specify --id or --ids"))
        return

    with feeds_db.connect(ctx.db_path) as conn:
        n = feeds_db.update_entry_starred(conn, entry_ids, not unstar)
        conn.commit()
    _output(_ok(updated=n, starred=not unstar, ids=entry_ids))


@cli.command("starred")
@click.option("--limit", type=int, default=25, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--feed-id", type=int, help="Filter by feed id")
@click.option("--category-id", type=int, help="Filter by category id")
@click.option("--category", help="Filter by category slug")
@click.option(
    "--order",
    type=click.Choice(["starred_at", "published_at", "created_at", "id"]),
    default="starred_at", show_default=True,
)
@click.option("--direction", type=click.Choice(["asc", "desc"]), default="desc",
              show_default=True)
@pass_ctx
def cmd_starred(
    ctx: FeedsContext, limit, offset, feed_id, category_id, category,
    order, direction,
) -> None:
    """List starred entries (independent of read/unread/removed status)."""
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        if category and category_id is None:
            cat = feeds_db.get_category_by_slug(conn, category)
            if cat is not None:
                category_id = cat.id
        entries = feeds_db.list_entries(
            conn,
            limit=limit, offset=offset,
            feed_id=feed_id, category_id=category_id,
            starred=True, order=order, direction=direction,
        )
        total = feeds_db.count_entries(
            conn, feed_id=feed_id, category_id=category_id, starred=True,
        )
    rows = [
        {
            "id": e.id,
            "feed_id": e.feed_id,
            "title": e.title,
            "url": safe_http_url(e.url),
            "published_at": e.published_at,
            "starred_at": e.starred_at,
            "status": e.status,
        }
        for e in entries
    ]
    _output({"status": "ok", "total": total, "count": len(rows), "entries": rows})


@cli.command("mark-read")
@click.option("--all", "mark_all", is_flag=True, help="Mark every unread entry read")
@click.option("--feed", "feed_id", type=int, help="Limit to one feed id")
@click.option("--category", "category_slug", help="Limit to a category slug")
@click.option("--category-id", type=int, help="Limit to a category id")
@click.option("--before-id", type=int,
              help="Cap to entries with id <= before-id (stable mark-visible)")
@pass_ctx
def cmd_mark_read(
    ctx: FeedsContext, mark_all, feed_id, category_slug, category_id, before_id,
) -> None:
    """Bulk mark unread entries as read by scope."""
    feeds_db.init_db(ctx.db_path)
    selected = sum(1 for x in (mark_all, feed_id, category_slug, category_id) if x)
    if selected == 0:
        _output(_err("specify --all, --feed, --category, or --category-id"))
        return
    if selected > 1:
        _output(_err("--all / --feed / --category / --category-id are mutually exclusive"))
        return

    with feeds_db.connect(ctx.db_path) as conn:
        if mark_all:
            scope = "all"
            scope_id = None
        elif feed_id:
            scope = "feed"
            scope_id = feed_id
        else:
            scope = "category"
            if category_id:
                scope_id = category_id
            else:
                cat = feeds_db.get_category_by_slug(conn, category_slug)
                if cat is None:
                    _output(_err(f"unknown category slug: {category_slug}"))
                    return
                scope_id = cat.id
        n = feeds_db.mark_as_read(
            conn, scope=scope, scope_id=scope_id, before_id=before_id,
        )
        conn.commit()
    _output(_ok(updated=n, scope=scope, scope_id=scope_id, before_id=before_id))


# ---------------------------------------------------------------------------
# add / remove
# ---------------------------------------------------------------------------


@cli.command("add")
@click.option("--url", required=True, help="Feed URL, tumblr:/arena: identifier or gmail:<label>")
@click.option("--title", help="Display title (not for a Gmail label)")
@click.option("--category", help="Category slug (creates if missing)")
@click.option("--poll-interval-minutes", type=int, help="Override per-feed poll interval")
@click.option(
    "--group-by", type=click.Choice(SOURCE_GROUPINGS),
    help="For a Gmail label: a feed for each sender (default), or one for the label",
)
@pass_ctx
def cmd_add(ctx: FeedsContext, url, title, category, poll_interval_minutes, group_by) -> None:
    """Subscribe to a feed, or have the mail under a Gmail label made into feeds."""
    if is_mail_feed_url(url):
        _output(_err(
            "A mail feed is made from its Gmail label. Add that, as gmail:<label>."
        ))
        return
    if is_source_url(url):
        _add_gmail_label(ctx, url, title, category, poll_interval_minutes, group_by)
        return
    if group_by:
        _output(_err("--group-by is for a Gmail label."))
        return

    # Canonicalize before anything looks at it, including the existence check:
    # `arena:/x` and `arena:x` are one channel, and storing both is two rows
    # polling the same API path (ISSUE-432).
    normalized = normalize_feed_url(url)
    if not normalized:
        _output(_err(f"unusable feed url: {url!r}"))
        return
    url = normalized

    with feeds_db.connect(ctx.db_path) as conn:
        # A row added before ISSUE-432 is stored under whatever was typed, so
        # the canonical form misses it and the insert below would make a second
        # subscription to the same channel — both of which now fetch, since
        # `provider_identifier` normalizes on the way to the request.
        url = feeds_db.stored_url_variants(conn).get(url, url)
        existing = feeds_db.get_feed_by_url(conn, url)
        if existing is not None:
            _output(_err(f"feed already exists: {url}"))
            return

        title = feeds_db.given_title(title, url)
        cat_id = feeds_db.ensure_category(conn, category) if category else None
        source_type = detect_source_type(url)
        interval = _resolve_interval(conn, source_type, poll_interval_minutes)
        feeds_db.upsert_feed(
            conn,
            url=url,
            title=title,
            site_url=None,
            source_type=source_type,
            category_id=cat_id,
            poll_interval_minutes=interval,
        )
        conn.commit()

    feed_payload: dict = {"url": url}
    if title:
        feed_payload["title"] = title
    if category:
        feed_payload["category"] = category
    if poll_interval_minutes is not None:
        feed_payload["poll_interval_minutes"] = poll_interval_minutes
    _output(_ok(feed=feed_payload))


def _add_gmail_label(
    ctx: FeedsContext, url, title, category, poll_interval_minutes, group_by,
) -> None:
    if title:
        _output(_err("A Gmail label takes no title: its feeds are named by their mail."))
        return
    given = {}
    if poll_interval_minutes is not None:
        given["poll_interval_minutes"] = poll_interval_minutes
    if group_by:
        given["group_by"] = group_by
    with feeds_db.connect(ctx.db_path) as conn:
        cat_id = feeds_db.ensure_category(conn, category) if category else None
        try:
            source = sources.add_source(conn, url, category_id=cat_id, **given)
        except ValueError as e:
            _output(_err(str(e)))
            return
        conn.commit()
    _output(_ok(
        source={
            "id": source.id,
            "url": source.url,
            "category": category or None,
            "poll_interval_minutes": source.poll_interval_minutes,
            "group_by": source.group_by,
        },
        message="The label is read by the next scheduled run, within about five "
        "minutes. If it cannot be read, `feeds list` then says why under `sources`.",
    ))


@cli.command("remove")
@click.option("--url", help="Feed URL to unsubscribe, or gmail:<label>")
@click.option("--id", "feed_id", type=int, help="DB feed id")
@pass_ctx
def cmd_remove(ctx: FeedsContext, url, feed_id) -> None:
    """Unsubscribe by URL or DB id.

    A Gmail label goes with all its feeds. A single one of them is
    remembered as removed, so its next mail does not bring it
    back.
    """
    if not url and not feed_id:
        _output(_err("specify --url or --id"))
        return

    with feeds_db.connect(ctx.db_path) as conn:
        if feed_id and not url:
            row = conn.execute(
                "SELECT url FROM feeds WHERE id = ?", (feed_id,),
            ).fetchone()
            if row is None:
                _output(_err(f"no feed with id {feed_id}"))
                return
            url = row["url"]
        elif is_source_url(url):
            source = sources.find_source(conn, url)
            if source is not None:
                feeds_removed = conn.execute(
                    "SELECT COUNT(*) FROM feeds WHERE source_id = ?", (source.id,),
                ).fetchone()[0]
                sources.delete_source(conn, source.id)
                conn.commit()
                _output(_ok(removed_url=source.url, feeds_removed=feeds_removed))
                return

        if feeds_db.get_feed_by_url(conn, url) is None:
            # Three spellings can name one feed and only one of them is stored.
            # A row added since ISSUE-432 holds the canonical form, so the
            # string that was typed to add it no longer matches; a row added
            # before it holds whatever was typed, so the canonical form does
            # not match either. Try the raw string first, so a legacy row stays
            # removable by exactly what `feeds list` shows, then the canonical
            # form, then the stored spelling that canonical form belongs to.
            canonical = normalize_feed_url(url)
            resolved = None
            if canonical and canonical != url:
                if feeds_db.get_feed_by_url(conn, canonical) is not None:
                    resolved = canonical
            if resolved is None and canonical:
                resolved = feeds_db.stored_url_variants(conn).get(canonical)
            if resolved is None:
                _output(_err(f"no feed with url {url}"))
                return
            url = resolved

        feed = feeds_db.get_feed_by_url(conn, url)
        mail_feeds = []
        if feed.source_id is not None:
            mail_feeds = [
                n for n in sources.list_mail_feeds(conn, feed.source_id)
                if n.feed_id == feed.id
            ]
            for mail_feed in mail_feeds:
                sources.remove_mail_feed(conn, mail_feed.id, now=datetime.now(timezone.utc))
        feeds_db.delete_feed(conn, url)
        conn.commit()

    result = _ok(removed_url=url)
    if mail_feeds:
        result["removed_mail_feeds"] = [
            {"id": n.id, "title": n.title} for n in mail_feeds
        ]
    _output(result)


# ---------------------------------------------------------------------------
# mail feeds
# ---------------------------------------------------------------------------


@cli.group("mail-feeds")
def mail_feeds_group() -> None:
    """The feeds made from Gmail labels, by mail feed id."""


@mail_feeds_group.command("list")
@pass_ctx
def cmd_mail_feeds_list(ctx: FeedsContext) -> None:
    """List mail feeds, removed ones too. Merged ones share a feed_id."""
    with feeds_db.connect(ctx.db_path) as conn:
        cats = {c.id: c for c in feeds_db.list_categories(conn)}
        label_urls = {s.id: s.url for s in sources.list_sources(conn)}
        mail_feeds = sources.list_mail_feeds(conn)
    rows = [
        {
            "id": n.id,
            "source": label_urls[n.source_id],
            "title": n.title,
            "identity": n.identity,
            "match_text": n.match_text,
            "feed_id": n.feed_id,
            **_category_fields(cats, n.category_id),
            "last_post_at": n.last_post_at,
            "removed": n.removed,
        }
        for n in mail_feeds
    ]
    _output(_ok(count=len(rows), mail_feeds=rows))


def _change_mail_feed(ctx: FeedsContext, change, mail_feed_id: int, **given) -> None:
    """Make one change of ``sources``, and answer with the feed it leads to."""
    with feeds_db.connect(ctx.db_path) as conn:
        try:
            feed_id = change(conn, mail_feed_id, **given)
        except (LookupError, sources.SourceError) as e:
            _output(_err(str(e)))
            return
        conn.commit()
    _output(_ok(id=mail_feed_id, feed_id=feed_id))


@mail_feeds_group.command("restore")
@click.option("--id", "mail_feed_id", type=int, required=True, help="Mail feed id")
@pass_ctx
def cmd_mail_feeds_restore(ctx: FeedsContext, mail_feed_id) -> None:
    """Give a removed mail feed an empty feed, which its next mail fills."""
    _change_mail_feed(ctx, sources.restore_mail_feed, mail_feed_id)


@mail_feeds_group.command("merge")
@click.option("--id", "mail_feed_id", type=int, required=True, help="Mail feed id")
@click.option("--into", type=int, required=True, help="Id of the mail feed that is kept")
@pass_ctx
def cmd_mail_feeds_merge(ctx: FeedsContext, mail_feed_id, into) -> None:
    """Move a mail feed and its posts into another."""
    _change_mail_feed(ctx, sources.merge_mail_feed, mail_feed_id, into=into)


@mail_feeds_group.command("split")
@click.option("--id", "mail_feed_id", type=int, required=True, help="Mail feed id")
@click.option("--match-text", required=True, help="Text only the mail to split off contains")
@click.option("--title", required=True, help="Title of the new feed")
@pass_ctx
def cmd_mail_feeds_split(ctx: FeedsContext, mail_feed_id, match_text, title) -> None:
    """Send later mail that contains a text to a feed of their own."""
    _change_mail_feed(
        ctx, sources.split_mail_feed, mail_feed_id, match_text=match_text, title=title,
    )


# ---------------------------------------------------------------------------
# refresh / poll / run-scheduled
# ---------------------------------------------------------------------------


@cli.command("refresh")
@click.option("--id", "feed_id", type=int, help="Feed id (omit to mark all due)")
@pass_ctx
def cmd_refresh(ctx: FeedsContext, feed_id) -> None:
    """Mark feeds due for the next poll cycle by clearing ``next_poll_at``.

    The poll claim goes with it. A poll killed mid-run — a skill-task timeout,
    a container restart — leaves a lease behind, and `feeds_due_for_poll`
    excludes a feed under one, so clearing only `next_poll_at` would report
    the feed made due while it stayed unpollable for up to five minutes. This
    is the one command whose whole purpose is "poll this now", so it is also
    the manual release for a lease whose process is gone.

    A mail feed is never polled by itself, so its Gmail label is made
    due in its place.
    """
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        if feed_id:
            cur = conn.execute(
                "UPDATE feeds SET next_poll_at = NULL, poll_claimed_until = NULL "
                "WHERE id = ? AND source_id IS NULL",
                (feed_id,),
            )
            feed = conn.execute(
                "SELECT source_id FROM feeds WHERE id = ? AND source_id IS NOT NULL",
                (feed_id,),
            ).fetchone()
            labels = sources.make_due(conn, feed["source_id"]) if feed else []
        else:
            cur = conn.execute(
                "UPDATE feeds SET next_poll_at = NULL, poll_claimed_until = NULL "
                "WHERE source_id IS NULL"
            )
            labels = sources.make_due(conn)
        conn.commit()
    _output(_ok(reset_count=cur.rowcount + len(labels), sources=[s.url for s in labels]))


def _poll_feeds(ctx: FeedsContext, limit, *, max_run_seconds: float) -> list:
    from istota.feeds.poller import poll_due_feeds

    api_key = ctx.tumblr_api_key or os.environ.get("TUMBLR_API_KEY", "")

    with feeds_db.connect(ctx.db_path) as conn:
        return poll_due_feeds(
            conn, tumblr_api_key=api_key, limit=limit,
            now=datetime.now(timezone.utc), private_hosts=ctx.private_hosts, vpn=ctx.vpn,
            max_run_seconds=max_run_seconds,
        )


def _poll_report(outcomes: list) -> dict:
    summary = []
    new_total = 0
    error_total = 0
    throttled_total = 0
    for feed, result, new_count in outcomes:
        new_total += new_count
        if result.error:
            error_total += 1
        # Counted separately from errors, and reported: a 429 is not a feed
        # failure, but a run that was turned away everywhere is not a clean run
        # either. Without this it was byte-identical to a successful poll that
        # found nothing (ISSUE-347).
        if result.rate_limited:
            throttled_total += 1
        summary.append({
            "feed_id": feed.id,
            "url": feed.url,
            "new_entries": new_count,
            "not_modified": result.not_modified,
            "error": result.error,
            "rate_limited": result.rate_limited,
            "retry_after_seconds": result.retry_after_seconds,
        })

    # Roll up per-source errors to the outer envelope as `partial_error`, which
    # the scheduler stores as the task's result but does not fail. That holds when every polled feed
    # errored too: a run often polls one due feed, so "all failed" usually means
    # one dead feed, and failing the task only bought a retry that found nothing
    # due (ISSUE-604). A dead feed surfaces on the feed itself, through
    # `last_error` and its backoff.
    polled = len(outcomes)
    payload = _ok(
        polled=polled,
        new_entries=new_total,
        errors=error_total,
        throttled=throttled_total,
        feeds=summary,
    )
    # A wholly throttled run is `partial_error` too, never a task failure: like
    # the all-errored case it is usually one due feed, and the 429 already
    # pushed that feed past the retry (ISSUE-621). `partial_error` plus the
    # throttled count is what keeps it from reading as a clean run (ISSUE-347).
    if error_total or (polled and throttled_total == polled):
        payload["status"] = "partial_error"
    return payload


def _framework_conn():
    """Istota's own database, to read, or None when it cannot be opened."""
    path = os.environ.get("ISTOTA_DB_PATH")
    if not path:
        return None
    try:
        conn = connect_read_only(path)
        conn.row_factory = sqlite3.Row
        return conn
    except (sqlite3.Error, OSError) as e:
        logger.warning("feeds: the framework database cannot be opened: %s", type(e).__name__)
        return None


def _source_polls(ctx: FeedsContext) -> list:
    """The kinds of source this run has to read, each as a call given the deadline.

    An address needs nothing from the daemon, so it is read whoever started the
    run. Gmail is, when the daemon gave this run a token or a reason for none,
    and folders are when it gave the accounts' sign-ins. A run it gave neither
    leaves the labels and the folders due: it is not the module's job, and has no
    answer to store on them.
    """
    polls: list = []
    with feeds_db.connect(ctx.db_path) as conn:
        if sources.sources_due_for_poll(conn, provider="alias"):
            polls.append(_poll_addresses)
    if ctx.gmail is not None:
        polls.append(_poll_gmail)
    if ctx.mail_accounts is not None:
        polls.append(_poll_folders)
    return polls


def _poll_addresses(ctx: FeedsContext, *, deadline: float) -> list:
    from istota.feeds.providers.alias import poll_due_alias_sources

    return poll_due_alias_sources(ctx, now=datetime.now(timezone.utc), deadline=deadline)


def _poll_gmail(ctx: FeedsContext, *, deadline: float) -> list:
    from istota.feeds.providers.gmail import poll_due_sources

    framework_conn = _framework_conn() if ctx.gmail.token else None
    try:
        return poll_due_sources(
            ctx, token=ctx.gmail.token, refused=ctx.gmail.refused,
            framework_conn=framework_conn, now=datetime.now(timezone.utc), deadline=deadline,
        )
    finally:
        if framework_conn is not None:
            framework_conn.close()


def _poll_folders(ctx: FeedsContext, *, deadline: float) -> list:
    from istota.feeds.providers.imap import poll_due_imap_sources

    framework_conn = _framework_conn()
    try:
        return poll_due_imap_sources(
            ctx, framework_conn=framework_conn, now=datetime.now(timezone.utc),
            deadline=deadline,
        )
    finally:
        if framework_conn is not None:
            framework_conn.close()


def _add_sources(payload: dict, results: list) -> None:
    """Add the sources to the run's report, by the rules `_poll_report` has for
    feeds. What the user has to put right is not an error."""
    from istota.feeds.account_access import USER_REASONS
    from istota.feeds.gmail_access import ACCESS_REASONS

    theirs = ACCESS_REASONS | USER_REASONS
    failed = [r for r in results if r.reason and r.reason not in theirs]
    throttled = [r for r in results if r.rate_limited]
    payload["sources"] = [
        {
            "source_id": r.source_id, "new_entries": r.new_entries, "reason": r.reason,
            "rate_limited": r.rate_limited, "more": r.more,
        }
        for r in results
    ]
    payload["new_entries"] += sum(r.new_entries for r in results)
    payload["errors"] += len(failed)
    payload["throttled"] += len(throttled)
    if failed or (results and len(throttled) == len(results)):
        payload["status"] = "partial_error"


@cli.command("poll")
@click.option("--limit", type=int, help="Cap how many feeds to poll this run")
@pass_ctx
def cmd_poll(ctx: FeedsContext, limit) -> None:
    """Poll every feed whose ``next_poll_at`` is in the past.

    Not the sources of mail: the scheduled run reads those, and it alone is
    given a token for Gmail.
    """
    from istota.feeds.models import DEFAULT_MAX_RUN_SECONDS

    payload = _poll_report(_poll_feeds(ctx, limit, max_run_seconds=DEFAULT_MAX_RUN_SECONDS))
    with feeds_db.connect(ctx.db_path) as conn:
        labels = sources.list_sources(conn)
    _output({**payload, "sources": [{"url": s.url, "status": "scheduled"} for s in labels]})


@cli.command("run-scheduled")
@click.option("--limit", type=int, help="Cap how many feeds to poll this run")
@pass_ctx
def cmd_run_scheduled(ctx: FeedsContext, limit) -> None:
    """Periodic entry point used by the scheduler module-job.

    Unlike ``poll``, this one caps its burst by default. It runs unattended
    every five minutes, and the two paths that make every feed due at once —
    "Refresh now" in the web UI and an OPML import — both hand it the whole
    subscription list. The due list is ordered oldest-first, so a backlog
    larger than the cap drains over consecutive ticks rather than being
    dropped. ``--limit`` still overrides, in both directions.

    Sources are polled after the feeds, one kind after another
    (:func:`_source_polls`). Neither the feeds nor one kind failing stops the
    rest. They share ``DEFAULT_MAX_RUN_SECONDS``.
    """
    from istota.feeds.models import (
        DEFAULT_MAX_RUN_SECONDS,
        DEFAULT_SCHEDULED_POLL_LIMIT,
        SOURCES_RUN_SECONDS,
    )

    if limit is None:
        limit = DEFAULT_SCHEDULED_POLL_LIMIT
    polls = _source_polls(ctx)
    if not polls:
        payload = _poll_report(_poll_feeds(ctx, limit, max_run_seconds=DEFAULT_MAX_RUN_SECONDS))
        _output({**payload, "sources": []})
        return

    deadline = monotonic() + DEFAULT_MAX_RUN_SECONDS
    outcomes: list = []
    feeds_error = None
    try:
        outcomes = _poll_feeds(
            ctx, limit, max_run_seconds=DEFAULT_MAX_RUN_SECONDS - SOURCES_RUN_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 — raised again once the sources are done
        feeds_error = e

    payload = _poll_report(outcomes)
    results: list = []
    failures = []
    for poll in polls:
        try:
            results += poll(ctx, deadline=deadline)
        except Exception as e:  # noqa: BLE001 — what the others did stands
            # Its text is left out: this run holds a token and somebody's mail.
            logger.warning("feeds: polling the sources failed: %s", type(e).__name__)
            failures.append(type(e).__name__)
    _add_sources(payload, results)
    if failures:
        payload.update(
            status="partial_error", errors=payload["errors"] + len(failures),
            sources_error=", ".join(failures),
        )
    if feeds_error is not None:
        raise feeds_error
    _output(payload)


@cli.command("prune")
@click.option("--dry-run", is_flag=True, help="Report what would go; delete nothing")
@pass_ctx
def cmd_prune(ctx: FeedsContext, dry_run) -> None:
    """Apply the retention policy: age window, per-feed maximum, image cascade."""
    from dataclasses import asdict

    from istota.feeds import retention

    try:
        result = retention.prune_feeds(ctx, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 — the envelope is the contract
        _output(_err(str(exc)))
        return
    _output(_ok(**asdict(result)))


# ---------------------------------------------------------------------------
# OPML
# ---------------------------------------------------------------------------


@cli.command("import-opml")
@click.argument("opml_path", type=click.Path(exists=True, dir_okay=False))
@pass_ctx
def cmd_import_opml(ctx: FeedsContext, opml_path) -> None:
    """Import subscriptions from an OPML file."""
    from istota.feeds.opml import import_opml

    text = Path(opml_path).read_text()
    result = import_opml(ctx, text)
    _output(_ok(
        feeds_added=result.feeds_added,
        feeds_updated=result.feeds_updated,
        feeds_skipped=result.feeds_skipped,
        categories_added=result.categories_added,
        rewritten_bridger_urls=result.rewritten_bridger_urls,
    ))


@cli.command("export-opml")
@click.option("--output", "-o", type=click.Path(dir_okay=False), help="Write to file (default: stdout)")
@pass_ctx
def cmd_export_opml(ctx: FeedsContext, output) -> None:
    """Export subscriptions as OPML 2.0."""
    from istota.feeds.opml import export_opml

    text = export_opml(ctx)
    if output:
        Path(output).write_text(text)
        _output(_ok(path=str(output), bytes=len(text)))
    else:
        # Raw OPML on stdout — caller asked for it; bypass JSON wrapping.
        click.echo(text)


if __name__ == "__main__":
    cli()
