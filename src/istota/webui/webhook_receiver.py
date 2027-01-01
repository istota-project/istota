"""FastAPI webhook receiver for istota.

Run as: uvicorn istota.webui.webhook_receiver:app --host 127.0.0.1 --port 8765

Currently handles:
- /webhooks/location — Overland GPS location data
- /webhooks/sms/twilio and /webhooks/sms/telnyx — SMS callbacks
- /webhooks/whatsapp — Meta Cloud API verification and signed events
"""

import asyncio
import json
import logging
import math
import re
import signal
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response

from istota import location
from istota.build_info import build_description
from istota.config import load_config, refresh_user_profiles_if_changed
from istota.credentials.schema import INGEST_TOKEN_MIN_LENGTH
from istota.location.models import LocationContext
from istota.lib.rate_limit import SlidingWindow
from istota.lib.timestamps import iso_now
from istota.webui.cli_requests import web_process
from istota.webui.origin import proxy_hops
from istota.webui.request_guards import BodyError, client_network, read_bounded_body

logger = logging.getLogger("istota.webui.webhook_receiver")

# Module-level state, populated on startup. The three dicts are rebound
# atomically under ``_lock`` by ``reload_config`` so any reader holding
# the lock sees a consistent snapshot.
_config = None
_sms_providers = None
# sha256 hex of a token -> (user_id, location_ingest_tokens row id). The row
# id is None for the legacy shared `overland` / `ingest_token` secret.
_token_map: dict[str, tuple[str, int | None]] = {}
_user_contexts: dict[str, LocationContext] = {}        # user_id -> ctx
_places_cache: dict[str, list] = {}                     # user_id -> places
_lock = threading.Lock()

# mtime of the ingest-reload sentinel as of the last rebuild. See
# ``_maybe_reload_for_signal``.
_sentinel_stamp: float = 0.0

# Whether `_load_if_never_loaded` has taken its one attempt. See there.
_never_loaded_claimed = False

# `last_used_at` is written at most this often per token, so a tracker
# posting every few seconds does not take a write lock on `istota.db` each time.
LAST_USED_INTERVAL_SECONDS = 600.0
# Keyed by (row id, token hash) rather than row id alone: replacing an 'app'
# row keeps its id, and the new token's first batch should still be recorded.
_last_used_writes: dict[tuple[int, str], float] = {}
_clock = time.monotonic

# One batch. Both sit well above what a tracker sends, which is 1,000 points of
# under 1 KB at most: a refused batch is sent again unchanged, so a limit that a
# real one meets would hold up that phone's queue for good.
MAX_LOCATION_BODY = 2 * 1024 * 1024
MAX_LOCATION_POINTS = 5000

# Limits on a point's text, in characters. A wifi or activity name is cut to
# fit. The others cannot be cut and keep their meaning, so the point is skipped.
MAX_TRACKER_TEXT = 64
MAX_CLIENT_ID = 128
MAX_TIMESTAMP = 64

# Wrong tokens short enough to guess, per client network. A full-length token is
# neither counted nor held up by the count, so no guess from a phone's network
# can stop a phone that has one. Nothing is counted without a trusted proxy to
# name the client: the count would be the proxy's, and one guesser's mistakes
# would hold up every phone behind it. Each wrong value counts once, since a phone
# whose token was removed keeps sending the same one.
GUESS_WINDOW_SECONDS = 900
GUESSES_PER_NETWORK = 20
_guess_window = SlidingWindow(GUESS_WINDOW_SECONDS, GUESSES_PER_NETWORK)
_guess_seen = SlidingWindow(GUESS_WINDOW_SECONDS, 1)

# Location requests do their database work here: off the event loop, which is the
# web app's own, and apart from the threads the rest of the web app uses.
# Tokens are checked apart from storage, which may wait for one user's lock.
_auth_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="location-auth")
_ingest_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="location-ingest")
_reload_check = threading.Lock()

# Hysteresis threshold: consecutive pings at new place before opening a visit
HYSTERESIS_THRESHOLD = 2

# Fallbacks when config hasn't been loaded (e.g., tests that call state-machine
# helpers directly). The webhook path always uses config values.
DEFAULT_ACCURACY_THRESHOLD_M = 100.0
DEFAULT_VISIT_EXIT_MINUTES = 5.0

# How a stay's worth of *declared* points is thinned at ingest (ISSUE-349).
#
# A declared point is a coordinate the iOS shell asserts while the device is on
# the configured home SSID, not a fix it took (ISSUE-229, which put the marker
# on the row). It is a constant by construction, so re-sending it says nothing
# the first one did not. The shell used to send it every 60 s for as long as the
# device stayed put, on the reasoning that iOS would eventually pause the
# location stream — measured over a month, it does not: 26,713 of 39,319 native
# pings were declared, all at one coordinate, 99.4% under 70 s apart, one stay
# running 2,326 points across 42 hours.
#
# The shell now establishes a stay in a few points and then stops standard
# location updates until the device leaves, which is the real fix — it saves the
# GPS as well as the rows, and a filter that discards a fix has still paid for
# it. This is the backstop, not a mirror of that rule: a released build stays on
# the phone for at least a TestFlight cycle, and every one of them keeps sending
# a point a minute. It is deliberately looser than the client, because the
# server cannot tell a stationary device from a quiet one and guessing wrong
# here deletes visits.
#
# The floors are not tuning knobs, they are what two downstream readers need.
# `_update_state_machine` opens a visit on HYSTERESIS_THRESHOLD consecutive
# pings at a place, and `location.db.reconcile_visits` discards a segment of
# fewer than `min_pings` (3) or shorter than `min_dwell_sec` (60) as a walk-by.
# So the first points of a stay are load-bearing and are never thinned; a rule
# that dropped them would delete visits, which is a far worse failure than the
# duplicate rows it set out to prevent.
DECLARED_ESTABLISHING_POINTS = 3
DECLARED_KEEPALIVE_SEC = 900.0
# ~11 cm. The coordinate arrives as the same JSON float every time, so this is
# an exactness tolerance rather than a spatial one; a reconfigured zone moves by
# orders of magnitude more, and a *measured* fix never reaches this test at all
# because the marker gates it first.
DECLARED_SAME_POINT_EPS_DEG = 1e-6


