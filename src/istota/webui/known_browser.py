"""The cookie that says which users have signed in from this browser.

It signs nobody in. It picks which budget an attempt is counted under
(`auth.Own`), and whether a sign-in counts as one from a new browser. It holds
user ids and the credential epoch each signed in at, signed, and a changed
epoch (a new password, "Sign out everywhere", a disabled login) ends an entry.
Logging out leaves it.
"""

from __future__ import annotations

from collections.abc import Mapping

from itsdangerous import BadData, URLSafeTimedSerializer

from istota.webui.auth import Identity, Own

COOKIE = "istota_known_browser"
# Browsers keep no cookie longer than 400 days; each sign-in starts it over.
_MAX_AGE_SECONDS = 400 * 86400
# People who share a browser each stay known; the one signed in longest ago goes.
_MAX_USERS = 5


def _serializer(secret: str) -> URLSafeTimedSerializer:
    # A salt of its own, so this cookie is no session and a session is not this.
    return URLSafeTimedSerializer(str(secret), salt="istota.known-browser")


def entries(cookies: Mapping[str, str], secret: str) -> dict[str, int]:
    """User id to credential epoch, empty for a cookie that is missing, old or not ours."""
    raw = cookies.get(COOKIE)
    if not raw or len(raw) > 4096:
        return {}
    try:
        value = _serializer(secret).loads(raw, max_age=_MAX_AGE_SECONDS)
    except BadData:
        return {}
    if not isinstance(value, dict):
        return {}
    return {user: epoch for user, epoch in value.items() if type(epoch) is int}


def describe(user_agent: str) -> str:
    """The browser in words of our own: whoever signed in chose the User-Agent, and its owner reads this."""
    system = next((name for mark, name in (
        ("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("CrOS", "ChromeOS"),
        ("Windows", "Windows"), ("Macintosh", "Mac"), ("Linux", "Linux")) if mark in user_agent), None)
    program = next((name for mark, name in (
        ("Edg", "Edge"), ("FxiOS", "Firefox"), ("Firefox", "Firefox"), ("CriOS", "Chrome"), ("Chrome", "Chrome"),
        ("Safari", "Safari")) if mark in user_agent), "a browser")
    return f"{program} on {system}" if system else program


def own_budget(known: dict[str, int], identity: Identity | None) -> Own | None:
    """The budget a browser that has signed in as ``identity`` spends, or None for a stranger's.

    One for each user, whichever browser the cookie is in, so more cookies or
    copies of one add no attempts.
    """
    if identity is None or known.get(identity.user_id) != identity.credential_epoch:
        return None
    return Own("known_browser", identity.user_id)


def remember(response, known: dict[str, int], user_id: str, epoch: int, *, secret: str, secure: bool) -> None:
    """Set the cookie on ``response`` with ``user_id`` added as the newest entry."""
    kept = {user: at for user, at in known.items() if user != user_id}
    kept = dict(list(kept.items())[-(_MAX_USERS - 1):])
    response.set_cookie(COOKIE, _serializer(secret).dumps({**kept, user_id: epoch}), max_age=_MAX_AGE_SECONDS,
                        path="/istota/", secure=secure, httponly=True, samesite="lax")
