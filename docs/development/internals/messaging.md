---
sidebar_label: Messaging channels
---

# Messaging channels

This page covers how Talk, SMS and WhatsApp messages get in and out, for someone changing that code. What a user or an operator sees is in [Talk](../../reference/messaging/talk.md), [SMS](../../reference/messaging/sms.md), [WhatsApp](../../reference/messaging/whatsapp.md) and the how-to guides under Connect. Those pages carry no source paths, so a change to the code below has to be carried to them by hand. Email has [a page of its own](email.md), and [Rooms](rooms.md) has the room model.

Every channel is a transport in `src/istota/transport/`. Inbound it normalizes a message and hands it to `transport/ingest.py`, which records it and decides whether to make a task. Outbound it delivers a finished answer.

## Talk

`transport/talk/inbound.py` polls with the ordinary user API. Its Nextcloud requests run on the daemon's one persistent event loop with one pooled HTTP client (`run_coro`), driven from a background thread.

- The first poll of a room only sets the cursor. Later ones pass `lookIntoFuture=1`, and the server holds the request for `talk_poll_timeout` seconds.
- A room is polled only when the room list says that it has something newer than the cursor. `talk_poll_full_sweep_interval` bounds what that test can miss. `0` switches it off.
- Rooms that answer are handled at once. `talk_poll_wait` is how long the cycle waits for the others.
- Participants are cached for five minutes, and the room list for one. A system message that reports a membership change (`_MEMBERSHIP_MESSAGES`) drops the cached list and reads it again before the batch is handled. If that read fails, the room is marked (`db.mark_roster_unknown`) and counts as shared until a read succeeds.
- The five-minute pass reads the participants again for every conversation that a user's deliveries go to (`routing.talk_delivery_rooms`): one request for each, and none for a one-to-one conversation.
- Messages are kept in a cache of `talk_cache_max_per_conversation` for each room.

With signaling on (`transport/talk/signaling.py`, `supervisor.py`), the poll loop is not started, so there is one driver at a time. `room_sync_interval` compares each room's latest message id with the cursor and fetches the rooms that are behind. The daemon does not start when no server is registered in Talk or `websockets` is missing, and there is no fallback to polling.

