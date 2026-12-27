# Location

This page covers the code of the location module: `src/istota/location/`, the receiver in `src/istota/webui/webhook_receiver.py`, and the skill in `src/istota/skills/location/`. The behaviour is in [Location](../../reference/modules/location.md). `tests/test_docs_inventories.py` holds some of its figures to the code.

## Storage

A user's data is in `{module_data_dir}/{user_id}/location.db`, on local disk, opened through `resolve_for_user(user_id, config)`.

| Table | Purpose |
|---|---|
| `location_pings` | Points. `source` is `overland` for a phone, whichever app, and `garmin` for a watch track |
| `places` | Named circles |
| `visits` | Detected visits |
| `location_state` | The state machine's current place |
| `dismissed_clusters` | Areas not to suggest again |
| `deleted_ranges` | Time the user deleted, as `since` and `until` in epoch seconds |

The Nominatim caches `geocode_cache` and `reverse_geocode_cache` are in the framework database, shared by all users. Code that needs one opens a second connection with `location.db.with_geocode_conn(framework_db_path)`. The scheduler deletes rows older than `location_ping_retention_days` from both.

`location/history.py` deletes a range for `POST /location/history/delete`. The range is kept because five readers would otherwise undo the delete: the receiver, the Garmin import, `reconcile_visits`, the day summary and the place statistics all consult `deleted_ranges`. New code that writes points, or that joins two points into one stay, has to do the same.

## Ingest tokens

`location_ingest_tokens` is in the framework database, since the receiver has to find the user before it knows which file to open. It holds the SHA-256 hash of a 256-bit random token. A salt would add nothing at that length, and the hash does not depend on `ISTOTA_SECRET_KEY`.

The routes, under `/istota/api`:

| Route | Does |
|---|---|
| `GET /location/devices` | Lists the rows (`id`, `kind`, `device_id`, `label`, `token_tail`, `created_at`, `last_used_at`), newest first, and `legacy_token` |
| `POST /location/devices` | Mints. Body: `kind` (`app` or `code`), `device_id` (a UUID, required for `app`, refused for `code`), optional `label`. Returns `id`, `token`, `endpoint`, `webhook_url` with 201 |
| `DELETE /location/devices/{id}` | Removes one. 404 for a row of somebody else |
| `DELETE /location/devices/legacy` | Removes the shared token. 404 when there is none |
| `DELETE /devices/phones/{device_id}` | Removes a phone's location and quick-note tokens in one transaction |

Minting refuses before it writes, in this order: 409 with the module off, 409 without `[site] hostname`, 400 with the field's name, 409 at 20 rows. Replacing a phone's row does not count against the 20. A label loses its control characters and is trimmed; over 64 characters is a 400, and a blank one becomes "iPhone" or "QR code". An unknown body key is a 400. The endpoint is always built from `[site] hostname`. An app connected under another name for the same server refuses it with `WRONG_SERVER`, and the row stays.

The receiver keeps a map from hash to user in memory. Minting, removing, a web write to the shared token, and disabling or enabling an account stamp `.location_ingest_reload` beside `istota.db`; the receiver stats it on each request. A stamp that fails means that the change waits for a restart. `istota secret ensure` does not stamp it, so that path needs a restart or a SIGHUP. A reload that cannot read the tables logs a warning and keeps the old map. `last_used_at` is written after a batch, at most every ten minutes.

`PUT /istota/api/settings/secrets/overland/ingest_token` and a settings plan can still write the shared token. They and `istota secret ensure` refuse one under `INGEST_TOKEN_MIN_LENGTH` (32) characters through `value_refusal` in `credentials/schema.py`; the CLI and the plan leave a shorter one alone when it is the value already stored. The old `POST …/ingest_token/generate` is gone.

## The code

The QR payload is `{v, endpoint, token}`, version 1, and not the webhook URL: a phone's camera app would open a bare `https://` code in the browser and leave the token in its history. The decoder refuses a wrong version, an endpoint that is not `https`, and anything over its size caps. It does not repair.

## Receiving points

The receiver runs on the web app's event loop, so `receive_location` only reads the body there. The token check, a reload of the token map, and the parse and storage of a batch run in two small thread pools that nothing else uses, `_auth_pool` for the check and `_ingest_pool` for the rest. The body is read up to `MAX_LOCATION_BODY` (2 MiB, the same as nginx's cap for the path) after the token was accepted, and `MAX_LOCATION_POINTS` is 5,000. A larger batch is a 413.

Wrong tokens under 32 characters are counted per client network (`request_guards.client_network`), each value once, so that a phone repeating a removed token does not use up the count. At 20 in 15 minutes the network's short tokens get a 429 before the lookup, a right one included, since the answer would otherwise show which guess was right. Longer tokens are neither counted nor refused this way. Nothing is counted when `[web] trusted_proxy_hops` is 0.

