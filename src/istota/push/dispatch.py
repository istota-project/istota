"""One background sweeper for inbox alerts, delayed chat and badge repair.

No write transaction spans APNs or relay I/O. Flags are acknowledged after attempts,
including failures; chat watermarks stop at the delay cutoff. A process killed
between a send and its acknowledgement can repeat that alert on restart.
"""

import importlib.util
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from istota import db, user_profiles
from istota.config import Config
from istota.lib.markdown_plain import to_plain_text
from istota.notifications import keepers, sources, store
from istota.push import delivery, devices, envelope, preferences
from istota.rooms.private_replies import (
    asks_about_web_address, is_draft_review_reference, is_job_approval_reference, is_note_of_another,
    is_relic_share_reference, is_secret_link_reference,
)

logger = logging.getLogger(__name__)
# Enough source for 180 characters of preview, and a bound on the flattening work.
_PREVIEW_SOURCE_MAX = 4000
SECRET_LINK_PUSH_BODY = "A link you asked for is in the chat"
RELIC_SHARE_PUSH_BODY = "The link to a page you shared is in the chat"
DRAFT_REVIEW_PUSH_BODY = "An email is waiting for your approval"
JOB_APPROVAL_PUSH_BODY = "A scheduled job is waiting for your approval"
WEB_ADDRESS_PUSH_BODY = "A web address is waiting for your approval"
# On a keeper's copy of a pending row: the name of the account the row is on.
_KEPT_LABEL = "kept_label"
# On a question about a web address that a task was not let open.
_WEB_ADDRESS = "web_address"
_warned_unavailable = False
_warned_signing_key = False
_dispatch_lock = threading.Lock()


def _notification_pushes(rows: list[dict], badge: int, preview: bool, oldest: float):
    for row in rows:
        if row["state"] != "open" or _timestamp(row["updated_at"]) < oldest:
            continue
        target = {"kind": "notification", "notification_id": row["id"]}
        title, body = row["title"], to_plain_text(row["body"][:_PREVIEW_SOURCE_MAX])
        account = row.get(_KEPT_LABEL)
        if account is not None:
            # A stranger's mail can be in the row, and its link leads into the account's own rooms.
            title = f"{account}: {keepers.push_title(row['source'], title)}"
            body = keepers.PUSH_POINTER
        elif sources.is_safe_path(row["link"]):
            target["link"] = row["link"]
        if not preview:
            title, body = "Something needs your attention", ""
        yield delivery.alert(title, body, badge, thread="notif:" + row["source"], group=None, target=target)


def _chat_pushes(rows: list[dict], badge: int, preview: bool, oldest: float):
    rooms = {}
    for row in rows:
        if _timestamp(row["created_at"]) >= oldest:
            rooms.setdefault(row["room_token"], []).append(row)
    for token, messages in rooms.items():
        newest = messages[-1]
        name = newest["room_name"] or "Chat"
        title = name if preview else "New message in " + name
        if not preview:
            body = ""
        elif is_secret_link_reference(newest.get("delivery_reference")):
            # The row's body is a live link; the lock screen is outside the room.
            body = SECRET_LINK_PUSH_BODY
        elif is_relic_share_reference(newest.get("delivery_reference")):
            body = RELIC_SHARE_PUSH_BODY
        elif is_draft_review_reference(newest.get("delivery_reference")):
            # A held mail notice carries live review links, for the same reason.
            # `unread_rooms_since` already leaves it out (#1332); kept as a backstop.
            body = DRAFT_REVIEW_PUSH_BODY
        elif is_job_approval_reference(newest.get("delivery_reference")):
            # A job's approval notice carries a live link too; also kept out upstream.
            body = JOB_APPROVAL_PUSH_BODY
        elif newest.get(_WEB_ADDRESS):
            # The address may be the private data itself.
            body = WEB_ADDRESS_PUSH_BODY
        else:
            # Stripped before _sanitize truncates, so markup cannot spend the budget.
            body = to_plain_text(newest["body"][:_PREVIEW_SOURCE_MAX])
            if len(messages) > 1:
                body = f"{len(messages)} new messages: {body}"
        target = {"kind": "chat", "room_token": token}
        if newest["room_id"] is not None:
            target["room_id"] = newest["room_id"]
        group = "room:" + token
        yield delivery.alert(title, body, badge, thread=group, group=group, target=target)


