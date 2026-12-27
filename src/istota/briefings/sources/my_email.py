"""The user's own mail, from one connected account per source.

Personal only: the kind is in neither ``GROUP_SOURCE_KINDS`` nor
``ALLOWED_SHARED_SOURCE_KINDS``, so a group briefing or a shared block refuses
it at save and at gather. Accounts are named by id rather than address:

- ``bot``: the user's mail in the bot mailbox, decided by the email skill's
  ``mine`` scope (plus-address, the user's own sender addresses, replies in
  their threads). The server-side criteria only narrow the fetch; the
  ownership filter decides what is returned. Fails closed without the
  framework DB, as the shared-pool ``email`` source does.
- ``google``: the user's Gmail inbox through their Google Workspace
  connection, read only with a ``gmail`` grant.
- ``imap:<id>``: one of the user's connected mail accounts (`mail.accounts`).
  The daemon decrypts its IMAP password through `resolve_for_daemon`, scoped
  on the briefing's user, and examines the account's default folder
  read-only. Every message there is the user's, so there is no ownership
  filter. An id that no longer resolves (deleted, turned off, another user's)
  reads as unavailable; the saved config is left as it is.

Every account leaves out the sign-in codes and password links Istota mails
(`mail.marks`).

Mail is written by strangers, so every result is marked untrusted and fenced at
prompt assembly. Source config::

    {"account": "bot"|"google"|"imap:<id>", "lookback_hours": 24}
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from istota.briefings.models import parse_my_email_account
from istota.briefings.sources import GatheredSource, SourceContext
from istota.mail import gmail_api
from istota.mail.gmail_message import gmail_email
from istota.mail.marks import is_auth_mail

logger = logging.getLogger(__name__)

KIND = "my_email"
MAX_MESSAGES = 50
DEFAULT_LOOKBACK_HOURS = 24
_GMAIL_LEVELS = ("readonly", "full")


def _empty(title: str, provenance: str, *, quiet: bool = False) -> GatheredSource:
    return GatheredSource(kind=KIND, title=title, provenance=provenance, ok=False, quiet=quiet)


def list_accounts(app_config, conn, user_id: str) -> list[dict]:
    """The accounts this user can pick for a ``my_email`` source.

    The bot address is always listed, unavailable only when the installation
    has no mailbox. Gmail is listed whenever Google Workspace is on, and is
    available once the user has granted Gmail read access.
    """
    from istota.mail.support import per_user_address

    address = per_user_address(app_config, user_id)
    imap_ready = bool(getattr(app_config.email, "imap_host", ""))
    bot_ready = bool(address) and imap_ready
    accounts = [{
        "id": "bot",
        "label": "Your bot address",
        "address": address,
        "available": bot_ready,
        "reason": "" if bot_ready else "Email is not set up on this installation.",
    }]
    gw = getattr(app_config, "google_workspace", None)
    if gw is not None and gw.enabled:
        level = _gmail_level(conn, app_config, user_id)
        if level in _GMAIL_LEVELS:
            reason = ""
        elif level is None:
            reason = "Connect Google in Settings, then allow Gmail access."
        else:
            reason = "Allow Gmail access for your Google connection in Settings."
        accounts.append({
            "id": "google",
            "label": "Gmail",
            "address": None,
            "available": level in _GMAIL_LEVELS,
            "reason": reason,
        })
    accounts.extend(_mail_account_choices(app_config, conn, user_id))
    return accounts


def _mail_account_choices(app_config, conn, user_id: str) -> list[dict]:
    """The user's enabled connected mail accounts. No host and no password."""
    from istota.mail import accounts as mail_accounts

    settings = app_config.mail_accounts
    choices = []
    for account in mail_accounts.list_accounts(conn, user_id):
        if not account.enabled:
            continue
        if not settings.enabled:
            reason = "Connected mail accounts are turned off on this installation."
        elif not account.has_imap_password:
            reason = "Set this account's password in Settings."
        else:
            reason = ""
        choices.append({
            "id": f"imap:{account.id}",
            "label": account.label or account.slug,
            "address": account.from_address or account.imap_username,
            "available": not reason,
            "reason": reason,
        })
    return choices


def account_refusal(app_config, user_id: str, account: object, *, stored: object = None) -> str | None:
    """Why a ``my_email`` source may not be saved naming ``account``, or None.

    An ``imap:<id>`` must be one of ``user_id``'s own accounts. ``stored`` is
    the value the source already holds: left unchanged, it passes, so an
    account deleted since does not block edits to the rest of the block. It
    still reads as unavailable until the user picks another.
    """
    try:
        parsed = parse_my_email_account(account)
    except ValueError as e:
        return str(e)
    if not isinstance(parsed, int) or account == stored:
        return None
    if app_config is None:
        return "mail accounts are unavailable"

    from istota import db
    from istota.mail import accounts as mail_accounts

    with db.get_db(app_config.db_path) as conn:
        row = mail_accounts.get_account_by_id(conn, user_id, parsed)
    if row is None:
        return "no such mail account"
    return None