def is_redundant_declared_point(
    recent: list, timestamp: str, lat: float, lon: float,
) -> bool:
    """Would storing this declared point add anything?

    ``recent`` is the newest ``DECLARED_ESTABLISHING_POINTS`` stored rows,
    newest first, each carrying ``timestamp``/``lat``/``lon``/``wifi_zone``.
    The caller has already established that the *incoming* point is declared.

    Suppress only when all of these hold, and read each one as a guard rather
    than a condition — any of them failing means something happened that a
    stored row should record:

    - There are already enough rows to have established the stay. Fewer means
      this point is one of the establishing ones.
    - Every one of them is declared, at this same coordinate. A measured fix or
      a different coordinate in the run means the device went somewhere and
      came back, or the zone was reconfigured, and the stay starts again.
    - The newest of them is less than the keepalive old. Past that, one point
      goes in so the stay stays visible to the live views and the day keeps a
      battery reading near its end.

    An out-of-order point (older than the newest stored row) is never
    suppressed: the run this reasons about is the tail of the table, and a
    backfilled point is not part of it. Same for an unparseable timestamp —
    the answer to "I cannot tell" is to store it.
    """
    if len(recent) < DECLARED_ESTABLISHING_POINTS:
        return False
    for row in recent:
        if not row["wifi_zone"]:
            return False
        if (abs(row["lat"] - lat) > DECLARED_SAME_POINT_EPS_DEG
                or abs(row["lon"] - lon) > DECLARED_SAME_POINT_EPS_DEG):
            return False
    try:
        gap = (_parse_ts(timestamp) - _parse_ts(recent[0]["timestamp"])).total_seconds()
    except (ValueError, TypeError):
        return False
    return 0 <= gap < DECLARED_KEEPALIVE_SEC


def _recent_pings_for_declared_check(conn: sqlite3.Connection) -> list:
    """The tail of the table, newest first. Indexed by
    ``idx_location_pings_time``, and only ever run for a declared point, so a
    measured fix pays nothing for this."""
    return conn.execute(
        "SELECT timestamp, lat, lon, wifi_zone FROM location_pings "
        "ORDER BY timestamp DESC LIMIT ?",
        (DECLARED_ESTABLISHING_POINTS,),
    ).fetchall()


def _get_user_db_path(user_id: str):
    """Resolve the per-user ``location.db`` path for an ingesting user.

    Caller must hold (or acquire+release) ``_lock`` around the dict read
    if it cares about a reload happening between the lookup and the open.
    Once the path is in hand, the DB file itself is stable across reloads
    — only the in-memory dict gets rebound.
    """
    return _user_contexts[user_id].db_path


def reload_config() -> bool:
    """Reload config, token map, user contexts, and places cache.

    Tokens are the user's `location_ingest_tokens` rows plus the legacy
    shared `overland` / `ingest_token` secret, all keyed by SHA-256. A user
    is scanned only with the location module on, a usable `location.db` and
    an account that is not disabled (the check `validate_session_credential`
    makes). A user with no token at all appears in none of the three dicts,
    and their requests fall through to the 403 path.

    A failure reading the framework database (locked, or the token table not
    migrated yet) keeps the previous dicts rather than emptying them, and
    returns False so a signalled reload can be retried.

    The three dicts are rebound under ``_lock`` as a single block so any
    reader holding the lock sees a consistent snapshot.
    """
    from istota import db  # noqa: PLC0415
    from istota.credentials import store as secrets_store  # noqa: PLC0415
    from istota.location import ingest_signal, ingest_tokens  # noqa: PLC0415
    from istota.webui import auth as web_auth  # noqa: PLC0415

    global _config, _sms_providers, _token_map, _user_contexts, _places_cache, _sentinel_stamp
    _config = load_config()
    from istota.transport.sms.providers.registry import make_provider_registry  # noqa: PLC0415

    _sms_providers = make_provider_registry(_config)

    # Read the sentinel *before* the tokens, not after: a token written
    # between the two would otherwise be marked as already-loaded and would
    # not apply until the next write.
    stamp = ingest_signal.reload_stamp(_config.db_path)

    try:
        disabled = {
            identity.user_id for identity in web_auth.list_identities(_config.db_path)
            if identity.disabled
        }
    except Exception:
        logger.warning(
            "could not read disabled accounts; keeping the previous location token map",
            exc_info=True,
        )
        return False

    # user_id -> (ctx, places, legacy token or None)
    candidates: dict[str, tuple[LocationContext, list, str | None]] = {}
    for user_id in location.list_users(_config):
        if user_id in disabled:
            continue
        try:
            ctx = location.resolve_for_user(user_id, _config)
        except location.UserNotFoundError as e:
            logger.warning(
                "skipping user '%s' for location ingest: %s", user_id, e,
            )
            continue
        # One user's unreadable location.db skips that user, not everyone:
        # in the web process a raise here fails the whole app's startup.
        try:
            # Lazily ensure the per-user file exists so the first ping after
            # provisioning lands in a real DB (Stage 2's lazy init pairs
            # with Stage 3's data copy).
            location.init_db(ctx.db_path)
            legacy = secrets_store.get_secret(
                _config.db_path, user_id, "overland", "ingest_token",
            )
            with location.connect(ctx.db_path) as conn:
                places = location.db.get_places(conn)
        except Exception:
            logger.exception("skipping user '%s' for location ingest", user_id)
            continue
        candidates[user_id] = (ctx, places, legacy or None)

    try:
        with db.get_db(_config.db_path) as conn:
            rows = ingest_tokens.all_token_hashes(conn, candidates)
    except Exception:
        logger.warning(
            "could not read location_ingest_tokens; keeping the previous location token map",
            exc_info=True,
        )
        return False

    token_map: dict[str, tuple[str, int | None]] = {}
    for user_id, (_ctx, _places, legacy) in candidates.items():
        if legacy:
            if len(legacy) < INGEST_TOKEN_MIN_LENGTH:
                logger.warning(
                    "the shared location token of '%s' is under %d characters; "
                    "set up each device again and remove it",
                    user_id, INGEST_TOKEN_MIN_LENGTH,
                )
            token_map[ingest_tokens.hash_token(legacy)] = (user_id, None)
    for token_hash, user_id, row_id in rows:
        token_map[token_hash] = (user_id, row_id)

    admitted = {user_id for user_id, _row_id in token_map.values()}
    user_contexts = {user_id: candidates[user_id][0] for user_id in admitted}
    places_cache = {user_id: candidates[user_id][1] for user_id in admitted}
    live_rows = {
        (row_id, token_hash) for token_hash, (_user, row_id) in token_map.items()
        if row_id is not None
    }

    with _lock:
        _token_map = token_map
        _user_contexts = user_contexts
        _places_cache = places_cache
        _sentinel_stamp = stamp
        for key in [key for key in _last_used_writes if key not in live_rows]:
            del _last_used_writes[key]

    logger.info(
        "Loaded location config: %d user(s) with tokens", len(user_contexts),
    )
    return True


