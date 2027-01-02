"""Tests for the legacy ``feeds.toml`` → SQLite importer and the v13 to v15 schema steps."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds._migrate import (
    _DEFAULTS_SENTINEL_KEY,
    _SENTINEL_KEY,
    ensure_initialised,
    migrate_legacy_toml,
    seed_default_opml,
)
from istota.feeds.models import FetchedItem, is_mail_feed_url
from istota.feeds.workspace import synthesize_feeds_context


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.delenv("ISTOTA_FEEDS_SKIP_DEFAULT_SEED", raising=False)
    c = synthesize_feeds_context("alice", tmp_path)
    c.ensure_dirs()
    return c


def _legacy_path(ctx):
    """The primary location the migrator searches first."""
    return ctx.data_dir / "config" / "feeds.toml"


def _write_toml(path, body: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


_SAMPLE = """\
[settings]
default_poll_interval_minutes = 45

[[categories]]
slug = "blogs"
title = "Blogs"

[[feeds]]
url = "https://example.com/feed.xml"
title = "Example"
category = "blogs"

[[feeds]]
url = "tumblr:nemfrog"
poll_interval_minutes = 90
"""


class TestNoSourceFile:
    def test_returns_none_when_no_toml(self, ctx):
        result = migrate_legacy_toml(ctx)
        assert result is None
        # Sentinel must NOT be written when there's nothing to import — a
        # later toml drop-in should still be picked up.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_SENTINEL_KEY,),
            ).fetchone()
            assert row is None


class TestImport:
    def test_imports_categories_and_feeds(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        result = migrate_legacy_toml(ctx)
        assert result is not None
        assert result["categories_added"] == 1
        assert result["feeds_added"] == 2

        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
            slugs = {
                r["slug"] for r in conn.execute("SELECT slug FROM feed_categories")
            }
        assert urls == {"https://example.com/feed.xml", "tumblr:nemfrog"}
        assert slugs == {"blogs"}

    def test_writes_default_interval_to_schema_meta(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        migrate_legacy_toml(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_default_poll_interval(conn) == 45

    def test_per_feed_interval_overrides_default(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        migrate_legacy_toml(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT poll_interval_minutes FROM feeds WHERE url = ?",
                ("tumblr:nemfrog",),
            ).fetchone()
            assert row["poll_interval_minutes"] == 90
            row = conn.execute(
                "SELECT poll_interval_minutes FROM feeds WHERE url = ?",
                ("https://example.com/feed.xml",),
            ).fetchone()
            assert row["poll_interval_minutes"] == 45

    def test_leaves_source_file_in_place(self, ctx):
        # Operators confirm via the log line and rm manually. The migrator
        # never deletes user data.
        _write_toml(_legacy_path(ctx), _SAMPLE)
        migrate_legacy_toml(ctx)
        assert _legacy_path(ctx).exists()

    def test_writes_sentinel(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        migrate_legacy_toml(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?",
                (_SENTINEL_KEY,),
            ).fetchone()
            assert row is not None


def test_a_gmail_address_is_not_a_legacy_subscription(ctx):
    """The file is older than Gmail labels, and a label is no row in `feeds`."""
    _write_toml(_legacy_path(ctx), """
