# Feeds

This page covers the code of the feeds module, `src/istota/feeds/`. The behaviour is in [Feeds](../../reference/modules/feeds.md), and `tests/test_docs_inventories.py` holds its settings and limits to the code. The bot's commands are in `src/istota/skills/feeds/skill.md`.

## Storage

A user's data is in `feeds.db` at `Config.module_db_path(user_id, "feeds")`: `feed_categories`, `feeds`, `feed_entries`, `entry_images`, `feed_sources`, `mail_feeds`, `feed_source_queue`, `schema_meta`, and the full-text index `feed_entries_fts`. Settings are rows under `feeds_settings.*` in `schema_meta`.

A poll refreshes an entry that it holds. A field is replaced only by a value that is not empty, and read state and stars are never touched. Only new rows count as new.

## Polling

The jobs `_module.feeds.run_scheduled` and `_module.feeds.prune` are seeded for each user. The scheduler looks every five minutes and queues the first when a feed is due. `poll` is the same without the limit of 50; `--limit` sets either. The due list is oldest first.

Pacing is per host and not per feed, because every Are.na channel is a request to `api.are.na`. When a run has waited 60 seconds in all it stops, and leaves the rest due. A fetch that cannot connect marks its host for the rest of the run. Two dead hosts with no answer from any end the run, with no error recorded for the feeds that were not tried. Pacing does not span users, since each poll is a process of its own.

A 429 is not an error. It sets `feeds.last_throttled_at`, which the next good fetch clears, and leaves `last_error`, `error_count` and `last_fetched_at` alone. The wait is the largest of the feed's interval, 30 minutes and 60 minutes, or `Retry-After` when that is longer, up to 6 hours. Each `next_poll_at` is moved by up to 10% at random, so that feeds drift apart. A run reports `throttled` beside `errors`, and `partial_error` when every feed was refused. `GET /api/feeds/config` has `throttled_feeds`, which no page shows.

The fetch goes through `sandbox/guarded_http.py`: each hop is checked, and private addresses need a grant.

## Gmail labels

A source is a Gmail label. It is polled once and fills one feed per sender or list, or one for the whole label (`feed_sources.group_by`). `sources.py` has the store and the operations, as plain functions over a connection that never commit. `providers/gmail.py` polls, and `providers/mail_items.py` makes a fetched message into an entry and stores it. `mail/identity.py` decides which feed a message belongs to and which messages are skipped, and `reading/render.py` turns a message into an entry's HTML, as it does an RSS or Are.na body, with a profile for each ([the reading engine](reading.md)).

One poll lists what Gmail's history shows since the cursor, and writes the ids and the new cursor in one transaction. Then it reads the queued messages one at a time, each stored or dropped in a transaction of its own. A run that is killed loses nothing and stores nothing twice. A cursor that Gmail no longer knows is replaced by a search from `last_read_at`, less ten minutes.

A message that Gmail answers with a 5xx is passed over, and the attempt counts if Gmail answers for another message in that run. Two such failures in a row end the run as an outage.

A message goes to the row in `mail_feeds` with its identity whose `match_text` it contains, else to the one with an empty `match_text`, else to a new one. With `group_by = 'label'` the identity is `label:all` for all mail. A row with `removed_at` set, or without a feed, drops it.

`gmail_access.py` makes the token. It runs in the poll process and, for the label list, in the web process, and the token goes no further. Its access reasons (`not_connected`, `access_not_granted`, `reconnect_needed`) are not counted as errors, so the poll goes on at the usual interval. `skip_auth` and `skip_transactional` turn the two subject filters off for a source. The mark check for Istota's own sign-in mail cannot be turned off, and it fails closed: the source keeps its cursor and queue, and stores nothing.

Feeds and sources share one run of 180 seconds. While a source is due, feeds stop starting 60 seconds before its end.

The settings save leaves sources and their feeds alone. The card has routes of its own under `GET /api/feeds/sources`, and every change answers with the whole source.

## Retention

`retention.py` explains why there are two passes. `prune` runs both, daily and by hand, and `--dry-run` rolls them back and reports the counts. After an upgrade to schema 8 both wait 90 days, reported as `entry_pruning_deferred_until`.

## Content

The poll cleans a body through [the reading engine](reading.md). An RSS item without a guid is identified by a hash of its text before the cleaning, so that a change to the cleaning does not bring it back as unread.

Are.na uses the v3 API, with a builder for `Text`, `Image`, `Link`, `Embed`, `Attachment` and `Channel`, and a fallback for others. HTML is cleaned with `nh3` when stored and again when served. Closed `<script>` and `<style>` elements go with their contents, and any other removed element keeps its text, links and pictures. A provider's iframe is never stored. The page builds the player itself from an allowlist (YouTube, youtube-nocookie, Vimeo), and `autoplay` is not allowed.

`image_dedupe.py` hides repeated pictures when the page is built, within the window and the shown slice. It changes no row.