def _record_last_used(row_id: int, token_hash: str) -> None:
    """Stamp `last_used_at` on a row, throttled and best-effort.

    A failure is logged at debug and swallowed: the batch is already stored,
    and a locked `istota.db` is no reason to make the device resend it. No
    sentinel stamp, since the token map does not change.
    """
    from istota import db  # noqa: PLC0415
    from istota.location import ingest_tokens  # noqa: PLC0415

    config = _config
    if config is None:
        return
    key = (row_id, token_hash)
    now = _clock()
    with _lock:
        last = _last_used_writes.get(key)
        if last is not None and now - last < LAST_USED_INTERVAL_SECONDS:
            return
        _last_used_writes[key] = now
    try:
        with db.get_db(config.db_path, busy_timeout_ms=1000) as conn:
            ingest_tokens.touch_last_used(conn, row_id, db.iso_utc_now())
    except Exception:
        logger.debug("could not record last_used_at for ingest token %s", row_id, exc_info=True)


def _maybe_reload_for_signal() -> None:
    """Rebuild the token map if the web process has provisioned a token.

    The two live in different processes, so the web app stamps a sentinel
    file (see :mod:`istota.location.ingest_signal`) and this runs one
    ``os.stat`` per ingest request to notice. Without it a token generated
    in the browser 403s until the receiver is restarted.

    The new stamp is claimed *before* the reload rather than after, so
    concurrent uvicorn threads produce one rebuild rather than one each. A
    reload that then fails stays claimed: it means config loading is broken,
    and re-attempting it on every subsequent ping would rescan every user's
    DB in a tight loop. SIGHUP and restart remain the way out. A reload that
    kept the previous map because `istota.db` could not be read is different:
    the change it was signalled for has not applied, so the stamp is handed
    back and the next request retries.
    """
    global _sentinel_stamp

    config = _config
    if config is None:
        _load_if_never_loaded()
        return

    from istota.location import ingest_signal  # noqa: PLC0415

    stamp = ingest_signal.reload_stamp(config.db_path)
    if not stamp:
        return
    with _lock:
        if stamp <= _sentinel_stamp:
            return
        previous_stamp = _sentinel_stamp
        _sentinel_stamp = stamp

    logger.info("location ingest reload signalled; rebuilding token map")
    try:
        rebuilt = reload_config()
    except Exception:
        logger.exception("failed to reload location ingest config")
        return
    if rebuilt is False:
        # The map was kept, so the signalled change (often a removal) has not
        # applied yet: hand the stamp back so the next request retries.
        with _lock:
            if _sentinel_stamp == stamp:
                _sentinel_stamp = previous_stamp


def _load_if_never_loaded() -> None:
    """Load the receiver on first use when nothing loaded it at startup.

    The startup load is the parent app's job (`serve._maybe_mount_webhooks`),
    and when it was missed every route answered as though nobody had a token
    or a provider: a 403 or a 404 that no reprovisioning could clear
    (ISSUE-704). One attempt per process, claimed under ``_lock``: a config
    that does not load fails the same way on every request, so retrying it per
    request would rescan every user's DB for nothing.
    """
    global _never_loaded_claimed

    if _config is not None:
        return
    with _lock:
        if _never_loaded_claimed:
            return
        _never_loaded_claimed = True

    logger.warning("webhook receiver was never loaded at startup; loading on first use")
    try:
        reload_config()
    except Exception:
        logger.exception("failed to load the webhook receiver on first use")


def install_sighup_reload() -> None:
    """Reload the receiver on SIGHUP, after whatever handler is already there.

    In the web process the web app's own lifespan has installed its SIGHUP
    reload first, and replacing it would stop that one reloading.

    Skipped off the main thread, where `signal.signal` raises: a lifespan run
    from a test client's portal thread would otherwise fail to start. The
    ingest sentinel still reloads the token map per request there.
    """
    if threading.current_thread() is not threading.main_thread():
        logger.info("not on the main thread; no SIGHUP reload for the webhook receiver")
        return
    previous = signal.getsignal(signal.SIGHUP)

    def handler(signum, frame):
        if callable(previous):
            previous(signum, frame)
        # On its own thread: the interrupted main thread may be holding
        # `_lock`, which the reload takes, and it is the web UI's event loop.
        threading.Thread(
            target=_reload_config_on_signal, name="webhook-sighup-reload", daemon=True,
        ).start()

    signal.signal(signal.SIGHUP, handler)


