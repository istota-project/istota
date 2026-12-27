"""Slim Monarch Money client — vendored after upstream auth broke (2026-05-15).

Background: ``monarchmoneycommunity`` 1.3.x talks to ``api.monarch.com`` with
``Authorization: Token <...>`` only. The web API now enforces Django CSRF on
``/graphql``, so every request needs:

- session cookies (``session_id`` and ``csrftoken``)
- ``X-Csrftoken`` header matching the ``csrftoken`` cookie
- ``Origin: https://app.monarch.com`` and ``Referer: https://app.monarch.com/``

Local probing (see PR description) confirmed:
- The two cookies above are the entire durable credential set;
  ``cf_clearance`` and ``__cf_bm`` are only needed at login time.
- ``/graphql`` tolerates but ignores the ``monarch-client*`` headers.
  The login route does **not** — see below.

Login route + client identity (2026-07-30). Browser login lives at
``/auth/web/login/``, the cookie endpoint. The older ``/auth/login/`` still
exists and still validates credentials, but it issues a bearer token rather
than the cookie pair, and it no longer serves web clients at all: it answers a
valid login with 403 "Please update to the latest version of the app to
continue login."

That message is about the client *identity*, not the version specifically —
which is what made this misread twice. Three properties make it nasty:

- It is checked **after** the credentials are validated. A probe with a bogus
  password gets 404 "Invalid email and password combination" and never reaches
  the gate, so no credential-free test can tell you anything is wrong.
- The web route turns it into a 503, so the only symptom is a *correct* login
  failing in a way that reads like a Monarch outage.
- It names the one cause that isn't the cause. The first fix chased the
  version; on 2026-07-30 prod sent ``v1.0.3698`` — byte-identical to the value
  the live bundle hardcodes — and was refused just the same. The endpoint had
  moved.

So the identity we present is the whole set the live app sends, captured from a
real browser request: ``Client-Platform``, ``Device-UUID``, ``Monarch-Client``
and ``Monarch-Client-Version``, plus an ``X-CSRFToken`` bootstrapped from
``CSRF_URL``. Sending a subset is indistinguishable, from here, from sending a
stale version.

The version is still validated, and its accepted value moves fast: ``2025.10.0``
was live-verified in 2026-05 (Monarch validated the field loosely then) and had
stopped working by 2026-07; watching ``VERSION_URL`` over one afternoon caught
it going ``v1.0.3697`` → ``v1.0.3696`` — within hours, and not always forwards.
A compile-time constant therefore cannot be right for long, so it is only a
cold-start fallback: the version is read from ``VERSION_URL`` *before*
attempting a login, and re-read once if the attempt is rejected anyway. The
pre-fetch matters because the alternative — discover only after a rejection —
spends a failed credential submission on every cold process, against an
endpoint with a rate limiter and a sticky CAPTCHA gate.

This module exposes only the operations we actually consume from
``monarch_api.py``. If we end up needing more (account list, balance edits),
add them here rather than reaching back into the third-party package.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Any

import httpx


logger = logging.getLogger(__name__)


GRAPHQL_URL = "https://api.monarch.com/graphql"
# Browser login is the *cookie* endpoint. `/auth/web/login/` sets the
# session_id + csrftoken pair every downstream call needs; the older
# `/auth/login/` returns a bearer token instead and no longer serves web
# clients at all (see the module docstring). Kept as a named constant rather
# than deleted so the retired route is greppable from the logs it produced.
WEB_LOGIN_URL = "https://api.monarch.com/auth/web/login/"
LEGACY_LOGIN_URL = "https://api.monarch.com/auth/login/"

# Issues a csrftoken cookie on a plain GET; Django then compares that cookie
# against the X-CSRFToken header on the login POST.
CSRF_URL = "https://api.monarch.com/auth/csrf/"
APP_ORIGIN = "https://app.monarch.com"
APP_REFERER = "https://app.monarch.com/"

# The web app's version manifest — a ~23-byte `{"version": "..."}` document
# carrying exactly the `clientVersion` its bundle sends on every request. It
# is what lets a stale CLIENT_VERSION heal itself (see below).
VERSION_URL = "https://app.monarch.com/version.json"

# /auth/login/ validates the monarch-client* headers, rejecting a stale value
# with "Please update to the latest version of the app to continue login."
# The live app sends a different client name per transport; /auth/login/ is the
# REST one. /graphql ignores both headers, but we send the matching pair there
# too so the request looks like what the app actually issues.
REST_CLIENT_NAME = "monarch-core-web-app-rest"
GRAPHQL_CLIENT_NAME = "monarch-core-web-app-graphql"

# Sent alongside the client name/version on every app request.
CLIENT_PLATFORM = "web"

# Namespace for deriving a stable per-account device id. Random constant with
# no meaning beyond keeping uuid5 output distinct from other namespaces.
_DEVICE_UUID_NAMESPACE = uuid.UUID("6f4d9c1e-3b7a-4c25-9d18-0a5e2f7b6c34")

# Cold-start fallback only — used when VERSION_URL can't be reached. Expect it
# to be stale (the value moved twice on the day it was set); it exists so an
# unreachable manifest degrades to "probably wrong" rather than "certainly
# missing". Kept current on a best-effort basis, not relied upon.
CLIENT_VERSION = "v1.0.3696"

# Process-wide cache of a version learned from VERSION_URL. `None` means
# "not discovered yet — fetch before the next login". Process-local by design:
# the web and scheduler units are separate processes and each pays one cheap
# GET, which is far less than coordinating shared state for a 23-byte document.
_discovered_version: str | None = None

# The discovered value is interpolated into an HTTP request header, so it is
# validated against a conservative charset rather than trusted — a payload
# carrying CR/LF would otherwise smuggle extra headers into the login request.
# Both the charset *and* the pre-match strip are load-bearing; `\Z` rather than
# `$` so a trailing newline can't slip through even if the strip is ever lost.
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,39}\Z")

# Sent on every request. Not cosmetic: Cloudflare fronts app.monarch.com and
# 403s an HTTP library's default User-Agent, so leaving it unset makes
# discovery fail from a host where curl succeeds (verified 2026-07-30). A stock
# browser UA is what the endpoints expect to see.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_MAX_REDIRECTS = 9

DEFAULT_TIMEOUT_SECS = 60
VERSION_FETCH_TIMEOUT_SECS = 15
_MAX_BODY_LOG_CHARS = 600
_OUTDATED_MARKER = "update to the latest version"


class MonarchAuthError(Exception):
    """Raised when the API rejects our credentials (401/403)."""


class MonarchAPIError(Exception):
    """Raised when the API returns a non-2xx response that isn't an auth issue,
    when the GraphQL response contains an ``errors`` array, or when no usable
    response came back at all."""


class MonarchMFARequired(Exception):
    """Raised when /auth/login/ demands a TOTP code we weren't given."""