def _gmail_level(conn, app_config, user_id: str) -> str | None:
    """None when Google is not connected, else the Gmail level the ceiling
    still allows ('off' if none)."""
    from istota.credentials.google_scopes import LEVEL_OFF, levels_from_scopes
    from istota.credentials.google_tokens import usable_scopes

    scopes = usable_scopes(conn, app_config, user_id)
    if scopes is None:
        return None
    return levels_from_scopes(scopes).get("gmail", LEVEL_OFF)


def resolve(config: dict, ctx: SourceContext) -> GatheredSource:
    try:
        lookback_hours = float(config.get("lookback_hours") or DEFAULT_LOOKBACK_HOURS)
    except (TypeError, ValueError):
        lookback_hours = float(DEFAULT_LOOKBACK_HOURS)
    try:
        account = parse_my_email_account(config.get("account"))
    except ValueError:
        return _empty("My email", "(unknown email account)")
    if ctx.conn is None:
        return _empty("My email", "(email skipped: no database to check ownership)")
    if account == "bot":
        return _resolve_bot(ctx, lookback_hours)
    if account == "google":
        return _resolve_gmail(ctx, lookback_hours)
    return _resolve_mail_account(ctx, account, lookback_hours)


# ---------------------------------------------------------------------------
# The bot mailbox
# ---------------------------------------------------------------------------