A declared point (`location_pings.wifi_zone`) is a coordinate that the app asserts on a chosen wifi. The receiver drops one that adds nothing: the newest three stored rows are declared at the same coordinate, and the newest is less than 15 minutes old. A point out of order or with an unreadable time is always stored. A dropped point returns before the insert, so the state machine does not run.

`client_id` in a point's properties is unique through a partial index, so points without one never collide. Without it a repeated batch would also raise the open visit's `ping_count`.

A point is skipped when its coordinates are not two numbers in range, its `timestamp` is not ISO-8601 with an offset, a numeric property (`speed`, `course`, `horizontal_accuracy`, `vertical_accuracy`, `altitude`, `battery_level`) is not finite, or `wifi`, `client_id`, the first `motion` entry or `activity` is not a string. So is one whose `client_id` is over 128 characters or whose `timestamp` is over 64. A longer `wifi` or activity is cut to 64. Refusing the batch would make the client send it again forever. A point without a `timestamp` takes the time of arrival. An ISO form that SQLite cannot read is stored as the same instant: `-0700` gets its colon, and an offset with seconds or beyond 14:59 becomes UTC. A body that is not an object, or whose `locations` is not a list, is a 400.

## Visits

The state machine opens a visit at the second point in a row (`HYSTERESIS_THRESHOLD`). A reconciler works out closed visits again from the points of the last hours, and replaces rows that a longer visit now spans. In both, points at one place are one visit however long the gap; `reconcile_grace_minutes` counts only for points at no place.

A day's summary ends a stop at the first later point elsewhere, less the travel time at the recorded speed, or 30 mph without one, and never more than six hours after the last point. `day-summary` and the web's Today both read past the end of the day for that point and do not count it.

## The tracker card

`DeviceTrackerCard.svelte` talks to the app, and nothing of it is stored on the server, since one account can have two phones. It is gated on the `IstotaApp/<version>` token of the user agent: 0.6.0 for tracking, 0.7.0 for the scanner. The presence of a plugin object is not enough. Both profiles ask for 100 m, because the server uses no point worse than `accuracy_threshold_m` for places. The send interval follows the profile and is not a setting.

## Sharing

`sharing.py` decides, and `share_maps.py` and `map_delivery.py` draw. The skill's commands are `location share [--room ROOM] [--precision exact|area] [--last-known] [--map auto|off] --request-key KEY`, `location share --for 1h --request-key KEY`, `location sharing` and `location unshare [--room ROOM | --all]`. `--map off` is refused with `--for`. Members read with `room location --user USER [--map auto|off]` or `room locations`, and can always stop with `room location-stop [--all]`, whose module gate is separate. A stop also takes an SMS or email turn of the owner's own (`sharing.stopping_task`), and withdraws the one-time posts that are held or queued. A repeated request key returns the first observation.

A map goes with an answer only when the answer has the observation's `map_url` unchanged. A card whose answer never carried it is deleted after 7 days. A message has at most three. The browser service draws from a page that Istota sends it (`browser/document_render.py`), which loads tiles and never calls Istota. A picture is 640 × 360. A room on both Talk and WhatsApp gets it once, on Talk. When an approved post gets no picture where one was announced, the owner's private notice says so.

A stop that commits before a query's last permission check removes the position from the result. A point more than two minutes ahead of the server's clock is skipped.

## Garmin import

`garmin_import.import_tracks()` serves the nightly job `_module.location.garmin_track_import`, `POST /istota/api/garmin/import-tracks`, the skill and a script. The bot's call has no master key, so it writes `task_<id>_garmin_import.json`, and the scheduler runs the import after the task.

A point is dropped when a point of the phone is within `--guard-band` (300 s) and `--guard-radius` (150 m). Declared points do not count: with them, a run lost its first and last stretch beside the parked phone. An import evicts the activity's points and inserts them again, so a phone's late upload removes what it now covers.

For a dry run or an odd range, there is the script, from a checkout with the `garmin` extra. It is not in the image. It needs `ISTOTA_DB_PATH` and `ISTOTA_SECRET_KEY`, and the module's database within reach:

```bash
scripts/import_garmin_tracks.py --user alice --days-back 30 --dry-run
```

## The time zone

`timezone.py` resolves coordinates offline with `tzfpy` (the `location` extra), whose `get_tz` takes the longitude first. Two samples, an hour apart and within 100 km, are needed, because an hour in one zone alone is also true of a long flight. Open water gives an `Etc/GMT±N` zone and is refused, unless there is a zone within 500 m: the boundary data is simplified and calls some beaches open sea. In Xinjiang the answer is `Asia/Shanghai`, the official time. Zones are compared by their clock, so `US/Pacific` against `America/Los_Angeles` is no change. The flag is `timezone_follow_location` on the profile, and `profile_mode = "managed"` is never followed.