class MonarchEmailOTPRequired(Exception):
    """Raised when Monarch wants a code it just emailed to the account.

    Distinct from ``MonarchMFARequired``: that one is a TOTP code from an
    authenticator app, this one is a one-time code sent by email, and they are
    submitted in different fields. Monarch chooses this challenge when it does
    not recognise the ``Device-UUID`` — so it fires on the first login from a
    given install and then stops, provided the device id stays stable.
    """


class MonarchCloudflareBlocked(Exception):
    """Raised when Cloudflare challenges the request before it reaches Monarch.

    Server-side IPs (especially cloud providers) get this regularly. What is
    left is a session taken from a browser and stored with `istota secret`.
    """


class MonarchClientOutdated(Exception):
    """Raised when the login route refuses our client identity.

    Named for the message Monarch sends ("update to the latest version"), which
    is *not* a reliable description of the cause: the same 403 covers any part
    of the client identity the server doesn't accept, and has been raised twice
    while the version we sent exactly matched the live web app's.

    ``login_with_credentials`` already resolved the version from ``VERSION_URL``
    before attempting, re-read it after the refusal, and retried once if the
    re-read differed — so reaching this means the version is almost certainly
    not the problem. Check the rest of the contract first: whether the login
    URL still matches ``WEB_LOGIN_URL``, and whether the header set still
    matches what the browser sends (DevTools → Network → the login request →
    Request Headers). ``scripts/probe_monarch_login.py`` reports the versions.
    """


