"""A connected third-party service whose stored credential stopped working.

Three services: Garmin, the user-scoped Nextcloud OAuth pair (ISSUE-333), and
Google Workspace (ISSUE-1125).

Garmin. A six-hourly sync hits an auth error,
`garmin.mark_token_error` wipes the OAuth blob so the settings card stops
claiming "Connected", and nothing at all is pushed — the "row, no push" half of
the inventory. Worse than merely silent: `health/jobs.py` renders the sync job
only for a user who *has* stored tokens, so the scheduler's idempotent sync pass
deletes the job row on its next tick and the failure stops recurring. The row
has to be written at the moment of the error, because there will not be a second
one.

Nextcloud. The web login's OAuth pair is deleted by a refresh rejection or by a
key rotation, and the login callback is the only thing that ever writes it — so,
exactly like Garmin, the moment of the error is the only moment anything knows.
`web_tokens.note_credential_lost` writes and delivers; `web_tokens.store_tokens`
closes on the next successful login, and the settings Disconnect handler closes
on a deliberate teardown.

Google. A refresh Google answers with `invalid_grant` (a revoked grant, or a
Testing-status OAuth app's seven-day expiry) marks the token row refused rather
than deleting it, so the card keeps the grant and nothing calls the token
endpoint again; `google_tokens.access_token_for` raises the row once, on the
call that set the mark. A reconnect (`upsert_google_token`) or a disconnect
clears the condition, and the callback and the disconnect route close the row.

**`object_id` is a service name, not an integer**, so it gets the explicit
segment check the spec asks for in place of the `int()` coercion the other
sources use: only a name in `SERVICES` below is ever rendered. The reconnect
link is now per-service rather than the one fixed path it began as, but it is
still **code-owned** — `RECONNECT_HREFS` is a literal table keyed by the same
allowlist, so `object_id` selects a path and never supplies one, and an
unknown name is refused before the lookup. `SAFE_PATH_RE` remains the runtime
backstop behind that rather than the check.

The consequence sentence and the remedy sentence are per service too, because
the services fail differently: Garmin stops collecting data, Nextcloud loses
nothing and silently changes how two features behave, and Google stops every
feature that uses the account. A warning that describes the wrong failure is
worse than a generic one.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from . import _common

if TYPE_CHECKING:
    from pathlib import Path

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

SOURCE = "connected_service"

# `secret`, matching the schema comment: the object being watched is the stored
# credential, not the remote account.
OBJECT_TYPE = "secret"

# Only the user can fix either of these, and both get worse the longer they
# stand — Garmin loses data, Nextcloud misattributes messages the user wrote.
SEVERITY = "warning"

# Where "Reconnect" goes, per service. A frontend-relative path, not an API one;
# `NotificationItem` renders it as `{base}{href}`, and `SAFE_PATH_RE` is enforced
# on it at runtime on every view.
#
# Garmin's is the settings page, which mounts its card
# (`web/src/routes/settings/+page.svelte` → `GarminCard`) and holds the whole
# reconnect flow inline. Nextcloud's is not: its reconnect *is* an OAuth
# authorize round trip, and the settings card is where the user was already told
# to log out and back in — linking there returns them to the mystery rather than
# to the remedy. `/reconnect` is the auth route that runs the flow and comes back
# with the session intact (ISSUE-333).
RECONNECT_HREFS: dict[str, str] = {
    "garmin": "/settings/connections",
    "nextcloud": "/reconnect",
    "google": "/settings/connections",
}

# Retained as the fallback for a service with no entry above, and because it is
# the spelling the original single-service version of this module exported.
RECONNECT_HREF = "/settings/connections"

# The allowlist that stands in for `int()` here. Keys are the `object_id` values
# this source may carry; the value is what the user calls the service.
SERVICES: dict[str, str] = {
    "garmin": "Garmin Connect",
    "nextcloud": "Nextcloud",
    "google": "Google Workspace",
}

_ACTION_LABELS: dict[str, str] = {}

_DEFAULT_ACTION_LABEL = "Reconnect"

# What stops working, per service, in the user's own terms. Garmin's is a sync
# that stops and data that stops arriving; Nextcloud's is neither — nothing is
# lost and nothing stops, two features silently change behaviour. Saying "no new
# data is coming in" there would be false, and a warning that describes the wrong
# failure is worse than a generic one.
_CONSEQUENCE: dict[str, str] = {
    "garmin": (
        "The stored {label} credentials were rejected, so syncing has stopped "
        "and no new data is coming in."
    ),
    "nextcloud": (
        "The stored {label} connection was lost, so messages you send from web "
        "chat are being reposted by the bot instead of appearing under your own "
        "name, and read state is no longer syncing with Talk."
    ),
    "google": (
        "Google refused the stored {label} connection, so nothing that uses your "
        "Google account works until you reconnect."
    ),
}

_DEFAULT_CONSEQUENCE = (
    "The stored {label} credentials were rejected, so syncing has stopped "
    "and no new data is coming in."
)

# The closing sentence, per service — the remedy differs, so the instruction has
# to as well.
_REMEDY: dict[str, str] = {
    "garmin": "Reconnect under Settings → Connections.",
    "nextcloud": "Reconnect to restore both — it takes one round trip and keeps you signed in.",
    "google": "Reconnect under Settings → Connections.",
}

_DEFAULT_REMEDY = "Reconnect under Settings → Connections."

# `notification_store._STALE_SWEEP_BUSY_TIMEOUT_MS`, for the same reason: see
# :func:`close_for_service`.
_CLOSE_BUSY_TIMEOUT_MS = 2000

# What the never-raises guards below exist to absorb: the framework DB was locked,
# gone or full at the moment the row went to be written. Anything else reaching
# one of them is a defect in *this* frame rather than a service that stopped
# working, and the two must not be the same journal line (ISSUE-460).
#
# Narrowing the catch itself is not an option — a dead credential must not become
# a traceback out of the sync engine or out of a token refresh, which is the whole
# reason these helpers exist. So the catch stays blanket and the *level* carries
# the distinction.
#
# `OperationalError` rather than `sqlite3.Error`: the siblings under that base are
# `ProgrammingError` ("Cannot operate on a closed database"), `IntegrityError` and
# `DataError`, which are the same class of defect as the `TypeError` this issue was
# filed about and must not be filed under "the database was busy". The residual
# ambiguity is priced in rather than missed — SQLite reports `no such column` as an
# `OperationalError` too, so a migration that renames one out from under this
# module still reads as operational here. There is no finer split in the DBAPI, and
# the alternative is losing the busy case, which is the one that actually happens.
#
# Live on the `write` and `close` legs only. `raise_notification` absorbs its own
# DB failures (`notification_store.raise_notification`), so nothing sqlite-shaped
# survives the call to reach :func:`raise_for_service` — everything arriving there
# is a defect by construction, and this tuple is why that stays true if someone
# widens it later.
_EXPECTED_FAILURES = (sqlite3.OperationalError, OSError)


def _log_swallowed(action: str, service: str, user_id: str, exc: Exception) -> None:
    """One spelling of 'this failed and the caller will never find out'."""
    if isinstance(exc, _EXPECTED_FAILURES):
        logger.warning(
            "could not %s the %s notification for %r", action, service, user_id,
            exc_info=True,
        )
        return
    logger.error(
        "could not %s the %s notification for %r: unexpected %s, so the alert was "
        "dropped by a bug here rather than by the failure this guard is for",
        action, service, user_id, type(exc).__name__, exc_info=True,
    )


def dedup_key(service: str) -> str:
    """``service:{name}``.

    The prefix is deliberately not ``OBJECT_TYPE``, unlike the integer-keyed
    sources: the object type is ``secret``, because what is being watched is the
    stored credential, while the key names the service the user reconnects.
    """
    return _common.object_dedup_key("service", service)


def label_for(service: str) -> str:
    return SERVICES.get(service, service or "a connected service")


def title_for(service: str) -> str:
    return f"{label_for(service)} needs to be reconnected"


def reconnect_href(service: str) -> str:
    return RECONNECT_HREFS.get(service, RECONNECT_HREF)


def body_for(service: str, reason: str = "") -> str:
    """The stored body, which is also what the push says."""
    from istota.confirmations import flatten

    label = label_for(service)
    detail = flatten(reason or "")[:200]
    lead = _CONSEQUENCE.get(service, _DEFAULT_CONSEQUENCE).format(label=label)
    parts = [lead, f"Error: {detail}" if detail else "", _REMEDY.get(service, _DEFAULT_REMEDY)]
    return "\n\n".join(part for part in parts if part)


def _row_kwargs(service: str, reason: str) -> dict:
    """The row itself, spelled once for all three entry points below."""
    return _common.row_kwargs(
        source=SOURCE,
        dedup_key=dedup_key(service),
        title=title_for(service),
        body=body_for(service, reason),
        severity=SEVERITY,
        actionable=True,
        object_type=OBJECT_TYPE,
        object_id=service,
        params={"service": service, "reason": reason},
    )


def write(
    conn: "sqlite3.Connection",
    user_id: str,
    *,
    service: str,
    reason: str = "",
) -> "RaiseResult | None":
    """Write the row on the caller's connection, inside its transaction."""
    from istota.notifications.store import write_notification

    return write_notification(conn, user_id, **_row_kwargs(service, reason))


