"""Google OAuth token access shared by skills and the web UI."""
import json
import logging
from datetime import datetime, timedelta, timezone

from istota import db

logger = logging.getLogger(__name__)


def _is_expired(token_expiry: str) -> bool:
    """Check if the token expiry (ISO 8601 UTC) is in the past."""
    try:
        expiry = datetime.fromisoformat(token_expiry).replace(tzinfo=timezone.utc)
        # Refresh 60s before actual expiry to avoid race conditions
        return datetime.now(timezone.utc) >= expiry
    except (ValueError, TypeError):
        return True


class RefreshRefused(Exception):
    """Google answered ``invalid_grant``: the refresh token is expired or revoked.

    Only this error means the stored grant is dead. Anything else (a network
    failure, a 5xx, ``invalid_client`` from an operator's credentials) is
    transient as far as the user's connection goes.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: The reason a user is told when Google would not issue a token limited to the
#: scopes this server still allows, so the only way on is a fresh consent.
NARROWING_REFUSED = (
    "Google would not issue a token limited to the access this server now allows."
)


class NarrowingRefused(RefreshRefused):
    """Google answered ``invalid_scope`` to a refresh asking for fewer scopes, or
    answered with more than was asked. The grant itself may still be good."""


def _refresh_token(
    refresh_token: str, client_id: str, client_secret: str, scopes: list[str] | None = None,
) -> dict | None:
    """Refresh a Google OAuth access token.

    Returns dict with access_token, expires_in on success, None on a transient
    failure. Raises :class:`RefreshRefused` on ``invalid_grant``, and on
    ``invalid_scope`` when ``scopes`` asked for a narrower token (ISSUE-1207).
    """
    import httpx

    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if scopes:
        data["scope"] = " ".join(scopes)
    try:
        resp = httpx.post(
            "https://oauth2.googleapis.com/token",
            data=data,
            timeout=10.0,
        )
    except Exception as e:
        logger.warning("Google token refresh error: %s", e)
        return None
    if resp.status_code != 200:
        logger.warning("Google token refresh failed: %s %s", resp.status_code, resp.text)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("error") == "invalid_grant":
            description = body.get("error_description")
            raise RefreshRefused(description if isinstance(description, str) else "")
        if scopes and isinstance(body, dict) and body.get("error") == "invalid_scope":
            raise NarrowingRefused(NARROWING_REFUSED)
        return None
    try:
        return resp.json()
    except ValueError:
        logger.warning("Google token refresh returned a body that is not JSON")
        return None


def _note_refused(conn, config, user_id: str, reason: str, sealed_refresh_token) -> None:
    """Mark the row and tell the user, once per refusal."""
    from istota.notifications.resolvers import connected_service

    if not db.mark_google_token_refused(
        conn, user_id, reason, sealed_refresh_token=sealed_refresh_token,
    ):
        return
    logger.warning(
        "Google refused the refresh token for user %s; marked for reconnect", user_id,
    )
    connected_service.raise_for_service(config, user_id, "google", reason)


def _scope_list(raw) -> list[str] | None:
    """A stored JSON scope list, or None when absent or unreadable."""
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, list):
        return None
    return [str(s) for s in parsed]


def access_token_for(conn, config, user_id: str) -> str | None:
    """The user's access token, limited to what the ceiling still allows (ISSUE-1207).

    ``[google_workspace] scopes`` is a ceiling, and an operator may narrow it
    after a user consented. So every refresh asks Google for the granted scopes
    the ceiling still covers (``google_scopes.within_ceiling``), and a stored
    access token is handed out only while what it was minted for
    (``access_scopes``, else the grant) stays inside the ceiling. A grant with
    nothing left inside the ceiling gets no token. If Google will not narrow,
    or answers with more than the ceiling allows, the row is marked refused and the
    user is asked to reconnect, as for a dead refresh token.

    A row whose grant was never recorded (``scopes`` empty) has nothing to
    narrow and is refreshed as it always was.
    """
    from istota.credentials import google_scopes

    gw_config = getattr(config, "google_workspace", None)
    if not gw_config or not gw_config.enabled:
        return None
    token_data = db.get_google_token(conn, user_id)
    if not token_data or token_data["refused_at"]:
        return None

    granted = _scope_list(token_data["scopes"]) or []
    allowed: list[str] | None = None
    if granted:
        allowed = google_scopes.within_ceiling(granted, gw_config.scopes)
        if all(s in google_scopes.BOILERPLATE_SCOPES for s in allowed):
            logger.info(
                "Google grant for user %s holds nothing the scope ceiling still "
                "allows; no token handed out", user_id,
            )
            return None

    access_token = token_data["access_token"]
    stored_covers = _scope_list(token_data["access_scopes"]) or granted
    within = not google_scopes.outside_ceiling(stored_covers, gw_config.scopes)

    if within and not _is_expired(token_data["token_expiry"]):
        return access_token

    try:
        refreshed = _refresh_token(
            token_data["refresh_token"],
            gw_config.client_id,
            gw_config.client_secret,
            allowed,
        )
    except RefreshRefused as refused:
        _note_refused(
            conn, config, user_id, refused.reason, token_data["sealed_refresh_token"],
        )
        return None
    if not refreshed or "access_token" not in refreshed:
        logger.warning("Could not refresh Google token for user %s", user_id)
        return None

    minted_for = None
    if allowed is not None:
        answered = refreshed.get("scope")
        minted_for = answered.split() if isinstance(answered, str) and answered else allowed
        wider = google_scopes.outside_ceiling(minted_for, gw_config.scopes)
        if wider:
            logger.warning(
                "Google answered user %s's narrowed refresh with %d scope(s) the "
                "ceiling does not allow; withholding the token", user_id, len(wider),
            )
            _note_refused(
                conn, config, user_id, NARROWING_REFUSED, token_data["sealed_refresh_token"],
            )
            return None

    access_token = refreshed["access_token"]
    expires_in = refreshed.get("expires_in", 3600)
    new_expiry = datetime.now(timezone.utc).replace(microsecond=0)
    new_expiry = (new_expiry + timedelta(seconds=expires_in)).isoformat()

    rotated = refreshed.get("refresh_token")
    if not isinstance(rotated, str) or rotated == token_data["refresh_token"]:
        rotated = None

    if not db.store_refreshed_google_token(
        conn, user_id, access_token, new_expiry,
        sealed_refresh_token=token_data["sealed_refresh_token"],
        rotated_refresh_token=rotated,
        access_scopes=json.dumps(minted_for) if minted_for is not None else None,
    ):
        logger.info(
            "Google connection for user %s changed during the refresh; "
            "not handing out the refreshed token", user_id,
        )
        return None
    logger.debug("Refreshed Google token for user %s", user_id)
    return access_token


def narrowed_token_for(conn, config, user_id: str, scopes: list[str]) -> str | None:
    """An access token minted for ``scopes`` alone, handed out and never stored.

    For a task that may reach one Google service and not the rest: a job answering
    Gmail as a correspondent gets a Gmail token, while gws, which shares the
    user's connection, keeps the wider stored one. So every call is one refresh,
    asking for ``scopes`` (the narrowing `access_token_for` does against the
    ceiling, ISSUE-1207), and nothing here writes the token row.

    ``scopes`` must be a non-empty subset of the grant as the ceiling allows it
    (`usable_scopes`); anything else is None with nothing asked. Raises
    `NarrowingRefused` when Google refuses the subset or answers with a scope
    beyond it, so a caller never falls back to the wide token. A dead refresh
    token is marked as `access_token_for` marks it, and is None.
    """
    gw_config = getattr(config, "google_workspace", None)
    if not gw_config or not gw_config.enabled or not scopes:
        return None
    usable = usable_scopes(conn, config, user_id) or []
    if any(scope not in usable for scope in scopes):
        return None
    token_data = db.get_google_token(conn, user_id)
    if not token_data or token_data["refused_at"]:
        return None
    try:
        refreshed = _refresh_token(
            token_data["refresh_token"], gw_config.client_id, gw_config.client_secret,
            list(scopes),
        )
    except NarrowingRefused:
        raise
    except RefreshRefused as refused:
        _note_refused(
            conn, config, user_id, refused.reason, token_data["sealed_refresh_token"],
        )
        return None
    if not refreshed or "access_token" not in refreshed:
        logger.warning("Could not mint a narrowed Google token for user %s", user_id)
        return None
    answered = refreshed.get("scope")
    if isinstance(answered, str) and answered:
        from istota.credentials import google_scopes

        wider = [
            s for s in answered.split()
            if s not in scopes and s not in google_scopes.BOILERPLATE_SCOPES
        ]
        if wider:
            logger.warning(
                "Google answered user %s's narrowed refresh with %d scope(s) beyond "
                "the ones asked for; withholding the token", user_id, len(wider),
            )
            raise NarrowingRefused(NARROWING_REFUSED)
    return refreshed["access_token"]


def usable_scopes(conn, config, user_id: str) -> list[str] | None:
    """The stored grant cut to the ceiling: what a token for this user may carry.

    None with no row. The gate every caller of `access_token_for` asks before
    it, so a service the ceiling withholds reads as not granted rather than as
    a Google error (ISSUE-1207).
    """
    from istota.credentials import google_scopes

    granted = db.get_google_scopes(conn, user_id)
    if granted is None:
        return None
    gw_config = getattr(config, "google_workspace", None)
    return google_scopes.within_ceiling(granted, gw_config.scopes if gw_config else [])


def scope_selection(config, user_id: str) -> dict[str, str]:
    """The user's stored per-service selection ({} when they never chose).

    Fails soft: a DB that is unreachable here must not block a connect, and
    the empty selection resolves to the operator's whole ceiling, which is
    what the user got before the picker existed.
    """
    try:
        from istota import user_profiles
        from istota.credentials import google_scopes

        profile = user_profiles.get_profile(config.db_path, user_id)
        if profile is None:
            return {}
        return google_scopes.normalize_selection(profile.google_scopes)
    except Exception:
        logger.warning(
            "google_workspace: could not read the scope selection for %s; "
            "falling back to the instance ceiling", user_id, exc_info=True,
        )
        return {}


def requested_scopes(config, user_id: str) -> list[str]:
    """What a connect for this user asks Google for, clamped to the instance ceiling.

    The web connect route and the chat `connect-link` verb both read this, so
    the services a link names are the ones its consent screen asks for.
    """
    from istota.credentials import google_scopes

    gw_config = getattr(config, "google_workspace", None)
    if not gw_config:
        return []
    return google_scopes.resolve_selection(scope_selection(config, user_id), gw_config.scopes)