class MonarchCaptchaRequired(Exception):
    """Raised when /auth/login/ demands a CAPTCHA challenge.

    Monarch trips this on accounts / IPs it has previously rate-limited or
    flagged as automated. Once tripped, the gate stays sticky for that
    (account, IP) pair and there is no programmatic path through it. What is
    left is a session taken from a browser and stored with `istota secret`.
    """


def _refused_login(status: int, detail: object) -> str:
    """What the settings page shows for a refused login: Monarch's own reason,
    never the response body, which is in the log."""
    said = f": {detail}" if isinstance(detail, str) and detail else "."
    return f"Monarch refused the sign-in (HTTP {status}){said}"


def _safe_json(text: str) -> dict[str, Any]:
    """Parse a response body, yielding ``{}`` for anything that isn't a JSON
    object. The isinstance guard is not redundant: ``json.loads`` happily
    returns a list/str/int/None for a valid non-object body, and every caller
    immediately does ``.get(...)`` — which would raise ``AttributeError`` from
    inside error-handling code and mask the real failure.
    """
    try:
        parsed = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _looks_like_cloudflare(status: int, body: str) -> bool:
    """Cloudflare's challenge / block pages are HTML, never JSON; paired with
    a 403 / 429 / 503 they're a clear signal we never reached Monarch.
    """
    if status not in (403, 429, 503):
        return False
    if not body:
        return False
    head = body.lstrip()[:200].lower()
    return (
        "<html" in head
        and ("cloudflare" in body.lower()[:2000]
             or "cf-ray" in body.lower()[:2000]
             or "attention required" in body.lower()[:2000])
    )


def device_uuid_for(email: str) -> str:
    """A stable device id for an account.

    Monarch treats ``Device-UUID`` as an identity: the browser generates one
    once and keeps it, so a returning login looks like a known device. A value
    that changed per call would present every sync as a new device, which is
    what turns an ordinary login into an MFA challenge.

    Derived rather than stored so it survives a restart without needing
    somewhere to persist it, and case/whitespace-normalised so the same account
    typed differently is still the same device.
    """
    return str(uuid.uuid5(_DEVICE_UUID_NAMESPACE, email.strip().lower()))


def _new_client(cookies: Mapping[str, str] | None = None) -> httpx.AsyncClient:
    """A client for one operation.

    The environment is not read, so no proxy variable applies. Certificates
    are the system's, which OpenSSL lets ``SSL_CERT_FILE`` and ``SSL_CERT_DIR``
    replace.
    """
    return httpx.AsyncClient(
        cookies=dict(cookies or {}),
        verify=ssl.create_default_context(),
        trust_env=False,
        timeout=None,  # `_send` bounds the whole exchange instead
        follow_redirects=True,
        max_redirects=_MAX_REDIRECTS,
    )