def raise_for_service(
    config: "Config", user_id: str, service: str, reason: str = "",
) -> int | None:
    """Write the row and hand its push to the daemon, on a connection of this call's own.

    Opening a connection here is safe: `sync_garmin` holds no framework-DB
    transaction at any of its three call sites (it reaches the framework DB only
    through `secrets_store`, whose helpers each open and close their own), and
    `web_tokens.note_credential_lost` reaches it only through that module's own
    short-lived `_connect`, and calls this outside the per-user refresh lock.

    Handed off rather than sent, whichever process this runs in: both callers
    run in the web process (the token refresh, and the Health page's Garmin
    Sync now), which holds no WhatsApp bridge, and a send from there over a
    Baileys route fails definitely and refuses every later push of this row on
    WhatsApp (ISSUE-702). From the daemon the push goes out on the next tick.

    Never raises: the whole point of this source is a sync that failed, and the
    failure must not turn into a traceback out of the sync engine. The guard is
    here rather than only in the store because `_row_kwargs` is evaluated in
    *this* frame, outside the store's own — and so is the splat into
    `write_notification`, which is why a signature change there would surface as
    a `TypeError` this handler catches and the store's never sees. Swallowing it
    at the same level as a locked database is what ISSUE-460 was: see
    :func:`_log_swallowed` for the split.
    """
    try:
        from istota import db
        from istota.notifications.store import hand_to_daemon, write_notification

        with db.get_db(config.db_path) as conn:
            result = write_notification(conn, user_id, **_row_kwargs(service, reason))
            hand_to_daemon(conn, [result])
        return result.notification_id if result is not None else None
    except Exception as exc:
        _log_swallowed("raise", service, user_id, exc)
        return None


