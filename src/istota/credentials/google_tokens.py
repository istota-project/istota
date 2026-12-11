"""Google OAuth token access shared by skills and the web UI."""
import logging
from datetime import datetime, timezone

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


def _refresh_token(refresh_token: str, client_id: str, client_secret: str) -> dict | None:
    """Refresh a Google OAuth access token.

    Returns dict with access_token, expires_in on success, None on a transient
    failure. Raises :class:`RefreshRefused` on ``invalid_grant``.
    """
    import httpx

    try:
        resp = httpx.post(
            "https://oauth2.googleapis.com/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
                "client_secret": client_secret,
            },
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


def access_token_for(conn, config, user_id: str) -> str | None:
    gw_config = getattr(config, "google_workspace", None)
    if not gw_config or not gw_config.enabled:
        return None
    token_data = db.get_google_token(conn, user_id)
    if not token_data or token_data["refused_at"]:
        return None

    access_token = token_data["access_token"]

    if _is_expired(token_data["token_expiry"]):
        try:
            refreshed = _refresh_token(
                token_data["refresh_token"],
                gw_config.client_id,
                gw_config.client_secret,
            )
        except RefreshRefused as refused:
            _note_refused(
                conn, config, user_id, refused.reason, token_data["sealed_refresh_token"],
            )
            return None
        if not refreshed or "access_token" not in refreshed:
            logger.warning("Could not refresh Google token for user %s", user_id)
            return None

        access_token = refreshed["access_token"]
        expires_in = refreshed.get("expires_in", 3600)
        new_expiry = datetime.now(timezone.utc).replace(microsecond=0)
        from datetime import timedelta
        new_expiry = (new_expiry + timedelta(seconds=expires_in)).isoformat()

        rotated = refreshed.get("refresh_token")
        if not isinstance(rotated, str) or rotated == token_data["refresh_token"]:
            rotated = None

        if not db.store_refreshed_google_token(
            conn, user_id, access_token, new_expiry,
            sealed_refresh_token=token_data["sealed_refresh_token"],
            rotated_refresh_token=rotated,
        ):
            logger.info(
                "Google connection for user %s changed during the refresh; "
                "not handing out the refreshed token", user_id,
            )
            return None
        logger.debug("Refreshed Google token for user %s", user_id)

    return access_token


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