[[feeds]]
url = "gmail:Newsletters"
[[feeds]]
url = "gmail-feed:3"
[[feeds]]
url = "https://example.com/feed.xml"
""")
    assert migrate_legacy_toml(ctx)["feeds_added"] == 1
    with feeds_db.connect(ctx.db_path) as conn:
        assert [f.url for f in feeds_db.list_feeds(conn)] == ["https://example.com/feed.xml"]


class TestIdempotence:
    def test_second_run_is_noop(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        first = migrate_legacy_toml(ctx)
        assert first is not None
        # Recreate the file (simulating a stale operator-saved copy).
        _write_toml(_legacy_path(ctx), _SAMPLE)
        second = migrate_legacy_toml(ctx)
        assert second is None
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
            assert count == 2  # not duplicated

    def test_skips_when_db_already_populated_without_sentinel(self, ctx, caplog):
        """If a user has rows from `feeds add` (no migration ran yet) and
        a stray toml is present, we must NOT overwrite — log a warning and bail.
        """
        feeds_db.init_db(ctx.db_path)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.upsert_feed(
                conn,
                url="https://added-via-cli.test/feed",
                title=None, site_url=None, source_type="rss",
                category_id=None, poll_interval_minutes=30,
            )
            conn.commit()
        _write_toml(_legacy_path(ctx), _SAMPLE)

        with caplog.at_level(logging.WARNING):
            result = migrate_legacy_toml(ctx)
        assert result is None
        assert any(
            "feeds_legacy_toml_present_but_db_populated" in rec.message
            for rec in caplog.records
        )
        # Sentinel NOT written — later cleanup or merge can still re-attempt.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_SENTINEL_KEY,),
            ).fetchone()
            assert row is None

    def test_warns_when_stale_toml_after_successful_import(self, ctx, caplog):
        """After import, an operator may drop a fresh feeds.toml back. The
        sentinel should suppress re-import; we should log so the operator
        notices the file is dead."""
        _write_toml(_legacy_path(ctx), _SAMPLE)
        migrate_legacy_toml(ctx)
        # Operator drops a new file.
        _write_toml(_legacy_path(ctx), _SAMPLE)
        with caplog.at_level(logging.WARNING):
            assert migrate_legacy_toml(ctx) is None
        assert any(
            "feeds_legacy_toml_present_but_already_imported" in rec.message
            for rec in caplog.records
        )


class TestSearchPaths:
    def test_picks_data_config_first(self, ctx, tmp_path):
        # data_dir/config/feeds.toml — the primary location.
        primary = ctx.data_dir / "config" / "feeds.toml"
        _write_toml(primary, _SAMPLE)
        # workspace_root/config/feeds.toml — secondary.
        secondary = tmp_path / "config" / "feeds.toml"
        _write_toml(secondary, "[[feeds]]\nurl = \"https://other/feed\"\n")

        result = migrate_legacy_toml(ctx)
        assert result is not None
        assert result["path"] == str(primary)
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://example.com/feed.xml", "tumblr:nemfrog"}

    def test_falls_back_to_workspace_config(self, ctx, tmp_path):
        # No primary; only the workspace-root fallback.
        secondary = tmp_path / "config" / "feeds.toml"
        _write_toml(
            secondary,
            "[[feeds]]\nurl = \"https://only-here/feed\"\n",
        )
        result = migrate_legacy_toml(ctx)
        assert result is not None
        assert result["path"] == str(secondary)


class TestParseErrors:
    def test_unparseable_toml_does_not_raise(self, ctx, caplog):
        _write_toml(_legacy_path(ctx), "not = valid = toml = ===\n")
        with caplog.at_level(logging.WARNING):
            assert migrate_legacy_toml(ctx) is None
        # No sentinel — a fix-and-retry should succeed later.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?", (_SENTINEL_KEY,),
            ).fetchone()
            assert row is None


class TestEnsureInitialised:
    def test_runs_init_and_migration(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        ensure_initialised(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count == 2

    def test_idempotent(self, ctx):
        _write_toml(_legacy_path(ctx), _SAMPLE)
        ensure_initialised(ctx)
        ensure_initialised(ctx)  # must not crash, must not re-import
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count == 2


_OVERRIDE_OPML = """\
<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>override</title></head>
  <body>
    <outline text="news" title="news">
      <outline type="rss" text="Override Feed"
        xmlUrl="https://override.example.com/feed.xml"
        htmlUrl="https://override.example.com/" />
    </outline>
  </body>