def write_for_service(
    db_path: "Path", user_id: str, service: str, reason: str = "",
) -> None:
    """Write the row and deliver nothing, on a connection of this call's own.

    For the skill-CLI leg of `sync_garmin`: a short-lived host-side process the
    skill proxy spawns, where `send_notification`'s Talk and ntfy fan-out does
    not belong. The *row* still has to be written there — this source exists
    because a Garmin auth failure removes the job that would have noticed it
    again, so "no config, no row" would leave the one process that saw the
    failure saying nothing at all. Same split the email skill CLI takes for a
    held outbound draft.

    Never raises, for the reason above, and distinguishes a defect from a
    locked database the same way.
    """
    try:
        from istota import db
        from istota.notifications.store import write_notification

        with db.get_db(db_path) as conn:
            write_notification(conn, user_id, **_row_kwargs(service, reason))
    except Exception as exc:
        _log_swallowed("write", service, user_id, exc)


def resolve_for_service(
    conn: "sqlite3.Connection", user_id: str, service: str, *, by: str,
) -> int:
    """Close the row for a service whose credentials are working again."""
    return _common.resolve_for(
        conn, user_id, SOURCE, OBJECT_TYPE, service, by=by,
    )


def close_for_service(db_path: "Path", user_id: str, service: str, *, by: str) -> None:
    """`resolve_for_service` for a caller that holds no connection at all.

    The close sites are `garmin.store_tokens`, `garmin.clear_tokens` and
    `garmin._write_back_rotation`, which reach the framework DB only through
    `secrets_store` or after their own transaction has closed — see
    :func:`raise_for_service` for why opening a connection there is safe. Never
    raises: closing an inbox row must not be able to fail a reconnect. Losing the
    short lock budget below is the expected half of that and stays a warning;
    anything else is logged as the defect it is.
    """
    try:
        from istota import db

        # A short lock budget rather than `get_db`'s 30-second default: this runs
        # inline in a Garmin sync's token write-back and in the settings page's
        # connect, and a close queued behind an unrelated writer would stall
        # either for half a minute. Losing the race is the case the resolver
        # backstop covers: the row goes `stale` on the next panel read instead
        # of `resolved` now.
        with db.get_db(db_path, busy_timeout_ms=_CLOSE_BUSY_TIMEOUT_MS) as conn:
            resolve_for_service(conn, user_id, service, by=by)
    except Exception as exc:
        _log_swallowed("close", service, user_id, exc)


class ConnectedServiceResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.notifications.sources import NotificationAction, NotificationView

        service = str(row.object_id or "").strip()
        if service not in SERVICES:
            logger.warning(
                "notification %s names an unknown service %r", row.id, row.object_id,
            )
            return None

        if _is_connected(config, row.user_id, service, conn):
            return None

        reason = ""
        if isinstance(row.params, dict):
            reason = str(row.params.get("reason") or "")

        return NotificationView(
            title=title_for(service),
            body=body_for(service, reason),
            severity=row.severity,
            actions=(
                NotificationAction(
                    id="reconnect",
                    label=_ACTION_LABELS.get(service, _DEFAULT_ACTION_LABEL),
                    kind="primary",
                    method="LINK", href=reconnect_href(service),
                ),
            ),
        )


def _is_connected(
    config: "Config", user_id: str, service: str, conn: "sqlite3.Connection",
) -> bool:
    """Whether the stored credential is usable again.

    Garmin and Nextcloud read the framework DB through their own status helper
    rather than through `conn`: `secrets_store` opens its own connection and is
    the only thing that knows how to decrypt. Both answer False when
    `ISTOTA_SECRET_KEY` is out of scope, which is the safe direction — an
    unreadable store leaves the row open rather than closing a warning nobody
    has acted on. Google reads `conn`, since its check decrypts nothing.
    """
    db_path = getattr(config, "db_path", None)
    if db_path is None:
        return False
    if service == "garmin":
        from istota.health import garmin

        return bool(garmin.get_status(db_path, user_id).get("connected"))
    if service == "nextcloud":
        # `token_status` reads the row without decrypting, so this answers
        # correctly in a process that has no `ISTOTA_WEB_TOKEN_KEY` — the panel
        # is served by the web unit, which does, but the resolver is also reached
        # by the store's liveness sweep and must not depend on that. A row that
        # is present but undecryptable reads as connected here and is deleted by
        # the next `get_access_token`, which raises the row again.
        from istota.webui import tokens as web_tokens

        return web_tokens.token_status(db_path, user_id) is not None
    if service == "google":
        # The condition is a refused row. No row is a deliberate disconnect,
        # which leaves nothing to reconnect, so it closes the notice too.
        from istota import db

        return db.google_token_state(conn, user_id) != "refused"
    return False


RESOLVER = ConnectedServiceResolver()