async def _send(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers: Mapping[str, str],
    *,
    timeout_seconds: float,
    body: str | None = None,
) -> tuple[int, str]:
    """One request and its whole answer, as ``(status, text)``.

    ``timeout_seconds`` covers everything from the connection to the last byte,
    redirects included. A GET whose connection drops is sent once more; a POST
    never is.
    """
    # Cloudflare judges the client by the bytes it sends, so the request is
    # built by hand, with its cookies in name order. `client.build_request` adds
    # `Connection: keep-alive` and puts the library's headers before ours.
    sent = {**headers, "Accept-Encoding": client.headers["Accept-Encoding"]}
    sends_left = 2 if method == "GET" else 1
    try:
        async with asyncio.timeout(timeout_seconds):
            while True:
                sends_left -= 1
                request = httpx.Request(
                    method, url, headers=sent, cookies=client.cookies,
                    content=body,
                )
                if "Cookie" in request.headers:
                    pairs = request.headers["Cookie"].split("; ")
                    request.headers["Cookie"] = "; ".join(
                        sorted(pairs, key=lambda pair: pair.partition("=")[0])
                    )
                try:
                    response = await client.send(request)
                    break
                except (
                    httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError,
                ):
                    if not sends_left:
                        raise
    except TimeoutError:
        raise TimeoutError(
            f"Monarch did not answer within {timeout_seconds} seconds"
        ) from None
    except httpx.ProtocolError:
        # Its text, and its cause's, quote the header that was refused, which
        # can be the session cookie.
        raise MonarchAPIError(
            "The request to Monarch failed: the connection closed early or a "
            "header was malformed"
        ) from None
    except httpx.HTTPError as exc:
        raise MonarchAPIError(
            f"The request to Monarch failed: {str(exc) or type(exc).__name__}"
        ) from exc
    # Strict, where `response.text` would put replacement characters into a
    # transaction.
    return response.status_code, response.content.decode(response.encoding or "utf-8")


def _is_cookie_value(value: str) -> bool:
    """Whether a value can be sent, in a cookie and in a header, as it is."""
    return value.isascii() and value.isprintable() and value == value.strip()


def _cookie_values(client: httpx.AsyncClient) -> dict[str, str]:
    """The cookies a client holds by name, the last one set winning.

    ``client.cookies.get`` raises when a name is set for two domains or paths.
    Values a server sent in quotes come back without them.
    """
    decode = SimpleCookie().value_decode
    return {
        cookie.name: decode(cookie.value)[0]
        for cookie in client.cookies.jar if cookie.value
    }


async def _fetch_csrf_token(
    client: httpx.AsyncClient, *, timeout_seconds: float,
) -> str | None:
    """Prime the client with a csrftoken cookie and hand back its value.

    Best-effort: returns ``None`` on any failure. Live probing showed the login
    route reaches credential validation without a CSRF token, so a bootstrap
    failure must not block the attempt — sending no header is strictly better
    than refusing to try. Uses the caller's client so the cookie it sets is the
    one the login POST sends back.
    """
    try:
        status, _text = await _send(
            client, "GET", CSRF_URL,
            {"Accept": "application/json", "User-Agent": USER_AGENT},
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:  # noqa: BLE001 — bootstrap is best-effort
        logger.warning("monarch_csrf_bootstrap_failed error=%s", exc)
        return None
    if status != 200:
        logger.warning("monarch_csrf_bootstrap_status status=%s", status)
        return None

    csrftoken = _cookie_values(client).get("csrftoken")
    if not csrftoken:
        logger.warning("monarch_csrf_bootstrap_no_cookie")
        return None
    if not _is_cookie_value(csrftoken):
        logger.warning("monarch_csrf_bootstrap_unusable")
        client.cookies.delete("csrftoken")
        return None
    return csrftoken


def _current_client_version() -> str:
    """The version to send: whatever we last discovered, else the constant."""
    return _discovered_version or CLIENT_VERSION


async def _resolve_client_version(*, force_refresh: bool = False) -> str:
    """The version to send on a login, discovering it if we don't have one.

    ``force_refresh`` re-reads even when a value is cached — used after a
    rejection, where the cached value is precisely what was refused.
    """
    global _discovered_version

    if _discovered_version is not None and not force_refresh:
        return _discovered_version

    live = await fetch_live_client_version()
    if live is not None:
        if live != _discovered_version:
            logger.info(
                "monarch_client_version_resolved old=%s new=%s",
                _discovered_version or CLIENT_VERSION, live,
            )
        _discovered_version = live
    return _current_client_version()


async def fetch_live_client_version(
    *, timeout_seconds: int = VERSION_FETCH_TIMEOUT_SECS,
) -> str | None:
    """Read the web app's current client version from ``VERSION_URL``.

    Returns ``None`` — never raises — on any failure (network, non-200,
    non-JSON, missing/oddly-shaped ``version``). A failure here just means the
    caller keeps using ``CLIENT_VERSION``, which is strictly no worse than not
    having tried.
    """
    try:
        async with _new_client() as client:
            status, text = await _send(
                client, "GET", VERSION_URL,
                {"Accept": "application/json", "User-Agent": USER_AGENT},
                timeout_seconds=timeout_seconds,
            )
    except Exception as exc:  # noqa: BLE001 — discovery is strictly best-effort
        logger.warning("monarch_version_fetch_failed error=%s", exc)
        return None

    if status != 200:
        logger.warning("monarch_version_fetch_status status=%s", status)
        return None
    version = _safe_json(text).get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version.strip()):
        logger.warning(
            "monarch_version_fetch_unusable body=%s",
            text[:_MAX_BODY_LOG_CHARS],
        )
        return None
    return version.strip()