def _reload_config_on_signal() -> None:
    """SIGHUP reload that survives a config that no longer loads.

    `load_config` raises on a malformed config (`[email]
    outbound_approval_floor` is a deliberate hard failure — no fallback value
    for a security floor is safe to pick). Failing at startup is intended;
    letting the exception escape a *signal handler* into arbitrary main-thread
    bytecode is not. `_maybe_reload_for_signal` above already catches for the
    ingest path — this gives SIGHUP the same treatment, keeping the running
    token map rather than taking the receiver down on an operator's typo.
    """
    try:
        reload_config()
    except Exception:
        logger.exception(
            "SIGHUP config reload failed, keeping the previously loaded config",
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The revision this process imported, not the one the checkout holds now.
    # See `build_info`.
    logger.info("STARTUP Running %s", build_description())
    reload_config()
    install_sighup_reload()
    with web_process():
        yield


app = FastAPI(title="Istota Webhook Receiver", lifespan=lifespan)

location_router = APIRouter(prefix="/webhooks/location")
sms_router = APIRouter(prefix="/webhooks/sms")
whatsapp_router = APIRouter(prefix="/webhooks/whatsapp")


async def _bounded_body(request: Request, limit: int | None = None) -> bytes | None:
    """Read the body, refusing anything over the adapters' own cap.

    Streamed rather than `await request.body()` so an oversize payload is
    refused as it arrives instead of after it is all in memory. The cap is the
    providers' `MAX_WEBHOOK_BODY`, not a second number here: a reader that
    accepted more than the adapter will parse is a difference with no purpose.
    """
    from istota.transport.sms.providers._types import MAX_WEBHOOK_BODY  # noqa: PLC0415

    ceiling = MAX_WEBHOOK_BODY if limit is None else limit
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > ceiling:
            return None
    return bytes(body)


async def _receive_sms(provider: str, request: Request, background: BackgroundTasks):
    """Authenticate and persist one provider message or delivery callback.

    One body for both providers. It was two, differing only in the provider
    name in four places — and this is the authentication boundary, which is the
    worst place to keep a copy that has to be edited twice. What actually
    differs between Twilio and Telnyx lives behind `adapter.parse_webhook`,
    which is the whole point of the adapter contract.
    """
    from istota import db  # noqa: PLC0415
    from istota.transport.sms.providers._types import (  # noqa: PLC0415
        SmsWebhookError,
        SmsWebhookRequest,
    )
    from istota.transport.sms.webhook import (  # noqa: PLC0415
        deliver_event_response,
        handle_provider_event,
    )

    _load_if_never_loaded()
    config = _config
    providers = _sms_providers
    if config is None or providers is None:
        return Response(status_code=404)
    adapter = providers.get(provider)
    if adapter is None:
        return Response(status_code=404)
    raw_body = await _bounded_body(request)
    if raw_body is None:
        return Response(status_code=413)
    try:
        parsed = adapter.parse_webhook(SmsWebhookRequest(
            raw_body=raw_body,
            headers=request.headers,
            # From the configured name, never a forwarded header: Twilio
            # signs the URL it called, so a caller-supplied host would let the
            # signature be computed over a string the caller chose.
            public_url=f"https://{config.site.link_hostname}/webhooks/sms/{provider}",
        ))
    except SmsWebhookError as exc:
        logger.info("sms.inbound.rejected provider=%s reason=%s", provider, str(exc))
        return Response(status_code=exc.status_code)

    if parsed.event is None:
        # Authenticated, understood, and modelling nothing the ledger holds.
        # Acknowledged rather than refused, so the provider stops retrying.
        return Response(
            content=parsed.response_body,
            status_code=parsed.response_status,
            media_type=parsed.response_content_type,
        )

    # The sender is matched against `config.users`, a snapshot; pick up an
    # SMS number saved since load. At most one check a second.
    refresh_user_profiles_if_changed(config, min_interval=1.0)

    def apply_event():
        with db.get_db(config.db_path) as conn:
            return handle_provider_event(
                conn,
                config,
                parsed.event,
                active_provider_ready=providers.active() is not None,
            )

    try:
        # In a thread, with its connection: the event may ask the reply
        # classifier before its lock (#1333), which would otherwise stall the
        # loop this router shares with the web app for up to its timeout.
        result = await asyncio.to_thread(apply_event)
    except sqlite3.Error:
        logger.warning(
            "sms.inbound.database_unavailable provider=%s", provider, exc_info=True,
        )
        return Response(status_code=503)
    background.add_task(deliver_event_response, config, providers, result)
    return Response(
        content=parsed.response_body,
        status_code=parsed.response_status,
        media_type=parsed.response_content_type,
    )


@sms_router.post("/twilio")
async def receive_twilio_sms(request: Request, background: BackgroundTasks):
    """Twilio's form-encoded webhook. See :func:`_receive_sms`."""
    return await _receive_sms("twilio", request, background)


@sms_router.post("/telnyx")
async def receive_telnyx_sms(request: Request, background: BackgroundTasks):
    """Telnyx's JSON webhook. See :func:`_receive_sms`."""
    return await _receive_sms("telnyx", request, background)


@whatsapp_router.get("")
async def verify_whatsapp_subscription(request: Request):
    """Meta's one-time subscription handshake.

    `hub.verify_token` is a shared secret arriving as a *query value*, which is
    why the deployment's nginx must not log the query string for this path and
    why nothing here logs the parameters either — not the presented token and
    not the configured one, on any branch.
    """
    from istota.config import whatsapp_webhooks_enabled  # noqa: PLC0415
    from istota.transport.whatsapp.webhook import (  # noqa: PLC0415
        WhatsAppWebhookError,
        verify_subscription,
    )

    _load_if_never_loaded()
    config = _config
    if config is None or not whatsapp_webhooks_enabled(config):
        return Response(status_code=404)
    try:
        challenge = verify_subscription(config, dict(request.query_params))
    except WhatsAppWebhookError as exc:
        logger.info("whatsapp.verify.rejected reason=%s", str(exc))
        return Response(status_code=exc.status_code)
    return Response(content=challenge, media_type="text/plain")


@whatsapp_router.post("")
async def receive_whatsapp(request: Request, background: BackgroundTasks):
    """One signed Meta batch: authenticate, normalize, commit, acknowledge.

    The three answers are the contract. A refused request is the adapter's own
    status and writes nothing. A database failure is 503, so Meta retries a
    batch that did not commit — and because normalization runs to completion
    before the transaction opens, a retry never re-applies a half-processed
    batch. Everything else is an empty 200, duplicates included, because a
    duplicate that answered anything else would be redelivered for ever.
    """
    from istota import db  # noqa: PLC0415
    from istota.config import whatsapp_webhooks_enabled  # noqa: PLC0415
    from istota.transport.whatsapp.providers.whatsapp_cloud import (  # noqa: PLC0415
        stage_cloud_media,
    )
    from istota.transport.whatsapp.webhook import (  # noqa: PLC0415
        MAX_WEBHOOK_BODY,
        WhatsAppWebhookError,
        deliver_event_responses,
        handle_whatsapp_batch,
        parse_webhook,
    )

    # The same predicate `serve._maybe_mount_webhooks` mounts on, asked again
    # here rather than left to the mount: a process can be started with the
    # router included and its config reloaded underneath it, and both handlers
    # answering 404 is what "turning the block off is turning the account off"
    # has always meant. It now also covers a provider that receives over its
    # own transport, where Meta's signed callback is a route nothing can
    # authenticate.
    _load_if_never_loaded()
    config = _config
    if config is None or not whatsapp_webhooks_enabled(config):
        return Response(status_code=404)
    raw_body = await _bounded_body(request, MAX_WEBHOOK_BODY)
    if raw_body is None:
        return Response(status_code=413)
    try:
        events = parse_webhook(config, raw_body, request.headers)
    except WhatsAppWebhookError as exc:
        logger.info("whatsapp.inbound.rejected reason=%s", str(exc))
        return Response(status_code=exc.status_code)

    # **Between the parse and the transaction, and that position is the whole
    # design.** Meta's media endpoint needs the access token, so the daemon is
    # the fetcher on this adapter — and a Graph round trip under
    # `BEGIN IMMEDIATE` would wait out the 30-second busy timeout against the
    # lock `handle_whatsapp_batch` holds, on a router that under `istota serve`
    # is mounted on the web app's own event loop. So the bytes land on disk
    # here and the transaction below sees a path.
    #
    # Not wrapped: `stage_cloud_media` never raises by contract, and a guard
    # here would turn a bug in it into a batch that looks staged. A batch
    # carrying no media returns immediately and touches no directory, which is
    # the common case — most callbacks are delivery statuses.
    events = await stage_cloud_media(config, events)

    def apply_batch():
        with db.get_db(config.db_path) as conn:
            # Named rather than defaulted: this route is Meta's signed
            # callback and nothing else, so the provenance is a fact about
            # the route. The gate inside compares it against the *active*
            # provider, which is what refuses an inbound message arriving for
            # an adapter this deployment no longer runs.
            return handle_whatsapp_batch(
                conn, config, events, provider=db.WHATSAPP_LEGACY_PROVIDER,
            )

    try:
        # In a thread, with its connection: the batch may ask the held mail
        # reply classifier before its lock, which would otherwise stall the
        # loop this router shares with the web app for up to its timeout.
        results = await asyncio.to_thread(apply_batch)
    except Exception:
        # Every exception, not just `sqlite3.Error`. The transaction rolls back
        # either way — `get_db` closes the connection, which discards an
        # uncommitted `BEGIN IMMEDIATE` — so the data outcome is already right
        # and what a narrower clause changes is only the answer and the log: a
        # `ValueError` out of `create_task`'s user-id guard would leave a 500
        # and a traceback where this route's own contract promises a 503, and
        # a traceback here prints the frames that hold the payload.
        #
        # The residual is stated rather than hidden: a *deterministic* failure
        # answers 503 and Meta redelivers the same batch into the same failure
        # until it gives up. That is what the spec asks for ("Any database
        # failure rolls the transaction back and returns 503 so Meta can
        # retry") and the alternative — claiming the message and reporting the
        # failure per event — is a change to the transaction contract rather
        # than a fix, so it belongs in the spec before it belongs here.
        logger.warning("whatsapp.inbound.database_unavailable", exc_info=True)
        return Response(status_code=503)
    background.add_task(deliver_event_responses, config, results)
    return Response(status_code=200)


@location_router.post("")
async def receive_location(
    request: Request,
    token: str = Query(default=""),
):
    """Receive Overland GPS batch payload."""
    # Resolve token from query param or Authorization header
    auth_token = token
    if not auth_token:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            auth_token = auth_header[7:].strip()

    if not auth_token:
        return JSONResponse({"error": "missing token"}, status_code=401)

    source = client_network(request, proxy_hops(_config, request.headers.get("host")))
    loop = asyncio.get_running_loop()
    device, refusal = await loop.run_in_executor(
        _auth_pool, _authenticate_device, auth_token, source,
    )
    if refusal is not None:
        return refusal

    try:
        raw_body = await read_bounded_body(request, MAX_LOCATION_BODY, require_length=False)
    except BodyError as exc:
        if exc.status == 413:
            _log_oversized(device[0], "body")
            return JSONResponse({"error": "batch too large"}, status_code=413)
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return await loop.run_in_executor(_ingest_pool, _store_batch, raw_body, *device)


def _log_oversized(user_id: str, what: str) -> None:
    logger.warning("Refused a location batch for %s: %s over the limit", user_id, what)


def _authenticate_device(auth_token: str, source: str | None):
    """``((user_id, row_id, token_hash, db_path), None)``, or ``(None, response)``."""
    from istota.location.ingest_tokens import hash_token  # noqa: PLC0415

    # Before the lookup, not after: a token provisioned seconds ago should
    # work on its first use, which is exactly when someone is watching. One at
    # a time, so a request that arrives during a reload waits for its result.
    with _reload_check:
        _maybe_reload_for_signal()

    guessable = source is not None and len(auth_token) < INGEST_TOKEN_MIN_LENGTH
    now = _clock()
    if guessable and _guess_window.is_full(source, now):
        return None, JSONResponse(
            {"error": "too many attempts"}, status_code=429,
            headers={"Retry-After": str(GUESS_WINDOW_SECONDS)},
        )

    token_hash = hash_token(auth_token)
    with _lock:
        user_id, row_id = _token_map.get(token_hash, (None, None))
        db_path = (
            _user_contexts[user_id].db_path
            if user_id and user_id in _user_contexts else None
        )
    if not user_id or db_path is None:
        if guessable and _guess_seen.admit((source, token_hash), now):
            _guess_window.admit(source, now)
        return None, JSONResponse({"error": "invalid token"}, status_code=403)
    return (user_id, row_id, token_hash, db_path), None


def _store_batch(raw_body: bytes, user_id: str, row_id: int | None, token_hash: str, db_path):
    """Store one authenticated batch and answer it."""
    try:
        body = json.loads(raw_body)
    except (ValueError, RecursionError):
        return JSONResponse({"error": "invalid json"}, status_code=400)

    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    locations = body.get("locations", [])
    if not isinstance(locations, list):
        return JSONResponse({"error": "invalid payload"}, status_code=400)
    if not locations:
        return JSONResponse({"result": "ok"})
    if len(locations) > MAX_LOCATION_POINTS:
        _log_oversized(user_id, "points")
        return JSONResponse({"error": "batch too large"}, status_code=413)

    skipped: list[str] = []
    try:
        with location.connect(db_path) as conn:
            # Refresh places from DB (picks up web UI changes without restart)
            # Under the write lock, so a history delete in the web process is
            # either whole before this batch or whole after it.
            conn.execute("BEGIN IMMEDIATE")
            deleted = location.db.get_deleted_ranges(conn)
            places = location.db.get_places(conn)
            with _lock:
                _places_cache[user_id] = places

            for feature in locations:
                problem = _process_feature(conn, feature, places, deleted)
                if problem is not None:
                    skipped.append(problem)
            conn.commit()
    except Exception:
        logger.exception("Error processing location batch for %s", user_id)
        return JSONResponse({"error": "processing error"}, status_code=500)

    if skipped:
        # A malformed point is answered with the batch's 2xx rather than an
        # error, because the sender redelivers a refused batch unchanged and
        # would stall its queue behind it. The reasons name fields, never
        # values, so no coordinate reaches the log.
        logger.warning(
            "Skipped %d of %d location points for %s: %s",
            len(skipped), len(locations), user_id, "; ".join(sorted(set(skipped))),
        )

    if row_id is not None:
        _record_last_used(row_id, token_hash)
    return JSONResponse({"result": "ok"})


app.include_router(location_router)
app.include_router(sms_router)
app.include_router(whatsapp_router)


_NUMERIC_PROPERTIES = (
    "speed", "course", "horizontal_accuracy", "vertical_accuracy",
    "altitude", "battery_level",
)
_TEXT_PROPERTIES = ("wifi", "client_id")


def _finite_number(value) -> float | None:
    """``value`` as a float, or None when it is not a finite real number.

    A bool is refused although it is an int; an int too large for a float is
    refused rather than handed to SQLite, which cannot bind it either.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _storable_text(value: str | None) -> str | None:
    """``value``, None when empty, with what UTF-8 cannot hold replaced.

    JSON can escape half a surrogate pair, which SQLite refuses to bind.
    """
    return value.encode("utf-8", "replace").decode("utf-8") if value else None


# The ISO forms SQLite's date functions read. Python accepts more (`-0700`,
# `+02`, basic format, week dates, offsets past 14:59), and for those
# `julianday` is NULL.
_SQLITE_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-](0\d|1[0-4]):[0-5]\d)"
)
_SQLITE_MAX_OFFSET = timedelta(hours=14, minutes=59)


def _storable_timestamp(timestamp) -> str | None:
    """The timestamp to store for an ISO-8601 string with a UTC offset, or None.

    An offset-free time cannot be placed on the timeline, and the state
    machine subtracts it from offset-aware ones. Epoch numbers are refused
    too: SQLite's ``julianday`` would take a number for a Julian day. A form
    SQLite reads is stored as sent; any other is rewritten as the same
    instant in one it does (ISSUE-1076), keeping the sender's offset unless
    SQLite cannot carry it (seconds, or past 14:59). A time whose UTC instant
    falls outside years 1 to 9999 is refused, since no form can hold it, and
    so is a string longer than any time needs.
    """
    if not isinstance(timestamp, str) or len(timestamp) > MAX_TIMESTAMP:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp)
        offset = parsed.utcoffset()
        if offset is None:
            return None
        instant = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    if _SQLITE_TIMESTAMP.fullmatch(timestamp):
        return timestamp
    whole_minutes = not (offset.seconds % 60 or offset.microseconds)
    if whole_minutes and abs(offset) <= _SQLITE_MAX_OFFSET:
        return parsed.isoformat()
    return instant.isoformat()


def _read_feature(feature) -> tuple[dict | None, str | None]:
    """The fields of one Overland feature, checked, or why it was refused.

    Returns ``(fields, None)`` or ``(None, reason)``. The reason names the
    field and never its value, since it is logged.
    """
    if not isinstance(feature, dict):
        return None, "feature is not an object"
    geom = feature.get("geometry")
    if not isinstance(geom, dict):
        return None, "geometry is not an object"
    coords = geom.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        return None, "coordinates missing"
    lon = _finite_number(coords[0])
    lat = _finite_number(coords[1])
    if lon is None or lat is None or not -180 <= lon <= 180 or not -90 <= lat <= 90:
        return None, "coordinates not a valid position"

    props = feature.get("properties")
    if props is None:
        props = {}
    if not isinstance(props, dict):
        return None, "properties is not an object"

    fields: dict = {"lat": lat, "lon": lon, "props": props}
    if "timestamp" in props:
        stored = _storable_timestamp(props["timestamp"])
        if stored is None:
            return None, "timestamp is not an ISO time with an offset"
        fields["timestamp"] = stored
    else:
        fields["timestamp"] = iso_now()

    for name in _NUMERIC_PROPERTIES:
        value = props.get(name)
        if value is None:
            fields[name] = None
            continue
        number = _finite_number(value)
        if number is None:
            return None, f"{name} is not a number"
        fields[name] = number

    for name in _TEXT_PROPERTIES:
        value = props.get(name)
        if value is not None and not isinstance(value, str):
            return None, f"{name} is not a string"
        fields[name] = _storable_text(value)
    if fields["wifi"]:
        fields["wifi"] = fields["wifi"][:MAX_TRACKER_TEXT]
    if fields["client_id"] and len(fields["client_id"]) > MAX_CLIENT_ID:
        return None, "client_id is too long"

    # Overland uses a "motion" array and/or an "activity" string; the first
    # motion state wins.
    motion = props.get("motion")
    if motion and isinstance(motion, list):
        if not isinstance(motion[0], str):
            return None, "motion is not a list of strings"
        fields["activity_type"] = motion[0]
    else:
        activity = props.get("activity")
        if activity is not None and not isinstance(activity, str):
            return None, "activity is not a string"
        fields["activity_type"] = activity
    fields["activity_type"] = _storable_text(fields["activity_type"])
    if fields["activity_type"]:
        fields["activity_type"] = fields["activity_type"][:MAX_TRACKER_TEXT]

    return fields, None


def _process_feature(
    conn: sqlite3.Connection,
    feature,
    places: list,
    deleted: list[tuple[float, float]] = (),
) -> str | None:
    """Process a single GeoJSON Feature from Overland.

    Returns None once the point is handled (stored, or recognised as a
    replay, a redundant declared point or one from a time the user deleted),
    or the reason it was refused without being stored. A refusal never raises, so one bad point cannot
    roll back the rest of its batch.

    ``conn`` is the per-user ``location.db`` connection, so no
    ``user_id`` parameter is needed — the file is the user scope.
    """
    fields, problem = _read_feature(feature)
    if problem is not None:
        return problem

    lat, lon = fields["lat"], fields["lon"]
    props = fields["props"]
    timestamp = fields["timestamp"]
    recorded = _parse_ts(timestamp).timestamp()
    if location.db.in_deleted_range(deleted, recorded):
        # The user deleted this time (#1399). A phone sends a batch again when
        # the answer was lost, and its `client_id`s went with the rows.
        return None
    activity_type = fields["activity_type"]

    speed = fields["speed"]
    if speed is not None and speed < 0:
        speed = None

    course = fields["course"]
    if course is not None and course < 0:
        course = None

    accuracy = fields["horizontal_accuracy"]
    vertical_accuracy = fields["vertical_accuracy"]

    # A wifi-zone point is a coordinate the client *declares* while the device
    # is on the configured home SSID, not a fix it took — so it has no
    # altitude, and the -1 the shell puts in that slot is its "unknown" rather
    # than a datum. Match on the marker the client already sends, never on the
    # value: -1 m is a legitimate altitude (Death Valley, the Salton Sea, most
    # of the Netherlands).
    wifi_zone = bool(props.get("wifi_zone"))

    if wifi_zone and is_redundant_declared_point(
        _recent_pings_for_declared_check(conn), timestamp, lat, lon,
    ):
        # The stay is already on record and nothing about it has changed.
        # Returning before the insert also skips the state machine, which is
        # correct: this point is not an arrival, and running it again would
        # only re-count a place the machine is already sitting on.
        return None

    altitude = fields["altitude"]
    if wifi_zone:
        # Both halves go: the shell sends a vertical accuracy of 0 with the
        # declared point, and an accuracy of zero metres beside a NULL altitude
        # would tell a later reader the device took a perfect vertical fix.
        altitude = None
        vertical_accuracy = None
    elif vertical_accuracy is not None and vertical_accuracy < 0:
        # iOS reports a negative vertical accuracy to say the altitude beside
        # it is invalid — the same negative-sentinel convention speed and
        # course are scrubbed by above. The signal itself is kept, since it is
        # the reason the altitude is gone.
        altitude = None

    # Accuracy gate: only use good pings for place matching and state updates.
    # Low-accuracy pings are still stored for history so the map isn't empty.
    threshold = (
        _config.location.accuracy_threshold_m
        if _config is not None else DEFAULT_ACCURACY_THRESHOLD_M
    )
    low_accuracy = accuracy is not None and accuracy > threshold

    if low_accuracy:
        place = None
        place_id = None
    else:
        place = resolve_place(lat, lon, places)
        place_id = place.id if place else None

    ping_id = location.db.insert_ping(
        conn, timestamp, lat, lon,
        altitude=altitude,
        accuracy=accuracy,
        vertical_accuracy=vertical_accuracy,
        speed=speed,
        course=course,
        battery=fields["battery_level"],
        activity_type=activity_type,
        wifi=fields["wifi"],
        wifi_zone=wifi_zone,
        place_id=place_id,
        source="overland",
        client_id=fields["client_id"],
    )

    if ping_id == 0:
        # Already stored under this client_id — a batch the device sent, and
        # kept, because our acknowledgement never arrived. Returning here is
        # the point of the id: running the state machine again would count a
        # resent point as a second arrival and manufacture a visit.
        return None

    if any(until > recorded for _since, until in deleted):
        # Recorded before time the user deleted and sent after it. The delete
        # ended the visit there, so running the state machine on this point
        # would open one across that time. The reconciler builds its visit.
        return None

    if low_accuracy:
        # Don't let a jittery ping move the state machine. The ping keeps its
        # place_id=NULL for history and stats.
        return None

    _update_state_machine(conn, ping_id, place_id, place, timestamp)
    return None


def _update_state_machine(
    conn: sqlite3.Connection,
    ping_id: int,
    new_place_id: int | None,
    new_place,
    timestamp: str,
) -> None:
    """Run the state machine for visit tracking.

    Uses two asymmetric thresholds:
    - opening a visit: ``HYSTERESIS_THRESHOLD`` consecutive pings at the new
      place (filters walk-bys and single-ping GPS spikes).
    - closing an open visit: continuous "away" time must reach
      ``visit_exit_minutes`` (filters GPS drift while stationary). A single
      ping back at the place resets the away clock.
    """
    state = location.db.get_location_state(conn)
    exit_minutes = (
        _config.location.visit_exit_minutes
        if _config is not None else DEFAULT_VISIT_EXIT_MINUTES
    )

    if state is None:
        visit_id = None
        if new_place_id is not None:
            visit_id = location.db.open_visit(
                conn, new_place_id, new_place.name, timestamp,
            )

        location.db.set_location_state(
            conn,
            current_place_id=new_place_id,
            current_visit_id=visit_id,
            consecutive_count=1,
            last_ping_place_id=new_place_id,
            exit_started_at=None,
        )
        location.db.update_ping_place(conn, ping_id, new_place_id, visit_id)
        return

    current_place_id = state.current_place_id
    current_visit_id = state.current_visit_id

    if current_place_id is not None and new_place_id == current_place_id:
        # Back at (or still at) the current place — clear exit timer.
        if current_visit_id is not None:
            location.db.increment_visit_ping_count(conn, current_visit_id)
        location.db.set_location_state(
            conn,
            current_place_id=current_place_id,
            current_visit_id=current_visit_id,
            consecutive_count=0,
            last_ping_place_id=new_place_id,
            exit_started_at=None,
        )
        location.db.update_ping_place(
            conn, ping_id, new_place_id, current_visit_id,
        )
        return

    # This ping is away from (or different from) the current place.
    # 1) Check if the current visit should close based on dwell exit.
    # 2) Independently, build up hysteresis for opening a new visit.

    exit_started_at = state.exit_started_at
    should_close = False
    close_exit_ts = timestamp

    if current_visit_id is not None:
        if exit_started_at is None:
            exit_started_at = timestamp
        away_sec = (_parse_ts(timestamp) - _parse_ts(exit_started_at)).total_seconds()
        if away_sec >= exit_minutes * 60:
            should_close = True
            close_exit_ts = exit_started_at

    if new_place_id == state.last_ping_place_id:
        consecutive = state.consecutive_count + 1
    else:
        consecutive = 1

    open_new = (
        new_place_id is not None
        and new_place is not None
        and consecutive >= HYSTERESIS_THRESHOLD
    )

    # Opening at a *different* named place always closes the old visit, even
    # if the dwell threshold isn't met yet — the user clearly moved.
    if open_new and current_visit_id is not None:
        should_close = True
        # If we never recorded an exit start (user teleported directly from
        # place A to place B), fall back to this ping's timestamp.
        close_exit_ts = exit_started_at or timestamp

    if should_close:
        location.db.close_visit(conn, current_visit_id, close_exit_ts)
        current_place_id = None
        current_visit_id = None
        exit_started_at = None

    if open_new:
        new_visit_id = location.db.open_visit(
            conn, new_place_id, new_place.name, timestamp,
        )
        location.db.set_location_state(
            conn,
            current_place_id=new_place_id,
            current_visit_id=new_visit_id,
            consecutive_count=0,
            last_ping_place_id=new_place_id,
            exit_started_at=None,
        )
        location.db.update_ping_place(conn, ping_id, new_place_id, new_visit_id)
        return

    location.db.set_location_state(
        conn,
        current_place_id=current_place_id,
        current_visit_id=current_visit_id,
        consecutive_count=consecutive,
        last_ping_place_id=new_place_id,
        exit_started_at=exit_started_at,
    )
    # Ping keeps its observed place_id; visit_id follows the open visit if any.
    location.db.update_ping_place(conn, ping_id, new_place_id, current_visit_id)


# =============================================================================
# Place resolution (lives in geo, shared with the day summary)
# =============================================================================

from istota.geo import _parse_ts, resolve_place  # noqa: E402