def _timestamp(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _tick_ceiling(conn, delay_s: int, *, now: float | None = None) -> int:
    cutoff = datetime.fromtimestamp(
        (time.time() if now is None else now) - delay_s, timezone.utc,
    ).isoformat()
    return int(conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM messages WHERE julianday(created_at) <= julianday(?)",
        (cutoff,),
    ).fetchone()[0])


def _prepare(config: Config, device: dict, logical, now: float, signing_key):
    """A PreparedPush, or the DeliveryError to record in its place.

    A legacy envelope that cannot fit still raises, as it did when payloads
    were built before sending: nothing for this user is sent.
    """
    try:
        return delivery.build_delivery(config, device, logical, now=now, signing_key=signing_key)
    except delivery.DeliveryError as error:
        return error


def _send(config: Config, device: dict, prepared):
    # A removal or account switch during an earlier send must apply before the
    # next alert. APNs itself cannot participate in the registration transaction.
    with db.get_db(config.db_path) as conn:
        current = conn.execute(
            "SELECT enrollment_state FROM push_devices WHERE id = ? AND user_id = ? AND created_at = ?",
            (device["id"], device["user_id"], device["created_at"]),
        ).fetchone()
    if current is None or devices.held_for_repair(config.push.delivery, dict(current)):
        return
    if not devices.registration_authorized(config, device):
        return
    if isinstance(prepared, delivery.DeliveryError):
        logger.warning("Native push payload refused device=%s: %s", device["id"], prepared.cause or prepared.reason)
        with db.get_db(config.db_path) as conn:
            devices.record_refusal(conn, device, prepared.reason)
        return
    result = delivery.send_prepared(config, device, prepared)
    with db.get_db(config.db_path) as conn:
        devices.record_result(conn, device["id"], result, credentials_dir=devices.relay_credentials_dir(config),
                              kind=prepared.kind)


def _dispatch_user(config: Config, user_id: str, pending: list[dict], ceiling: int, now: float,
                   signing_key=None):
    # The rows of an account the user keeps have other readers still to come (`run_push_dispatch`).
    own = [row for row in pending if _KEPT_LABEL not in row]
    with db.get_db(config.db_path) as conn:
        # Under relay delivery a device in repair is skipped until it registers again.
        registered = [device for device in devices.devices_for_user(conn, user_id)
                      if not devices.held_for_repair(config.push.delivery, device)]
        if not registered:
            store.clear_push_pending(conn, [], snapshots=own)
            return
        profile = user_profiles.get_profile(config.db_path, user_id, conn=conn)
        fallback = config.users.get(user_id)
        setting = getattr(profile or fallback, "push_chat_alerts", "alerts")
        preview = getattr(profile or fallback, "push_preview", True)
        state = conn.execute(
            "SELECT last_pushed_message_id FROM push_state WHERE user_id = ?", (user_id,),
        ).fetchone()
        floor = int(state[0]) if state else ceiling
        badge = preferences.push_badge_count(
            conn, user_id, accounts=keepers.accounts_kept_by(conn, config, user_id),
            profile=profile or fallback,
        )
        categories = preferences.stored_inbox_categories(getattr(profile or fallback, "push_inbox_categories", {}))
        chat = [row for row in db.unread_rooms_since(conn, user_id, "web", floor, ceiling)
                if preferences.effective_room_mode(setting, row["push_notifications"]) == "alerts"
                # Its own notice announces it, and the body is a stranger's mail.
                and not is_note_of_another(conn, row["delivery_reference"], user_id)]
        if chat:
            handles = {}
            for row in chat:
                row[_WEB_ADDRESS] = asks_about_web_address(conn, row["delivery_reference"])
                if row["room_id"] is None and _timestamp(row["created_at"]) >= now - config.push.max_age_seconds:
                    token = row["room_token"]
                    if token not in handles:
                        handles[token] = db.ensure_web_chat_handle(
                            conn, user_id, token, row["room_name"] or "Chat",
                        ).id
                    row["room_id"] = handles[token]
    oldest = now - config.push.max_age_seconds
    # Materialize before sending: malformed content must not partly send a user
    # and then repeat its successful alerts on every subsequent tick.
    enabled = [row for row in pending if categories.get(row["source"], True)]
    alerts = list(_notification_pushes(enabled, badge, preview, oldest))
    if chat:
        alerts.extend(_chat_pushes(chat, badge, preview, oldest))
    # Sealed with this user's own build time: earlier users' sends can outlast an envelope's 300 s.
    sealed_at = time.time()
    outgoing = []
    for device in registered:
        builds = [_prepare(config, device, logical, sealed_at, signing_key) for logical in alerts]
        if not alerts and device["last_badge"] != badge:
            builds.append(_prepare(config, device, delivery.badge_only(badge), sealed_at, signing_key))
        outgoing.append((device, builds))
    for device, builds in outgoing:
        for prepared in builds:
            _send(config, device, prepared)
    with db.get_db(config.db_path) as conn:
        store.clear_push_pending(conn, [], snapshots=own)
        conn.execute(
            "INSERT INTO push_state (user_id, last_pushed_message_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_pushed_message_id = "
            "MAX(push_state.last_pushed_message_id, excluded.last_pushed_message_id), "
            "updated_at = excluded.updated_at",
            (user_id, max(floor, ceiling), db.iso_utc_now()),
        )