@dataclass
class MonarchCookieAuth:
    """Cookie-based credentials.

    Both fields are mandatory. The csrftoken value MUST match the value
    inside the cookie jar (Django compares them byte-for-byte).
    """
    session_id: str
    csrftoken: str


_GET_TRANSACTIONS_QUERY = """\
query GetTransactionsList(
  $offset: Int, $limit: Int,
  $filters: TransactionFilterInput, $orderBy: TransactionOrdering
) {
  allTransactions(filters: $filters) {
    totalCount
    results(offset: $offset, limit: $limit, orderBy: $orderBy) {
      id
      ...TransactionOverviewFields
      __typename
    }
    __typename
  }
}

fragment TransactionOverviewFields on Transaction {
  id
  amount
  pending
  date
  hideFromReports
  plaidName
  notes
  isRecurring
  reviewStatus
  needsReview
  isSplitTransaction
  createdAt
  updatedAt
  category { id name group { id type __typename } __typename }
  merchant { name id transactionsCount __typename }
  account { id displayName __typename }
  tags { id name color order __typename }
  __typename
}
"""


_PROBE_QUERY = "query ProbeMe { me { id email name } }"


class MonarchClient:
    """Stateless GraphQL caller for ``api.monarch.com``.

    A single instance can issue many calls. Each call opens a short-lived
    HTTP client with the configured cookies — there's no persistent
    connection pool because Monarch sync is a once-per-day batch and the
    overhead is negligible.
    """

    def __init__(
        self,
        auth: MonarchCookieAuth,
        *,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECS,
    ) -> None:
        if not auth.session_id or not auth.csrftoken:
            raise MonarchAuthError(
                "Monarch cookie auth requires both session_id and csrftoken"
            )
        for name in ("session_id", "csrftoken"):
            if not _is_cookie_value(getattr(auth, name)):
                raise MonarchAuthError(
                    f"The stored Monarch {name} is not a cookie value: it holds "
                    f"a space at an end, a line break or a character outside "
                    f"ASCII. Copy it from the browser again."
                )
        self._auth = auth
        self._timeout_seconds = timeout_seconds

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Origin": APP_ORIGIN,
            "Referer": APP_REFERER,
            "X-Csrftoken": self._auth.csrftoken,
            "monarch-client": GRAPHQL_CLIENT_NAME,
            "monarch-client-version": _current_client_version(),
        }

    def _cookies(self) -> dict[str, str]:
        # Quoted where a value holds characters a cookie should not, which httpx
        # would send as they are.
        encode = SimpleCookie().value_encode
        return {
            "csrftoken": encode(self._auth.csrftoken)[1],
            "session_id": encode(self._auth.session_id)[1],
        }

    async def _post_graphql(
        self, operation: str, query: str, variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = json.dumps({
            "operationName": operation,
            "variables": variables or {},
            "query": query,
        })
        async with _new_client(self._cookies()) as client:
            status, text = await _send(
                client, "POST", GRAPHQL_URL, self._headers(),
                timeout_seconds=self._timeout_seconds, body=body,
            )
        if _looks_like_cloudflare(status, text):
            # Not an answer about the session: the settings page says a refused
            # one needs a new sign-in, which would not help here.
            logger.warning(
                "monarch_api_cloudflare_blocked operation=%s status=%s",
                operation, status,
            )
            raise MonarchCloudflareBlocked(
                f"Cloudflare blocked the request to Monarch (HTTP {status})."
            )
        if status in (401, 403):
            snippet = text[:_MAX_BODY_LOG_CHARS]
            logger.warning(
                "monarch_auth_rejected operation=%s status=%s body=%s",
                operation, status, snippet,
            )
            raise MonarchAuthError(
                f"Monarch rejected credentials (HTTP {status}): "
                f"{snippet}"
            )
        if status >= 400:
            snippet = text[:_MAX_BODY_LOG_CHARS]
            logger.warning(
                "monarch_api_error operation=%s status=%s body=%s",
                operation, status, snippet,
            )
            raise MonarchAPIError(
                f"Monarch API error (HTTP {status}): {snippet}"
            )
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            snippet = text[:_MAX_BODY_LOG_CHARS]
            logger.warning(
                "monarch_bad_json operation=%s body=%s",
                operation, snippet,
            )
            raise MonarchAPIError(
                f"Monarch returned non-JSON response: {snippet}"
            ) from exc
        if payload.get("errors"):
            err = payload["errors"]
            logger.warning(
                "monarch_graphql_errors operation=%s errors=%s",
                operation, json.dumps(err)[:_MAX_BODY_LOG_CHARS],
            )
            raise MonarchAPIError(
                f"Monarch GraphQL errors: {json.dumps(err)[:_MAX_BODY_LOG_CHARS]}"
            )
        return payload.get("data") or {}

    async def whoami(self) -> dict[str, Any]:
        """Tiny ``me`` query — useful for auth health checks."""
        data = await self._post_graphql("ProbeMe", _PROBE_QUERY)
        return data.get("me") or {}

    @staticmethod
    async def login_with_credentials(
        *,
        email: str,
        password: str,
        mfa_totp: str | None = None,
        email_otp: str | None = None,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECS,
    ) -> MonarchCookieAuth:
        """Programmatic login via the web login route.

        Captures session cookies from the response. Returns the cookie pair
        the rest of this module needs.

        ``mfa_totp`` is the *current* 6-digit TOTP code, not the secret. The
        caller is responsible for generating it (we don't want to hold the
        TOTP secret in storage). If the account requires MFA and no code is
        supplied, ``MonarchMFARequired`` is raised.

        Server-side login from cloud IPs is often blocked by Cloudflare;
        ``MonarchCloudflareBlocked`` is raised so a caller can tell it from a
        wrong password.

        The client version is read from ``VERSION_URL`` before the attempt
        (cached process-wide thereafter) and re-read once if Monarch rejects it
        anyway, retrying **exactly once**. One retry, never a loop: this is a
        live auth endpoint behind a rate limiter and a sticky CAPTCHA gate,
        where a failed attempt is a real cost.
        """
        if not (email and password):
            raise MonarchAuthError("email and password are required")

        attempted = await _resolve_client_version()
        try:
            return await MonarchClient._login_once(
                email=email, password=password, mfa_totp=mfa_totp,
                email_otp=email_otp,
                timeout_seconds=timeout_seconds, client_version=attempted,
            )
        except MonarchClientOutdated as first_exc:
            live = await _resolve_client_version(force_refresh=True)
            if live == attempted:
                # Either the manifest is unreachable (we kept the same value)
                # or it agrees with what was just refused. Retrying identical
                # bytes would only burn a second attempt.
                raise MonarchClientOutdated(
                    f"Monarch refused our client at {WEB_LOGIN_URL} while "
                    f"sending version {attempted}, which is the best value "
                    f"available from {VERSION_URL}. The version is therefore "
                    f"unlikely to be the cause — check the login URL and the "
                    f"header set against a browser capture. "
                    f"Server response: {first_exc}"
                ) from first_exc

            logger.warning(
                "monarch_client_version_refreshed old=%s new=%s",
                attempted, live,
            )
            try:
                return await MonarchClient._login_once(
                    email=email, password=password, mfa_totp=mfa_totp,
                    email_otp=email_otp,
                    timeout_seconds=timeout_seconds, client_version=live,
                )
            except MonarchClientOutdated as retry_exc:
                # Keep the discovered value rather than reverting to the
                # constant: the next call then short-circuits on the branch
                # above after one attempt instead of repeating this two-attempt
                # sequence indefinitely.
                raise MonarchClientOutdated(
                    f"Monarch refused our client at {WEB_LOGIN_URL} on both "
                    f"{attempted} and the live version {live} from "
                    f"{VERSION_URL}. The version is therefore unlikely to be "
                    f"the cause — check the login URL and the header set "
                    f"against a browser capture. Server response: {retry_exc}"
                ) from retry_exc
            except MonarchAuthError as retry_exc:
                if not mfa_totp:
                    raise
                # The first attempt got far enough to be judged on its client
                # version, so the credentials — TOTP included — were already
                # validated, and a one-time code is spent when it is validated.
                # Reporting that as "wrong credentials" would send an MFA user
                # to re-check a password that is fine; ask for a fresh code.
                raise MonarchMFARequired(
                    "Monarch's client version was out of date and has been "
                    "refreshed, but the one-time code was already used by the "
                    "first attempt. Enter a new code and try again."
                ) from retry_exc

    @staticmethod
    async def _login_once(
        *,
        email: str,
        password: str,
        mfa_totp: str | None,
        email_otp: str | None,
        timeout_seconds: int,
        client_version: str,
    ) -> MonarchCookieAuth:
        """One login round trip with a given client version.

        Raises the same exception set as ``login_with_credentials``; the
        caller owns the retry policy for ``MonarchClientOutdated``.
        """
        # Mirrors the web app's own webLogin payload. The `supports_*` flags
        # advertise which challenge types we can answer — omitting one lets
        # Monarch choose a challenge this client has no way to complete.
        payload: dict[str, Any] = {
            "username": email,
            "password": password,
            "supports_mfa": True,
            "supports_email_otp": True,
            "supports_recaptcha": True,
            # The app's "stay signed in" box. We want the long-lived session:
            # this cookie pair is the durable credential a background sync
            # runs on, so a short session would expire between syncs.
            "web_stay_signed_in": True,
        }
        if mfa_totp:
            payload["totp"] = mfa_totp
        if email_otp:
            payload["email_otp"] = email_otp

        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
            "Origin": APP_ORIGIN,
            "Referer": APP_REFERER,
            # The login route rejects a client it doesn't recognise with
            # "Please update to the latest version of the app". That message
            # covers the whole client identity, not just the version — all
            # four of these are part of what the live app presents.
            "Client-Platform": CLIENT_PLATFORM,
            "Device-UUID": device_uuid_for(email),
            "monarch-client": REST_CLIENT_NAME,
            "monarch-client-version": client_version,
        }
        body = json.dumps(payload)

        async with _new_client() as client:
            csrftoken = await _fetch_csrf_token(
                client, timeout_seconds=timeout_seconds,
            )
            if csrftoken:
                headers["X-CSRFToken"] = csrftoken
            status, text = await _send(
                client, "POST", WEB_LOGIN_URL, headers,
                timeout_seconds=timeout_seconds, body=body,
            )
            cookies = _cookie_values(client)
        snippet = text[:_MAX_BODY_LOG_CHARS]

        if _looks_like_cloudflare(status, text):
            logger.warning(
                "monarch_login_cloudflare_blocked status=%s body=%s",
                status, snippet,
            )
            raise MonarchCloudflareBlocked(
                "Cloudflare blocked the sign-in before it reached Monarch, "
                "so your password was not checked. Try again later. If it "
                "keeps happening, whoever runs this server can store a "
                "Monarch session from a browser."
            )

        if status == 403:
            # Distinguish three flavors of 403:
            #  - MFA required (we need a TOTP code)
            #  - Client outdated (the version we sent was refused)
            #  - Everything else (bad creds, etc.)
            parsed = _safe_json(text)
            detail = parsed.get("detail", "") if text else ""
            error_code = parsed.get("error_code", "")
            # Monarch emails a one-time code when it doesn't recognise
            # the device. Distinct from TOTP: different field, and the
            # user has to go and fetch it rather than read it off an
            # authenticator. Checked before the MFA branch because the
            # detail text ("Retrieve the code from your email to
            # continue login") contains no "mfa" marker but the two
            # challenges are otherwise easy to conflate.
            if error_code == "EMAIL_OTP_REQUIRED":
                logger.warning(
                    "monarch_login_email_otp_required body=%s", snippet,
                )
                raise MonarchEmailOTPRequired(
                    detail or "Email one-time code required"
                )
            if "mfa" in detail.lower() or error_code in (
                "REQUIRES_MFA", "MFA_REQUIRED",
            ):
                logger.warning(
                    "monarch_login_mfa_required body=%s", snippet,
                )
                raise MonarchMFARequired(detail or "MFA required")
            if _OUTDATED_MARKER in detail.lower():
                logger.warning(
                    "monarch_login_client_outdated sent=%s body=%s",
                    client_version, snippet,
                )
                raise MonarchClientOutdated(detail)
            logger.warning(
                "monarch_login_403 body=%s", snippet,
            )
            raise MonarchAuthError(
                _refused_login(status, detail)
            )

        # 429 with CAPTCHA_REQUIRED is Monarch's bot-protection gate
        # — distinct from generic rate-limiting and from credential
        # failures. Once tripped, programmatic login is permanently
        # dead for that (account, IP) pair.
        parsed = _safe_json(text)
        if (
            status == 429
            and parsed.get("error_code") == "CAPTCHA_REQUIRED"
        ):
            logger.warning(
                "monarch_login_captcha_required body=%s", snippet,
            )
            raise MonarchCaptchaRequired(
                "Monarch asks for a CAPTCHA, which Istota cannot answer. "
                "Whoever runs this server can store a Monarch session "
                "from a browser instead."
            )

        # Monarch returns 404 (not 401) for "Invalid email and
        # password combination". 401 / 404 / other 4xx all map to
        # MonarchAuthError so the UI can show "wrong credentials".
        if status >= 400:
            logger.warning(
                "monarch_login_failed status=%s body=%s",
                status, snippet,
            )
            raise MonarchAuthError(
                _refused_login(status, parsed.get("detail"))
            )

        # 2xx — pull session_id + csrftoken out of what was set.
        session_id = cookies.get("session_id")
        csrftoken = cookies.get("csrftoken")
        if not (session_id and csrftoken):
            logger.warning(
                "monarch_login_no_cookies cookies=%s body=%s",
                sorted(cookies.keys()), snippet,
            )
            raise MonarchAuthError(
                "Monarch login returned no session cookies. "
                f"Cookies seen: {sorted(cookies.keys())}"
            )
        return MonarchCookieAuth(
            session_id=session_id, csrftoken=csrftoken,
        )

    async def get_transactions(
        self,
        *,
        start_date: str,
        end_date: str,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Fetch transactions in a date range.

        Returns the full ``data`` dict (mirrors the upstream surface the
        rest of istota.money already consumes — i.e. the caller pulls
        ``allTransactions.results`` out of it).
        """
        variables: dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "orderBy": "date",
            "filters": {
                "search": "",
                "categories": [],
                "accounts": [],
                "tags": [],
                "startDate": start_date,
                "endDate": end_date,
            },
        }
        return await self._post_graphql(
            "GetTransactionsList", _GET_TRANSACTIONS_QUERY, variables,
        )