</opml>
"""


class TestSeedDefaultOpml:
    def test_seeds_bundled_defaults_into_empty_db(self, ctx):
        result = seed_default_opml(ctx)
        assert result is not None
        assert result["feeds_added"] >= 1
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count >= 1

    def test_writes_sentinel_on_success(self, ctx):
        seed_default_opml(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = ?",
                (_DEFAULTS_SENTINEL_KEY,),
            ).fetchone()
            assert row is not None

    def test_second_run_is_noop(self, ctx):
        first = seed_default_opml(ctx)
        assert first is not None
        with feeds_db.connect(ctx.db_path) as conn:
            count1 = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        second = seed_default_opml(ctx)
        assert second is None
        with feeds_db.connect(ctx.db_path) as conn:
            count2 = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count1 == count2

    def test_skips_when_db_already_populated(self, ctx):
        feeds_db.init_db(ctx.db_path)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.upsert_feed(
                conn,
                url="https://added-via-cli.test/feed",
                title=None, site_url=None, source_type="rss",
                category_id=None, poll_interval_minutes=30,
            )
            conn.commit()
        result = seed_default_opml(ctx)
        assert result is None
        # Sentinel still written so we don't re-check on every boot.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_DEFAULTS_SENTINEL_KEY,),
            ).fetchone()
            assert row is not None
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        # User's own feed left intact.
        assert urls == {"https://added-via-cli.test/feed"}

    def test_per_user_override_wins_over_bundled(self, ctx):
        override = ctx.data_dir / "config" / "feeds-defaults.opml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_OPML)
        result = seed_default_opml(ctx)
        assert result is not None
        assert result["path"] == str(override)
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}

    def test_workspace_override_beats_bundled(self, ctx, tmp_path):
        # data_dir.parent is the workspace root (synthesize_feeds_context layout).
        override = tmp_path / "config" / "feeds-defaults.opml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_OPML)
        result = seed_default_opml(ctx)
        assert result is not None
        assert result["path"] == str(override)
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}

    def test_data_dir_override_wins_over_workspace_override(self, ctx, tmp_path):
        primary = ctx.data_dir / "config" / "feeds-defaults.opml"
        primary.parent.mkdir(parents=True, exist_ok=True)
        primary.write_text(_OVERRIDE_OPML)
        secondary = tmp_path / "config" / "feeds-defaults.opml"
        secondary.parent.mkdir(parents=True, exist_ok=True)
        secondary.write_text(
            '<?xml version="1.0"?><opml version="2.0"><body>'
            '<outline type="rss" xmlUrl="https://wrong.example.com/feed.xml" />'
            '</body></opml>'
        )
        result = seed_default_opml(ctx)
        assert result is not None
        assert result["path"] == str(primary)
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}


class TestSeedDefaultOpmlFootguns:
    """Behaviour around the lockout cases scully flagged: a parse error
    or a missing bundled file must not write the sentinel — fixing the
    underlying issue should unblock seeding without operator surgery on
    ``schema_meta``."""

    def test_parse_error_does_not_lock_out(self, ctx, caplog):
        # Per-user override wins over bundled, so a malformed override
        # actually exercises the import-error branch.
        override = ctx.data_dir / "config" / "feeds-defaults.opml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text("not valid xml at all <<<>>>")
        with caplog.at_level(logging.WARNING):
            assert seed_default_opml(ctx) is None
        assert any(
            "feeds_default_opml_import_failed" in rec.message
            for rec in caplog.records
        )
        # No sentinel — fixing the override file should let seeding run.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_DEFAULTS_SENTINEL_KEY,),
            ).fetchone()
            assert row is None

        # Replace with a valid override and re-run.
        override.write_text(_OVERRIDE_OPML)
        result = seed_default_opml(ctx)
        assert result is not None
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}

    def test_missing_bundled_does_not_lock_out(self, ctx, monkeypatch):
        # Simulate a build that ships without the bundled OPML and no
        # operator override on disk.
        from istota.feeds import _migrate as mig
        monkeypatch.setattr(mig, "_read_bundled_defaults_opml", lambda: None)

        result = seed_default_opml(ctx)
        assert result is None
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_DEFAULTS_SENTINEL_KEY,),
            ).fetchone()
            assert row is None

        # Operator drops a file later — seeding picks it up.
        override = ctx.data_dir / "config" / "feeds-defaults.opml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_OPML)
        result = seed_default_opml(ctx)
        assert result is not None
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}


class TestSeedDefaultOpmlWorkspaceRoot:
    """Operator overrides at the workspace level must work even when
    ``data_dir`` is overridden to a non-workspace path."""

    def test_explicit_workspace_root_used_when_data_dir_is_remote(
        self, tmp_path, monkeypatch,
    ):
        from istota.feeds.workspace import synthesize_feeds_context

        monkeypatch.delenv("ISTOTA_FEEDS_SKIP_DEFAULT_SEED", raising=False)

        workspace = tmp_path / "workspace"
        remote_data = tmp_path / "remote-data" / "feeds-store"
        workspace.mkdir()
        ctx = synthesize_feeds_context(
            "alice",
            workspace,
            data_dir=remote_data,
            db_path=remote_data / "feeds.db",
        )
        ctx.ensure_dirs()

        override = workspace / "config" / "feeds-defaults.opml"
        override.parent.mkdir(parents=True, exist_ok=True)
        override.write_text(_OVERRIDE_OPML)

        result = seed_default_opml(ctx)
        assert result is not None
        assert result["path"] == str(override)
        with feeds_db.connect(ctx.db_path) as conn:
            urls = {r["url"] for r in conn.execute("SELECT url FROM feeds")}
        assert urls == {"https://override.example.com/feed.xml"}


class TestEnsureInitialisedSeedsDefaults:
    def test_seeds_when_no_legacy_toml(self, ctx):
        ensure_initialised(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
            sentinel = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_DEFAULTS_SENTINEL_KEY,),
            ).fetchone()
        assert count >= 1
        assert sentinel is not None

    def test_legacy_toml_takes_precedence_over_defaults(self, ctx):
        # When the operator already has a populated TOML, the migration
        # imports it and the default OPML must not pile on more entries.
        _write_toml(_legacy_path(ctx), _SAMPLE)
        ensure_initialised(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute("SELECT COUNT(*) AS c FROM feeds").fetchone()["c"]
        assert count == 2  # only the TOML rows


class TestBackfillImageDedup:
    """Heal entries stored before the image-dedup poller change.

    Old rows keep the hero image embedded in ``content_html`` (the poller
    used ``INSERT OR IGNORE`` and never rewrote them), so the reader paints
    it twice — once as the hero, once inside the body. The backfill drops
    every ``image_urls`` member from ``content_html``.
    """

    def _seed_entry(self, ctx, *, guid, content_html, image_urls):
        feeds_db.init_db(ctx.db_path)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="https://xkcd.com/rss.xml", title="xkcd",
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=180,
            )
            conn.execute(
                """
                INSERT INTO feed_entries(
                    feed_id, guid, title, url, author, content_html,
                    content_text, image_urls, published_at, fetched_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    feed_id, guid, "Holes", "https://xkcd.com/3266/", None,
                    content_html, "body text",
                    __import__("json").dumps(image_urls),
                    "2026-07-01T04:00:00+00:00", "2026-07-01T05:00:00+00:00",
                    "unread",
                ),
            )
            conn.commit()
        return feed_id

    def test_strips_hero_image_from_stale_body(self, ctx):
        from istota.feeds._migrate import backfill_image_dedup

        img = "https://imgs.xkcd.com/comics/holes.png"
        self._seed_entry(
            ctx,
            guid="https://xkcd.com/3266/",
            content_html=f'<img src="{img}" alt="Holes" />',
            image_urls=[img],
        )
        result = backfill_image_dedup(ctx)
        assert result is not None
        assert result["entries_updated"] == 1
        with feeds_db.connect(ctx.db_path) as conn:
            entries = feeds_db.list_entries(conn)
        assert img not in (entries[0].content_html or "")
        # Hero image is untouched — still available for the reader hero.
        assert entries[0].image_urls == [img]

    def test_collapses_resolution_variant_in_body(self, ctx):
        from istota.feeds._migrate import backfill_image_dedup

        hero = "https://cdn.example.com/photo.jpg?width=700"
        body_variant = "https://cdn.example.com/photo.jpg?width=140"
        self._seed_entry(
            ctx,
            guid="g1",
            content_html=f'<p>Text</p><img src="{body_variant}" />',
            image_urls=[hero],
        )
        result = backfill_image_dedup(ctx)
        assert result["entries_updated"] == 1
        with feeds_db.connect(ctx.db_path) as conn:
            html = feeds_db.list_entries(conn)[0].content_html
        assert "photo.jpg" not in (html or "")
        assert "Text" in html

    def test_leaves_genuine_inline_image_alone(self, ctx):
        from istota.feeds._migrate import backfill_image_dedup

        hero = "https://img/hero.jpg"
        inline = "https://img/midarticle.jpg"
        self._seed_entry(
            ctx,
            guid="g2",
            content_html=f'<img src="{hero}" /><p>body</p><img src="{inline}" />',
            image_urls=[hero],
        )
        backfill_image_dedup(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            html = feeds_db.list_entries(conn)[0].content_html
        assert hero not in html
        assert inline in html

    def test_is_idempotent_via_sentinel(self, ctx):
        from istota.feeds._migrate import backfill_image_dedup

        img = "https://img/x.jpg"
        self._seed_entry(
            ctx, guid="g3",
            content_html=f'<img src="{img}" />', image_urls=[img],
        )
        first = backfill_image_dedup(ctx)
        assert first["entries_updated"] == 1
        second = backfill_image_dedup(ctx)
        assert second is None  # sentinel set → no-op

    def test_no_op_when_nothing_to_strip(self, ctx):
        from istota.feeds._migrate import backfill_image_dedup

        self._seed_entry(
            ctx, guid="g4",
            content_html="<p>just text, no images</p>", image_urls=[],
        )
        result = backfill_image_dedup(ctx)
        # Runs (writes sentinel), but touches zero rows.
        assert result is not None
        assert result["entries_updated"] == 0

    def test_ensure_initialised_runs_backfill(self, ctx):
        from istota.feeds._migrate import _BACKFILL_SENTINEL_KEY

        ensure_initialised(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            sentinel = conn.execute(
                "SELECT 1 FROM schema_meta WHERE key = ?",
                (_BACKFILL_SENTINEL_KEY,),
            ).fetchone()
        assert sentinel is not None


def _v12_db(path):
    """A database as schema v12 left it, holding a feed, an entry and a star."""
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        category = feeds_db.ensure_category(conn, "blogs")
        feed_id = feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title="Example", site_url=None,
            source_type="rss", category_id=category, poll_interval_minutes=45,
        )
        feeds_db.insert_entries(conn, feed_id, [feeds_db.EntryRecord(
            id=0, feed_id=feed_id, guid="g1", title="One", url=None, author=None,
            content_html="<p>x</p>", content_text="x",
            image_urls=["https://img.example.com/a.jpg"],
            published_at="2026-05-01T10:00:00+00:00",
            fetched_at="2026-05-02T00:00:00+00:00",
        )])
        conn.execute("UPDATE feed_entries SET starred = 1, status = 'read'")
        conn.commit()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP INDEX idx_feeds_source")
        conn.execute("ALTER TABLE feeds DROP COLUMN source_id")
        for table in ("feed_source_queue", "mail_feeds", "feed_sources"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("UPDATE schema_meta SET value = '12' WHERE key = 'version'")
        conn.commit()
    finally:
        conn.close()


def _rows(path):
    """Every row of the tables v12 had, by column name."""
    with feeds_db.connect(path) as conn:
        return {
            table: [
                {k: r[k] for k in r.keys() if k != "source_id"}
                for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in ("feed_categories", "feeds", "feed_entries", "entry_images")
        }


def _schema(path):
    """Tables by column, foreign key and index. Not the stored SQL: an added
    column sits last in a migrated table, and in its place in a fresh one."""
    with feeds_db.connect(path) as conn:
        names = [r["name"] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )]
        tables = {
            name: (
                {tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info({name})")},
                {tuple(r)[2:] for r in conn.execute(f"PRAGMA foreign_key_list({name})")},
            )
            for name in names
        }
        others = {
            r["name"]: r["sql"] for r in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('index', 'trigger')"
            )
        }
    return tables, others


class TestSchemaV13:
    """Sources: three tables and ``feeds.source_id``, nothing rewritten."""

    def test_every_row_is_kept(self, tmp_path):
        path = tmp_path / "feeds.db"
        _v12_db(path)
        before = _rows(path)
        assert before["feed_entries"] and before["entry_images"]

        feeds_db.init_db(path)

        assert _rows(path) == before
        with feeds_db.connect(path) as conn:
            assert [f.source_id for f in feeds_db.list_feeds(conn)] == [None]
            version = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'version'"
            ).fetchone()["value"]
        assert version == str(feeds_db.SCHEMA_VERSION)

    def test_a_migrated_database_matches_a_fresh_one(self, tmp_path):
        old, fresh = tmp_path / "old.db", tmp_path / "fresh.db"
        _v12_db(old)
        feeds_db.init_db(old)
        feeds_db.init_db(fresh)

        tables, others = _schema(fresh)
        assert {"feed_sources", "mail_feeds", "feed_source_queue"} <= set(tables)
        assert {"idx_feeds_source", "idx_feed_sources_label"} <= set(others)
        assert _schema(old) == (tables, others)

    def test_a_second_opener_repeats_the_step_harmlessly(self, tmp_path):
        """Two processes can both read version 12 before either writes 13."""
        path = tmp_path / "feeds.db"
        _v12_db(path)
        feeds_db.init_db(path)
        before = _schema(path)
        with feeds_db.connect(path) as conn:
            feeds_db._migrate_v12_to_v13(conn)
            conn.commit()
        assert _schema(path) == before


def _v13_db(path):
    """A database as schema v13 left it: a label with one feed and one removed."""
    now = datetime(2026, 5, 3, tzinfo=timezone.utc)
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        source = sources.add_source(conn, "gmail:Newsletters", poll_interval_minutes=60)
        for name in ("harbour", "ledger"):
            feed_id = sources.route_identity(
                conn, source.id, identity=f"from:{name}@example.com", title=name.title(),
                subject="", text="", now=now,
            )
            sources.store_message(conn, feed_id, FetchedItem(guid=f"gmail:{name}"), now=now)
        gone = sources.list_mail_feeds(conn)[-1]
        sources.remove_mail_feed(conn, gone.id, now=now)
        conn.execute("UPDATE feeds SET url = replace(url, 'gmail-feed:', 'gmail-newsletter:')")
        conn.commit()
    conn = sqlite3.connect(path)
    try:
        conn.execute("ALTER TABLE mail_feeds RENAME TO feed_newsletters")
        for column in ("group_by", "skip_auth"):
            conn.execute(f"ALTER TABLE feed_sources DROP COLUMN {column}")
        conn.execute("UPDATE schema_meta SET value = '13' WHERE key = 'version'")
        conn.commit()
    finally:
        conn.close()


class TestSchemaV14:
    """The mail feeds take their new name, and a source two settings."""

    def test_the_feeds_and_what_was_removed_are_kept(self, tmp_path):
        path = tmp_path / "feeds.db"
        _v13_db(path)
        with feeds_db.connect(path) as conn:
            before = [tuple(r) for r in conn.execute("SELECT * FROM feed_newsletters")]
            entries = [tuple(r) for r in conn.execute("SELECT * FROM feed_entries")]
        assert len(before) == 2 and len(entries) == 1

        feeds_db.init_db(path)

        with feeds_db.connect(path) as conn:
            assert [tuple(r) for r in conn.execute("SELECT * FROM mail_feeds")] == before
            assert [tuple(r) for r in conn.execute("SELECT * FROM feed_entries")] == entries
            [source] = sources.list_sources(conn)
            assert (source.group_by, source.skip_auth) == ("sender", True)
            assert source.poll_interval_minutes == 60
            [feed] = feeds_db.list_feeds(conn)
            assert is_mail_feed_url(feed.url) and feed.source_id == source.id
            # The next mail finds its feed, and the removed one stays away.
            kept, gone = sources.list_mail_feeds(conn)
            assert (kept.feed_id, kept.removed, gone.removed) == (feed.id, False, True)

    def test_a_migrated_database_matches_a_fresh_one(self, tmp_path):
        old, fresh = tmp_path / "old.db", tmp_path / "fresh.db"
        _v13_db(old)
        feeds_db.init_db(old)
        feeds_db.init_db(fresh)
        assert _schema(old) == _schema(fresh)

    def test_a_second_opener_repeats_the_step_harmlessly(self, tmp_path):
        path = tmp_path / "feeds.db"
        _v13_db(path)
        feeds_db.init_db(path)
        before = _schema(path)
        with feeds_db.connect(path) as conn:
            feeds_db._migrate_v13_to_v14(conn)
            conn.commit()
        assert _schema(path) == before


def test_schema_v15_keeps_what_was_queued(tmp_path):
    """A queued Gmail message has its id and no payload, and is read as before."""
    path, fresh = tmp_path / "feeds.db", tmp_path / "fresh.db"
    now = datetime(2026, 5, 3, tzinfo=timezone.utc)
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        source = sources.add_source(conn, "gmail:Newsletters")
        sources.queue_messages(conn, source.id, ["18c0", "18c1"], now=now)
        sources.count_failed_attempt(conn, source.id, "18c0", max_attempts=3)
        conn.commit()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE feed_source_queue DROP COLUMN payload")
        conn.execute("UPDATE schema_meta SET value = '14' WHERE key = 'version'")
        conn.commit()

    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        # A second process that read version 14 too.
        feeds_db._migrate_v14_to_v15(conn)
        conn.commit()
        rows = conn.execute(
            "SELECT message_id, attempts, payload FROM feed_source_queue ORDER BY message_id")
        assert [tuple(r) for r in rows] == [("18c0", 1, None), ("18c1", 0, None)]
        assert sources.next_queued(conn, source.id, limit=5) == ["18c1", "18c0"]
    feeds_db.init_db(fresh)
    assert _schema(path) == _schema(fresh)