**Progress.** The id of the first acknowledgement is stored on the task, and `TalkEventSubscriber` edits that message from the [task event stream](scheduler.md#task-event-streaming). `LogChannelSubscriber` reads the same stream on its own, prefixes its lines with `[task_id #channel]` and serves the `log` purpose: an edited stream where the surface can edit, one summary where it cannot. Tool output of several lines is cut to the first. Neither quotes.

The split at 30,000 characters is below Talk's own limit of 32,000.

## Phone rooms

An SMS thread and a private WhatsApp chat each own one room, made at the first accepted turn by `ingest.record_phone_turn`. The binding's ref is a hash of the user id, so the room survives a new number, provider or adapter. The surface has no transcript view, so nothing written into the room causes a message.

Within a minute of the room being made, a backfill copies earlier turns and answers of that surface into it, and memory recall covers them there.

## The send ledger

`sent_sms` and `sent_whatsapp` have one row for each logical message, unique by `logical_key`. The row is claimed and committed before the network call. After the call it is settled once:

- a definite refusal is `failed`
- anything that may have been accepted is `unknown`, which nothing retries

A delivery report can arrive before the id that it names has been stored. It is then parked and replayed after the row is settled. A report cannot move a row out of a final state.

A failure alert leaves the failing surface out of its route.

## SMS

An adapter in `transport/sms/providers/` checks signatures, reads the payload, sends and maps states. The common code sees neutral events only.

- The webhook answers 200 or 204 once the event is committed. The work of a request is a task, so no agent runs on that path. When a question waits in the chat, the small reply classifier runs before the database lock and before the answer, for up to `draft_reply_timeout_seconds`.
- Twilio signs the exact public URL, which is built from `[site] hostname` and never from a forwarded header.
- Twilio states that the adapter does not know are acknowledged and dropped. Telnyx ones are refused with 400.
- A send is one POST over `httpx`. Nothing repeats it and no redirect is followed, since a second request could text somebody twice. An answer that is not 2xx is a definite refusal, with the provider's code. A timeout, a broken connection or an answer that cannot be read is `unknown`.
- Both sends name the status callback, so the portal's own setting for it is not used.
- The segment count is of GSM-7 septets, or of UTF-16 code units when a character does not fit.
- Two instances behind one failover address need the same database.

What a text may reach, approve and run is decided by the surface being declared weak, not by its name. See the gates in `rooms/surfaces.py`, `rooms/scopes.py` and `confirmations.py`.

## The WhatsApp seam

`transport/whatsapp/providers/` has one adapter for each way. An adapter declares its capabilities (metered, service window, templates, pictures out, body limits) and the gates in `outbound.py` read those, not the provider's name. Only `identity.py` branches on the name.

**Identity.** A binding holds the Cloud user id (BSUID) and the Baileys address (JID), and which adapter set it. The first message from the bootstrap number stores the id, in the same transaction. A Baileys message also stores the key fingerprint of the sender's main phone and the account id (LID). When any of these differs from what the binding has, or WhatsApp reports a changed main phone, `holds.py` puts the number on hold: nothing arriving from it runs as the user and nothing is sent to it until the user or an admin confirms it. `hold_id` names the contested identity, so a third account rotates it and an earlier code no longer works. The state of an open window is discarded when a Baileys message takes over a binding, since it would otherwise allow a Cloud message later on.

**Media.** Files are on disk before the transaction opens, and the transaction sees a path only. The format comes from the bytes. The staging directory is `whatsapp-media` in the state directory. It is derived from `db_path` and has no setting. Every touch sweeps files older than ten minutes, and `whatsapp.media_staging` reports what is left. A GIF arrives as a short MP4 and is decoded in a child process with PyAV, which the `whisper` extra brings, with a limit of 20 seconds.

**Requests from tasks.** `istota-skill whatsapp send --request-key KEY "text"` queues a message to the task's own user, and `whatsapp status REQUEST_ID` reads its state. The key belongs to the user and task: the same content returns the first request, other content needs another key.

### Meta's webhook

`GET /webhooks/whatsapp` answers Meta's handshake. The verify token is in the query string there, so the shipped nginx turns the access log off for the path, and the web process runs without uvicorn's access log. A receiver started by hand needs `--no-access-log`.

`POST` checks size, content type and `X-Hub-Signature-256` over the raw bytes before it reads anything. Istota's limit is 256 KiB, and nginx allows `client_max_body_size 512k` on that path, so that Istota answers with its own 413. A batch is one transaction. When the database is not available the answer is 503, and Meta tries again.

`graph_api_version` left empty follows the version that PyWa pins.

## The Baileys sidecar

`docker/whatsapp-baileys/` is a Node program that holds the WhatsApp connection. The daemon listens on a Unix socket in the state directory `{db_path.parent}/whatsapp`, and the sidecar dials in. On the stack that directory is a volume, and the only thing the sidecar mounts.

- WhatsApp may name a person by a LID instead of a number. The sidecar maps it to the number when it can. In a group, somebody it cannot map is a guest.
- A roster without the bot means that somebody removed it or that it left. The frame does not say which, so the daemon [works it out](rooms.md#room-containers-on-whatsapp-and-email) from the room.
- While no daemon is connected, the sidecar keeps frames in memory (`HOLD_LIMIT`, `HOLD_MAX_AGE_MS`) and passes them on in order. Contents are never written to disk.
- The files in the session directory that are not the credential: `sidecar.log`, `logout-backoff.json` (attempts after an unlink), `connection-replaced.json` (the run of 440 closes). A restart does not shorten a wait. If the backoff file cannot be written, the wait stays at five minutes.
- An unlinked `creds.json` still looks like an account to the library, which is why a new pairing needs the directory moved aside.
- The sidecar reads the current WhatsApp Web version before it connects and again after a 405.

**Pairing.** The web app and `istota whatsapp pair` write one row, and the daemon takes it up on its next poll. It asks the connected sidecar to stop and moves the directory only after that connection has dropped. The code crosses to the web process in a file with mode 0600 (`pairing_relay_path`, by default `whatsapp-pairing.json` beside the database), and is drawn on the server. A path that a sandbox can see is refused. A restarted daemon takes an open window up again. `restart_interval_seconds` only changes when the card says that the sidecar is missing; unset, that is after 30 seconds.

**The state directory move.** Installs from before the `whatsapp` directory had the session beside the database. The daemon moves it once, before it starts the bridge, and the sidecar waits for that. A failure is logged as `whatsapp.state_move_failed` and leaves the old files. A rollback to such a release starts unpaired, unless the session is copied back to `/data/db`.

### Pairing in a checkout

This is for a development machine with Node, where no daemon runs. `sidecar_command` can have the daemon start the sidecar itself. By default it starts nothing and waits.

1. Set `provider = "baileys"` and `enabled = true` under `[whatsapp]`.
2. Stop the scheduler and any other sidecar. Two on one session damage it.
3. Run `npm ci` in `docker/whatsapp-baileys/`.
4. Run `istota whatsapp pair` and scan the code.
5. Start the scheduler and the sidecar, and check with `istota doctor --only whatsapp.`.

### Moving to a newer Baileys

The version is pinned in the sidecar's `package.json` and installed from its lockfile. `whatsapp.baileys_release` warns when a newer release of the same major version has been out for 14 days.

1. Run `scripts/bump-baileys.sh <version>` with an exact version of 7 or later. It changes both files, runs the sidecar's tests, builds the image, checks that the library loads in it, and commits nothing. A release less than 7 days old fails with "No matching version found", because of `min-release-age` in `docker/whatsapp-baileys/.npmrc`. For an urgent fix, run it with `npm_config_min_release_age=0`, which lifts the wait for every package in that run.
2. Review and merge the change.

An install whose config sets `[whatsapp.baileys] library_version` keeps a warning until that is cleared or set to the new version.

## Trying a change

The tests stand in for each provider. After a change to an adapter, also send a real message in each direction and look at the delivery states. A change to the WhatsApp Web client needs a paired number.