def _signing_key(config: Config):
    """The private deployment's signing key, read once per sweep; None and one warning if unreadable."""
    global _warned_signing_key
    if config.push.content != "private":
        return None
    try:
        key = envelope.load_signing_key(config.push.signing_key_path)
    except envelope.KeyFileError as exc:
        if not _warned_signing_key:
            logger.warning("Private push signing key unreadable, sending only the generic alert: %s", exc)
            _warned_signing_key = True
        return None
    _warned_signing_key = False
    return key


def _by_reader(conn, config: Config, pending: list[dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """The batch under whoever is told of each row, and the rows told to keepers."""
    grouped: dict[str, list[dict]] = {}
    kept: list[dict] = []
    keepings: dict[str, keepers.Keeping | None] = {}
    for row in pending:
        account = row["user_id"]
        if account not in keepings:
            try:
                keepings[account] = keepers.keeping_for(conn, config, account)
            except Exception as exc:
                logger.warning("Could not read who answers for %s (%s); pushing to the account",
                               account, type(exc).__name__)
                keepings[account] = None
        keeping = keepings[account]
        if keeping is None or not keeping.members:
            grouped.setdefault(account, []).append(row)
            continue
        kept.append(row)
        copy = {**row, _KEPT_LABEL: keepers.account_label(config, account)}
        for member in keeping.members:
            grouped.setdefault(member, []).append(copy)
    return grouped, kept


def run_push_dispatch(config: Config) -> None:
    """Best-effort sweep; a broken user cannot stop another user's delivery."""
    global _warned_unavailable
    if not _dispatch_lock.acquire(blocking=False):
        return
    try:
        if config.push.delivery == "relay":
            # The relay holds the APNs key and speaks HTTP/2 to Apple; nothing here needs either.
            unavailable = None if config.push.enabled else "enable push"
        elif (not config.push.enabled or importlib.util.find_spec("h2") is None
                or not config.push.apns_key_path or not Path(config.push.apns_key_path).is_file()):
            unavailable = "enable push, install h2 and configure the APNs key"
        else:
            unavailable = None
        if unavailable:
            if not _warned_unavailable:
                logger.warning("Native push unavailable: %s", unavailable)
                _warned_unavailable = True
            return
        with db.get_db(config.db_path) as conn:
            if not devices.any_devices(conn):
                return
        signing_key = _signing_key(config)
        with db.get_db(config.db_path) as conn:
            now = time.time()
            ceiling = _tick_ceiling(conn, config.push.chat_delay_seconds, now=now)
            pending = store.take_pending_pushes(conn, config.push.alert_batch_limit)
            users = {row[0] for row in conn.execute("SELECT DISTINCT user_id FROM push_devices")}
            grouped, kept = _by_reader(conn, config, pending)
        for user_id in sorted(users | grouped.keys()):
            try:
                _dispatch_user(config, user_id, grouped.get(user_id, []), ceiling, now, signing_key)
            except Exception as exc:
                logger.warning("Native push user sweep failed user=%s: %s", user_id, type(exc).__name__)
        if kept:
            with db.get_db(config.db_path) as conn:
                store.clear_push_pending(conn, [], snapshots=kept)
    except Exception as exc:
        logger.warning("Native push sweep failed: %s", type(exc).__name__)
    finally:
        _dispatch_lock.release()