def _resolve_bot(ctx: SourceContext, lookback_hours: float) -> GatheredSource:
    from istota.briefings.sources.email import _since_date

    title = "My email"
    try:
        from imap_tools import AND

        from istota.mail.support import get_email_config
        from istota.skills.email import _mine_criteria, _scope_filter, list_emails
    except Exception as e:  # noqa: BLE001
        logger.warning("my_email: imports unavailable: %s", e)
        return _empty(title, "(email unavailable: email dependencies missing)")

    email_config = get_email_config(ctx.app_config)
    if not email_config or not getattr(email_config, "imap_host", ""):
        return _empty(title, "(email unavailable: no mailbox configured)")
    mine = _mine_criteria(ctx.app_config, email_config, ctx.user_id, ctx.conn)
    if mine is None:
        return _empty(title, "(email unavailable: no address routes to you)")

    folder = getattr(ctx.app_config.email, "poll_folder", "INBOX") or "INBOX"
    try:
        envelopes = list_emails(
            folder=folder, limit=None, config=email_config,
            criteria=AND(mine, date_gte=_since_date(lookback_hours, ctx.now)),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("my_email: envelope fetch failed: %s", e)
        return _empty(title, "(email fetch failed)")

    owned = _scope_filter(ctx.app_config, ctx.user_id, "mine", ctx.conn, envelopes)
    items = _window_items(ctx, owned, folder, email_config, lookback_hours)
    if not items:
        return _empty(title, f"(no email for you in the last {int(lookback_hours)}h)", quiet=True)
    return GatheredSource(
        kind=KIND, title=title, items=items, untrusted=True,
        provenance=f"{len(items)} messages to you (past {int(lookback_hours)}h)",
    )


def _resolve_mail_account(ctx: SourceContext, account_id: int, lookback_hours: float) -> GatheredSource:
    from istota.briefings.sources.email import _since_date
    from istota.mail import accounts as mail_accounts

    title = "My email"
    settings = ctx.app_config.mail_accounts
    resolved = mail_accounts.resolve_for_daemon(
        ctx.app_config.db_path, ctx.user_id, account_id, purpose="read", settings=settings,
    )
    if isinstance(resolved, mail_accounts.Unresolved):
        return _empty(title, "(mail account unavailable)")
    try:
        from imap_tools import AND

        from istota.mail.connect import classify_error
        from istota.skills.email import account_email_config, list_emails
    except Exception as e:  # noqa: BLE001
        logger.warning("my_email: imports unavailable: %s", type(e).__name__)
        return _empty(title, "(email unavailable: email dependencies missing)")

    account = resolved.account
    # Always EXAMINE, whatever the account's permission: a briefing only reads.
    email_config = account_email_config(
        account, mail_accounts.login_blocks(resolved),
        private_hosts=settings.private_hosts, readonly=True,
    )
    folder = account.default_folder or "INBOX"
    try:
        envelopes = list_emails(
            folder=folder, limit=None, config=email_config,
            criteria=AND(date_gte=_since_date(lookback_hours, ctx.now)),
        )
    except Exception as e:  # noqa: BLE001
        # Server text can echo the username; only the classified reason is kept.
        reason = classify_error(e)
        logger.warning(
            "my_email: mail account read failed account_id=%s reason=%s (%s)",
            account_id, reason, type(e).__name__,
        )
        return _empty(title, f"(mail account read failed: {reason})")

    readable = [env for env in envelopes if not is_auth_mail(ctx.conn, env)]
    items = _window_items(ctx, readable, folder, email_config, lookback_hours)
    if not items:
        return _empty(title, f"(no email in the last {int(lookback_hours)}h)", quiet=True)
    return GatheredSource(
        kind=KIND, title=title, items=items, untrusted=True,
        provenance=f"{len(items)} messages (past {int(lookback_hours)}h)",
    )


def _window_items(ctx: SourceContext, envelopes, folder: str, email_config, lookback_hours: float) -> list[dict]:
    """The newest `MAX_MESSAGES` envelopes inside the window, with their bodies.

    A body fetch that fails falls back to each envelope's snippet.
    """
    from imap_tools import AND

    from istota.briefings.sources.email import _clean_body, _cutoff_dt, _env_before_cutoff
    from istota.skills.email import fetch_emails_full

    cutoff = _cutoff_dt(lookback_hours, ctx.now)
    kept = [env for env in envelopes if not _env_before_cutoff(env, cutoff)]
    kept.sort(key=_envelope_sort_key, reverse=True)
    kept = kept[:MAX_MESSAGES]
    if not kept:
        return []

    bodies: dict[str, str] = {}
    try:
        full = fetch_emails_full(
            folder=folder, limit=None, config=email_config,
            criteria=AND(uid=",".join(env.id for env in kept)),
        )
        bodies = {msg.id: (msg.body or "") for msg in full}
    except Exception as e:  # noqa: BLE001
        logger.warning("my_email: body fetch failed, using snippets: %s", type(e).__name__)

    max_chars = int(ctx.module_config.max_source_chars)
    items = []
    for env in kept:
        raw = bodies.get(env.id, "")
        body = _clean_body(raw) if raw else (env.snippet or "")
        items.append(_item(env.sender, env.subject, env.date, body, max_chars))
    return items


def _envelope_sort_key(env) -> float:
    d = getattr(env, "date", None)
    if not isinstance(d, datetime):
        return 0.0
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _item(sender, subject, date, body, max_chars: int) -> dict:
    if max_chars and len(body) > max_chars:
        body = body[:max_chars] + "\n[...truncated]"
    return {"sender": sender or "", "subject": subject or "", "date": date, "body": body}


# ---------------------------------------------------------------------------
# Gmail
# ---------------------------------------------------------------------------


def _resolve_gmail(ctx: SourceContext, lookback_hours: float) -> GatheredSource:
    from istota.briefings.sources.email import _cutoff_dt
    from istota.credentials import google_tokens

    title = "Gmail"
    gw = getattr(ctx.app_config, "google_workspace", None)
    if gw is None or not gw.enabled:
        return _empty(title, "(Gmail unavailable: Google is not set up on this installation)")
    if gmail_api.gmail_access(ctx.conn, ctx.app_config, ctx.user_id) is None:
        return _empty(title, "(Gmail unavailable: Gmail access is not granted)")
    token = google_tokens.access_token_for(ctx.conn, ctx.app_config, ctx.user_id)
    if not token:
        return _empty(title, "(Gmail unavailable: reconnect Google in Settings)")

    cutoff = _cutoff_dt(lookback_hours, ctx.now)
    max_chars = int(ctx.module_config.max_source_chars)
    try:
        with gmail_api.new_client() as client:
            listing = gmail_api.list_messages(
                token, q=f"in:inbox after:{int(cutoff.timestamp())}",
                max_results=MAX_MESSAGES, client=client,
            )
            items = []
            for ref in (listing.get("messages") or [])[:MAX_MESSAGES]:
                message_id = str(ref.get("id") or "")
                if not gmail_api.GMAIL_ID.fullmatch(message_id):
                    continue
                message = gmail_api.get_message(token, message_id, format="full", client=client)
                if is_auth_mail(ctx.conn, gmail_email(message)):
                    continue
                item = _gmail_item(message, cutoff, max_chars)
                if item is not None:
                    items.append(item)
    except gmail_api.GmailError as e:
        return _empty(title, f"(Gmail read failed: {_gmail_failure(e)})")

    if not items:
        return _empty(title, f"(no Gmail in your inbox in the last {int(lookback_hours)}h)", quiet=True)
    items.sort(key=lambda item: item["date"], reverse=True)
    return GatheredSource(
        kind=KIND, title=title, items=items, untrusted=True,
        provenance=f"{len(items)} Gmail messages (past {int(lookback_hours)}h)",
    )


def _gmail_failure(error) -> str:
    if error.reason == "reconnect":
        return "Google rejected the connection; reconnect it in Settings"
    if error.reason == "gmail_refused":
        return "Google refused Gmail access"
    if error.status is None:
        return "unreachable"
    if 200 <= error.status < 300:
        return "Gmail sent an unreadable answer"
    return f"Gmail answered {error.status}"


def _gmail_item(message: dict, cutoff: datetime, max_chars: int) -> dict | None:
    from istota.briefings.sources.email import _clean_body

    try:
        received = datetime.fromtimestamp(int(message.get("internalDate", 0)) / 1000, tz=timezone.utc)
    except (TypeError, ValueError):
        received = None
    if received is not None and received < cutoff:
        return None
    payload = message.get("payload") or {}
    headers = {h.get("name", "").lower(): h.get("value", "") for h in payload.get("headers") or []}
    plain, html = gmail_api.message_bodies(payload)
    if plain:
        body = plain
    elif html:
        body = _clean_body(html)
    else:
        body = message.get("snippet") or ""
    return _item(headers.get("from"), headers.get("subject"),
                 received or datetime.fromtimestamp(0, tz=timezone.utc), body, max_chars)
