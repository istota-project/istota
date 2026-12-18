"""Authenticated web interface for istota.

Run as: uvicorn istota.webui.app:app --host 127.0.0.1 --port 8766

Email and Nextcloud authentication with signed, revocable sessions.
SvelteKit frontend served as static files, Python handles auth and API.
"""
from istota.credentials import kdbx_import as credential_read

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import secrets
from collections import OrderedDict, deque
import contextlib
import json
import logging
import math
import mimetypes
import os
import platform
import re
import shutil
import signal
import sqlite3
import stat
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field as _dc_field, replace as _dc_replace
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path, PurePosixPath

import httpx
from authlib.integrations.base_client.errors import MismatchingStateError, OAuthError
from authlib.integrations.starlette_client import OAuth
from istota.modules import module_loader as _module_loader
from istota.lib.date_parse import iso_utc as _iso_utc

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.background import BackgroundTask
from starlette.middleware.sessions import SessionMiddleware

from istota import db as _db
from istota import user_profiles
from istota.webui import auth as web_auth
from istota.webui import auth_mail as web_auth_mail
from istota.webui import mobile_auth
from istota.webui import public_api
from istota.webui.mobile_routes import read_handoff_fields
from istota.webui.router_stubs import require_session_or_device, session_or_device as _session_or_device
from istota.webui import shutdown as web_shutdown
from istota.build_info import RUNNING_VERSION, build_description
from istota.lib.filenames import filename_parts
from istota.brain import make_brain
from .chat_files import ChatFileError, open_chat_file
from .fd_response import fd_file_response
from istota.config import (
    Config, load_config, local_login_hosts, no_auth_hosts, no_auth_origins, refresh_user_profiles_if_changed,
)
from istota.lib.image_sniff import SNIFF_BYTES, sniff_raster
from istota.lib.rate_limit import SlidingWindow
from istota.lib.workspace_marker import storage_mode
from istota.workspace.preview import PREVIEW_MAX_BYTES, classify as classify_preview
from istota.storage import NOTES_MAX_BYTES
from istota.workspace import text_files
from istota.nextcloud.ocs import OcsError, ocs_data
from istota.usage.telemetry import SYSTEM_USER_ID
from istota.location.logic import (
    _location_discover_places,
    _location_dismiss_cluster,
    _location_list_dismissed,
    _location_place_stats,
    _location_restore_dismissed,
    location_current,
    location_day_summary,
    location_history,
    location_places,
    resolve_timezone,
    utc_day_bounds,
)
from istota.sandbox.process_group import signal_task_worker

logger = logging.getLogger("istota.webui.app")

# Module-level state
_config = None
_oauth = None
_WEB_START_TIME = time.time()

# Sentinel for "key absent from the PATCH body" — distinguishes "clear this
# field" (explicit null) from "leave it untouched" in _chat_update_room.
_UNSET = object()

# Static build directory resolution lives in `istota.webui.static_dir`, a stdlib-only
# leaf, so `doctor`'s `web.static` check can ask the same question without
# importing this module — which would cost it the whole FastAPI stack and a
# nested `load_config()`. Aliased under the old private names because this
# module's own call sites and its tests use them. The bundle's cache policy and
# mount are there too, shared with the first-run setup server.
from .request_guards import (
    BodyError, cross_site_refusal, host_refusal, origin_authority_refusal, origin_refusal, published_authority,
    read_bounded_body,
)
from .static_dir import (  # noqa: F401 - re-export, see above
    cache_header_statics,
    pick_static_dir as _pick_static_dir,
    resolve_static_dir as _resolve_static_dir,
)


_STATIC_DIR = _resolve_static_dir()


def _reload_config(launch_app: FastAPI | None = None):
    """Load config and register OAuth clients.

    Web auth uses NC's built-in OAuth2 provider (auth-only). Google is
    a separate, unrelated OAuth client used only by the google_workspace skill.
    """
    global _config, _oauth
    config = load_config()
    # Two callers build a CLI env here: the speech gate (inside
    # `record_inbound`) and the biomarker explainer.
    from istota.llm.providers import resolve_process_auth
    resolve_process_auth(config)
    _assert_no_auth_launch_safe(config.web.auth, launch_app or app)
    oauth = OAuth()
    if config.web.oauth2_client_id:
        # NC built-in OAuth2 — no metadata discovery, register endpoints directly.
        provider = config.web.oauth2_provider.rstrip("/")
        oauth.register(
            name="nextcloud",
            client_id=config.web.oauth2_client_id,
            client_secret=config.web.oauth2_client_secret,
            authorize_url=f"{provider}/index.php/apps/oauth2/authorize",
            access_token_url=(
                config.web.oauth2_token_endpoint
                or f"{provider}/index.php/apps/oauth2/api/v1/token"
            ),
            client_kwargs={"scope": ""},  # NC built-in OAuth2 ignores scope
        )
    if config.google_workspace.enabled and config.google_workspace.client_id:
        oauth.register(
            name="google",
            client_id=config.google_workspace.client_id,
            client_secret=config.google_workspace.client_secret,
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            client_kwargs={"scope": " ".join(config.google_workspace.scopes)},
            authorize_params={"access_type": "offline", "prompt": "consent"},
        )
    # token_storage = "encrypted" without the web-only key is a deploy
    # misconfiguration: fail loud once, then run as ephemeral (the
    # web_tokens.feature_enabled gate is False everywhere downstream).
    if config.web.token_storage == "encrypted":
        from istota.webui import tokens as _wt  # noqa: PLC0415
        if not _wt.token_key_available():
            logger.error(
                "[web] token_storage = \"encrypted\" is configured but "
                "ISTOTA_WEB_TOKEN_KEY is missing or too short — running as "
                "\"ephemeral\" (no post-as-user mirroring, no read sync). "
                "Provision the key for the web unit only.",
            )

    _config, _oauth = config, oauth


def _publish_config(app: FastAPI) -> None:
    """Expose the loaded istota config to mounted routers via app.state."""
    app.state.istota_config = _config


def _reload_config_on_signal(app: FastAPI) -> None:
    """SIGHUP reload that keeps the running config when the new one won't load.

    `load_config` raises on a malformed config — `[email]
    outbound_approval_floor` is a deliberate hard failure, since no fallback
    value for a security floor is safe to pick. At startup that is what we want:
    the lifespan fails loudly and the process doesn't serve. On SIGHUP it is
    not. The exception would propagate out of the signal handler into whatever
    main-thread bytecode uvicorn happened to be executing, so an operator
    typo'ing a value and reloading would take down a running web process rather
    than being told the reload failed. Keep serving the config we have and say
    so — the same shape `webhook_receiver._maybe_reload_for_signal` already uses.
    """
    try:
        _reload_config(app)
        _publish_config(app)
    except Exception as e:
        logger.error(
            "SIGHUP config reload failed, keeping the previously loaded "
            "config: %s", e,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # The revision this process imported, not the one the checkout holds now.
    # See `build_info`: the web service is restarted last by the Ansible deploy,
    # so it is the one that stays stale longest.
    logger.info("STARTUP Running %s", build_description())
    global _started_at
    _started_at = _utc_stamp()
    _reload_config(app)
    _publish_config(app)
    from istota.groups.system import refresh_all_users
    await asyncio.to_thread(refresh_all_users, _config, provision=True)
    signal.signal(signal.SIGHUP, lambda *_: _reload_config_on_signal(app))
    # Wrap the stop signals so the SSE streams below can end themselves instead
    # of being cancelled at the graceful-shutdown timeout — which is what put a
    # CancelledError traceback in the log on every Ctrl-C and every restart.
    # Here rather than in `serve.py` because this is the one startup path both
    # `istota serve` and a plain `uvicorn istota.webui.app:app` share, and it runs
    # after uvicorn has installed the handler being wrapped.
    web_shutdown.install_signal_hook()
    yield


# Starlette's SessionMiddleware keeps the whole session in a *signed* cookie
# (no server-side store), so the signing key is the only thing between a forged
# cookie and an authenticated session — a shared/guessable key is a full auth
# bypass (ISSUE-124). It must be resolved before the middleware is constructed
# (import time). Resolution order:
#   1. ISTOTA_WEB_SESSION_SECRET_KEY env var (Ansible EnvironmentFile path).
#   2. config.web.session_secret_key — the Docker entrypoint generates this on
#      first boot and persists it into config.toml on the data volume (and
#      load_config folds the env var from (1) in too), so it's the single merged
#      source of truth across both deploy paths.
#   3. No real secret found → fail closed. There is deliberately no constant
#      fallback. For local dev/test, ISTOTA_WEB_ALLOW_INSECURE_SESSION=1 opts
#      into a random per-process key (sessions don't survive a restart).
from istota.webui.session_secret import (
    ALLOW_INSECURE_SESSION_ENV as _ALLOW_INSECURE_SESSION_ENV,
    resolve as _resolve_web_session_secret,
)


def _resolve_session_secret() -> str:
    # Loading can fail at import time; the resolver still honors an env key.
    try:
        config = load_config()
    except Exception:  # pragma: no cover - defensive
        config = None
    secret = _resolve_web_session_secret(config, os.environ)
    if secret:
        return secret
    raise RuntimeError(
        "No web session signing secret configured. Set "
        "ISTOTA_WEB_SESSION_SECRET_KEY (or web.session_secret_key in config.toml) "
        "to a long random value. Refusing to start with an insecure default — a "
        "shared signing key allows forged session cookies and auth bypass "
        f"(ISSUE-124). For local development set {_ALLOW_INSECURE_SESSION_ENV}=1."
    )


_session_secret = _resolve_session_secret()

# `https_only` defaults to True so cookies carry `Secure`. Setup writes
# `ISTOTA_WEB_INSECURE_COOKIES=1` for `local` ingress, plain http on loopback,
# where Secure protects nothing and Safari and WKWebView drop the cookie.
_https_only = os.environ.get("ISTOTA_WEB_INSECURE_COOKIES", "").strip() not in ("1", "true", "yes")

API_BODY_GUARD_PREFIX = "/istota/api/"


def _may_carry_body(scope, headers) -> bool:
    # HTTP/2 need not declare a length, so only a bodiless read is let by.
    if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
        return True
    length = headers.get("content-length")
    return "transfer-encoding" in headers or (length is not None and length.strip() != "0")


# The routes that depend on `router_stubs.require_session_or_device`, which
# the guard below has to let a device token through to.
# `tests/test_device_tokens.py` holds this equal to the routes themselves.
DEVICE_TOKEN_ROUTES = frozenset({
    ("POST", "/istota/api/workspace/notes"),
    ("POST", "/istota/api/chat/voice"),
    ("DELETE", "/istota/api/devices/self"),
})


async def _body_request_authorized(request: Request) -> bool:
    from istota.lib.tokens import bearer_token

    presented = bearer_token(request.headers.get("authorization", ""))
    if presented is not None and (request.method, request.url.path) in DEVICE_TOKEN_ROUTES:
        # The bearer alone, as the route will check it: never the cookie beside it.
        return await asyncio.to_thread(_authenticate_device, presented) is not None
    return await _stream_authorized(request)


class _ApiBodyAuthGuard:
    """Refuse a request to the API that may carry a body and has no live session.

    FastAPI reads a declared body parameter (`UploadFile`, `Form`, `Body`)
    before any dependency runs, so `require_auth` refused an anonymous upload
    only once all of it had arrived (ISSUE-783). This answers 401 before the
    body is read, for every route under the prefix, including ones not written
    yet. It asks the question the routes ask, through `_require_api_auth`, so
    no-auth mode passes; on a `DEVICE_TOKEN_ROUTES` route carrying a bearer,
    the question is the device token instead. Added before `SessionMiddleware`
    so it runs inside it and sees the decoded session.
    """

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith(API_BODY_GUARD_PREFIX):
            request = Request(scope)
            if _may_carry_body(scope, request.headers) and not await _body_request_authorized(request):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.inner(scope, receive, send)


app = FastAPI(title="Istota Web", lifespan=lifespan)
app.add_middleware(_ApiBodyAuthGuard)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret,
    same_site="lax",
    https_only=_https_only,
    max_age=7 * 24 * 60 * 60,  # 7 days
    session_cookie="istota_session",
    path="/istota/",
)


def _trusted_loopback_hosts(config: Config) -> frozenset[str] | None:
    """The ``Host`` values a loopback-only install answers at, or None for any.

    ``local_code`` derives them from ``[site] hostname``; no-auth from the
    port ``istota serve`` bound, which ``--port`` can make differ from
    ``[web] port``.
    """
    if config.web.has_method("local_code"):
        return local_login_hosts(config.site.hostname)
    if config.web.has_method("none"):
        return no_auth_hosts(_no_auth_port(config))
    return None


def _no_auth_port(config: Config) -> int:
    port = getattr(app.state, "local_no_auth_port", None)
    return config.web.port if port is None else port


class _LocalLoginHostGuard:
    """On a loopback-only install, answer only at its loopback names.

    That is an install with local login codes, or no-auth on a checkout.
    Against DNS rebinding: a page on another name resolving to 127.0.0.1 would
    otherwise reach the login code route and the API with its own ``Host``,
    and in no-auth mode the API as the local administrator (ISSUE-778).
    Pure ASGI rather than ``@app.middleware``, which would wrap every
    streamed response.
    """

    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        config = _config
        allowed = None
        if scope["type"] in ("http", "websocket") and config is not None:
            allowed = _trusted_loopback_hosts(config)
        if allowed is not None:
            from starlette.datastructures import Headers

            headers = Headers(scope=scope)
            # Fetch Metadata stops a page on another site, which the Host
            # check cannot see, firing a side-effecting GET (ISSUE-778).
            if host_refusal(headers, allowed) or (
                config.web.has_method("none") and cross_site_refusal(headers)
            ):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await Response("Unknown host", status_code=403, media_type="text/plain")(scope, receive, send)
                return
        await self.inner(scope, receive, send)


app.add_middleware(_LocalLoginHostGuard)


@app.get("/", include_in_schema=False)
async def _root_redirect() -> RedirectResponse:
    """Send the bare root to the app.

    The whole UI lives under ``/istota`` (the base path is baked into the
    SvelteKit build and shared with the server deployment, where nginx routes
    ``/istota/`` to this service). Under ``istota serve`` or a direct uvicorn
    run there is no nginx in front, so opening ``http://host:port/`` would otherwise 404 —
    redirect it so the printed bare-port URL just works.
    """
    return RedirectResponse(url="/istota/", status_code=307)


# ============================================================================
# Auth helpers
# ============================================================================

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0.0.0.0"})


def is_loopback_host(host: str) -> bool:
    """Whether a bind host is loopback-only (safe for no-auth).

    ``0.0.0.0`` is deliberately NOT loopback — it binds all interfaces. Only
    ``127.0.0.1`` / ``::1`` / ``localhost`` count. (Listed here for clarity;
    the guard below rejects everything not in the accept set.)
    """
    return host.strip().lower() in ("127.0.0.1", "::1", "localhost")


def assert_no_auth_bind_safe(auth: list[str], host: str) -> None:
    """Refuse to serve no-auth on a non-loopback bind.

    The lifespan separately requires proof that the local launcher performed
    this check; a loopback bind alone can sit behind a public proxy.
    """
    if "none" not in auth:
        return
    if not is_loopback_host(host):
        raise RuntimeError(
            f"[web] auth = \"none\" (no authentication) refuses to bind to a "
            f"non-loopback host {host!r}. no-auth mode is only safe on "
            f"127.0.0.1/::1/localhost. Either bind loopback-only or set "
            f"[web] auth = \"nextcloud\"."
        )


def _assert_no_auth_launch_safe(auth: list[str], launch_app: FastAPI) -> None:
    if "none" not in auth:
        return
    host = getattr(launch_app.state, "local_no_auth_bind", None)
    if not isinstance(host, str) or not is_loopback_host(host):
        raise RuntimeError(
            '[web] auth = ["none"] requires istota serve with a verified '
            "loopback bind; direct uvicorn and public proxy deployments are refused."
        )


def _no_auth_mode() -> bool:
    """Whether the web app is running with authentication bypassed.

    ``[web] auth = "none"``, which only ``istota serve`` on a loopback bind
    accepts (development on a checkout). The stack refuses it, so there this is
    always False.
    """
    return bool(_config) and _config.web.has_method("none")


def _local_user() -> dict:
    """The fixed local user dict for no-auth mode.

    Shape mirrors the session user (``{"username", "display_name"}``). The id
    is the single configured local user; the display name comes from its
    profile when present.
    """
    uid = _config.local_user_id if _config else "local"
    uc = _config.users.get(uid) if _config else None
    display = (uc.display_name if uc and uc.display_name else uid)
    return {"username": uid, "display_name": display}


def _get_session_user(request: Request) -> dict | None:
    """Get user from session, or None."""
    return request.session.get("user")


def _require_api_auth(request: Request) -> dict:
    """Dependency for API routes: returns user or 401.

    In no-auth mode (``[web] auth = "none"``) every request is the fixed local
    user — an early return before any session read, so it holds for every route
    without override wiring and survives a SIGHUP config reload.
    """
    if _config is not None:
        # A profile written since load (the settings page, `istota user
        # ensure`) reaches this process here, at most once a second.
        refresh_user_profiles_if_changed(_config, min_interval=1.0)
    if _no_auth_mode():
        return _local_user()
    user = _get_session_user(request)
    if not user:
        raise _UnauthorizedException()
    _session_auth(request)
    return user


def _session_auth(request: Request) -> dict:
    """Validate the cookie against the enabled method and live credential."""
    if _no_auth_mode():
        return {"method": "none", "epoch": 0}
    user = _get_session_user(request)
    if not user or not _config:
        raise _UnauthorizedException()
    auth = request.session.get("auth") or {}
    if not isinstance(auth, dict):
        raise _UnauthorizedException()
    method = auth.get("method") or "nextcloud"
    # A generationless cookie is the original Nextcloud epoch, never today's.
    epoch = auth.get("epoch") if auth.get("method") else 0
    try:
        identity = web_auth.validate_session_credential(
            _config.db_path, user["username"], method, epoch, _config.web,
        )
    except ValueError:
        raise _UnauthorizedException() from None
    except Exception:
        logger.warning("Session credential lookup failed", exc_info=True)
        raise _UnauthorizedException() from None
    if not auth.get("method"):
        auth = {"method": "nextcloud", "epoch": 0}
        request.session["auth"] = auth
    request.state.web_auth_identity = identity
    return auth


async def _stream_authorized(request: Request, *, admin: bool = False) -> bool:
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
        return not admin or _user_is_web_admin(user["username"])
    except _UnauthorizedException:
        return False


async def _authenticated_stream(request: Request, frames, *, admin: bool = False):
    """Check again after reads and between frames, including buffered batches."""
    try:
        async for frame in frames:
            if not await _stream_authorized(request, admin=admin):
                return
            yield frame
    finally:
        await frames.aclose()


def _user_is_web_admin(username: str) -> bool:
    """Web dashboard admin check — fails closed.

    Distinct from ``Config.is_admin``, which treats an empty ``admin_users``
    set as "the sole user is admin" on a single-user config. The
    web admin dashboard requires an explicit allowlist: a missing or empty
    ``/etc/istota/admins`` means no admin access via the web UI.

    Exception: in no-auth mode the single local user is always admin (the
    install is single-user and trusted by construction), so a local instance
    doesn't need an ``/etc/istota/admins`` entry.
    """
    if _no_auth_mode() and _config and username == _config.local_user_id:
        return True
    if not _config or not _config.admin_users:
        return False
    return _config.is_named_admin(username)


def _require_admin(user: dict = Depends(_require_api_auth)) -> dict:
    """Dependency for admin API routes: returns user or 403."""
    if not _user_is_web_admin(user["username"]):
        raise _ForbiddenException("admin only")
    return user


def _verify_origin(request: Request) -> None:
    """Check Origin/Referer header against configured hostname for CSRF protection.

    In no-auth mode a page on any site can still POST to the loopback port, so
    an Origin or Referer must name this listener or the Vite dev server, port
    included (ISSUE-778). A request carrying neither is let through: curl sends
    none, and a browser POST always sends Origin.
    """
    if _no_auth_mode():
        if not (request.headers.get("origin") or request.headers.get("referer")):
            return
        refusal = origin_authority_refusal(request.headers, no_auth_origins(_no_auth_port(_config)))
        if refusal:
            raise _ForbiddenException(refusal)
        return
    if not (request.headers.get("origin") or request.headers.get("referer")):
        raise _ForbiddenException("missing origin")
    if not _config or not _config.site.hostname:
        raise _ForbiddenException("site.hostname not configured")
    hostname, scheme = _get_external_origin()
    expected_scheme: str | None = scheme
    if scheme == "http" or not _https_only:
        hostname = published_authority(hostname, request.headers.get("host") or "")
        if scheme == "https":
            # Insecure cookies on a public name say the front may be plain
            # http, not that it is, so the scheme is left open there.
            expected_scheme = None
    refusal = origin_refusal(request.headers, hostname, expected_scheme)
    if refusal:
        raise _ForbiddenException(refusal)


def _get_external_origin() -> tuple[str, str]:
    """Get the external hostname and scheme for OAuth redirect URIs.

    Requires site.hostname to be configured — does not fall back to
    request headers, which can be forged. Scheme is `http` when hostname is
    a literal localhost / loopback (Docker dev path); otherwise `https`.
    """
    from istota.webui.origin import external_origin

    return external_origin(_config)


class _ForbiddenException(Exception):
    pass


class _UnauthorizedException(Exception):
    pass


class _LoginRedirectException(Exception):
    pass


@app.exception_handler(_ForbiddenException)
async def _handle_forbidden(request: Request, exc: _ForbiddenException):
    return JSONResponse({"error": "forbidden"}, status_code=403)


@app.exception_handler(_UnauthorizedException)
async def _handle_unauthorized(request: Request, exc: _UnauthorizedException):
    return JSONResponse({"error": "unauthorized"}, status_code=401)


@app.exception_handler(_LoginRedirectException)
async def _handle_login_redirect(request: Request, exc: _LoginRedirectException):
    return RedirectResponse(url="/istota/login", status_code=302)


# ============================================================================
# Auth routes (server-rendered, not SvelteKit)
# ============================================================================

auth_router = APIRouter(prefix="/istota")


def _nc_redirect_uri(request: Request) -> str:
    """Compute the OAuth redirect URI for the NC flow.

    Precedence: explicit ``web.oauth2_redirect_uri`` > derived from ``site.hostname``.
    Must match the URI registered with the NC OAuth2 client exactly.
    """
    if _config and _config.web.oauth2_redirect_uri:
        return _config.web.oauth2_redirect_uri
    hostname, scheme = _get_external_origin()
    return f"{scheme}://{hostname}/istota/callback"


async def _nc_oauth2_userinfo(token: dict) -> dict:
    """Fetch identity from NC's OCS endpoint with a bearer token, then drop the token.

    The endpoint returns `{ocs: {data: {id, displayname, email, ...}}}`.
    Token is not stored — it lives only in this function's stack frame.

    An answer carrying no `ocs` envelope at all raises `OcsError` rather than
    reducing to an empty identity: the caller turned that into "Access denied:
    user not configured", which names the wrong fault. It catches and answers
    502. `snippet=False` because that error is logged and this endpoint is
    configurable — one pointed at the *token* endpoint answers JSON with an
    `access_token` in it, and the body prefix would carry that into the log.

    An envelope whose `data` is falsy still collapses to `{}` and still reads
    as "user not configured": PHP renders an empty associative array as `[]`,
    so that is a shape a working Nextcloud emits, not a broken answer.
    """
    access_token = token.get("access_token")
    if not access_token:
        raise ValueError("token response missing access_token")
    endpoint = (
        _config.web.oauth2_userinfo_endpoint
        or f"{_config.web.oauth2_provider.rstrip('/')}/ocs/v2.php/cloud/user?format=json"
    )
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            endpoint,
            headers={
                "Authorization": f"Bearer {access_token}",
                "OCS-APIRequest": "true",
                "Accept": "application/json",
            },
        )
        resp.raise_for_status()
        inner = ocs_data(resp, "OCS userinfo", default={}, snippet=False) or {}
    if not isinstance(inner, dict):
        raise ValueError("unexpected OCS userinfo shape")
    return inner


# Project homepage, linked from the login footer. Names the software, not the
# deployment — a rebranded `bot_name` still runs Istota.
ISTOTA_SITE_URL = "https://istota.cynium.com"

# Tokens mirror web/src/app.css. Dark is the default (as in the app); an explicit
# `data-theme="light"` from the stored preference flips it, so a user who picked
# light in the app doesn't get flashed a dark login page.
_LOGIN_PAGE_CSS = """
:root {
  color-scheme: dark;
  --surface-base: #111;
  --surface-card: #1a1a1a;
  --surface-raised: #222;
  --text-primary: #e0e0e0;
  --text-muted: #888;
  --text-dim: #666;
  --border-default: #333;
  --border-subtle: #222;
  --accent-amber: #f5a623;
  --accent-blue: #7aa3d8;
  --glow: rgba(245, 166, 35, 0.09);
}
:root[data-theme='light'] {
  color-scheme: light;
  --surface-base: #ffffff;
  --surface-card: #f4f4f5;
  --surface-raised: #e8e8ea;
  --text-primary: #1a1a1a;
  --text-muted: #6b6b70;
  --text-dim: #8a8a90;
  --border-default: #d4d4d8;
  --border-subtle: #e4e4e7;
  --accent-amber: #b9740a;
  --accent-blue: #2563b0;
  --glow: rgba(185, 116, 10, 0.07);
}
* { box-sizing: border-box; touch-action: manipulation; }
body {
  margin: 0;
  min-height: 100vh;
  padding: max(2rem, env(safe-area-inset-top)) max(1.25rem, env(safe-area-inset-right))
    max(2rem, env(safe-area-inset-bottom)) max(1.25rem, env(safe-area-inset-left));
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 1.5rem;
  background: var(--surface-base);
  background-image: radial-gradient(60rem 32rem at 50% -8rem, var(--glow), transparent 70%);
  color: var(--text-primary);
  font-family: system-ui, -apple-system, 'Segoe UI', sans-serif;
  -webkit-font-smoothing: antialiased;
}
.card {
  width: 100%;
  max-width: 22rem;
  padding: 1.75rem 1.5rem 1.5rem;
  background: var(--surface-card);
  border: 1px solid var(--border-subtle);
  border-radius: 1rem;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.2), 0 12px 32px rgba(0, 0, 0, 0.25);
  text-align: center;
}
/* The sigil is a flat near-white silhouette on transparency, so it needs no
   badge chrome — and light theme inverts it to near-black rather than shipping
   a second asset. Mirrors .app-nav .app-name .sigil in app.css. */
.mark {
  height: 3.25rem;
  width: auto;
  margin: 0 auto 1rem;
  display: block;
}
:root[data-theme='light'] .mark { filter: invert(1); }
/* The bot icon is a photograph rather than a silhouette, so it opts out of the
   inversion above — running one through that filter produces a negative. Same
   reason `Avatar.svelte` never applies `--sigil-filter`. */
.mark.icon { border-radius: 1rem; }
:root[data-theme='light'] .mark.icon { filter: none; }
h1 {
  margin: 0;
  font-size: 1.35rem;
  font-weight: 600;
  letter-spacing: -0.01em;
}
.tagline {
  margin: 0.4rem 0 1.25rem;
  font-size: 0.85rem;
  color: var(--text-muted);
}
.btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 0.6rem;
  width: 100%;
  padding: 0.7rem 1rem;
  border-radius: 0.6rem;
  border: 1px solid var(--border-default);
  font-family: inherit;
  font-size: 0.9rem;
  line-height: 1.4;
  font-weight: 500;
  text-decoration: none;
  color: var(--text-primary);
  background: var(--surface-raised);
  transition: border-color 0.15s, background 0.15s, transform 0.15s;
}
.btn:hover {
  border-color: var(--accent-amber);
  transform: translateY(-1px);
}
.btn:focus-visible, input:focus-visible, .recovery:focus-visible {
  outline: 2px solid var(--accent-amber);
  outline-offset: 2px;
}
.btn svg { flex: none; }
.lucide-cloud { color: var(--accent-blue); }
.btn-disabled {
  margin-top: 0.75rem;
  color: var(--text-dim);
  background: transparent;
  border-style: dashed;
  cursor: not-allowed;
}
.soon {
  padding: 0.1rem 0.45rem;
  border-radius: 999px;
  background: var(--surface-raised);
  border: 1px solid var(--border-subtle);
  font-size: 0.65rem;
  font-weight: 500;
  letter-spacing: 0.02em;
  text-transform: uppercase;
  color: var(--text-muted);
}
.divider {
  display: flex;
  align-items: center;
  gap: 0.75rem;
  margin: 1.25rem 0;
  font-size: 0.7rem;
  text-transform: uppercase;
  letter-spacing: 0.08em;
  color: var(--text-dim);
}
.divider::before, .divider::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--border-subtle);
}
form { display: grid; gap: 0.75rem; width: 100%; text-align: left; }
label { font-size: 0.85rem; color: var(--text-muted); }
input { box-sizing: border-box; width: 100%; padding: 0.7rem; font: inherit;
  font-size: 16px; color: var(--text-primary); background: var(--surface-base);
  border: 1px solid var(--border-default); border-radius: 0.4rem; }
button.btn { cursor: pointer; }
.btn-primary { background: var(--text-primary); color: var(--surface-base); }
.email-login {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 0;
  min-width: 0;
  margin: 0;
  padding: 0;
  border: 0;
}
.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip-path: inset(50%);
  white-space: nowrap;
}
.email-choice {
  padding: 0.65rem 0.5rem;
  border-bottom: 2px solid var(--border-default);
  cursor: pointer;
}
.email-login > input:checked + label {
  color: var(--text-primary);
  border-color: var(--accent-blue);
}
.email-login > input:focus-visible + label {
  outline: 2px solid var(--accent-blue);
  outline-offset: 2px;
}
.email-panel { display: none; grid-column: 1 / -1; padding-top: 1.25rem; }
#email-password:checked ~ .password-panel,
#email-code:checked ~ .code-panel { display: block; }
.code-input { font-size: 1.4rem; letter-spacing: 0.3em; text-align: center; font-variant-numeric: tabular-nums; }
.form-field { display: grid; gap: 0.4rem; }
.password-label { display: flex; align-items: baseline; justify-content: space-between; gap: 0.5rem; }
.recovery { color: var(--text-muted); font-size: 0.75rem; text-decoration: none; }
.recovery:hover { color: var(--text-primary); text-decoration: underline; }
.form-help { margin: 0; color: var(--text-muted); font-size: 0.8rem; line-height: 1.5; }
.form-error { color: var(--text-primary); }
/* The secret link form: what is being stored, then the fields. */
.link-summary {
  margin: 0 0 1.25rem;
  padding: 0 0.9rem;
  text-align: left;
  font-size: 0.85rem;
  background: var(--surface-base);
  border: 1px solid var(--border-subtle);
  border-radius: 0.6rem;
}
.link-summary > div {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 1rem;
  padding: 0.55rem 0;
}
.link-summary > div + div { border-top: 1px solid var(--border-subtle); }
.link-summary dt { flex: none; color: var(--text-muted); }
.link-summary dd { margin: 0; min-width: 0; text-align: right; overflow-wrap: anywhere; }
.link-summary code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 0.8rem; }
.form-alert, .field-error {
  display: flex;
  align-items: flex-start;
  gap: 0.5rem;
  margin: 0;
  text-align: left;
  line-height: 1.45;
  color: var(--text-primary);
}
.form-alert {
  margin: 0 0 1rem;
  padding: 0.6rem 0.75rem;
  font-size: 0.85rem;
  background: var(--surface-base);
  border: 1px solid var(--border-default);
  border-left: 3px solid var(--accent-amber);
  border-radius: 0.5rem;
}
.field-error { font-size: 0.8rem; }
.form-alert svg, .field-error svg { flex: none; width: 1rem; height: 1rem; margin-top: 0.1rem; color: var(--accent-amber); }
input[aria-invalid='true'] { border-color: var(--accent-amber); }
.reveal { padding: 0; font: inherit; font-size: 0.75rem; background: none; border: 0; cursor: pointer; }
.btn-text {
  width: 100%;
  padding: 0.6rem;
  font: inherit;
  font-size: 0.8rem;
  color: var(--text-muted);
  background: none;
  border: 0;
  border-radius: 0.4rem;
  cursor: pointer;
}
.btn-text:hover { color: var(--text-primary); text-decoration: underline; }
.btn-text:focus-visible { outline: 2px solid var(--accent-amber); outline-offset: 2px; }
.result-icon { display: flex; justify-content: center; margin: 0 0 0.75rem; color: var(--accent-amber); }
.result-icon svg { width: 2rem; height: 2rem; }
footer {
  font-size: 0.72rem;
  color: var(--text-dim);
}
footer a {
  color: var(--text-muted);
  text-decoration: none;
  border-bottom: 1px solid var(--border-default);
}
footer a:hover { color: var(--accent-amber); border-bottom-color: var(--accent-amber); }
/* Inside the iOS app's sign-in sheet, which brings its own header and host
   line: the form starts at the top with no card around it, so it reads as part
   of the sheet rather than a web page floating in it. */
body.in-app-sheet {
  min-height: 0;
  justify-content: flex-start;
  padding: 1.5rem max(1.25rem, env(safe-area-inset-right))
    max(2rem, env(safe-area-inset-bottom)) max(1.25rem, env(safe-area-inset-left));
  background-image: none;
}
.in-app-sheet .card {
  max-width: 24rem;
  padding: 0;
  background: none;
  border: 0;
  box-shadow: none;
}
.in-app-sheet .mark { height: 2.75rem; margin-bottom: 0.75rem; }
@media (prefers-reduced-motion: reduce) {
  .btn { transition: none; }
  .btn:hover { transform: none; }
}
"""

# Reads the same localStorage key the SvelteKit theme store writes (a JSON
# string), so the login page matches the app the user is about to enter. Runs
# before first paint — keep it in <head>.
# No stored choice follows the OS, as the web UI's pre-paint script does.
# In the iOS app's WebView it also locks the viewport, as app.html does
# (ISSUE-821); the sign-in sheet's UA cannot say, so `_render_form_page` locks
# that one server-side. nginx's starting page carries a copy of this script.
_VIEWPORT_LOCKED = (
    "width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover"
)
_LOGIN_PAGE_THEME_SCRIPT = (
    "try{var t=JSON.parse(localStorage.getItem('theme'));"
    "if(t==='light'||(t!=='dark'&&window.matchMedia&&matchMedia('(prefers-color-scheme: light)').matches))"
    "document.documentElement.setAttribute('data-theme','light')}catch(e){}"
    r"if(/(?:^|\s)IstotaApp\//.test(navigator.userAgent)){"
    "var v=document.querySelector('meta[name=\"viewport\"]');"
    f"if(v)v.setAttribute('content','{_VIEWPORT_LOCKED}')}}"
)

# A cut-down `installKeyboardDismiss()` (web/src/lib/platform/input.ts), which
# these pages can't import. Links and buttons are exempt: a blur before their
# click arrives can make the first tap miss (ISSUE-204).
_LOGIN_PAGE_KEYBOARD_SCRIPT = (
    "(function(){"
    "function entry(el){return !!el&&((el.tagName==='INPUT'&&!/^(radio|checkbox)$/.test(el.type))"
    "||el.tagName==='TEXTAREA'||el.isContentEditable===true)}"
    "var opts={capture:true,passive:true},start=null;"
    "window.addEventListener('pointerdown',function(e){start={x:e.clientX,y:e.clientY}},opts);"
    "window.addEventListener('pointercancel',function(){start=null},opts);"
    "window.addEventListener('pointerup',function(e){"
    "var s=start;start=null;"
    "if(!s||Math.abs(e.clientX-s.x)>10||Math.abs(e.clientY-s.y)>10)return;"
    "if(!window.matchMedia||!window.matchMedia('(pointer: coarse)').matches)return;"
    "var field=document.activeElement,t=e.target;"
    "if(!entry(field)||!t||typeof t.closest!=='function')return;"
    "if(t===field||entry(t)||t.closest('a[href],button,select,summary'))return;"
    "var label=t.closest('label');if(label&&entry(label.control))return;"
    "field.blur()},opts)})();"
)

# Lucide icons, inlined. This page is server-rendered FastAPI HTML, so it can't
# import `@lucide/svelte` the way the SvelteKit app does — the path data and the
# default attributes are copied verbatim from the package so the two surfaces
# draw the same glyphs.
def _lucide(name: str, body: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" '
        f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
        f'class="lucide lucide-{name}">{body}</svg>'
    )


_CLOUD_ICON = _lucide("cloud", '<path d="M17.5 19H9a7 7 0 1 1 6.71-9h1.79a4.5 4.5 0 1 1 0 9Z"/>')

_MAIL_ICON = _lucide(
    "mail",
    '<path d="m22 7-8.991 5.727a2 2 0 0 1-2.009 0L2 7"/>'
    '<rect x="2" y="4" width="20" height="16" rx="2"/>',
)

_CIRCLE_CHECK_ICON = _lucide(
    "circle-check",
    '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
)

_CIRCLE_ALERT_ICON = _lucide(
    "circle-alert",
    '<circle cx="12" cy="12" r="10"/><line x1="12" x2="12" y1="8" y2="12"/>'
    '<line x1="12" x2="12.01" y1="16" y2="16"/>',
)


# The mark at the top of both server-rendered cards: the deployment's bot icon
# when an admin has set one, and the octopus sigil otherwise.
#
# The icon is inlined as a `data:` URI rather than reached through a second
# route. That is **not** a privacy measure and should not be read as one — this
# same page already serves the favicon and the sigil to an unauthenticated
# browser off the static mount, and the inlined icon is public by the same
# token. It is one fewer route for one image on one page, and the icon is
# deployment branding rather than anything confidential.
#
# Memoized on the content hash, so a page load costs one connection and a
# `SELECT content_hash`, never a BLOB. The connection is not saved by the memo
# and that is deliberate: the database is what decides which mark is current,
# and the two branches that depend on it are one line apart. A *replaced* icon
# misses because the key is the hash. A *cleared* one takes the early return
# above the memo read, which is the only thing standing between a warm memo and
# an icon served on the login page after an admin deleted it — so the hash must
# be queried before the memo is consulted, and
# `test_clearing_the_icon_reverts_the_login_page_while_the_memo_is_warm` is what
# holds that ordering against the obvious "check the memo first" optimization.
#
# One tuple replaced whole: two threads racing here encode the same bytes from
# the same row and the rebind is atomic, so a lock would buy a consistency
# nothing can observe.
#
# It runs on a dedicated single worker rather than the default executor, for the
# reason the doctor deep check and the avatar decode each have one: this is the
# app's only *unauthenticated* route that touches SQLite, and the default pool
# is shared with every other `to_thread` caller in a single-process uvicorn — so
# an anonymous flood against the login page would otherwise contend with the
# authenticated app for the same bounded threads. Serializing costs nothing
# worth measuring: a memo hit is one indexed row.
_login_mark_executor = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="login-mark",
)
_LOGIN_SIGIL_MARK = (
    '<img class="mark sigil" src="/istota/octopus-sigil.webp" alt="" '
    'width="68" height="72">'
)
_login_icon_memo: tuple[str, str] | None = None


def _login_icon_src() -> str | None:
    """The bot icon as a ``data:`` URI, or None for the sigil.

    Never raises. This runs on the unauthenticated login path, the sign-in
    failure path and the signed-out pages' views, and a decoration that could
    take any of those down would be a worse bug than a missing picture.
    """
    global _login_icon_memo

    if _config is None:
        return None
    try:
        from istota import db  # noqa: PLC0415
        from istota.webui import avatars  # noqa: PLC0415

        with db.get_db(_config.db_path) as conn:
            content_hash = avatars.bot_avatar_hash(conn)
            if not content_hash:
                return None
            memo = _login_icon_memo
            if memo is not None and memo[0] == content_hash:
                return memo[1]
            icon = avatars.get_bot_avatar(conn)
        if icon is None:
            return None
        encoded = base64.b64encode(icon.image).decode("ascii")
        # `mime` is read back from the column, and `get_bot_avatar` is written
        # as though that column were untrusted (it tolerates a NULL). Only
        # `put_bot_avatar` writes it and it binds the literal `NORMALIZED_MIME`,
        # so nothing shipped can put a quote in there — but this lands in an
        # `src="…"` attribute on the one page an anonymous browser sees, and the
        # app has no CSP behind it. Escaped so the guarantee is this line's
        # rather than a different function's. The base64 needs none: it is
        # `[A-Za-z0-9+/=]` by construction.
        src = f"data:{escape(icon.mime, quote=True)};base64,{encoded}"
        _login_icon_memo = (icon.content_hash, src)
        return src
    except Exception:
        logger.debug("bot icon unavailable for the login page", exc_info=True)
        return None


def _login_page_mark() -> str:
    """The card's `<img>`: the bot icon inlined, or the sigil. Never raises."""
    src = _login_icon_src()
    if src is None:
        return _LOGIN_SIGIL_MARK
    return f'<img class="mark icon" src="{src}" alt="" width="72" height="72">'


_AUTH_PAGE_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_LOGIN_FAILURE_SECONDS = 0.150
_password_slots = asyncio.Semaphore(4)
# Bounded memory and per-key windows: random addresses cannot spend a global
# quota. This cheap gate precedes the database's authoritative reservation.
_login_ingress: OrderedDict[tuple, deque] = OrderedDict()
_LOGIN_INGRESS_KEYS = 4096


def _csrf_token(request: Request, purpose: str) -> str:
    key = f"csrf.{purpose}"
    if key not in request.session:
        request.session[key] = secrets.token_urlsafe(32)
    return request.session[key]


def _check_csrf(request: Request, purpose: str, submitted: object) -> bool:
    expected = request.session.get(f"csrf.{purpose}")
    return (isinstance(expected, str) and isinstance(submitted, str)
            and hmac.compare_digest(expected.encode(), submitted.encode()))


def _client_ip(request: Request) -> str | None:
    hops = _config.web.trusted_proxy_hops
    if hops <= 0:
        return None
    forwarded = request.headers.get("x-forwarded-for", "").split(",")
    if len(forwarded) < hops:
        return None
    try:
        return str(ipaddress.ip_address(forwarded[-hops].strip()))
    except ValueError:
        return None


def _admit_password_request(email: str, ip: str | None, policy: web_auth.Policy) -> float | None:
    """The reservation's stamp (a positive monotonic time), or None when refused.

    Called without an await on the event loop: check and reservation are one
    operation. Refusals never extend either window.
    """
    now = time.monotonic()
    keys = [(str(_config.db_path), "email", email, policy.throttle_max_email)]
    if ip is not None:
        keys.append((str(_config.db_path), "ip", ip, policy.throttle_max_ip))
    for root, kind, value, maximum in keys:
        times = _login_ingress.get((root, kind, value))
        if times is not None:
            while times and times[0] <= now - policy.throttle_window_seconds:
                times.popleft()
        if maximum <= 0 or (times is not None and len(times) >= maximum):
            return None
    for root, kind, value, _ in keys:
        key = (root, kind, value)
        if key not in _login_ingress:
            if len(_login_ingress) >= _LOGIN_INGRESS_KEYS:
                _login_ingress.popitem(last=False)
            _login_ingress[key] = deque()
        _login_ingress[key].append(now)
        _login_ingress.move_to_end(key)
    return now


def _release_password_request(email: str, ip: str | None, admitted_at: float) -> None:
    """Give back the reservation `_admit_password_request` stamped `admitted_at`."""
    for kind, value in (("email", email), ("ip", ip)):
        times = _login_ingress.get((str(_config.db_path), kind, value)) if value is not None else None
        if times is not None and admitted_at in times:
            times.remove(admitted_at)


def _render_form_page(
    bot_name: str, headline: str, body: str, mark: str, head: str = "", *, sheet: bool = False,
) -> str:
    """Shared auth card. Body is rendered HTML; scalar callers escape fields.

    Unauthenticated, so it names no version: an exact version tells a visitor
    which advisories apply (ISSUE-569). `/admin` carries it instead.

    `sheet` is the iOS app's sign-in sheet (see `_in_app_sheet`): the sheet has
    its own chrome showing the host, so the page drops its card, glow and footer,
    and locks the viewport (ISSUE-821). The sheet runs Safari's engine, which
    may ignore the lock; `touch-action` still stops double-tap zoom there.
    """
    name = escape(bot_name)
    body_class = ' class="in-app-sheet"' if sheet else ""
    viewport = _VIEWPORT_LOCKED if sheet else "width=device-width, initial-scale=1"
    footer = "" if sheet else (
        f'<footer>Running <a href="{ISTOTA_SITE_URL}" target="_blank" '
        'rel="noopener">Istota</a></footer>'
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="{viewport}">'
        f'<title>{escape(headline)} &middot; {name}</title>'
        '<link rel="icon" href="/istota/favicon.png">'
        f'<script>{_LOGIN_PAGE_THEME_SCRIPT}</script>'
        f'<style>{_LOGIN_PAGE_CSS}</style>{head}</head>'
        f'<body{body_class}>'
        f'<main class="card">{mark}<h1>{name}</h1>'
        f'<p class="tagline">{escape(headline)}</p>{body}</main>{footer}'
        f'<script>{_LOGIN_PAGE_KEYBOARD_SCRIPT}</script></body></html>'
    )


def _render_login_page(
    bot_name: str, mark: str, *, methods: list[str],
    login_csrf: str = "", code_csrf: str = "", error: str | None = None,
    email_prefill: str = "", sheet: bool = False, next_key: str | None = None,
) -> str:
    body = f'<p class="form-error">{escape(error)}</p>' if error else ""
    if "nextcloud" in methods:
        # The provider hop is a second GET /login, which starts the marker over,
        # so the key has to ride on the link as well as in the session.
        go = "/istota/login?go=1" + (f"&next={next_key}" if next_key else "")
        body += (f'<a class="btn" href="{escape(go)}">{_CLOUD_ICON}'
                 'Log in with Nextcloud</a>')
    if "email" in methods:
        if "nextcloud" in methods:
            body += '<div class="divider">or</div>'
        body += (
            '<fieldset class="email-login"><legend class="visually-hidden">Sign in with email</legend>'
            '<input class="visually-hidden" type="radio" name="email-method" id="email-password" checked>'
            '<label class="email-choice" for="email-password">Password</label>'
            '<input class="visually-hidden" type="radio" name="email-method" id="email-code">'
            '<label class="email-choice" for="email-code">Email code</label>'
            '<div class="email-panel password-panel">'
            '<form method="post" action="/istota/login/email">'
            f'<input type="hidden" name="csrf_token" value="{escape(login_csrf)}">'
            '<div class="form-field"><label for="login-email">Email</label>'
            f'<input id="login-email" type="email" name="email" value="{escape(email_prefill)}" '
            'autocomplete="username" required></div>'
            '<div class="form-field"><div class="password-label"><label for="login-password">Password</label>'
            '<a class="recovery" href="/istota/auth/reset">Forgot password?</a></div>'
            '<input id="login-password" type="password" name="password" '
            'autocomplete="current-password" required></div>'
            '<button class="btn btn-primary" type="submit">Log in</button></form></div>'
            '<div class="email-panel code-panel">'
            '<form method="post" action="/istota/auth/sign-in-code/request">'
            f'<input type="hidden" name="csrf_token" value="{escape(code_csrf)}">'
            '<div class="form-field"><label for="code-email">Email</label>'
            f'<input id="code-email" type="email" name="email" value="{escape(email_prefill)}" '
            'autocomplete="email" aria-describedby="code-help" required></div>'
            '<p class="form-help" id="code-help">We’ll email you a 6-digit sign-in code. No password needed.</p>'
            f'<button class="btn btn-primary" type="submit">{_MAIL_ICON}Email me a code</button>'
            '</form></div></fieldset>'
            '<script>'
            'const passwordEmail = document.getElementById("login-email");'
            'const codeEmail = document.getElementById("code-email");'
            'document.getElementById("email-code").addEventListener("change", () => {'
            'codeEmail.value = passwordEmail.value;});'
            'document.getElementById("email-password").addEventListener("change", () => {'
            'passwordEmail.value = codeEmail.value;});'
            '</script>'
        )
    if "local_code" in methods and not {"nextcloud", "email"} & set(methods):
        body += '<p class="tagline">Open Istota from the app on this Mac to sign in.</p>'
    return _render_form_page(bot_name, "Sign in to continue", body, mark, sheet=sheet)


def _render_login_error_page(
    bot_name: str, headline: str, detail: str, mark: str, *, sheet: bool = False,
) -> str:
    body = (f'<p class="tagline">{escape(detail)}</p>'
            '<a class="btn" href="/istota/login">Try signing in again</a>')
    return _render_form_page(bot_name, headline, body, mark, sheet=sheet)


async def _auth_error(request: Request, headline: str, detail: str, status_code: int) -> HTMLResponse:
    mark = await asyncio.get_running_loop().run_in_executor(_login_mark_executor, _login_page_mark)
    return HTMLResponse(
        _render_login_error_page(_config.bot_name, headline, detail, mark, sheet=_in_app_sheet(request)),
        status_code=status_code, headers=_AUTH_PAGE_HEADERS,
    )


# The largest of the sign-in forms is set-password: two passwords at
# `web_auth`'s 1024-byte cap, percent-encoded to at most 3 KiB each, plus a
# link token and a CSRF token. These forms are read with no session (ISSUE-777),
# and nginx caps their locations at twice this.
_AUTH_FORM_BODY_LIMIT = 16 * 1024


async def _read_auth_form(request: Request, limit: int = _AUTH_FORM_BODY_LIMIT, refuse=None):
    """The posted sign-in form, or the page refusing it, as ``(form, refusal)``.

    The body is read through `read_bounded_body` before anything parses it,
    and Starlette's parser is then handed only those bytes. ``refuse`` builds
    the refusal page for a form that is not a sign-in, from ``(headline,
    detail, status)``.
    """
    refuse = refuse or (lambda headline, detail, status: _auth_error(request, headline, detail, status))
    try:
        raw = await read_bounded_body(request, limit)
    except BodyError as exc:
        if exc.status == 413:
            return None, await refuse("This form is too large", "Reload and try again.", 413)
        return None, await refuse("This form was interrupted", "Reload and try again.", 400)
    replayed = False

    async def receive():
        nonlocal replayed
        if replayed:
            return {"type": "http.disconnect"}
        replayed = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return await Request(request.scope, receive).form(), None


@auth_router.get("/login")
async def login(request: Request):
    request.session.pop(_POST_LOGIN_KEY, None)
    next_key = _requested_post_login_key(request)
    if next_key is not None:
        request.session[_POST_LOGIN_KEY] = next_key
    if request.query_params.get("go"):
        if not _config.web.has_method("nextcloud"):
            raise HTTPException(status_code=404)
        if _oauth is None or not hasattr(_oauth, "nextcloud"):
            return Response("Auth not configured", status_code=500, headers=_AUTH_PAGE_HEADERS)
        return await _oauth.nextcloud.authorize_redirect(request, _nc_redirect_uri(request))
    mark = await asyncio.get_running_loop().run_in_executor(_login_mark_executor, _login_page_mark)
    # First-run setup ends here with `?email=`, so the new admin types only the
    # password. Escaped on the way into the field like every other value.
    email = request.query_params.get("email", "")
    return HTMLResponse(_render_login_page(
        _config.bot_name, mark, methods=_config.web.auth,
        login_csrf=_csrf_token(request, "login"),
        code_csrf=_csrf_token(request, "sign-in-code-request"),
        email_prefill=email if len(email) <= 320 else "",
        sheet=_in_app_sheet(request), next_key=next_key,
    ), headers=_AUTH_PAGE_HEADERS)


def _requested_post_login_key(request: Request) -> str | None:
    """The `?next=` key of a login entry, or ``None`` unless the table has it."""
    key = request.query_params.get("next")
    return key if key in _POST_LOGIN_TARGETS else None


def _landing_after_login(request: Request) -> str:
    """Where a password, code or link sign-in lands. Read before `_start_session` clears it."""
    return _post_login_target(request.session.get(_POST_LOGIN_KEY))


@auth_router.post("/login/email")
async def login_email(request: Request):
    started = time.monotonic()
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    if not _check_csrf(request, "login", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Reload and try again.", 403)
    email = form.get("email", "")
    password = form.get("password", "")
    status, identity = "bad", None
    if isinstance(email, str) and isinstance(password, str) and len(email) <= 320:
        email = web_auth.normalize_email(email)
        ip = _client_ip(request)
        policy = web_auth.policy_from_config(_config)
        if _admit_password_request(email, ip, policy):
            status, identity = await _run_password_work(
                web_auth.authenticate, _config.db_path, policy, email, password, ip=ip,
            )
    if status == "ok" and identity is not None:
        # authenticate has already checked the live profile atomically with
        # the credential. Never seed one here, even after an operator deletion.
        try:
            profile = await asyncio.to_thread(user_profiles.get_profile, _config.db_path, identity.user_id)
        except Exception:
            logger.warning("Login profile lookup failed", exc_info=True)
            profile = None
        if profile is not None:
            landing = await _mobile_login_target(request) or _landing_after_login(request)
            _start_session(request, identity.user_id, profile.display_name, "email", identity.credential_epoch)
            return RedirectResponse(landing, status_code=302, headers=_AUTH_PAGE_HEADERS)
    await asyncio.sleep(max(0, _LOGIN_FAILURE_SECONDS - (time.monotonic() - started)))
    return await _auth_error(request, "Sign-in failed", "Email or password was not accepted.", 400)


async def _run_password_work(function, *args, **kwargs):
    """Keep a KDF slot until the worker ends, including on client disconnect."""
    slots = _password_slots
    await slots.acquire()
    work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))

    def finished(task):
        slots.release()
        # Retrieve exceptions even if the HTTP caller stopped awaiting it.
        if not task.cancelled():
            task.exception()

    work.add_done_callback(finished)
    return await asyncio.shield(work)


async def _auth_form(
    request: Request, headline: str, body: str, status_code: int = 200, head: str = "",
    headers: dict | None = None,
) -> HTMLResponse:
    mark = await asyncio.get_running_loop().run_in_executor(_login_mark_executor, _login_page_mark)
    return HTMLResponse(
        _render_form_page(_config.bot_name, headline, body, mark, head, sheet=_in_app_sheet(request)),
        status_code=status_code, headers=headers or _AUTH_PAGE_HEADERS,
    )


async def _invalid_auth_link(request: Request) -> HTMLResponse:
    return await _auth_error(request, "This link is invalid", "It may have expired or already been used. Request a new link.", 400)


async def _peek_auth_link(token: object):
    if not isinstance(token, str):
        return None
    try:
        record = await asyncio.to_thread(web_auth.peek_token, _config.db_path, token)
    except Exception:
        logger.warning("Auth link lookup failed")
        return None
    return record if record and record.purpose in {"enrol", "reset"} else None


async def _start_email_session(request: Request, result, method: str = "email") -> Response | None:
    """Mint the session for a verified email credential, or ``None`` if it went stale.

    ``method`` is the one the session records, so turning that method off
    ends the session (`_session_auth`).
    """
    user_id, email, epoch = result
    try:
        profile = await asyncio.to_thread(user_profiles.get_profile, _config.db_path, user_id)
        identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, user_id)
    except Exception:
        logger.warning("Email sign-in session lookup failed")
        return None
    if (profile is None or identity is None or identity.disabled
            or identity.email != email or identity.credential_epoch != epoch):
        return None
    landing = await _mobile_login_target(request) or _landing_after_login(request)
    _start_session(request, user_id, profile.display_name, method, epoch)
    return RedirectResponse(landing, status_code=302, headers=_AUTH_PAGE_HEADERS)


async def _set_password_form(request: Request, token: str, purpose: str, error: str = ""):
    headline = "Reset your password" if purpose == "reset" else "Set your password"
    body = f'<p class="form-error">{escape(error)}</p>' if error else ""
    body += (
        '<form method="post" action="/istota/auth/set-password">'
        f'<input type="hidden" name="token" value="{escape(token)}">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "set-password"))}">'
        '<label for="new-password">New password</label>'
        '<input id="new-password" type="password" name="password" autocomplete="new-password" required>'
        '<label for="confirm-password">Confirm password</label>'
        '<input id="confirm-password" type="password" name="confirm_password" autocomplete="new-password" required>'
        '<button class="btn" type="submit">Set password and sign in</button></form>'
    )
    return await _auth_form(request, headline, body, 400 if error else 200)


_MOBILE_LOGIN_KEY = "mobile_login_request"
_MOBILE_ROOT = "/istota/auth/mobile"


def _in_app_sheet(request: Request) -> bool:
    """Whether this sign-in page is inside the iOS app's sign-in sheet.

    The sheet is the system browser, so the User-Agent cannot say. The flow can:
    the app's attempt is parked in the session until sign-in finishes, and its
    own pages live under the mobile root. Presentation only; nothing trusts it.
    """
    if request.url.path.startswith(_MOBILE_ROOT + "/"):
        return True
    return "session" in request.scope and _MOBILE_LOGIN_KEY in request.session


def _start_session(request: Request, user_id: str, display_name: str, method: str, epoch: int) -> None:
    request.session.clear()
    request.session["user"] = {"username": user_id, "display_name": display_name}
    request.session["auth"] = {"method": method, "epoch": epoch}
    request.session["session_id"] = secrets.token_hex(16)


async def _mobile_login_target(request: Request) -> str | None:
    request_id = request.session.pop(_MOBILE_LOGIN_KEY, None)
    if request_id is None:
        return None
    try:
        attempt = await asyncio.to_thread(mobile_auth.get_request, _config.db_path, request_id)
    except (mobile_auth.HandoffError, sqlite3.Error):
        return None
    return f"{_MOBILE_ROOT}/authorize/{attempt.request_id}"


def _mobile_error(exc) -> JSONResponse:
    if isinstance(exc, BodyError):
        status = exc.status
    elif isinstance(exc, mobile_auth.HandoffError):
        status = {"replay": 409, "expired": 410, "throttled": 429}.get(str(exc), 400)
    else:
        status = 503
    return JSONResponse({"error": "mobile_handoff_failed"}, status_code=status, headers=_AUTH_PAGE_HEADERS)


@auth_router.post("/auth/mobile/requests")
async def mobile_request(request: Request):
    try:
        fields = await read_handoff_fields(request, _config, json_body=True, names={"challenge", "state"})
        source = _client_ip(request) or (request.client.host if request.client else "unknown")
        attempt = await asyncio.to_thread(mobile_auth.create_request, _config.db_path, source=source, **fields)
    except (BodyError, mobile_auth.HandoffError, sqlite3.Error) as exc:
        return _mobile_error(exc)
    return JSONResponse({"request_id": attempt.request_id,
                         "authorize_path": f"{_MOBILE_ROOT}/authorize/{attempt.request_id}",
                         "expires_in": mobile_auth.REQUEST_TTL_SECONDS}, headers=_AUTH_PAGE_HEADERS)


@auth_router.post("/auth/mobile/pair")
async def mobile_pair(request: Request):
    """Spend a QR sign-in code for the app's challenge; the exchange route does the rest.

    Anonymous, and under the auth root for the reason the other handoff routes
    are: `_ApiBodyAuthGuard` refuses an anonymous body under `/istota/api/`.
    """
    try:
        fields = await read_handoff_fields(request, _config, json_body=True,
                                           names={"pairing", "challenge", "state"})
        source = _client_ip(request) or (request.client.host if request.client else "unknown")
        approval = await asyncio.to_thread(mobile_auth.redeem_pairing, _config, source=source, **fields)
    except (BodyError, mobile_auth.HandoffError, sqlite3.Error) as exc:
        return _mobile_error(exc)
    return JSONResponse({"request_id": approval.request_id, "code": approval.code, "state": approval.state},
                        headers=_AUTH_PAGE_HEADERS)


@auth_router.get("/auth/mobile/authorize/{request_id}")
async def mobile_authorize_page(request: Request, request_id: str):
    try:
        await asyncio.to_thread(mobile_auth.get_request, _config.db_path, request_id)
    except (mobile_auth.HandoffError, sqlite3.Error) as exc:
        return _mobile_error(exc)
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        # One server-owned id, bounded by the request's DB expiry. Never a URL
        # supplied by a caller, and separate from the provider's OAuth state.
        request.session[_MOBILE_LOGIN_KEY] = request_id
        return RedirectResponse("/istota/login", status_code=302, headers=_AUTH_PAGE_HEADERS)
    from istota.webui.origin import external_origin

    try:
        host, scheme = external_origin(_config)
    except ValueError as exc:
        return _mobile_error(exc)
    body = (
        f'<p>Connect the Istota app as <strong>{escape(user["display_name"])}</strong> '
        f'({escape(user["username"])}) on {escape(f"{scheme}://{host}/istota/")}?</p>'
        f'<form method="post" action="{_MOBILE_ROOT}/authorize/{request_id}">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "mobile-approve"))}">'
        '<button class="btn btn-primary" type="submit">Connect app</button></form>'
        '<p class="tagline">Approve only if you started this sign-in in the app. '
        'To cancel, close this sign-in window.</p>'
    )
    return await _auth_form(request, "Connect the Istota app", body)


@auth_router.post("/auth/mobile/authorize/{request_id}")
async def mobile_authorize(request: Request, request_id: str):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
        credential = await asyncio.to_thread(_session_auth, request)
    except _UnauthorizedException:
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers=_AUTH_PAGE_HEADERS)
    try:
        fields = await read_handoff_fields(request, _config, json_body=False, names={"csrf_token"})
        if not _check_csrf(request, "mobile-approve", fields["csrf_token"]):
            raise BodyError(403, "form expired")
        approval = await asyncio.to_thread(
            mobile_auth.approve_request, _config, request_id, user_id=user["username"],
            method=credential["method"], epoch=credential["epoch"],
        )
    except (BodyError, mobile_auth.HandoffError, sqlite3.Error) as exc:
        return _mobile_error(exc)
    from urllib.parse import urlencode

    request.session.pop(_MOBILE_LOGIN_KEY, None)
    callback = "com.cynium.istota.auth://complete?" + urlencode({
        "request_id": approval.request_id, "code": approval.code, "state": approval.state,
    })
    return RedirectResponse(callback, status_code=303, headers=_AUTH_PAGE_HEADERS)


@auth_router.post("/auth/mobile/exchange")
async def mobile_exchange(request: Request):
    try:
        fields = await read_handoff_fields(request, _config, json_body=False,
                                           names={"request_id", "code", "verifier"})
        credential = await asyncio.to_thread(mobile_auth.redeem_request, _config, **fields)
        profile = await asyncio.to_thread(user_profiles.get_profile, _config.db_path, credential.user_id)
    except (BodyError, mobile_auth.HandoffError, sqlite3.Error) as exc:
        return _mobile_error(exc)
    _start_session(request, credential.user_id, profile.display_name if profile else credential.user_id,
                   credential.method, credential.epoch)
    request.session["mobile_handoff_id"] = fields["request_id"]
    return RedirectResponse(f"{_MOBILE_ROOT}/complete", status_code=303, headers=_AUTH_PAGE_HEADERS)


@auth_router.get("/auth/mobile/complete")
async def mobile_complete(request: Request):
    return await _auth_form(request, "Return to the Istota app", '<p>Your sign-in has been received.</p>')


@auth_router.get("/auth/set-password")
async def set_password_page(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    token = request.query_params.get("token", "")
    record = await _peek_auth_link(token)
    if record is None:
        return await _invalid_auth_link(request)
    return await _set_password_form(request, token, record.purpose)


@auth_router.post("/auth/set-password")
async def set_password_submit(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    token = form.get("token", "")
    record = await _peek_auth_link(token)
    if record is None:
        return await _invalid_auth_link(request)
    if not _check_csrf(request, "set-password", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Reload and try again.", 403)
    password = form.get("password", "")
    if not isinstance(password, str) or password != form.get("confirm_password"):
        return await _set_password_form(request, token, record.purpose, "Passwords must match.")
    policy = web_auth.policy_from_config(_config)
    error = web_auth.password_policy_error(password, policy, email=record.email, user_id=record.user_id)
    if error:
        return await _set_password_form(request, token, record.purpose, error)
    try:
        result = await _run_password_work(
            web_auth.consume_and_set_password, _config.db_path, token, record.purpose, password, policy,
        )
    except Exception:
        logger.warning("Auth link password update failed")
        return await _invalid_auth_link(request)
    response = await _start_email_session(request, result) if result is not None else None
    return response or await _invalid_auth_link(request)


# Secret links (`webui/secret_links.py`, issued by `istota-credential
# request-link`): a one-use page that stores one credential, opened from the
# user's private chat. The token is the authority, so no login is needed, and
# GET writes nothing, since link previews fetch it. A `credential` or
# `draft_review` link gets the signed-out page at this same address
# (`_public_shell`), whose JSON calls are on `public_router` below; a
# `google_connect` link still gets its server-rendered form here.
_SECRET_LINK_PATH = "/istota/secret"
_SECRET_LINK_HEADERS = {
    **_AUTH_PAGE_HEADERS,
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Robots-Tag": "noindex",
}
# A value and a username at the store's 8 KiB cap, each percent-encoded to up
# to three times that in a form, or escaped to twice that in JSON (six for a
# control character), plus the token. nginx caps the credential link's location
# and the form's at twice this.
_SECRET_FORM_BODY_LIMIT = 64 * 1024
_SECRET_FIELD_LABELS = {"value": "The password", "username": "The username"}


class _SecretLinkRace(Exception):
    """The spend found the link already spent; raised to roll the store back."""


def _secret_link_account_refusal(conn, user_id: str, *, vault: bool = True) -> bool:
    """Whether the link's user can no longer use a link here.

    Removed from the config, profile deleted, web identity disabled, or, for
    a credential (``vault``), the credential store's isolation gate refusing
    them, as Settings would.
    """
    if user_id not in _config.users:
        return True
    if user_profiles.get_profile(_config.db_path, user_id, conn=conn) is None:
        return True
    row = conn.execute("SELECT disabled FROM web_auth_identities WHERE user_id=?", (user_id,)).fetchone()
    if row is not None and row[0]:
        return True
    return vault and bool(_web_vault_refusal(user_id))


def _secret_link_view(token: object) -> dict | None:
    """What the page shows for a live ``credential`` link, or None. Writes nothing.

    For a credential name that already exists, the hosts are the ones the
    stored credential is bound to, which the save keeps, not the URL the link
    carried. A ``google_connect`` link's view is `_google_link_view`'s, and a
    ``draft_review`` link's `_draft_link_view`'s.
    """
    from istota import db
    from istota.credentials import local
    from istota.credentials.broker import bindings
    from istota.webui import secret_links

    link = secret_links.peek(_config.db_path, token)
    if link is None or link.intent != "credential":
        return None
    name = link.params["name"]
    with db.get_db(_config.db_path) as conn:
        if _secret_link_account_refusal(conn, link.user_id):
            return None
        profile = user_profiles.get_profile(_config.db_path, link.user_id, conn=conn)
        existing = local.is_local(conn, link.user_id, name)
        if existing:
            hosts = list((bindings.get_entry_binding(conn, link.user_id, name) or {"hosts": []})["hosts"])
            username_set = local.stored_fields(conn, link.user_id, name)["username_set"]
        else:
            host = secret_links.link_host(link.params.get("url"))
            hosts = [host] if host else []
            username_set = False
    expires = secret_links.local_clock(_config, link.user_id, secret_links.expiry(link.expires_at))
    return {
        "intent": "credential",
        "link": link, "name": name, "hosts": hosts, "existing": existing,
        "asks_username": link.params.get("username") is True, "username_set": username_set,
        "display_name": (profile.display_name if profile else "") or link.user_id,
        "expires": expires, "caution": secret_links.caution(link),
    }


def _google_link_view(link) -> dict | None:
    """What a live ``google_connect`` link's page shows: the account, and the
    services the consent would ask for now, in the settings card's words."""
    from istota import db
    from istota.credentials import google_scopes
    from istota.webui import secret_links

    with db.get_db(_config.db_path) as conn:
        if _secret_link_account_refusal(conn, link.user_id, vault=False):
            return None
        profile = user_profiles.get_profile(_config.db_path, link.user_id, conn=conn)
    scopes = _google_requested_scopes(link.user_id)
    return {
        "intent": "google_connect", "link": link,
        "display_name": (profile.display_name if profile else "") or link.user_id,
        "expires": secret_links.local_clock(_config, link.user_id, secret_links.expiry(link.expires_at)),
        "scopes": scopes, "services": google_scopes.requested_services(scopes),
        "caution": secret_links.caution(link),
    }


def _draft_link_view(link) -> dict | None:
    """What a live ``draft_review`` link's page shows: the held draft, read live.

    None, so the dead-link answer, when the account can no longer use the link,
    or the draft is gone, unreadable or another user's. A draft no longer
    pending is a view with ``pending`` False, so the page can say so. An HTML
    draft also carries its readable text (the text part it would be sent
    with) and every address its HTML loads or links to.
    """
    from istota import db
    from istota.mail import drafts as outbound_drafts
    from istota.mail.draft_answers import review_digest, scan_linked_urls
    from istota.skills.email import plain_part
    from istota.webui import secret_links

    with db.get_db(_config.db_path) as conn:
        if _secret_link_account_refusal(conn, link.user_id, vault=False):
            return None
        try:
            draft = outbound_drafts.get(conn, link.params["draft_id"])
        except outbound_drafts.DraftCorrupt:
            logger.warning("secret_link id=%s draft_review: the draft could not be read", link.id)
            return None
    if draft is None or draft.user_id != link.user_id:
        return None
    urls, urls_complete = scan_linked_urls(draft.body) if draft.html else ([], True)
    if draft.from_line:
        sender = draft.from_line
    else:
        bot_email = _config.email.bot_email
        sender = f"{_config.bot_name} ({bot_email})" if bot_email else _config.bot_name
    return {
        "intent": "draft_review", "link": link, "draft_id": draft.id,
        "pending": draft.status == outbound_drafts.STATUS_PENDING,
        "from": sender, "to": draft.to_addrs, "cc": draft.cc_addrs, "bcc": draft.bcc_addrs,
        "subject": draft.subject, "hold_reason": draft.hold_reason,
        # The stored body, HTML source included: what is sent, and what the
        # digest covers. The text and the addresses are reading aids beside it.
        "body": draft.body, "html": draft.html,
        "text": plain_part(draft.body, content_type="html") if draft.html else None,
        "urls": urls, "urls_complete": urls_complete,
        "attachments": [PurePosixPath(path).name for path in draft.attachments],
        "digest": review_digest(draft),
        "expires": secret_links.local_clock(
            _config, link.user_id, secret_links.expiry(link.expires_at), with_date=True),
    }


def _stored_headers(binding: dict) -> str:
    """The binding's header names as `local.update` takes them, the default as empty."""
    from istota.credentials.broker.bindings import DEFAULT_HEADERS

    headers = list(binding.get("headers") or [])
    return "" if headers == sorted(DEFAULT_HEADERS) else ", ".join(headers)


def _grant_secret_link_entry(conn, link) -> None:
    """Grant a new credential to the conversation that asked for the link, as `vault_create` does.

    The asking task's own snapshot is not extended (#1001): the task may still
    be running, and what led it to ask may be a page it read, so only a later
    turn in the conversation can use the credential. A savepoint, so a grant
    that fails leaves the credential stored.
    """
    from istota.credentials.broker.grants import grant_created_entry

    conn.execute("SAVEPOINT secret_link_grant")
    try:
        grant_created_entry(conn, link.user_id, link.params["name"], link.task_id, extend_snapshot=False)
    except Exception as exc:
        conn.execute("ROLLBACK TO secret_link_grant")
        logger.warning("secret_link id=%s: conversation grant failed: %s", link.id, type(exc).__name__)
    conn.execute("RELEASE secret_link_grant")


def _store_secret_link(token: object, action: str, value: str, username: str) -> dict:
    """Cancel or save through a credential link, in one ``BEGIN IMMEDIATE``.

    The live row is read again under the write lock, so of two saves racing
    one stores and the other finds the link spent. A refused value rolls back
    to a savepoint and counts a failure; ``record_failure`` spends the link on
    the last one. Returns ``{"result": ...}``: ``invalid``, ``cancelled``,
    ``refused`` (the account changed since issue, link spent), ``retry``,
    ``closed`` or ``stored``.
    """
    from istota import db
    from istota.credentials import local
    from istota.credentials.broker import bindings
    from istota.webui import secret_links

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        link = secret_links.live_for_update(conn, token)
        if link is None or link.intent != "credential":
            return {"result": "invalid"}
        if action == "cancel":
            secret_links.spend(conn, link.id, "cancelled")
            return {"result": "cancelled", "link": link}
        user_id, name = link.user_id, link.params["name"]
        existing = local.is_local(conn, user_id, name)
        if (_secret_link_account_refusal(conn, user_id)
                or (not existing and name in local._taken_names(conn, user_id))):
            secret_links.spend(conn, link.id, "failed")
            return {"result": "refused", "link": link}
        asks_username = link.params.get("username") is True
        actor = f"secret_link:{link.id}"
        conn.execute("SAVEPOINT secret_link_write")
        try:
            if existing:
                stored = local.stored_fields(conn, user_id, name)
                binding = bindings.get_entry_binding(conn, user_id, name) or {}
                local.update(
                    conn, user_id, name, value=value,
                    username=(username or None) if asks_username else None,
                    url=stored["url"], extra_hosts=stored["extra_hosts"],
                    headers=_stored_headers(binding), revealable=bool(binding.get("revealable")),
                    actor=actor,
                )
            else:
                local.create(conn, user_id, local.LocalCredential(
                    name=name, value=value, username=username if asks_username else "",
                    url=link.params["url"],
                ), actor=actor)
        except local.LocalCredentialError as exc:
            conn.execute("ROLLBACK TO secret_link_write")
            conn.execute("RELEASE secret_link_write")
            failures = secret_links.record_failure(conn, link.id)
            result = "closed" if failures >= secret_links.MAX_FAILURES else "retry"
            return {"result": result, "link": link, "field": exc.field, "message": str(exc),
                    "failures": failures}
        conn.execute("RELEASE secret_link_write")
        if not existing:
            _grant_secret_link_entry(conn, link)
        if not secret_links.spend(conn, link.id, "stored"):
            raise _SecretLinkRace()
    return {"result": "stored", "link": link, "created": not existing}


def _secret_link_notice(link, kind: str) -> None:
    """The bell row confirming a use of the link, handed to the daemon to deliver.

    After the store's commit, in a transaction of its own, so a notice that
    fails leaves the store standing. The web process holds no WhatsApp bridge,
    so it never sends one itself (ISSUE-702).
    """
    from istota import db
    from istota.notifications.resolvers import task_alert
    from istota.notifications.store import hand_to_daemon
    from istota.webui import secret_links

    at = secret_links.local_clock(_config, link.user_id, datetime.now(timezone.utc))
    name = link.params.get("name", "")
    if link.intent == "google_connect" and kind == "connected":
        title = "Google connected"
        body = (f"A Google account was connected from a link at {at}. If that wasn't you, "
                "disconnect it in Settings, Connections, or tell me.")
        severity = "warning"
    elif link.intent == "google_connect":
        title = "Link to connect Google cancelled"
        body = f"The link was cancelled at {at}. Nothing was connected."
        severity = "info"
    elif kind == "stored":
        title = f"Credential {name} saved"
        body = (f"Saved from a link at {at}. If that wasn't you, delete it in "
                "Settings, Credentials, or tell me.")
        severity = "warning"
    elif kind == "cancelled":
        title = f"Link for {name} cancelled"
        body = f"The link to enter it was cancelled at {at}. Nothing was stored."
        severity = "info"
    else:
        title = f"Link for {name} closed"
        body = (f"The link to enter it was closed at {at} after {secret_links.MAX_FAILURES} "
                "failed tries. Nothing was stored. Ask me for a new one if you still need it.")
        severity = "warning"
    try:
        with db.get_db(_config.db_path) as conn:
            raised = task_alert.write(
                conn, link.user_id, dedup_key=f"secret-link:{link.id}", title=title, body=body,
                severity=severity, params={"task_id": link.task_id, "status": f"secret_link_{kind}"},
            )
            hand_to_daemon(conn, [raised])
    except Exception as exc:
        logger.warning("secret_link id=%s: notice could not be sent: %s", link.id, type(exc).__name__)


async def _secret_link_page(request: Request, headline: str, detail: str, status_code: int,
                            icon: str = "") -> HTMLResponse:
    body = (f'<div class="result-icon">{icon}</div>' if icon else "") + f"<p>{escape(detail)}</p>"
    return await _auth_form(request, headline, body, status_code, headers=_SECRET_LINK_HEADERS)


async def _secret_link_dead(request: Request) -> HTMLResponse:
    # One page for unknown, expired, used and cancelled, so a guess learns nothing.
    return await _secret_link_page(
        request, "This link has expired or was already used",
        f"Ask {_config.bot_name} for a new one.", 400,
    )


async def _secret_link_other_account(request: Request) -> HTMLResponse:
    return await _secret_link_page(
        request, "This link belongs to another account",
        "Sign out first, or open the link where you are not signed in.", 403,
    )


async def _secret_link_signed_in_as(request: Request) -> str | None:
    """The user a valid web session is for, or None without one."""
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return None
    return user["username"]


def _secret_link_error_text(field: str, message: str) -> str:
    """A store refusal as a sentence naming the form's own field, not the store's."""
    label = _SECRET_FIELD_LABELS.get(field)
    if label and message.startswith(field + " "):
        message = label + message[len(field):]
    message = message[:1].upper() + message[1:]
    return message if message.endswith(".") else message + "."


def _secret_link_caution(view: dict) -> str:
    """The page's copy of the caution a link not asked for cleanly carries (#1001), or nothing."""
    if not view.get("caution"):
        return ""
    return f'<p class="form-alert">{_CIRCLE_ALERT_ICON}<span>{escape(view["caution"])}</span></p>'


_EXTERNAL_LINK_ICON = _lucide(
    "external-link",
    '<path d="M15 3h6v6"/><path d="M10 14 21 3"/>'
    '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
)

# A `google_connect` link's POST binds its user to this browser session for the
# callback, which then needs no login. The keys live until the callback or the
# link's own lifetime, whichever comes first.
_GOOGLE_LINK_USER_KEY = "secret_link_user"
_GOOGLE_LINK_ID_KEY = "secret_link_id"
_GOOGLE_LINK_UNTIL_KEY = "secret_link_until"
_GOOGLE_CONNECTED_PATH = "/istota/google/connected"


def _google_oauth_ready() -> bool:
    return _oauth is not None and hasattr(_oauth, "google")


async def _google_unavailable(request: Request) -> HTMLResponse:
    return await _secret_link_page(
        request, "Google isn’t set up here",
        f"Ask whoever runs {_config.bot_name} to set up Google Workspace. This link still works "
        "until it expires.", 503,
    )


async def _google_no_services(request: Request, status_code: int) -> HTMLResponse:
    return await _secret_link_page(
        request, "Choose Google services first",
        "No Google services are selected for this account. Choose them in Settings, "
        "Connections, then open this link again.", status_code,
    )


async def _google_not_connected(request: Request) -> HTMLResponse:
    return await _secret_link_page(
        request, "Google wasn’t connected",
        f"Nothing was stored. Ask {_config.bot_name} for a new link to try again.", 400,
    )


async def _google_link_form(request: Request, token: str, view: dict) -> HTMLResponse:
    rows = [("Account", escape(view["display_name"]))]
    rows += [(escape(label), escape(level)) for label, level in view["services"]]
    rows.append(("Link expires", escape(view["expires"])))
    hidden = (
        f'<input type="hidden" name="token" value="{escape(token)}">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "secret-link"))}">'
    )
    body = (
        '<dl class="link-summary">'
        + "".join(f"<div><dt>{label}</dt><dd>{value}</dd></div>" for label, value in rows)
        + "</dl>"
        + _secret_link_caution(view)
        + f'<form method="post" action="{_SECRET_LINK_PATH}">{hidden}'
        '<input type="hidden" name="action" value="connect">'
        '<p class="form-help">Google asks you to sign in and approve this access. The Google '
        f'account you approve is connected to {escape(view["display_name"])} in '
        f'{escape(_config.bot_name)}.</p>'
        f'<button class="btn btn-primary" type="submit">{_EXTERNAL_LINK_ICON}Continue to Google</button>'
        '</form>'
        f'<form method="post" action="{_SECRET_LINK_PATH}">{hidden}'
        '<input type="hidden" name="action" value="cancel">'
        '<button class="btn-text" type="submit">Cancel this link</button></form>'
    )
    return await _auth_form(request, "Connect Google", body, headers=_SECRET_LINK_HEADERS)


async def _google_link_page(request: Request, token: str, view: dict) -> HTMLResponse:
    if not _google_oauth_ready():
        return await _google_unavailable(request)
    if not view["scopes"]:
        return await _google_no_services(request, 200)
    return await _google_link_form(request, token, view)


def _spend_google_link(token: object, outcome: str):
    """Spend a live ``google_connect`` link, or say why not, in one ``BEGIN IMMEDIATE``.

    ``("spent", link)``, ``("invalid", None)``, or ``("refused", link)`` when
    the account changed since issue, which spends the link ``failed``.
    """
    from istota import db
    from istota.webui import secret_links

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        link = secret_links.live_for_update(conn, token)
        if link is None or link.intent != "google_connect":
            return "invalid", None
        if _secret_link_account_refusal(conn, link.user_id, vault=False):
            secret_links.spend(conn, link.id, "failed")
            return "refused", link
        if not secret_links.spend(conn, link.id, outcome):
            return "invalid", None
        return "spent", link


async def _google_authorize(request: Request, scopes: list[str]):
    """Send the browser to Google's consent screen for ``scopes``.

    ``access_type=offline`` is what makes Google issue a refresh token at all,
    and ``prompt=consent`` is what makes it issue one *again* on a reconnect;
    ``google_callback`` refuses a response without one (it could not refresh
    an hour later). Changing the per-user selection is exactly such a reconnect.
    The registered client carries the operator's whole ceiling as its default
    scope; authlib prefers the ``scope`` passed here, so this is an override.
    """
    hostname, scheme = _get_external_origin()
    return await _oauth.google.authorize_redirect(
        request, f"{scheme}://{hostname}/istota/google/callback",
        scope=" ".join(scopes), access_type="offline", prompt="consent",
    )


async def _google_link_submit(request: Request, form, link) -> Response:
    """POST on a ``google_connect`` link: cancel it, or spend it and start Google's consent.

    The redirect is built before the link is spent, so a failure reaching
    Google leaves the link usable. The spend binds the link's user to this
    browser session for `google_callback`.
    """
    token = form.get("token", "")
    action = form.get("action")
    if action not in ("connect", "cancel"):
        return await _secret_link_page(request, "This form was interrupted", "Reload the page and try again.", 400)
    if action == "cancel":
        result, spent = await asyncio.to_thread(_spend_google_link, token, "cancelled")
        if result != "spent":
            return await _secret_link_dead(request)
        logger.info("secret_link id=%s google_connect: cancelled", spent.id)
        await asyncio.to_thread(_secret_link_notice, spent, "cancelled")
        return await _secret_link_page(request, "Link cancelled", "Nothing was connected. You can close this page.", 200)
    if not _google_oauth_ready():
        return await _google_unavailable(request)
    scopes = await asyncio.to_thread(_google_requested_scopes, link.user_id)
    if not scopes:
        return await _google_no_services(request, 400)
    try:
        redirect = await _google_authorize(request, scopes)
    except Exception as exc:
        logger.error("secret_link id=%s google_connect: consent could not start: %s", link.id, type(exc).__name__)
        return await _secret_link_page(
            request, "Google couldn’t be reached", "Nothing was connected. Try this link again in a minute.", 502)
    result, spent = await asyncio.to_thread(_spend_google_link, token, "consent_started")
    if result != "spent":
        if result == "refused":
            logger.info("secret_link id=%s google_connect: refused, the account changed since issue", spent.id)
        return await _secret_link_dead(request)
    request.session[_GOOGLE_LINK_USER_KEY] = spent.user_id
    request.session[_GOOGLE_LINK_ID_KEY] = spent.id
    request.session[_GOOGLE_LINK_UNTIL_KEY] = int(time.time()) + _config.secret_links.ttl_seconds
    logger.info("secret_link id=%s google_connect: consent started", spent.id)
    return redirect


def _pop_google_link_binding(request: Request) -> dict | None:
    """The link user this session was bound to by a ``google_connect`` POST, or None.

    Always removes the keys, so a binding serves one callback at most. One
    past its lifetime, or of the wrong shape, is None.
    """
    user_id = request.session.pop(_GOOGLE_LINK_USER_KEY, None)
    link_id = request.session.pop(_GOOGLE_LINK_ID_KEY, None)
    until = request.session.pop(_GOOGLE_LINK_UNTIL_KEY, None)
    if not isinstance(user_id, str) or not user_id or type(link_id) is not int or type(until) is not int:
        return None
    if time.time() > until:
        return None
    return {"user_id": user_id, "link_id": link_id}


def _bound_google_link(conn, binding: dict):
    """The bound link, when it is the user's ``google_connect`` link this flow spent; else None.

    Only a ``consent_started`` link qualifies: one already ``connected`` has
    served its callback, and a replay of the session must not store again.
    """
    from istota.webui import secret_links

    link, outcome = secret_links.spent_link(conn, binding["link_id"])
    if link is None or link.user_id != binding["user_id"] or link.intent != "google_connect":
        return None
    return link if outcome == "consent_started" else None


def _answer_draft_link(token: object, action: str, digest: object) -> dict:
    """Spend a live ``draft_review`` link on a send or a discard, in one ``BEGIN IMMEDIATE``.

    Returns ``{"result": ...}``: ``invalid`` (no such live link, or the draft
    is gone or not the link user's), ``refused`` (the account changed since
    issue, link spent ``failed``), ``resolved`` (the draft is no longer
    pending, nothing spent), ``changed`` (the draft no longer digests as the
    page showed it, nothing spent), ``discarded``, or ``send`` (spent, the
    release still to run after commit). A discard's `DraftError` propagates
    and rolls the spend back.
    """
    from istota import db
    from istota.mail import drafts as outbound_drafts
    from istota.mail.draft_answers import review_digest
    from istota.webui import secret_links

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        link = secret_links.live_for_update(conn, token)
        if link is None or link.intent != "draft_review":
            return {"result": "invalid"}
        if _secret_link_account_refusal(conn, link.user_id, vault=False):
            secret_links.spend(conn, link.id, "failed")
            return {"result": "refused", "link": link}
        try:
            draft = outbound_drafts.get(conn, link.params["draft_id"])
        except outbound_drafts.DraftCorrupt:
            logger.warning("secret_link id=%s draft_review: the draft could not be read", link.id)
            return {"result": "invalid"}
        if draft is None or draft.user_id != link.user_id:
            return {"result": "invalid"}
        if draft.status != outbound_drafts.STATUS_PENDING:
            return {"result": "resolved", "link": link}
        if not isinstance(digest, str) or review_digest(draft) != digest:
            return {"result": "changed", "link": link}
        outcome = "sent" if action == "send" else "discarded"
        if not secret_links.spend(conn, link.id, outcome):
            return {"result": "invalid"}
        if action == "discard":
            outbound_drafts.discard(conn, draft.id, by="link")
            return {"result": "discarded", "link": link}
        return {"result": "send", "link": link}


def _draft_link_unsent(link_id: int, draft_id: int) -> None:
    """Record a spent link's send as ``failed`` when its release sent nothing:
    the draft is still pending. The link stays spent. Never raises."""
    from istota import db

    try:
        with db.get_db(_config.db_path) as conn:
            conn.execute(
                "UPDATE secret_links SET outcome = 'failed' WHERE id = ? AND outcome = 'sent' "
                "AND EXISTS (SELECT 1 FROM outbound_drafts WHERE id = ? AND status = 'pending')",
                (link_id, draft_id),
            )
    except Exception as exc:
        logger.warning("secret_link id=%s draft_review: could not record the failed send (%s)",
                       link_id, type(exc).__name__)


async def _draft_review_release(link, token: str, action: str, digest: str) -> JSONResponse:
    """Discard the draft, or spend the link and release it; the answer as a state.

    The release runs after the spend has committed and outside its
    transaction, since `drafts.release` commits a claim of its own before
    SMTP. The link stays spent whatever the release does, so the page never
    retries a send whose outcome is unknown. Every answer is a fixed state.
    """
    from istota.mail import drafts as outbound_drafts

    link_id, draft_id = link.id, link.params["draft_id"]
    try:
        outcome = await asyncio.to_thread(_answer_draft_link, token, action, digest)
    except outbound_drafts.DraftError:
        outcome = {"result": "resolved", "link": link}
    except Exception as exc:
        logger.error("secret_link id=%s draft_review: answer failed: %s", link_id, type(exc).__name__)
        return _public_answer("error", 500)
    result = outcome["result"]
    if result in ("invalid", "refused"):
        if result == "refused":
            logger.info("secret_link id=%s draft_review: refused, the account changed since issue", link_id)
        return _public_answer("dead", 404)
    if result == "resolved":
        return _public_answer("resolved", 409)
    if result == "changed":
        return _public_answer("changed", 409)
    if result == "discarded":
        logger.info("secret_link id=%s draft_review draft=%s: discarded", link_id, draft_id)
        return _public_answer("discarded")
    try:
        await asyncio.to_thread(outbound_drafts.release, _config, draft_id, by="link", expect_digest=digest)
    except outbound_drafts.DraftChanged:
        # Edited between the spend and the release's claim.
        await asyncio.to_thread(_draft_link_unsent, link_id, draft_id)
        logger.info("secret_link id=%s draft_review draft=%s: changed before the send", link_id, draft_id)
        return _public_answer("changed_while_sending", 409)
    except outbound_drafts.DraftSentButUnrecorded:
        # Before DraftError, which it subclasses: the mail went out.
        logger.error("secret_link id=%s draft_review draft=%s: sent but unrecorded", link_id, draft_id)
        return _public_answer("sent_unrecorded", 500)
    except (outbound_drafts.DraftNotPending, outbound_drafts.DraftNotFound):
        return _public_answer("resolved", 409)
    except Exception as exc:
        logger.warning("secret_link id=%s draft_review draft=%s: release failed: %s",
                       link_id, draft_id, type(exc).__name__)
        await asyncio.to_thread(_draft_link_unsent, link_id, draft_id)
        return _public_answer("send_failed", 409 if isinstance(exc, outbound_drafts.DraftError) else 502)
    logger.info("secret_link id=%s draft_review draft=%s: sent", link_id, draft_id)
    return _public_answer("sent")


def _peek_secret_link(token: object):
    """The live link ``token`` names, or None, a failed read logged by its type only."""
    from istota.webui import secret_links

    try:
        return secret_links.peek(_config.db_path, token)
    except Exception as exc:
        logger.warning("secret_link lookup failed: %s", type(exc).__name__)
        return None


@auth_router.get("/secret")
async def secret_link_page(request: Request):
    """A secret link's address. Writes nothing.

    A live ``credential`` or ``draft_review`` link gets the signed-out page,
    which reads the token from the query and asks `secret_link_lookup` what it
    is; every refusal after that is the page's. A ``google_connect`` link still
    gets its server-rendered form, and anything else the one dead page.
    """
    token = request.query_params.get("token", "")
    link = await asyncio.to_thread(_peek_secret_link, token)
    if link is not None and link.intent in _SECRET_LINK_PAGE_INTENTS:
        return await _public_shell(request, _SECRET_LINK_SHELL)
    view = None
    if link is not None and link.intent == "google_connect":
        try:
            view = await asyncio.to_thread(_google_link_view, link)
        except Exception as exc:
            logger.warning("secret_link lookup failed: %s", type(exc).__name__)
    if view is None:
        return await _secret_link_dead(request)
    if (await _secret_link_signed_in_as(request)) not in (None, link.user_id):
        return await _secret_link_other_account(request)
    return await _google_link_page(request, token, view)


@auth_router.post("/secret")
async def secret_link_submit(request: Request):
    """The ``google_connect`` form. Every other intent posts JSON to its own route."""
    def refuse(headline, detail, status):
        return _secret_link_page(request, headline, detail, status)

    form, refused = await _read_auth_form(request, _SECRET_FORM_BODY_LIMIT, refuse)
    if refused is not None:
        return refused
    link = await asyncio.to_thread(_peek_secret_link, form.get("token", ""))
    if link is None or link.intent != "google_connect":
        return await _secret_link_dead(request)
    if (await _secret_link_signed_in_as(request)) not in (None, link.user_id):
        return await _secret_link_other_account(request)
    if not _check_csrf(request, "secret-link", form.get("csrf_token")):
        return await _secret_link_page(request, "This form expired", "Reload the page and try again.", 403)
    return await _google_link_submit(request, form, link)


# Signed-out pages (`webui/public_api.py`): a SvelteKit route rendered bare,
# whose document `_public_shell` serves at the address that carries its token,
# and whose JSON calls live under `/istota/public/api/`, outside the body guard
# on `/istota/api/` and out of nginx's access log.
public_router = APIRouter(prefix=public_api.PREFIX)
# The CSRF purpose every signed-out page's POST checks; the GET hands it out.
_PUBLIC_CSRF = "public"
# The prerendered route a secret link's address serves (`routes/(public)/secret`).
_SECRET_LINK_SHELL = "secret"
# The intents that page renders; a `google_connect` link still gets its form.
_SECRET_LINK_PAGE_INTENTS = frozenset({"credential", "draft_review"})
_CREDENTIAL_LINK_FIELDS = frozenset({"token", "action", "value", "username"})
_DRAFT_REVIEW_FIELDS = frozenset({"token", "action", "digest"})


async def _public_shell(request: Request, page: str) -> Response:
    """A signed-out route's document, with `public_api.HEADERS`.

    A checkout with no web build has none, and gets a plain page saying so.
    """
    response = public_api.shell_response(_STATIC_DIR, page)
    if response is None:
        logger.warning("public page %s: the web build has no document for it", page)
        return await _secret_link_page(
            request, "This page isn’t available here",
            f"Ask whoever runs {_config.bot_name} to build the web app.", 503)
    return response


def _public_answer(state: str, status: int = 200, **fields) -> JSONResponse:
    """`public_api.answer` with the bot's name, which every signed-out page heads with."""
    return public_api.answer(state, status, bot_name=_config.bot_name, **fields)


async def _public_view_answer(request: Request, state: str, status: int = 200, **fields) -> JSONResponse:
    """A signed-out page's GET answer: `_public_answer` plus the bot's mark and a CSRF token.

    ``mark`` is the bot icon as a ``data:`` URI, or None for the sigil, read on
    the login page's own executor. ``csrf`` is the token the page's POST sends
    back in `public_api.CSRF_HEADER`; asking for it sets the session cookie
    the check reads.
    """
    mark = await asyncio.get_running_loop().run_in_executor(_login_mark_executor, _login_icon_src)
    return _public_answer(state, status, mark=mark, csrf=_csrf_token(request, _PUBLIC_CSRF), **fields)


def _public_csrf_ok(request: Request, submitted: str) -> bool:
    return _check_csrf(request, _PUBLIC_CSRF, submitted)


async def _read_public_json(request: Request, fields: frozenset[str],
                            limit: int = public_api.BODY_LIMIT) -> dict[str, str]:
    """`public_api.read_json` with this app's origin and CSRF checks."""
    return await public_api.read_json(
        request, fields=fields, verify_origin=_verify_origin, verify_csrf=_public_csrf_ok, limit=limit)


def _draft_review_lookup(token: object) -> dict | None:
    """A live ``draft_review`` link's view, or None. Writes nothing."""
    from istota.webui import secret_links

    link = secret_links.peek(_config.db_path, token)
    if link is None or link.intent != "draft_review":
        return None
    return _draft_link_view(link)


def _draft_review_payload(view: dict) -> dict:
    """The held draft as the page shows it. Raw values: the page renders text nodes."""
    keys = ("from", "to", "cc", "bcc", "subject", "hold_reason", "html", "body", "text", "urls",
            "urls_complete", "attachments", "digest")
    return {key: view[key] for key in keys}


@public_router.get("/draft-review")
async def draft_review_view(request: Request):
    """The held draft a ``draft_review`` link names, for the review page. Writes nothing.

    ``dead`` (404) for an unknown, expired, used or superseded link, an account
    changed since issue, or a draft gone, unreadable or another user's, so a
    guess learns nothing; ``other_account`` (403) for a session of another
    user; ``resolved`` for a draft no longer pending; else ``pending``.
    """
    token = request.query_params.get("token", "")
    try:
        view = await asyncio.to_thread(_draft_review_lookup, token)
    except Exception as exc:
        logger.warning("secret_link lookup failed: %s", type(exc).__name__)
        view = None
    if view is None:
        return await _public_view_answer(request, "dead", 404)
    if (await _secret_link_signed_in_as(request)) not in (None, view["link"].user_id):
        return await _public_view_answer(request, "other_account", 403)
    if not view["pending"]:
        return await _public_view_answer(request, "resolved")
    return await _public_view_answer(
        request, "pending", draft=_draft_review_payload(view), expires=view["expires"])


@public_router.post("/draft-review")
async def draft_review_answer(request: Request):
    """Send or discard the draft a ``draft_review`` link names: ``{token, action, digest}``.

    The origin, the CSRF token and the JSON body are `_read_public_json`'s.
    The spend, the checks before it and the release are `_answer_draft_link`
    and `_draft_review_release`, so an answer is one state, never exception text.
    """
    from istota.webui import secret_links

    try:
        body = await _read_public_json(request, _DRAFT_REVIEW_FIELDS)
    except public_api.Refusal as refusal:
        return _public_answer(refusal.state, refusal.status)
    token, action, digest = body["token"], body["action"], body["digest"]
    if action not in ("send", "discard"):
        return _public_answer("invalid_request", 400)
    try:
        link = await asyncio.to_thread(secret_links.peek, _config.db_path, token)
    except Exception as exc:
        logger.warning("secret_link lookup failed: %s", type(exc).__name__)
        link = None
    if link is None or link.intent != "draft_review":
        return _public_answer("dead", 404)
    if (await _secret_link_signed_in_as(request)) not in (None, link.user_id):
        return _public_answer("other_account", 403)
    return await _draft_review_release(link, token, action, digest)


@public_router.get("/secret-link")
async def secret_link_lookup(request: Request):
    """Which page a secret link's address shows: ``live`` with its ``intent``, else ``dead`` (404).

    Writes nothing. Only the intents the signed-out page renders are named;
    each has its own view, which makes every other check.
    """
    link = await asyncio.to_thread(_peek_secret_link, request.query_params.get("token", ""))
    if link is None or link.intent not in _SECRET_LINK_PAGE_INTENTS:
        return await _public_view_answer(request, "dead", 404)
    return await _public_view_answer(request, "live", intent=link.intent)


def _credential_link_payload(view: dict) -> dict:
    keys = ("name", "hosts", "existing", "asks_username", "username_set", "display_name")
    return {key: view[key] for key in keys}


@public_router.get("/credential-link")
async def credential_link_view(request: Request):
    """What a ``credential`` link's page shows. Writes nothing.

    ``dead`` (400) for an unknown, expired, used or cancelled link, another
    intent, or an account changed since issue, so a guess learns nothing;
    ``other_account`` (403) for a session of another user; else ``pending``
    with the credential, the expiry in the user's zone and the link's caution,
    the fixed line a link not asked for cleanly carries in its message too.
    """
    token = request.query_params.get("token", "")
    try:
        view = await asyncio.to_thread(_secret_link_view, token)
    except Exception as exc:
        logger.warning("secret_link lookup failed: %s", type(exc).__name__)
        view = None
    if view is None:
        return await _public_view_answer(request, "dead", 400)
    if (await _secret_link_signed_in_as(request)) not in (None, view["link"].user_id):
        return await _public_view_answer(request, "other_account", 403)
    return await _public_view_answer(
        request, "pending", credential=_credential_link_payload(view), expires=view["expires"],
        caution=view["caution"])


@public_router.post("/credential-link")
async def credential_link_answer(request: Request):
    """Save or cancel through a ``credential`` link: ``{token, action, value, username}``.

    The origin, the CSRF token and the JSON body are `_read_public_json`'s, at
    `_SECRET_FORM_BODY_LIMIT`, since the body carries a credential value. The
    store is `_store_secret_link`. A refused value answers ``retry`` with the
    field it concerns, the store's fixed sentence for it (which never holds the
    value) and the tries left; every other answer is a state alone.
    """
    from istota.credentials import names as secrets_vault
    from istota.webui import secret_links

    try:
        body = await _read_public_json(request, _CREDENTIAL_LINK_FIELDS, limit=_SECRET_FORM_BODY_LIMIT)
    except public_api.Refusal as refusal:
        return _public_answer(refusal.state, refusal.status)
    token, action = body["token"], body["action"]
    if action not in ("save", "cancel"):
        return _public_answer("invalid_request", 400)
    link = await asyncio.to_thread(_peek_secret_link, token)
    if link is None or link.intent != "credential":
        return _public_answer("dead", 400)
    if (await _secret_link_signed_in_as(request)) not in (None, link.user_id):
        return _public_answer("other_account", 403)
    try:
        outcome = await asyncio.to_thread(_store_secret_link, token, action, body["value"], body["username"])
    except _SecretLinkRace:
        return _public_answer("dead", 400)
    except Exception as exc:
        # The type only: an exception's text could carry what was being stored.
        logger.error("secret_link id=%s: store failed: %s", link.id, type(exc).__name__)
        return _public_answer("error", 500)
    result = outcome["result"]
    label = secrets_vault._label(link.params["name"])
    if result in ("invalid", "refused"):
        if result == "refused":
            logger.info("secret_link id=%s name=%s: refused, the account changed since issue", link.id, label)
        return _public_answer("dead", 400)
    if result == "cancelled":
        logger.info("secret_link id=%s name=%s: cancelled", link.id, label)
        await asyncio.to_thread(_secret_link_notice, link, "cancelled")
        return _public_answer("cancelled")
    if result == "closed":
        logger.info("secret_link id=%s name=%s: closed after %s failures", link.id, label, outcome["failures"])
        await asyncio.to_thread(_secret_link_notice, link, "closed")
        return _public_answer("closed", 400)
    if result == "retry":
        logger.info("secret_link id=%s name=%s: refused field=%s", link.id, label, outcome["field"] or "-")
        field = outcome["field"] if outcome["field"] in _SECRET_FIELD_LABELS else None
        return _public_answer(
            "retry", 400, field=field, message=_secret_link_error_text(outcome["field"], outcome["message"]),
            tries_left=secret_links.MAX_FAILURES - outcome["failures"])
    logger.info("secret_link id=%s name=%s: stored (%s)", link.id, label,
                "created" if outcome["created"] else "updated")
    await asyncio.to_thread(_secret_link_notice, link, "stored")
    return _public_answer("stored")


# Email sign-in by code (ISSUE-574). The browser that asks holds a secret in its
# signed session, and the emailed code redeems only together with it. A link
# opened in whatever app reads the mail, iOS's browser rather than the istota
# app's web view for one, could never complete a sign-in begun somewhere else.
_SIGN_IN_SESSION_KEY = "sign_in"


def _pending_sign_in(request: Request) -> dict | None:
    value = request.session.get(_SIGN_IN_SESSION_KEY)
    if isinstance(value, dict) and isinstance(value.get("secret"), str):
        return value
    return None


async def _sign_in_code_form(request: Request, error: str = "", status_code: int = 200) -> HTMLResponse:
    body = f'<p class="form-error">{escape(error)}</p>' if error else ""
    body += (
        '<p class="tagline">If this address can sign in, a 6-digit code is on its way. '
        'Enter it here, in this window.</p>'
        '<form method="post" action="/istota/auth/sign-in-code">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "sign-in-code"))}">'
        '<div class="form-field"><label for="sign-in-code">Code</label>'
        '<input id="sign-in-code" class="code-input" type="text" name="code" inputmode="numeric" '
        'autocomplete="one-time-code" maxlength="9" required autofocus></div>'
        '<button class="btn btn-primary" type="submit">Sign in</button></form>'
        '<a class="recovery" href="/istota/login">Use a different address or send a new code</a>'
    )
    return await _auth_form(request, "Check your email", body, status_code)


def _send_sign_in_code(config, request_id: str):
    # BackgroundTask runs this after the response, so the identity lookup and
    # the mail cannot be timed from the page.
    try:
        issued = web_auth.issue_sign_in_code_if_allowed(
            config.db_path, web_auth.policy_from_config(config), request_id,
        )
        if issued is None:
            return
        code, identity = issued
        profile = user_profiles.get_profile(config.db_path, identity.user_id)
        if profile is None:
            return
        message = web_auth_mail.build_sign_in_code_email(
            config.bot_name, profile.display_name, code, config.web.auth_sign_in_code_ttl_minutes,
        )
        web_auth_mail.send_auth_email(config, identity.email, *message)
    except Exception:
        # Backend/SMTP exception text may contain the address or the code.
        logger.warning("Requested sign-in code could not be sent")


@auth_router.post("/auth/sign-in-code/request")
async def sign_in_code_request(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    if not _check_csrf(request, "sign-in-code-request", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Reload and try again.", 403)
    email = form.get("email", "")
    if not isinstance(email, str) or not email.strip() or len(email) > 320:
        return await _auth_error(request, "Sign-in failed", "Enter a valid email address.", 400)
    email = web_auth.normalize_email(email)
    policy = web_auth.policy_from_config(_config)
    # Address-blind: the same gate as a password attempt, before any database work.
    if not _admit_password_request(email, _client_ip(request), policy):
        return await _auth_error(request, "Too many attempts", "Wait a few minutes and try again.", 429)
    # One secret per browser, so a repeat request past the mail budget leaves
    # the code already sent working rather than stranding the user.
    previous = _pending_sign_in(request)
    secret = previous["secret"] if previous else secrets.token_urlsafe(32)
    try:
        request_id = await asyncio.to_thread(web_auth.start_sign_in, _config.db_path, policy, email, secret)
    except Exception:
        logger.warning("Sign-in request could not be recorded")
        return await _auth_error(request, "Sign-in is unavailable", "Try again in a moment.", 503)
    request.session[_SIGN_IN_SESSION_KEY] = {"secret": secret}
    response = await _sign_in_code_form(request)
    response.background = BackgroundTask(_send_sign_in_code, _config, request_id)
    return response


@auth_router.get("/auth/sign-in-code")
async def sign_in_code_page(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    if _pending_sign_in(request) is None:
        return RedirectResponse("/istota/login", status_code=302, headers=_AUTH_PAGE_HEADERS)
    return await _sign_in_code_form(request)


@auth_router.post("/auth/sign-in-code")
async def sign_in_code_submit(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    if not _check_csrf(request, "sign-in-code", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Reload and try again.", 403)
    pending = _pending_sign_in(request)
    code = form.get("code", "")
    status, result = "dead", None
    if pending is not None and isinstance(code, str):
        try:
            status, result = await asyncio.to_thread(
                web_auth.redeem_sign_in_code, _config.db_path, pending["secret"], code,
            )
        except Exception:
            logger.warning("Sign-in code redemption failed")
            return await _auth_error(request, "Sign-in is unavailable", "Try again in a moment.", 503)
    if status == "ok":
        response = await _start_email_session(request, result)
        if response is not None:
            return response
    elif status == "bad":
        return await _sign_in_code_form(request, "That code was not accepted. Check it and try again.", 400)
    request.session.pop(_SIGN_IN_SESSION_KEY, None)
    return await _auth_error(request, 
        "This code has expired",
        "It may have been used, replaced by a newer one, or mistyped too many times. Request a new code.", 400,
    )


# Local login codes (the Mac app). `istota web login-code` mints one inside the
# VM and the app opens /istota/auth/local#<code>: the fragment never reaches a
# server log, and the page drops it from history before posting it here.
_LOCAL_LOGIN_SCRIPT = (
    'const form = document.getElementById("local-login");'
    'const code = decodeURIComponent(location.hash.slice(1));'
    'history.replaceState(null, "", location.pathname);'
    'if (code) { form.elements.code.value = code; form.submit(); }'
)


# The page stays on screen through the POST, the redirect and the web UI's first
# paint, so with a code to post it never draws the card: the Mac app's window
# goes from its own "Signing in…" to this one to the web UI.
_LOCAL_LOGIN_HANDOFF = (
    '<style>html.handoff main,html.handoff footer{display:none}'
    'html.handoff body{display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}'
    'html.handoff body::before{content:"Signing in\\2026";color:var(--text-muted)}</style>'
    '<script>if(location.hash.length>1)document.documentElement.classList.add("handoff")</script>'
)


@auth_router.get("/auth/local")
async def local_login_page(request: Request):
    if not _config.web.has_method("local_code"):
        raise HTTPException(status_code=404)
    body = (
        '<form method="post" action="/istota/auth/local" id="local-login">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "local-login"))}">'
        '<div class="form-field"><label for="local-code">Login code</label>'
        '<input id="local-code" type="text" name="code" autocomplete="off" spellcheck="false" required></div>'
        '<button class="btn btn-primary" type="submit">Sign in</button></form>'
        f'<script>{_LOCAL_LOGIN_SCRIPT}</script>'
    )
    return await _auth_form(request, "Signing in on this Mac", body, head=_LOCAL_LOGIN_HANDOFF)


@auth_router.post("/auth/local")
async def local_login_submit(request: Request):
    if not _config.web.has_method("local_code"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    if not _check_csrf(request, "local-login", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Open Istota from the app again.", 403)
    try:
        result = await asyncio.to_thread(web_auth.consume_local_login, _config.db_path, form.get("code"))
    except Exception:
        logger.warning("Local login code redemption failed")
        return await _auth_error(request, "Sign-in is unavailable", "Try again in a moment.", 503)
    response = await _start_email_session(request, result, "local_code") if result is not None else None
    return response or await _auth_error(request, 
        "This login code has expired",
        "A login code works once, for a minute. Open Istota from the app again.", 400,
    )


_mail_link_pending: set[tuple[str, str]] = set()
_mail_link_lock = threading.Lock()


def _send_requested_auth_link(config, email: str, pending_key: tuple[str, str]):
    # BackgroundTask runs this synchronous function through anyio's threadpool.
    # Its finally also runs if the HTTP request is cancelled during delivery.
    try:
        from istota.webui.origin import external_origin

        host, scheme = external_origin(config)
        issued = web_auth.issue_mail_link_if_allowed(
            config.db_path, web_auth.policy_from_config(config), email, "reset",
        )
        if issued is None:
            return
        token, identity = issued
        profile = user_profiles.get_profile(config.db_path, identity.user_id)
        if profile is None:
            return
        link = f"{scheme}://{host}/istota/auth/set-password?token={token}"
        message = web_auth_mail.build_reset_email(
            config.bot_name, profile.display_name, link, config.web.auth_reset_ttl_hours,
        )
        web_auth_mail.send_auth_email(config, identity.email, *message)
    except Exception:
        # Backend/SMTP exception text may contain the address or the token.
        logger.warning("Requested auth email could not be sent")
    finally:
        with _mail_link_lock:
            _mail_link_pending.discard(pending_key)


@auth_router.get("/auth/reset")
async def reset_page(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    body = (
        '<form method="post" action="/istota/auth/reset">'
        f'<input type="hidden" name="csrf_token" value="{escape(_csrf_token(request, "reset"))}">'
        '<label for="reset-email">Email</label>'
        '<input id="reset-email" type="email" name="email" autocomplete="email" required>'
        '<button class="btn" type="submit">Send password reset link</button></form>'
    )
    return await _auth_form(request, "Reset your password", body)


@auth_router.post("/auth/reset")
async def reset_submit(request: Request):
    if not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    form, refused = await _read_auth_form(request)
    if refused is not None:
        return refused
    if not _check_csrf(request, "reset", form.get("csrf_token")):
        return await _auth_error(request, "This form expired", "Reload and try again.", 403)
    response = await _auth_form(request, 
        "Check your email",
        '<p class="tagline">If this address can sign in, an email with a link will arrive shortly.</p>'
        '<a class="btn" href="/istota/login">Back to sign in</a>',
    )
    email = form.get("email", "")
    if isinstance(email, str) and len(email) <= 320:
        email = web_auth.normalize_email(email)
        key = (str(_config.db_path), email)
        # Reserve after the final await, so cancellation during rendering cannot
        # leave a marker for a background task that was never handed off.
        with _mail_link_lock:
            if key not in _mail_link_pending:
                _mail_link_pending.add(key)
                response.background = BackgroundTask(_send_requested_auth_link, _config, email, key)
    return response


# Where a completed OAuth round trip may land, keyed rather than stored as a
# URL. The key rides in the signed session cookie, so a user can only ever set it
# for themselves — but it still becomes a `Location` header, and "only the victim
# can poison their own redirect" is the argument that ends in a phishing hop off
# somebody's login flow. A fixed table cannot be talked into an absolute URL, a
# protocol-relative one, or a traversal.
_POST_LOGIN_TARGETS = {
    "settings": "/istota/settings/connections",
    # `/login?next=notes-new`, from the web editor whose session ran out; its
    # draft is in the browser and comes back with the page.
    "notes-new": "/istota/notes/new/",
}
_DEFAULT_POST_LOGIN_TARGET = "/istota/"

# The session key carrying that choice across the provider hop.
_POST_LOGIN_KEY = "post_login_redirect"


def _post_login_target(key: object) -> str:
    """Resolve a post-login landing page from an allowlisted key."""
    if isinstance(key, str):
        return _POST_LOGIN_TARGETS.get(key, _DEFAULT_POST_LOGIN_TARGET)
    return _DEFAULT_POST_LOGIN_TARGET


@auth_router.get("/reconnect")
async def reconnect(request: Request):
    """Re-run the OAuth authorize flow for an already signed-in user.

    The stored Nextcloud pair and the web session have independent lifetimes and
    nothing connects them: the session is a signed cookie Starlette re-issues on
    every response, while the pair is a row two paths can delete at any moment.
    So the credential can be dead for weeks behind a healthy session, and until
    this route the only remedy was a full logout/login cycle the user had to work
    out for themselves — the settings card said so in words (ISSUE-333, item 1).

    Nothing here mints, stores or deletes anything: the callback already does all
    of that for whoever authenticates, and it stores under the identity the
    provider returns rather than the one in the session, so a user who signs in
    as somebody else gets that account rather than a pair filed under the wrong
    name. The only thing this adds is the landing page at the far end.
    """
    if not _config.web.has_method("nextcloud"):
        raise HTTPException(status_code=404)
    if _oauth is None or not hasattr(_oauth, "nextcloud"):
        return Response("Auth not configured", status_code=500)
    # An action on an existing account. An anonymous caller has no connection to
    # re-establish and belongs on the login page.
    try:
        await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/login", status_code=302)
    request.session.pop(_MOBILE_LOGIN_KEY, None)
    request.session[_POST_LOGIN_KEY] = "settings"
    return await _oauth.nextcloud.authorize_redirect(request, _nc_redirect_uri(request))


@auth_router.get("/callback")
async def callback(request: Request):
    if not _config.web.has_method("nextcloud"):
        raise HTTPException(status_code=404)
    if _oauth is None or not hasattr(_oauth, "nextcloud"):
        return Response("Auth not configured", status_code=500)

    _bot_name = _config.bot_name if _config else "Istota"

    async def _login_error(status: int, headline: str, detail: str) -> HTMLResponse:
        # `async` so the mark's one indexed read stays off the event loop, the
        # same way the login page resolves it. The card is the login card, so
        # the two must not diverge on what they render at the top.
        mark = await asyncio.get_running_loop().run_in_executor(
            _login_mark_executor, _login_page_mark,
        )
        return HTMLResponse(
            _render_login_error_page(
                _bot_name, headline, detail, mark, sheet=_in_app_sheet(request),
            ),
            status_code=status, headers=_AUTH_PAGE_HEADERS,
        )

    # A failure here is not a server fault and must not surface as a bare 500.
    # The common causes are all recoverable by starting again: the session
    # cookie carrying the OAuth ``state`` was cleared or never sent, a stale or
    # bookmarked callback URL was opened, or the authorize hop happened in a
    # different cookie jar than the callback (an embedded WebView handing off
    # to the system browser does exactly this).
    try:
        token = await _oauth.nextcloud.authorize_access_token(request)
    except MismatchingStateError:
        logger.warning(
            "OAuth2 callback state mismatch — session cookie missing or stale "
            "(client=%s)", request.client.host if request.client else "?",
        )
        return await _login_error(
            400,
            "Sign-in could not be completed",
            "This sign-in link has expired, or your browser did not send the "
            "cookie that started it. Please sign in again.",
        )
    except OAuthError as e:
        # The provider declined — a cancelled consent, a revoked client.
        logger.warning("OAuth2 callback rejected by provider: %s", e)
        return await _login_error(
            400,
            "Sign-in was declined",
            "The identity provider did not authorise this sign-in.",
        )
    except Exception:
        # Token-endpoint unreachable or misbehaving. Distinct from the above:
        # retrying may work, but nothing the user did caused it.
        logger.exception("OAuth2 token exchange failed")
        return await _login_error(
            502,
            "Sign-in is temporarily unavailable",
            "Could not reach the identity provider. Please try again shortly.",
        )

    # NC's built-in OAuth2 returns the resource owner's username inline in
    # the token response (`user_id`), so we don't need a second HTTP round-trip.
    # The token is dropped after we extract user_id — the OCS userinfo path
    # is kept as a fallback for older NC versions or custom auth backends
    # that don't include `user_id`.
    username = token.get("user_id") or ""
    display_name = ""
    if not username:
        try:
            data = await _nc_oauth2_userinfo(token)
        except Exception as e:
            logger.warning("OAuth2 userinfo fetch failed: %s", e)
            return Response("identity verification failed", status_code=502)
        username = data.get("id") or data.get("user_id") or ""
        display_name = data.get("displayname") or data.get("display-name") or ""
    if not display_name:
        display_name = username

    if _config is not None:
        # Unthrottled: a user added since load must not be refused here just
        # because another request checked within the last second.
        await asyncio.to_thread(refresh_user_profiles_if_changed, _config)
        username = _config.resolve_user_id(username) or username
    if not username or (_config and _config.users and username not in _config.users):
        return Response("Access denied: user not configured", status_code=403)

    try:
        identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, username)
        epoch = identity.credential_epoch if identity else await asyncio.to_thread(
            web_auth.get_retired_epoch, _config.db_path, username,
        )
    except Exception:
        logger.warning("OAuth session credential lookup failed", exc_info=True)
        return await _login_error(403, "Sign-in failed", "Sign-in could not be completed.")
    if identity and identity.disabled:
        return await _login_error(403, "Sign-in failed", "Sign-in could not be completed.")

    # Phase 6: auto-seed the user_profiles row on first login.
    # Idempotent — existing rows are not overwritten on subsequent logins.
    # The TOML UserConfig is passed as ``seed_from`` so the row carries the
    # full operator-supplied profile (emails, channels, …) the
    # moment it's created, even if the scheduler's startup migration hasn't
    # run yet (web service may boot first). The ``created`` signal gates
    # the NC display_name refresh to first-login only — any subsequent
    # web-UI edit to display_name is preserved across logins.
    if _config and _config.db_path and Path(_config.db_path).exists():
        try:
            from istota import user_profiles as _up  # noqa: PLC0415

            uc = _config.get_user(username) if _config else None
            seeded, created = _up.ensure_profile_with_status(
                _config.db_path, username,
                display_name=display_name or username,
                seed_from=uc,
            )
            if (
                created
                and display_name
                and seeded.display_name == username
                and display_name != username
            ):
                _up.update_profile(_config.db_path, username, display_name=display_name)
        except ValueError:
            logger.warning("user_profile auto-seed refused user=%s", username)
            return await _login_error(403, "Sign-in failed", "Sign-in could not be completed.")
        except Exception as e:  # noqa: BLE001
            logger.warning("user_profile auto-seed failed user=%s: %s", username, e)

    # Retain the user-scoped OAuth pair when the operator opted in
    # ([web] token_storage = "encrypted" + ISTOTA_WEB_TOKEN_KEY provisioned).
    # Every successful login overwrites the stored pair, so a dead refresh
    # token self-heals here. Best-effort: a storage failure must not break
    # login (the feature degrades to today's behaviour).
    if _config and _config.db_path:
        try:
            from istota.webui import tokens as _wt  # noqa: PLC0415

            if _wt.feature_enabled(_config) and token.get("refresh_token"):
                _wt.store_tokens(
                    _config.db_path,
                    username,
                    token.get("access_token", ""),
                    token["refresh_token"],
                    token.get("expires_in", 3600),
                )
        except Exception as e:  # noqa: BLE001
            logger.warning("web token persistence failed user=%s: %s", username, e)

    # Read before the clear, resolve through the allowlist, and consume it: a
    # marker left in place would send every later login of this session to
    # settings.
    landing = await _mobile_login_target(request) or _landing_after_login(request)
    _start_session(request, username, display_name, "nextcloud", epoch)
    return RedirectResponse(url=landing, status_code=302, headers=_AUTH_PAGE_HEADERS)


@auth_router.get("/logout")
async def logout(request: Request):
    user = request.session.get("user")
    session_id = request.session.get("session_id")
    if isinstance(user, dict) and isinstance(session_id, str) and session_id:
        await asyncio.to_thread(_push_session_delete, user.get("username"), session_id)
    request.session.clear()
    return RedirectResponse(url="/istota/login", status_code=302)


# ============================================================================
# Google OAuth routes (auth_router only — API routes added after api_router definition)
# ============================================================================


@auth_router.get("/google/connect")
async def google_connect(request: Request):
    """Initiate Google OAuth flow. User must be logged in."""
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/login", status_code=302)
    if not _oauth or not hasattr(_oauth, "google"):
        return Response("Google Workspace not configured", status_code=500)
    requested = _google_requested_scopes(user["username"])
    if not requested:
        # An empty scope string would send the user to a consent screen that
        # grants nothing. Say why instead.
        logger.info(
            "Google connect declined for user %s: nothing selected within the "
            "instance scope ceiling", user["username"],
        )
        return RedirectResponse(url="/istota/settings/connections?google=no_scopes", status_code=302)
    return await _google_authorize(request, requested)


class _GoogleLinkRefused(Exception):
    """The bound link's account changed during the provider round trip."""


@auth_router.get("/google/callback")
async def google_callback(request: Request):
    """Handle Google OAuth callback — store tokens in DB.

    Two ways in: a logged-in session, as before, or a session a
    ``google_connect`` secret link bound to its user (`_google_link_submit`),
    which needs no login. A logged-in session decides the user when there is
    one. A link-bound callback ends on the link's card, never a raw error.
    """
    binding = _pop_google_link_binding(request)
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        user = None
    if user is None and binding is None:
        return RedirectResponse(url="/istota/login", status_code=302)
    user_id = user["username"] if user is not None else binding["user_id"]
    via_link = binding is not None and binding["user_id"] == user_id

    async def failed() -> Response:
        if user is None:
            return await _google_not_connected(request)
        return RedirectResponse(url="/istota/settings/connections?google=error", status_code=302)

    if not _oauth or not hasattr(_oauth, "google"):
        if user is None:
            return await _google_unavailable(request)
        return Response("Google Workspace not configured", status_code=500)
    try:
        token = await _oauth.google.authorize_access_token(request)
    except Exception as e:
        if user is None:
            # The provider's text can quote the request; the type is enough here.
            logger.error("Google OAuth callback failed for a link: %s", type(e).__name__)
        else:
            logger.error("Google OAuth callback failed: %s", e)
        return await failed()

    access_token = token.get("access_token", "")
    refresh_token = token.get("refresh_token", "")
    expires_in = token.get("expires_in", 3600)
    scopes = token.get("scope", "")

    if not access_token or not refresh_token:
        logger.error("Google OAuth: missing tokens (access=%s, refresh=%s)",
                      bool(access_token), bool(refresh_token))
        return await failed()

    import json
    from istota.credentials import google_scopes
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=expires_in)).isoformat()
    granted = scopes.split() if isinstance(scopes, str) else [str(s) for s in scopes or ()]
    # ISSUE-1207: the scope list rides in the browser's redirect to Google, so a
    # grant can come back wider than this server offers. Store only what the
    # ceiling covers, and record what the access token in hand really carries so
    # its first use refreshes it down to that.
    clamped = google_scopes.within_ceiling(granted, _config.google_workspace.scopes)
    scopes_json = json.dumps(clamped)
    access_scopes = json.dumps(granted) if clamped != granted else None
    if access_scopes is not None:
        logger.warning(
            "Google granted user %s %d scope(s) outside the instance ceiling; "
            "stored without them", user_id, len(granted) - len(clamped),
        )

    from istota import db
    from istota.notifications.resolvers import connected_service
    from istota.webui import secret_links
    link = None
    try:
        with db.get_db(_config.db_path) as conn:
            # Revocation can occur during the provider round trip. Serialize
            # the final check and write with credential mutations.
            conn.execute("BEGIN IMMEDIATE")
            if user is not None:
                _require_api_auth(request)
            if via_link:
                link = _bound_google_link(conn, binding)
                # With no login the bound link is the only authority, so it must still hold.
                if user is None and (link is None
                                     or _secret_link_account_refusal(conn, user_id, vault=False)):
                    raise _GoogleLinkRefused()
            # Before the upsert, whose own commit then carries both writes.
            if link is not None and not secret_links.finish_consent(conn, link.id):
                raise _GoogleLinkRefused()
            connected_service.resolve_for_service(conn, user_id, "google", by="reconnect")
            db.upsert_google_token(
                conn, user_id, access_token, refresh_token, expiry, scopes_json,
                access_scopes=access_scopes,
            )
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/login", status_code=302)
    except _GoogleLinkRefused:
        logger.info("secret_link id=%s google_connect: refused at the callback", binding["link_id"])
        return await failed()
    except Exception as exc:
        if link is None:
            raise
        logger.error("secret_link id=%s google_connect: the token could not be stored: %s",
                     link.id, type(exc).__name__)
        return await failed()
    if link is not None:
        logger.info("secret_link id=%s google_connect: Google account connected for user %s",
                    link.id, user_id)
        await asyncio.to_thread(_secret_link_notice, link, "connected")
        return RedirectResponse(url=_GOOGLE_CONNECTED_PATH, status_code=302)
    logger.info("Google account connected for user %s", user_id)
    return RedirectResponse(url="/istota/settings/connections?google=connected", status_code=302)


@auth_router.get("/google/connected")
async def google_connected(request: Request):
    """Where a link-started Google connection ends. Static: it says nothing about who."""
    return await _secret_link_page(
        request, "Google connected", "You can close this page and go back to the chat.", 200,
        icon=_CIRCLE_CHECK_ICON,
    )


# ============================================================================
# API routes
# ============================================================================

api_router = APIRouter(prefix="/istota/api")


@api_router.get("/search")
async def search_all(
    request: Request,
    q: str = Query(default="", max_length=200),
    sources: str | None = None,
    limit: int = Query(default=5, ge=1, le=25),
    offset: int = Query(default=0, ge=0, le=500),
):
    from istota.search.core import run_search

    user = _require_api_auth(request)
    selected = [source.strip() for source in sources.split(",")] if sources is not None else None
    return await run_search(_config, user["username"], q, sources=selected, limit=limit, offset=offset)


def _user_has_feeds(username: str) -> bool:
    """True if the feeds module is enabled for the user (default-on)."""
    if not _config:
        return False
    return _config.is_module_enabled(username, "feeds")


def _user_has_money(username: str) -> bool:
    """True if the money module is enabled for the user (default-on)."""
    if not _config:
        return False
    return _config.is_module_enabled(username, "money")


def _user_has_location(username: str) -> bool:
    """True if the location module is enabled for the user (default-on)."""
    if not _config:
        return False
    if not _config.location.enabled:
        return False
    return _config.is_module_enabled(username, "location")


def _user_has_health(username: str) -> bool:
    """True if the health module is enabled for the user (default-on)."""
    if not _config:
        return False
    return _config.is_module_enabled(username, "health")


def _user_has_briefings(username: str) -> bool:
    """True if the briefings module is enabled for the user (default-on)."""
    if not _config:
        return False
    return _config.is_module_enabled(username, "briefings")


def _has_google_token(username: str) -> bool:
    """Check if a user has connected their Google account."""
    if not _config:
        return False
    try:
        from istota import db
        with db.get_db(_config.db_path) as conn:
            return db.has_google_token(conn, username)
    except Exception:
        return False


def _google_granted_scopes(username: str) -> tuple[list[str] | None, bool]:
    """Scopes Google granted this user (None if never connected), and whether
    Google has since refused the stored refresh token.

    Decryption-free (``db.get_google_scopes``): the display must survive a
    rotated ``ISTOTA_SECRET_KEY`` on a row that is still present.

    Deliberately **not** wrapped in a swallow, unlike ``_has_google_token``.
    ``None`` here means "no row", and the caller turns that into "Not
    connected" — so folding a transient DB failure into the same value would
    invite the user to redo a consent flow they do not need. A read failure
    is a 500 the card reports as a failure to load, which is what happened.
    """
    if not _config:
        return None, False
    from istota import db
    with db.get_db(_config.db_path) as conn:
        scopes = db.get_google_scopes(conn, username)
        return scopes, db.google_token_state(conn, username) == "refused"


def _google_scope_selection(username: str) -> dict[str, str]:
    """The user's stored per-service selection ({} when they never chose)."""
    if not _config:
        return {}
    from istota.credentials import google_tokens
    return google_tokens.scope_selection(_config, username)


def _google_requested_scopes(username: str) -> list[str]:
    """What a connect for this user would ask Google for, ceiling-clamped."""
    if not _config:
        return []
    from istota.credentials import google_tokens
    return google_tokens.requested_scopes(_config, username)


def _get_location_config(username: str) -> tuple[str, str, str] | None:
    """Resolve (per-user location.db path, user_id, timezone), or None.

    Per-user split: ``db_path`` now points at
    ``{workspace}/location/data/location.db`` rather than the framework
    ``istota.db``. Callers that also need the framework-side geocode
    cache open a second connection to ``_config.db_path``.
    """
    if not _config or not _config.location.enabled:
        return None
    uc = _config.get_user(username)
    if not uc:
        return None
    from istota import location as _location  # noqa: PLC0415
    try:
        loc_ctx = _location.resolve_for_user(username, _config)
    except _location.UserNotFoundError:
        return None
    # Lazy init so /location/* endpoints work even before a ping arrives.
    _location.init_db(loc_ctx.db_path)
    # Live DB timezone so a just-saved web-UI change is reflected (ISSUE-099).
    return str(loc_ctx.db_path), username, _config.resolve_user_timezone(username)


def _resolve_tz(client_tz: str, fallback: str) -> str:
    """Accept a client-supplied IANA timezone only if zoneinfo validates it."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not client_tz:
        return fallback
    try:
        ZoneInfo(client_tz)
        return client_tz
    except (ZoneInfoNotFoundError, ValueError):
        return fallback


@api_router.get("/setup/state")
async def setup_state():
    """The first-run setup page's question, answered by an app that is set up.

    The page is in this bundle too; asked here, it says so and offers Sign in.
    No session is needed, and no other setup route exists in this app: the
    setup server (`webui/setup_app.py`) is a separate process.
    """
    return {"phase": "configured"}


def _user_show_nav_unread_badges(username: str) -> bool:
    """Read the current account preference, falling back to config before seeding."""
    from istota import user_profiles

    if _config is None:
        return False
    profile = user_profiles.get_profile(_config.db_path, username)
    preferences = profile if profile is not None else _config.users.get(username)
    return bool(getattr(preferences, "show_nav_unread_badges", False))


@api_router.get("/nav/unread")
async def api_nav_unread(user: dict = Depends(_require_api_auth)):
    from istota.webui.nav_unread import get_nav_unread_counts

    username = user["username"]
    enabled = await asyncio.to_thread(_user_show_nav_unread_badges, username)
    counts = {"chat": None, "briefings": None, "feeds": None}
    if enabled:
        counts = await asyncio.to_thread(get_nav_unread_counts, _config, username)
    return JSONResponse({"enabled": enabled, **counts}, headers={"Cache-Control": "no-store"})


@api_router.get("/mobile/session")
def mobile_session(request: Request):
    try:
        user = _require_api_auth(request)
        credential = _session_auth(request)
        # Local mode bypasses ordinary cookie auth; a handoff receipt still
        # needs its approved account to be enabled and configured.
        with _db.get_db(_config.db_path) as conn:
            mobile_auth._validate_credential(conn, _config, user["username"],
                                             credential["method"], credential["epoch"])
        request_id = request.session.get("mobile_handoff_id")
        if (not mobile_auth._valid_proof(request_id) or not request.session.get("session_id")
                or request.session.get("user", {}).get("username") != user["username"]
                or request.session.get("auth") != credential):
            raise _UnauthorizedException()
    except (_UnauthorizedException, mobile_auth.HandoffError, sqlite3.Error):
        return JSONResponse({"error": "unauthorized"}, status_code=401, headers=_AUTH_PAGE_HEADERS)
    return JSONResponse({"request_id": request_id, "user_id": user["username"]}, headers=_AUTH_PAGE_HEADERS)


# QR sign-in codes, minted and watched by a signed-in browser. The route's own
# answers, refusals included, are `no-store`. A POST or DELETE with no live
# session is answered by `_ApiBodyAuthGuard` before it gets here.
_PAIRING_HEADERS = {"Cache-Control": "no-store"}
_PAIRING_ID = re.compile(r"[1-9][0-9]{0,17}")


def _pairing_refusal(status: int, error: str) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status, headers=_PAIRING_HEADERS)


def _pairing_write_credential(request: Request) -> dict:
    _verify_origin(request)
    return _session_auth(request)


@api_router.post("/mobile/pairings")
async def mobile_pairing_create(request: Request, user: dict = Depends(_require_api_auth)):
    """Mint a five-minute code for this session's credential. No body is read."""
    try:
        credential = await asyncio.to_thread(_pairing_write_credential, request)
    except _UnauthorizedException:
        return _pairing_refusal(401, "unauthorized")
    except _ForbiddenException:
        return _pairing_refusal(403, "forbidden")
    try:
        server = mobile_auth.pairing_server(_config)
    except ValueError:
        return _pairing_refusal(503, "pairing_unavailable")
    try:
        pairing = await asyncio.to_thread(
            mobile_auth.create_pairing, _config, user_id=user["username"],
            method=credential["method"], epoch=credential["epoch"],
        )
    except mobile_auth.HandoffError as exc:
        if str(exc) == "throttled":
            return _pairing_refusal(429, "too_many_codes")
        return _pairing_refusal(401, "unauthorized")
    except sqlite3.Error:
        return _pairing_refusal(503, "unavailable")
    return JSONResponse({
        "id": pairing.id, "payload": mobile_auth.pairing_payload(server, pairing.code),
        "server": server, "expires_in": mobile_auth.PAIRING_TTL_SECONDS,
    }, status_code=201, headers=_PAIRING_HEADERS)


@api_router.get("/mobile/pairings/{pairing_id}")
async def mobile_pairing_get(request: Request, pairing_id: str):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return _pairing_refusal(401, "unauthorized")
    if not _PAIRING_ID.fullmatch(pairing_id):
        return _pairing_refusal(404, "not_found")
    try:
        status = await asyncio.to_thread(mobile_auth.pairing_status, _config.db_path,
                                         user["username"], int(pairing_id))
    except mobile_auth.HandoffError:
        return _pairing_refusal(404, "not_found")
    except sqlite3.Error:
        return _pairing_refusal(503, "unavailable")
    return JSONResponse({"status": status}, headers=_PAIRING_HEADERS)


@api_router.delete("/mobile/pairings/{pairing_id}")
async def mobile_pairing_cancel(request: Request, pairing_id: str, user: dict = Depends(_require_api_auth)):
    """204 whether or not a live code was cancelled: the code expires anyway."""
    try:
        await asyncio.to_thread(_pairing_write_credential, request)
    except _UnauthorizedException:
        return _pairing_refusal(401, "unauthorized")
    except _ForbiddenException:
        return _pairing_refusal(403, "forbidden")
    if not _PAIRING_ID.fullmatch(pairing_id):
        return _pairing_refusal(404, "not_found")
    try:
        await asyncio.to_thread(mobile_auth.cancel_pairing, _config.db_path, user["username"], int(pairing_id))
    except sqlite3.Error:
        return _pairing_refusal(503, "unavailable")
    return Response(status_code=204, headers=_PAIRING_HEADERS)


@api_router.get("/me")
async def api_me(request: Request, user: dict = Depends(_require_api_auth)):
    method = "none" if _no_auth_mode() else request.session["auth"]["method"]
    identity = getattr(request.state, "web_auth_identity", None)
    username = user["username"]
    show_nav_unread_badges = await asyncio.to_thread(_user_show_nav_unread_badges, username)
    is_admin = _user_is_web_admin(username)
    features: dict = {
        "chat": True,  # web chat is always-on
        "feeds": False,
        "location": False,
        "money": False,
        "health": False,
        "briefings": False,
        "google_workspace": False,
        "google_workspace_enabled": False,
        "workspace": False,
        "files": False,
        "groups": is_admin,
        "admin": is_admin,
        "sharing": False,
        "sharing_ocm": False,
        "assignments": False,
    }
    if _config:
        from istota.webui.assignment_routes import can_use as _can_use_assignments

        features["assignments"] = await asyncio.to_thread(_can_use_assignments, _config, username)
        # Calendar feeds have no switch of their own; the card needs the database.
        features["sharing"] = bool(_config.db_path)
        features["sharing_ocm"] = bool(_config.db_path) and bool(_config.sharing.ocm.enabled)
        features["feeds"] = _user_has_feeds(username)
        features["location"] = _user_has_location(username)
        features["money"] = _user_has_money(username)
        features["health"] = _user_has_health(username)
        features["briefings"] = _user_has_briefings(username)
        features["google_workspace_enabled"] = _config.google_workspace.enabled
        features["workspace"] = _config.has_workspace
        if not is_admin:
            from istota import db

            def _has_groups():
                with db.get_db(_config.db_path) as conn:
                    return bool(db.list_user_groups(conn, username))

            features["groups"] = await asyncio.to_thread(_has_groups)
        receiving = features["sharing_ocm"] and bool(_config.site.hostname)
        if not features["workspace"] and _config.db_path:
            from istota import db
            from istota.workspace.places import list_places

            def _connections():
                with db.get_db(_config.db_path) as conn:
                    return {p.kind for p in list_places(_config, conn, username)}

            kinds = await asyncio.to_thread(_connections)
            features["workspace"] = "drive" in kinds
            # The Files page also holds the index of shares from other servers
            # (#849), which needs no workspace: the bell sends a waiting offer there.
            features["files"] = features["workspace"] or receiving or "share" in kinds
        else:
            features["files"] = features["workspace"] or receiving
        if _config.google_workspace.enabled:
            features["google_workspace"] = _has_google_token(username)
    # Nextcloud user-token status: null when the feature is off (ephemeral /
    # keyless), {connected: false} when on but nothing stored (user hasn't
    # logged in since enablement, or disconnected), {connected: true,
    # expires_at} when a pair is held. Drives the settings card.
    nextcloud_token = None
    if _config:
        from istota.webui import tokens as _wt  # noqa: PLC0415
        if _wt.feature_enabled(_config):
            nextcloud_token = (
                _wt.token_status(_config.db_path, username)
                or {"connected": False, "expires_at": None}
            )
    # Ways to reach the bot outside the web UI. Surfaced so the dashboard can
    # tell the user their actual plus-address rather than a generic "you can
    # email me"; null/false when the surface isn't deployed.
    contact = {"email": None, "talk": False}
    if _config:
        from istota.mail.support import per_user_address  # noqa: PLC0415
        contact["email"] = per_user_address(_config, username)
        contact["talk"] = bool(_config.talk.enabled and _config.nextcloud.url)
    return {
        "username": username,
        "display_name": user.get("display_name", username),
        "bot_name": _config.bot_name if _config else "Istota",
        "show_nav_unread_badges": show_nav_unread_badges,
        "is_admin": is_admin,
        "features": features,
        "contact": contact,
        "nextcloud_token": nextcloud_token,
        "auth": {"method": method, "email": identity.email if identity else None,
                 **_password_capability(method, identity)},
        # Content hashes for the two identities the client always renders, so
        # it can build an immutable URL for each without a round trip. A third
        # party's hash deliberately does not travel here or per message: the
        # client asks `/avatars/user/{id}` with no version and pays one
        # conditional request per author per session, which is cheaper than a
        # field on every row of the byte-budgeted room-event stream.
        "avatars": _avatar_hashes(username),
    }


# A Nextcloud session holds the same identity row, and the password it may
# hold signs in by email; changing it revokes that session too (one epoch).
_PASSWORD_SESSION_METHODS = ("email", "nextcloud")


def _password_capability(method: str, identity) -> dict:
    """Whether Settings may change this account's password, or only send a link to set one."""
    usable = bool(_config and _config.web.has_method("email") and method in _PASSWORD_SESSION_METHODS
                  and identity and not identity.disabled)
    return {"can_change_password": usable and bool(identity.password_hash),
            "can_set_password": usable and not identity.password_hash}


@api_router.post("/account/password")
async def api_account_password(request: Request):
    if not _config or not _config.web.has_method("email"):
        raise HTTPException(status_code=404)
    _require_api_auth(request)
    _verify_origin(request)
    if request.session["auth"]["method"] not in _PASSWORD_SESSION_METHODS:
        raise HTTPException(status_code=403, detail="Sign in by email or Nextcloud to change your password.")
    identity = request.state.web_auth_identity
    if identity is None:
        raise HTTPException(status_code=403, detail="This account has no email login.")
    if not identity.password_hash:
        raise HTTPException(status_code=400, detail="Use a password reset link to set your first password.")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid password request.")
    if (not isinstance(payload, dict)
            or not isinstance(payload.get("current_password"), str)
            or not isinstance(payload.get("new_password"), str)):
        raise HTTPException(status_code=400, detail="Both passwords are required.")
    policy = web_auth.policy_from_config(_config)
    error = web_auth.password_policy_error(
        payload["new_password"], policy, email=identity.email, user_id=identity.user_id,
    )
    if error:
        raise HTTPException(status_code=400, detail=error)
    started = time.monotonic()
    ip = _client_ip(request)
    changed = False
    if _admit_password_request(identity.email, ip, policy):
        try:
            changed = await _run_password_work(
                web_auth.change_password, _config.db_path, policy, identity,
                payload["current_password"], payload["new_password"], ip=ip,
            )
        except Exception:
            logger.warning("Account password update failed")
            raise HTTPException(status_code=503, detail="Password could not be changed. Try again later.")
    if not changed:
        await asyncio.sleep(max(0, _LOGIN_FAILURE_SECONDS - (time.monotonic() - started)))
        raise HTTPException(status_code=400, detail="Current password was not accepted. Try again later.")
    request.session.clear()
    return {"signed_out": True}


# ---- Admin email identities ----


def _admin_identity_view(identity):
    if identity is None:
        return None
    return {"email": identity.email, "disabled": identity.disabled,
            "last_login_at": _iso_utc(identity.last_login_at)}


@api_router.get("/admin/users")
async def admin_users(_: dict = Depends(_require_admin)):
    from istota.user_profiles import list_profiles
    config = _config
    profiles = await asyncio.to_thread(list_profiles, config.db_path)
    identities = {i.user_id: i for i in await asyncio.to_thread(web_auth.list_identities, config.db_path)}
    users, orphans = [], []
    for user_id in sorted(profiles.keys() | identities.keys()):
        profile = profiles.get(user_id)
        identity = identities.get(user_id)
        row = {"user_id": user_id, "display_name": profile.display_name if profile else user_id,
               "identity": _admin_identity_view(identity), "is_admin": config.is_named_admin(user_id),
               "state": "nextcloud_only" if identity is None else "password_set" if identity.password_hash else "passwordless"}
        (users if profile else orphans).append(row)
    return {"users": users, "orphans": orphans, "email_enabled": config.web.has_method("email")}


async def _admin_auth_write(function, *args, **kwargs):
    try:
        return await asyncio.to_thread(function, *args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.warning("Admin identity update failed")
        raise HTTPException(status_code=503, detail="Identity could not be updated. Try again later.")


async def _admin_send_auth_link(config, user_id: str, purpose: str):
    if not config.web.has_method("email"):
        raise HTTPException(status_code=400, detail="Email sign-in is not enabled.")
    from istota.user_profiles import get_profile
    from istota.webui.origin import external_origin
    try:
        host, scheme = external_origin(config)
    except ValueError:
        raise HTTPException(status_code=500, detail="site.hostname must be configured before sending login links.")

    def send():
        identity = web_auth.get_identity(config.db_path, user_id)
        profile = get_profile(config.db_path, user_id)
        if identity is None:
            raise ValueError("No email identity for this user")
        if identity.disabled or profile is None:
            raise ValueError("An enabled identity and a live profile are required to send a link")
        policy = web_auth.policy_from_config(config)
        ttl = {"enrol": policy.enrol_ttl_seconds, "reset": policy.reset_ttl_seconds}[purpose]
        token = web_auth.issue_token(config.db_path, user_id, purpose, ttl, expected_identity=identity)
        link = f"{scheme}://{host}/istota/auth/set-password?token={token}"
        builder = {"enrol": web_auth_mail.build_enrol_email, "reset": web_auth_mail.build_reset_email}[purpose]
        message = builder(config.bot_name, profile.display_name, link, ttl // 3600)
        try:
            return web_auth_mail.send_auth_email(config, identity.email, *message)
        except Exception:
            return False

    sent = await _admin_auth_write(send)
    if not sent:
        logger.warning("Admin auth mail could not be sent user=%s purpose=%s", user_id, purpose)
        raise HTTPException(status_code=502, detail="The invitation or reset link could not be sent. The identity is saved; try sending again.")
    return {"sent": True}


@api_router.post("/admin/users")
async def admin_create_user(request: Request, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    config = _config
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid user request.")
    if (not isinstance(payload, dict) or not isinstance(payload.get("user_id"), str)
            or not isinstance(payload.get("email"), str) or not isinstance(payload.get("display_name", ""), str)):
        raise HTTPException(status_code=400, detail="User ID and email are required.")
    email = web_auth.normalize_email(payload["email"])
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    if not config.web.has_method("email"):
        raise HTTPException(status_code=400, detail="Email sign-in is not enabled.")
    canonical = config.resolve_user_id(payload["user_id"])
    if canonical is not None and canonical != payload["user_id"]:
        raise HTTPException(status_code=400, detail=f"User ID differs only in case from {canonical!r}")
    identity = await _admin_auth_write(
        web_auth.upsert_identity, config.db_path, payload["user_id"], email,
        create_profile=True, display_name=payload.get("display_name", ""), reject_case_collision=True,
        reject_address_holders=True,
    )
    return await _admin_send_auth_link(config, identity.user_id, "enrol")


@api_router.post("/admin/users/{user_id}/invite")
async def admin_user_invite(user_id: str, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    return await _admin_send_auth_link(_config, user_id, "enrol")


@api_router.post("/admin/users/{user_id}/reset")
async def admin_user_reset(user_id: str, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    return await _admin_send_auth_link(_config, user_id, "reset")


@api_router.post("/admin/users/{user_id}/disable")
async def admin_user_disable(user_id: str, request: Request, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="A disabled boolean is required.")
    if not isinstance(payload, dict) or not isinstance(payload.get("disabled"), bool):
        raise HTTPException(status_code=400, detail="A disabled boolean is required.")
    await _admin_auth_write(web_auth.set_disabled, _config.db_path, user_id, payload["disabled"],
                            protected_admins=set(_config.admin_users))
    return {"updated": True}


@api_router.post("/admin/users/{user_id}/logout-all")
async def admin_user_logout_all(user_id: str, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    await _admin_auth_write(web_auth.bump_epoch, _config.db_path, user_id)
    return {"updated": True}


@api_router.delete("/admin/users/{user_id}")
async def admin_user_remove(user_id: str, _: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin)):
    await _admin_auth_write(web_auth.delete_identity, _config.db_path, user_id,
                            protected_admins=set(_config.admin_users))
    return {"removed": True}


# ---- Admin user settings editor ----
#
# One user's profile, WhatsApp binding and login email, for the admin modal.
# Which fields an admin may write is `user_profiles.ADMIN_EDITABLE_FIELDS`; the
# validation is `coerce_profile_field`, shared with the self PUT. The WhatsApp
# number and the login email are not profile columns and are handled beside it.

_ADMIN_WHATSAPP_FIELD = user_profiles.WHATSAPP_NUMBER_FIELD
_ADMIN_PATCH_FIELDS = (*user_profiles.ADMIN_EDITABLE_FIELDS, _ADMIN_WHATSAPP_FIELD)
_CONFLICT_KINDS = {"email_addresses": "email", "sms_phone_number": "sms",
                   _ADMIN_WHATSAPP_FIELD: "whatsapp"}


class _FieldRefusal(Exception):
    """A refusal naming the fields to mark, raised in the write thread.

    Answered in the managed refusal's shape — `error`, `fields`, and `detail`
    as a top-level string — so the client reads one shape for every 4xx that
    points at a field.
    """

    def __init__(self, status: int, error: str, fields: list[str], detail: str):
        super().__init__(error)
        self.status, self.error, self.fields, self.detail = status, error, fields, detail

    def response(self) -> JSONResponse:
        return JSONResponse(
            {"error": self.error, "fields": self.fields, "detail": self.detail},
            status_code=self.status,
        )


def _whatsapp_view(binding) -> dict:
    """The binding as the modal shows it: the number in full, the identity masked."""
    identity = (binding.jid or binding.bsuid) if binding else ""
    if binding is None or not (binding.bootstrap_phone_number or identity):
        status = "unbound"
    elif binding.opted_out_at:
        status = "opted_out"
    elif identity:
        status = "enrolled"
    else:
        status = "awaiting_first_message"
    return {
        "number": binding.bootstrap_phone_number if binding else "",
        "status": status,
        "identity": user_profiles.mask_whatsapp_identifier(identity) if identity else None,
        # The stamp asserts nothing on a row with no identity (`WhatsAppBinding`).
        "provider": binding.provider if identity else None,
        "last_seen_at": _iso_utc(binding.last_seen_at) if binding else None,
    }


def _admin_user_options(config) -> dict:
    from istota.mail.outbound_policy import VALID_POLICIES
    from istota.rooms.scopes import CORRESPONDENT_DEFAULT_SCOPES, scope_names
    from istota.skills._loader import load_skill_index

    try:
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
    except Exception:
        logger.warning("admin user editor: skill index unavailable", exc_info=True)
        index = {}
    not_a_choice = {*user_profiles.CORRESPONDENT_REFUSED_SCOPES, *CORRESPONDENT_DEFAULT_SCOPES}
    return {
        "modules": _visible_modules(config),
        "skills": sorted(index),
        "correspondent_scopes": [
            "web", *(name for name in scope_names(index) if name not in not_a_choice),
        ],
        "correspondent_default_scopes": sorted(CORRESPONDENT_DEFAULT_SCOPES),
        "outbound_approval": ["", *VALID_POLICIES],
        "outbound_approval_floor": config.email.outbound_approval_floor,
        "email_enabled": config.email.enabled,
        "email_login_enabled": config.web.has_method("email"),
        "sms_enabled": config.sms.enabled,
        "whatsapp_enabled": config.whatsapp.enabled,
    }


def _admin_user_detail(conn, config, user_id: str) -> dict | None:
    """The GET body without `options`, read on ``conn``; None without a profile row."""
    profile = user_profiles.get_profile(config.db_path, user_id, conn=conn)
    if profile is None:
        return None
    identity = web_auth._get_identity(conn, user_id)
    identity_view = _admin_identity_view(identity)
    if identity_view is not None:
        identity_view["state"] = "password_set" if identity.password_hash else "passwordless"
    return {
        "user_id": user_id,
        "is_admin": config.is_named_admin(user_id),
        "identity": identity_view,
        "profile": {field: getattr(profile, field) for field in user_profiles.ADMIN_EDITABLE_FIELDS},
        "channels": {"log_channel": profile.log_channel, "alerts_channel": profile.alerts_channel},
        "whatsapp": _whatsapp_view(_db.get_whatsapp_binding(conn, user_id)),
        "managed": sorted(user_profiles.managed_fields(conn, user_id)),
    }


def _with_options(config, detail: dict) -> dict:
    detail["options"] = _admin_user_options(config)
    # The user's own skill set, as their Text messages card reads it, so the two
    # editors offer the same names.
    detail["options"]["weak_turn_options"] = _weak_turn_options(config, detail["user_id"])
    return detail


def _read_admin_user(config, user_id: str) -> dict | None:
    with _db.get_db(config.db_path) as conn:
        detail = _admin_user_detail(conn, config, user_id)
    return None if detail is None else _with_options(config, detail)


def _admin_display_name(admin: dict) -> str:
    return admin.get("display_name") or admin["username"]


def _admin_conflict(admin_id: str, user_id: str, field: str, message: str) -> _FieldRefusal:
    # Neither the holder nor the value is logged: the response names the holder
    # to the admin, and the log is read more widely than that.
    logger.info("admin_user_conflict admin=%s user=%s kind=%s",
                admin_id, user_id, _CONFLICT_KINDS[field])
    return _FieldRefusal(409, "identity_conflict", [field], message)


def _check_admin_conflicts(conn, admin_id: str, user_id: str, updates: dict,
                           whatsapp: str | None) -> None:
    """Refuse a value another user holds, naming the holder. One call per kind:
    an SMS and a WhatsApp number may be the same string and must not share a key."""
    checks = (
        ("email_addresses", {"email_addresses": updates.get("email_addresses")}),
        ("sms_phone_number", {"sms": updates.get("sms_phone_number") or None}),
        (_ADMIN_WHATSAPP_FIELD, {"whatsapp": whatsapp or None}),
    )
    for field, kwargs in checks:
        conflicts = user_profiles.find_identity_conflicts(conn, user_id, **kwargs)
        if conflicts:
            holder = conflicts[sorted(conflicts)[0]]
            raise _admin_conflict(admin_id, user_id, field, f"Already assigned to {holder}.")


def _write_admin_profile(config, admin: dict, user_id: str, updates: dict) -> tuple[dict, list[str]]:
    """The PATCH's checks and write, in one `BEGIN IMMEDIATE` transaction.

    Returns the GET body and the fields whose value changed. A refusal raises,
    and every check runs before the first write, so a refused PATCH writes
    nothing. The notification row and its hand-off to the daemon commit with
    the change they report; the daemon sends the push (ISSUE-702).
    """
    from istota.notifications.resolvers import admin_profile_change
    from istota.notifications.store import hand_to_daemon

    admin_id = admin["username"]
    whatsapp = updates.pop(_ADMIN_WHATSAPP_FIELD, None)
    with _db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        stored = user_profiles.get_profile(config.db_path, user_id, conn=conn)
        if stored is None:
            raise HTTPException(status_code=404, detail="No profile for this user.")
        checked = dict(updates)
        if whatsapp is not None:
            checked[_ADMIN_WHATSAPP_FIELD] = whatsapp
        refused = user_profiles.refused_managed_fields(conn, user_id, checked)
        if refused:
            raise _FieldRefusal(409, "managed_by_provisioning", refused, MANAGED_FIELDS_DETAIL)

        binding = _db.get_whatsapp_binding(conn, user_id)
        stored_number = binding.bootstrap_phone_number if binding else ""
        # `""` on a row with no number (a BSUID-only enrollment) still clears it.
        whatsapp_changed = whatsapp is not None and (
            whatsapp != stored_number or (whatsapp == "" and binding is not None)
        )
        _check_admin_conflicts(conn, admin_id, user_id, updates,
                               whatsapp if whatsapp_changed else None)

        changed = [field for field, value in updates.items()
                   if not user_profiles._same_value(field, getattr(stored, field), value)]
        if updates:
            try:
                user_profiles.update_profile(config.db_path, user_id, conn=conn, **updates)
            except ValueError as exc:
                raise _admin_conflict(admin_id, user_id, "sms_phone_number", str(exc))
        if whatsapp_changed:
            # An unchanged number is never rewritten: `set_whatsapp_binding`
            # discards the latched identity on any change, so a resubmit would
            # reset an enrolled user.
            try:
                if whatsapp:
                    _db.set_whatsapp_binding(conn, user_id, bootstrap_phone_number=whatsapp)
                else:
                    _db.clear_whatsapp_binding(conn, user_id)
            except ValueError as exc:
                raise _admin_conflict(admin_id, user_id, _ADMIN_WHATSAPP_FIELD, str(exc))
            changed.append(_ADMIN_WHATSAPP_FIELD)

        contact = admin_profile_change.contact_fields(changed)
        if contact and user_id != admin_id:
            hand_to_daemon(conn, [admin_profile_change.write(
                conn, user_id, admin_name=_admin_display_name(admin), fields=contact,
            )])
        detail = _admin_user_detail(conn, config, user_id)
    return _with_options(config, detail), changed


@api_router.get("/admin/users/{user_id}")
async def admin_user_detail(user_id: str, _: dict = Depends(_require_admin)):
    detail = await asyncio.to_thread(_read_admin_user, _config, user_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="No profile for this user.")
    return detail


@api_router.patch("/admin/users/{user_id}")
async def admin_user_update(
    user_id: str, request: Request, admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
):
    """Partial, all-or-nothing update of the fields an admin may set."""
    config = _config
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid settings request.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    if "default_briefings" in payload:
        raise HTTPException(status_code=400, detail="default_briefings is migration input only; use All users delivery preferences")
    unknown = sorted(set(payload) - set(_ADMIN_PATCH_FIELDS))
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown field: {unknown[0]}")
    current = await asyncio.to_thread(user_profiles.get_profile, config.db_path, user_id)
    updates: dict[str, object] = {}
    for field, value in payload.items():
        try:
            if field == _ADMIN_WHATSAPP_FIELD:
                # Not `null`: only `""` clears, since clearing discards the
                # enrollment, the window and the opt-out.
                if not isinstance(value, str):
                    raise ValueError(f"{field} must be a string; send \"\" to clear")
                updates[field] = user_profiles.normalize_whatsapp_phone_number(
                    value.strip(), allow_empty=True,
                )
            else:
                # No room-bearing field is admin-editable, so the target's
                # room membership is never consulted here.
                updates[field] = coerce_profile_field(
                    field, value, user_id, getattr(current, field, None),
                )
        except ValueError as exc:
            return _FieldRefusal(400, "invalid_field", [field], str(exc)).response()
    try:
        detail, changed = await asyncio.to_thread(
            _write_admin_profile, config, admin, user_id, dict(updates),
        )
    except _FieldRefusal as refusal:
        if refusal.error == "managed_by_provisioning":
            logger.info("admin_user_update admin=%s user=%s fields=%s managed_refused=%s",
                        admin["username"], user_id, sorted(updates), refusal.fields)
        return refusal.response()
    logger.info("admin_user_update admin=%s user=%s fields=%s managed_refused=[]",
                admin["username"], user_id, sorted(changed))
    return detail


def _reset_admin_whatsapp(config, user_id: str) -> dict:
    with _db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if user_profiles.get_profile(config.db_path, user_id, conn=conn) is None:
            raise HTTPException(status_code=404, detail="No profile for this user.")
        try:
            _db.reset_whatsapp_identity(conn, user_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        detail = _admin_user_detail(conn, config, user_id)
    return _with_options(config, detail)


@api_router.post("/admin/users/{user_id}/whatsapp/reset")
async def admin_user_whatsapp_reset(
    user_id: str, admin: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """Keep the number; forget the latched identity, the window and the opt-out."""
    detail = await asyncio.to_thread(_reset_admin_whatsapp, _config, user_id)
    logger.info("admin_user_update admin=%s user=%s fields=%s managed_refused=[]",
                admin["username"], user_id, ["whatsapp_identity"])
    return detail


def _write_admin_identity(
    config, admin: dict, user_id: str, email: str, add_to_addresses: bool,
) -> tuple[dict, str, str | None, list[str]]:
    """Attach or change the login email, in one transaction with the address append.

    Returns the GET body; ``attached``, ``changed`` or ``unchanged``; why an
    asked-for append was skipped (``managed``), or None; and the contact
    fields that changed.
    """
    from istota.notifications.resolvers import admin_profile_change
    from istota.notifications.store import hand_to_daemon

    skipped = None
    with _db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        profile = user_profiles.get_profile(config.db_path, user_id, conn=conn)
        if profile is None:
            raise HTTPException(status_code=404, detail="No profile for this user.")
        previous = web_auth._get_identity(conn, user_id)
        try:
            identity = web_auth.upsert_identity(
                config.db_path, user_id, email, reject_case_collision=True,
                reject_address_holders=True, conn=conn,
            )
        except ValueError as exc:
            if "already" in str(exc):
                logger.info("admin_user_conflict admin=%s user=%s kind=email",
                            admin["username"], user_id)
            raise HTTPException(status_code=400, detail=str(exc))
        if previous is None:
            outcome = "attached"
        elif previous.email != identity.email:
            outcome = "changed"
        else:
            outcome = "unchanged"
        fields = [] if outcome == "unchanged" else ["login_email"]
        listed = {web_auth.normalize_email(a) for a in profile.email_addresses}
        if add_to_addresses and identity.email not in listed:
            if "email_addresses" in user_profiles.managed_fields(conn, user_id):
                skipped = "managed"
            else:
                user_profiles.update_profile(
                    config.db_path, user_id, conn=conn,
                    email_addresses=[*profile.email_addresses, identity.email],
                )
                fields.append("email_addresses")
        if fields and user_id != admin["username"]:
            hand_to_daemon(conn, [admin_profile_change.write(
                conn, user_id, admin_name=_admin_display_name(admin), fields=fields,
            )])
        detail = _admin_user_detail(conn, config, user_id)
    return _with_options(config, detail), outcome, skipped, fields


@api_router.put("/admin/users/{user_id}/identity")
async def admin_user_set_identity(
    user_id: str, request: Request, admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
):
    """Attach or change the login email. A change signs the user out everywhere
    and voids their outstanding links; `upsert_identity` does both."""
    config = _config
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid identity request.")
    if (not isinstance(payload, dict) or not isinstance(payload.get("email"), str)
            or not isinstance(payload.get("invite", False), bool)
            or not isinstance(payload.get("add_to_addresses", False), bool)):
        raise HTTPException(status_code=400, detail="An email is required.")
    if not config.web.has_method("email"):
        raise HTTPException(status_code=400, detail="Email sign-in is not enabled.")
    email = web_auth.normalize_email(payload["email"])
    if not re.fullmatch(r"[^\s@]+@[^\s@]+", email):
        raise HTTPException(status_code=400, detail="Enter a valid email address.")
    try:
        detail, outcome, skipped, fields = await asyncio.to_thread(
            _write_admin_identity, config, admin, user_id, email,
            payload.get("add_to_addresses", False),
        )
    except HTTPException:
        raise
    except Exception:
        logger.warning("Admin identity update failed")
        raise HTTPException(status_code=503, detail="Identity could not be updated. Try again later.")
    invite = "skipped"
    try:
        if payload.get("invite", False):
            invite = "failed"
            # A send failure is the existing 502, "the identity is saved".
            await _admin_send_auth_link(config, user_id, "enrol")
            invite = "sent"
    finally:
        logger.info(
            "admin_user_update admin=%s user=%s fields=%s managed_refused=%s identity=%s invite=%s",
            admin["username"], user_id, sorted(fields),
            ["email_addresses"] if skipped else [], outcome, invite,
        )
    if skipped:
        detail["addresses_skipped"] = skipped
    return detail


# ---- Admin dashboard ----


def _iso_z(dt: datetime) -> str:
    """A bound in the format `task_usage.created_at` stores.

    Named apart from the space-separated `strftime` the `tasks` queries use, so
    a caller needing both has to choose between two named things rather than
    reuse one in the wrong place. Mixing them fails in *both* directions and neither raises: `' '` (0x20)
    sorts below `'T'` (0x54), so a space-separated bound against the ISO-Z
    column **over-includes** (a 24h window silently widens to ~36h), while an
    ISO-Z bound against the space-separated column **drops** every row on the
    boundary day. Both report a plausible number.
    """
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _gather_admin_stats() -> dict:
    """Aggregate read-only system stats for the admin dashboard.

    Single payload — every section is best-effort: a failure in one
    sub-aggregator is captured as an error string rather than failing the
    whole request.
    """
    from istota import db

    # Read the global once. `_reload_config` rebinds it wholesale on SIGHUP, and
    # the subscription section below takes the deployment's own config: whether
    # the poll is enabled at all, and which directory the shared cache file
    # lives in. A payload built against two configs is the hazard the doctor
    # route snapshots against for the same reason.
    config = _config
    db_path = config.db_path
    now = datetime.now(timezone.utc)

    payload: dict = {
        "system": _admin_system_section(RUNNING_VERSION, db_path),
        "users": [],
        "scheduler": {"jobs_total": 0, "jobs_active": 0, "jobs_paused": 0, "last_errors": []},
        "modules": {},
        "tasks": {},
        "usage": {},
        "storage": _admin_storage_section(db_path),
    }

    try:
        with db.get_db(db_path) as conn:
            payload["users"] = _admin_users_section(conn, now)
            payload["scheduler"] = _admin_scheduler_section(conn)
            payload["tasks"] = _admin_tasks_section(conn, now)
            # Best-effort like every other section: a failure here is an error
            # string in the payload, not a 500 on the whole dashboard.
            try:
                payload["usage"] = _admin_usage_section(conn, now)
            except Exception as usage_exc:
                logger.exception("admin usage section failed")
                payload["usage"] = {"error": str(usage_exc)}
            last_run, healthy = _admin_scheduler_health(conn, now)
            payload["system"]["last_scheduler_run"] = last_run
            payload["system"]["scheduler_healthy"] = healthy
    except Exception as exc:
        logger.exception("admin stats DB aggregation failed")
        payload["error"] = str(exc)

    payload["modules"] = _admin_modules_section()
    payload["chat"] = _admin_chat_section()
    payload["models"] = _admin_models_section()
    payload["brain_status"] = _admin_brain_status_section()
    # Best-effort like every other section, and with more reason than most: this
    # one can make a network request. A failure is an error string in the
    # payload, not a 500 on the whole dashboard. It is off the event loop only
    # because the endpoint dispatches `_gather_admin_stats` through
    # `asyncio.to_thread` — without that, a slow fetch would stall every other
    # request in the process. Note what that does *not* buy: the thread comes
    # from the loop's shared default executor, and `subscription_usage`'s
    # timeout is urllib's per-socket-operation one rather than a deadline on the
    # request, so a server dripping bytes holds a pool thread for longer than
    # the configured seconds.
    try:
        # Omitted entirely rather than sent as null when there is no card to
        # draw — Claude Code is not in play here, or the reading could not be
        # obtained. The frontend's `{#if stats.subscription}` is the only gate
        # it needs, and an absent key cannot be mistaken for a failed one.
        section = _admin_subscription_section(config, now)
        if section is not None:
            payload["subscription"] = section
    except Exception as exc:  # noqa: BLE001 — never fail the stats payload
        logger.exception("admin subscription section failed")
        payload["subscription"] = {"error": str(exc)}
    return payload


def _admin_chat_section() -> dict:
    """Web-chat surface gauges. `room_stream_connections` is the live count of
    open room-event streams (one per open /chat tab): the metric that decides
    whether the deferred shared per-user broker — one poller per user fanning
    out in-process instead of one per connection — is ever needed."""
    return {
        "room_stream_connections": _room_stream_conn_delta(0),
        "room_stream_poll_interval_ms": int(
            _chat_knob("room_stream_poll_interval_ms", 1000),
        ),
    }


def _admin_brain_status_section() -> dict:
    """Live brain posture for the admin dashboard (ISSUE-188).

    Distinct from :func:`_admin_models_section`, which reports the *configured*
    brain: this reads the scheduler's published availability state so the
    operator can see when the primary brain is down and the fallback is serving
    traffic. The local single-process launcher also sees its in-memory breaker.
    When either source is open, reports ``degraded: true`` with the configured
    fallback kind as ``active``; otherwise ``degraded: false`` on the primary.
    Best-effort: any failure returns an ``error`` string rather than aborting the
    whole stats payload.
    """
    if not _config:
        return {}

    try:
        from istota.brain._fallback import (
            effective_fallback_kind,
            primary_brain_unavailable,
        )

        brain_config = _config.brain
        primary_kind = brain_config.kind
        available, reason = primary_brain_unavailable(brain_config)
        from istota.brain_availability import read_unavailable

        persisted = read_unavailable(_config, primary_kind)
        if available and persisted is None:
            return {
                "degraded": False,
                "active": primary_kind,
                "primary": primary_kind,
            }
        # Breaker open. With a fallback configured the primary is skipped and
        # the fallback serves; with none, `active` is null and the primary keeps
        # being called (and keeps failing) — the pane renders that case as
        # "<primary> down · no fallback".
        return {
            "degraded": True,
            "primary": primary_kind,
            "active": effective_fallback_kind(brain_config),
            "reason": persisted["reason"] if persisted is not None else reason,
        }
    except Exception as exc:  # noqa: BLE001 — never fail the stats payload
        logger.exception("admin brain status section failed")
        return {"error": str(exc)}


def _claude_code_is_in_play(config) -> bool:
    """Whether this deployment can spend a Claude Code subscription at all.

    Not ``brain.kind == "claude_code"``. A deployment running ``kind =
    "native"`` with ``fallback = "claude_code"`` burns the plan on every
    failover — that is the motivating case for reporting the windows in the
    first place — so gating on the primary alone would hide a working reading
    on exactly the shape that most needs it. The fallback counts.

    Read defensively: a config predating either field behaves as "not in play",
    which errs toward hiding a card rather than drawing an empty one.
    """
    brain = getattr(config, "brain", None)
    if brain is None:
        return False
    for field in ("kind", "fallback"):
        try:
            if str(getattr(brain, field, "") or "").strip().lower() == "claude_code":
                return True
        except Exception:  # noqa: BLE001 — a stats section never raises on config shape
            continue
    return False


def _admin_subscription_section(config, now: datetime) -> dict | None:
    """Claude Code plan utilization for the admin dashboard.

    On a subscription deployment the Token usage card's cost column is
    deliberately blank — a plan-equivalent list price is not spend — so these
    rate-limit windows are the only budget there is, and the deployment
    otherwise learns it is out of plan headroom at the moment a task fails over.

    Everything here comes from ``subscription_usage.get_snapshot``, which holds
    the credential resolution, the fetch, the parse and the deployment-wide disk
    cache. This function renders; it knows nothing about the endpoint's shape.
    The doctor check reads the same snapshot, and the two agree on both words
    that matter: *available* means there are windows to draw, and *stale* means
    the numbers are real but came from an earlier fetch than the one that just
    failed. They part company on the *verdict*: doctor weighs the age against
    ``subscription_usage_stale_after_seconds`` to decide whether a stale reading
    is worth a status of its own, and that threshold is not on the wire — the
    card says how old the reading is and lets the operator judge, while `istota
    doctor` and the Health pane are where a status is reached.

    ``warn_percent`` and ``high_percent`` *are* on the wire, because the card
    tints each tile by them. The alternatives were both worse: literals in the
    TypeScript would ignore a configured threshold without saying so, and a
    second endpoint would let the tint and the number it tints come from two
    different reads. They are configuration rather than credentials, and the
    only person who sees this dashboard is the one who set them.

    ``available`` is ``True`` wherever the key is present at all, kept so the
    shape does not change under a client that still reads it. Disabled, no
    credential, a refused credential and a shape change all return ``None``
    below instead: there is no reading, so there is no card, and the operator
    learns the reason from ``runtime.subscription_usage``, which reports it as
    a SKIP rather than as a note that would be permanent on both server
    shapes.

    ``token_source`` is the resolver's branch name (``env`` / ``file`` /
    ``keychain``) and never the token. Nothing downstream would catch a leak:
    this credential is not in the config, so the redaction pass that covers
    configured secrets has never seen it.
    """
    from istota.usage import subscription as subscription_usage

    if not _claude_code_is_in_play(config):
        return None

    settings = getattr(getattr(config, "brain", None), "claude_code", None)

    # The payload's own clock, not a fresh reading of the wall clock: the
    # countdowns and the cache age have to be measured against the same moment
    # as every other timestamp on this dashboard.
    snapshot = subscription_usage.get_snapshot(config, now_ts=now.timestamp())

    # No windows, no card. This section used to emit `available: false` with a
    # reason so an operator who expected the reading learned why it was absent,
    # and that was right while a missing reading meant something was wrong. It
    # is not right now: the endpoint does not serve the long-lived setup-token
    # credential that both server shapes deploy, so on those deployments the
    # note was permanent and told the operator nothing they could act on. A
    # reading that cannot be obtained is reported by `runtime.subscription_usage`
    # as a SKIP, which is where a diagnostic belongs.
    if not snapshot.has_data:
        return None

    # Windows *and* an error is the stale-cache branch and the only way to be
    # stale — an old real reading, plus the failure that made it old. Doctor
    # renders the same pair off the same condition. A stale reading still draws
    # the card: an old real number outranks no card at all.
    stale = bool(snapshot.error) and snapshot.has_data
    error = snapshot.error

    return {
        # Always true where the key is present at all — kept so the shape does
        # not change under a client that still reads it.
        "available": True,
        "windows": [
            {
                "key": window.key,
                "label": window.label,
                # A window that reset since the reading has no current figure
                # (ISSUE-1244); null keeps an older client on its placeholder.
                "percent": None if window.reset_since_read else window.percent,
                "resets_at": _iso_utc(window.resets_at),
                "resets_in_seconds": window.resets_in_seconds,
                "severity": window.severity,
                "is_active": window.is_active,
                "reset_since_read": window.reset_since_read,
            }
            for window in snapshot.windows
        ],
        "spend": _admin_subscription_spend(snapshot.spend),
        "fetched_at": _iso_utc_from_epoch(snapshot.fetched_at),
        "stale": stale,
        "token_source": snapshot.token_source,
        "warn_percent": _subscription_threshold(
            settings, "subscription_usage_warn_percent", 80.0
        ),
        "high_percent": _subscription_threshold(
            settings, "subscription_usage_high_percent", 95.0
        ),
        "error": error,
    }


def _subscription_threshold(settings, field: str, default: float) -> float:
    """A percentage threshold for the card, or `default` for a non-number.

    Second line behind the loader, which clamps these to ``[0, 100]`` and
    corrects an inverted pair. A value arriving past the loader — a config built
    in code, an older TOML — must not reach the wire as a `null` the card would
    have to invent a literal for. ``bool`` is excluded explicitly: it is an
    ``int``, and ``True`` would tint every tile amber at 1%.

    Doctor's ``_setting_float`` is the same rule for the same fields, restated
    rather than imported — that module is imported from inside every
    ``load_config``, and the web app has no business dragging it in for four
    lines. **The same rule to the letter, including not clamping**, which is the
    part that is easy to get wrong here: a clamp looks like tightening and is
    the one edit that would make the two surfaces disagree. An unclamped ``150``
    reaching both means doctor never warns (its threshold is ``min(warn, high)``
    = 150) and the card never tints, which is one wrong answer rather than two
    different ones; clamped to 100 here, the card would paint a full window red
    while doctor still called it OK. The loader is where a nonsense threshold is
    corrected, and correcting it in one of two readers is worse than nowhere.
    """
    value = getattr(settings, field, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    as_float = float(value)
    if not math.isfinite(as_float):
        return default
    return as_float


def _admin_subscription_spend(spend) -> dict | None:
    """Pay-as-you-go credits, or ``None`` when the payload carried none.

    This is real money the account has committed, reported in minor units with
    an explicit currency — not a token count priced at list — so it does not
    contradict the rule that keeps a dollar figure off the Token usage card on a
    subscription deployment.
    """
    if spend is None:
        return None
    return {
        "enabled": spend.enabled,
        "used_minor": spend.used_minor,
        "limit_minor": spend.limit_minor,
        "currency": spend.currency,
        "exponent": spend.exponent,
        "percent": spend.percent,
    }


def _iso_utc_from_epoch(ts: float) -> str | None:
    """Epoch seconds as ISO 8601 UTC, or ``None`` when there is no such moment.

    A snapshot carrying no data has ``fetched_at = 0.0``, and rendering that as
    1970 would put a timestamp on a card that has nothing to timestamp. The
    guard is wider than that one case on purpose: this number comes back out of
    a JSON file on disk that two processes write, and ``fromtimestamp`` raises
    on a NaN, an infinity and anything past the year 9999. The magnitude arm is
    load-bearing rather than belt-and-braces — the module's coercer bounds an
    integer from that file but not a float, so ``1e300`` reaches here intact.
    ``bool`` is excluded because ``True`` is an ``int`` that would otherwise
    render as one second past the epoch.
    """
    try:
        if isinstance(ts, bool) or not ts or ts <= 0:
            return None
        return _iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc).isoformat())
    except (OverflowError, OSError, ValueError, TypeError):
        return None


def _admin_models_section() -> dict:
    """Configured model + brain-backend block for the admin dashboard.

    Shows the active brain kind, the effective default model/effort, and how the
    portable role aliases (``fast``/``general``/``smart``) resolve right now
    (reflecting any operator ``[models.aliases]`` overrides). ``endpoint`` /
    ``provider`` are only populated for the native brain, which talks to a
    configurable OpenAI-compatible endpoint. Best-effort: any failure returns an
    ``error`` string rather than aborting the whole stats payload.
    """
    if not _config:
        return {}

    from istota.brain import CANONICAL_ROLES, make_brain

    try:
        brain_config = _config.brain
        brain = make_brain(brain_config)

        # Effective default model: the *active brain's* own configured default
        # (may be an alias), resolved to a canonical id. It used to read the
        # top-level `model`, which was claude_code's own and which this card
        # therefore reported as the deployment's on a native deployment too
        # (ISSUE-418). Empty = the backend's own default.
        default_model = brain.effective_default_model()
        if not default_model:
            default_model = (
                "endpoint default" if brain_config.kind == "native" else "CLI default"
            )

        roles: list[dict] = []
        for role in CANONICAL_ROLES:
            resolved = brain.resolve_alias(role)
            target = resolved[0] if resolved and resolved[0] else None
            roles.append({"role": role, "resolved": target or "brain default"})

        section: dict = {
            "brain_kind": brain_config.kind,
            "default_model": default_model,
            "default_effort": brain.default_effort or None,
            "roles": roles,
        }

        if brain_config.kind == "native":
            from istota.brain import native_provider_spec
            spec = native_provider_spec(brain_config)
            section["endpoint"] = spec.base_url if spec is not None else ""
            # The provider id native sends to, legacy `base_url` installs
            # included, rather than the raw field, which those leave empty.
            section["provider"] = spec.id if spec is not None else brain_config.native.provider

        if brain_config.source_type_overrides:
            section["source_type_overrides"] = dict(brain_config.source_type_overrides)

        # The *effective* allowlist rather than the raw `[brain] room_selectable`
        # list: `room_selectable_kinds` drops a name `make_brain` cannot build,
        # and this pane says what the deployment does, not what was typed. The
        # dropped name is reported where an operator can act on it — a warning at
        # load, and `doctor`.
        from istota.brain import room_selectable_kinds
        selectable = sorted(room_selectable_kinds(brain_config))
        if selectable:
            section["room_selectable"] = selectable

        section["providers"] = _admin_provider_rows()
        return section
    except Exception as exc:  # noqa: BLE001 — never fail the stats payload
        logger.exception("admin models section failed")
        return {"error": str(exc)}


def _admin_provider_rows() -> list[dict]:
    """One row per configured provider for the Models card.

    Kind, the base URL's host (never the URL, which may carry a path or a
    query an operator would not publish), whether the daemon fetches its model
    list, when it last did and what the last fetch reported, how many current
    models the catalogue holds for it and how many of those `[models] enabled`
    admits. Reads the caches; never fetches and never touches a key.
    """
    from urllib.parse import urlparse

    from istota.brain._resolve import enabled_patterns, enabled_refs
    from istota.llm import discovery
    from istota.llm.catalog import current_catalogue
    from istota.llm.providers import build_providers

    _install_model_caches()
    catalogue = current_catalogue()
    enabled = set(enabled_refs(catalogue, enabled_patterns(_config)))
    cache_dir = discovery.config_cache_dir(_config)
    rows = []
    for spec in sorted(build_providers(_config).values(), key=lambda s: s.id):
        models = [m for m in catalogue.models(spec.id) if not m.deprecated]
        fetched_at, last_error = discovery.cache_state(cache_dir, spec.id)
        try:
            host = urlparse(spec.base_url or "").hostname or ""
        except ValueError:
            host = ""
        rows.append({
            "id": spec.id,
            "kind": spec.kind,
            "host": host,
            "discovers": discovery.wants_discovery(spec, _config),
            "discovered_at": (
                _iso_utc_from_epoch(fetched_at) if isinstance(fetched_at, (int, float)) else None
            ),
            "last_error": str(last_error) if last_error else None,
            "models": len(models),
            "enabled": sum(1 for m in models if m.ref in enabled),
        })
    return rows


def _admin_system_section(version: str, db_path: Path) -> dict:
    db_size = 0
    try:
        if db_path.exists():
            db_size = db_path.stat().st_size
    except OSError:
        db_size = 0
    return {
        "version": version,
        "uptime_seconds": int(time.time() - _WEB_START_TIME),
        "db_size_bytes": db_size,
        "python_version": platform.python_version(),
        "last_scheduler_run": None,
        "scheduler_healthy": False,
    }


def _admin_storage_section(db_path: Path) -> dict:
    db_size = 0
    try:
        if db_path.exists():
            db_size = db_path.stat().st_size
    except OSError:
        db_size = 0
    mount_healthy = False
    if _config:
        try:
            if _config.workspace_mount_path is not None:
                mount_healthy = os.path.ismount(_config.workspace_mount_path)
            elif _config.workspace_path is not None:
                mount_healthy = Path(_config.workspace_path).is_dir()
        except OSError:
            mount_healthy = False
    backups_count, last_backup = _db_backup_summary(_config)
    return {
        "db_size_bytes": db_size,
        "backups_count": backups_count,
        "last_backup": last_backup,
        # Whether a Nextcloud server is configured at all; the frontend hides
        # the row on an install with none.
        "nextcloud_configured": bool(_config and _config.nextcloud_enabled),
        "nextcloud_mount_healthy": mount_healthy,
        # Where the workspace lives, which also tells the local Mac VM from a
        # server: only the Mac installer writes host-folder.
        "mode": storage_mode(bool(_config and _config.storage_is_nextcloud)),
        # The bot's own Nextcloud account, so the bot-icon control can name the
        # picture it is *not* changing rather than implying the two are linked.
        # The app password the daemon holds cannot set an avatar there —
        # `POST /index.php/avatar` is a session-and-CSRF-guarded web route, not
        # OCS — so the divergence is permanent and worth stating.
        "nextcloud_username": (
            (_config.nextcloud.username or None)
            if (_config and _config.nextcloud_enabled) else None
        ),
    }


def _db_backup_summary(config) -> tuple[int, str | None]:
    """Dated snapshot count and last successful run (ISO Z), read through
    ``maintenance.db_backup``'s own destination and last-run record."""
    if config is None:
        return 0, None
    from istota.maintenance import db_backup

    count = db_backup.snapshot_count(config)
    last_run = db_backup.last_backup_time(config)
    if last_run <= 0:
        return count, None
    try:
        iso = datetime.fromtimestamp(last_run, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return count, None
    return count, iso


# The spellings here must be the ones writers actually store on ``tasks``:
# ``istota_file`` (tasks_file_poller), not the ``tasks_file`` this set carried
# until ISSUE-253 and which no writer has ever produced. Not the same list as
# ``executor._INTERACTIVE_SOURCE_TYPES`` / ``transport.routing``'s — those
# answer "can a reply be routed back to this surface", which ``cli`` and
# ``istota_file`` fail while still being a person doing something.
#
# Wider in one direction only, which a test now holds rather than a comment:
# routing's set is a *subset* of this one, since a surface a reply can be
# routed back to is a person by construction. ``sms`` and ``whatsapp`` were in
# routing's from the day each landed and in neither this set nor the hand-typed
# list in its own positive control, so both stayed missing for a month
# (ISSUE-499) — that control duplicates the list to catch a member no writer
# produces, and cannot catch one no author thought of.
_INTERACTIVE_SOURCES = frozenset(
    {"talk", "email", "istota_file", "cli", "web", "repl", "sms", "whatsapp"}
)
_AUTOMATED_SOURCES = frozenset({"scheduled", "briefing", "heartbeat", "subtask", "assignment"})


def _classify_source(source_type: str | None) -> str:
    """Classify a ``source_type`` as ``interactive``/``automated``.

    Applied to model tasks only: command and skill tasks (the module pollers
    among them) are counted as ``no_model`` whatever their source, by
    ``db.NO_MODEL_TASK_SQL``. Unknown / NULL source_types fall into
    ``automated`` so the headline split never silently undercounts —
    ``interactive_24h + automated_24h + no_model_24h`` always equals
    ``last_24h``. The risk of misclassifying a future interactive type is
    preferred to silent drift.
    """
    if source_type in _INTERACTIVE_SOURCES:
        return "interactive"
    return "automated"


def _admin_users_section(conn: sqlite3.Connection, now: datetime) -> list[dict]:
    """Per-user task counts, joined with config metadata.

    ``last_active`` reflects the user's most recent *interactive* task
    creation. Two exclusions, for the same reason: not ``updated_at`` (the
    latter bumps on background retries and would show "active 30s ago" for
    users who logged off hours earlier), and not the automated source types
    (a ``CRON.md`` job, a briefing or a module poller runs whether or not
    anyone is there, so counting one reports the scheduler's liveness rather
    than the user's). The placeholders are built from ``_INTERACTIVE_SOURCES``
    rather than a second hand-typed list, so this column and the 24h
    interactive/automated split on the same row cannot drift on what
    "interactive" means.

    A user whose only traffic is automated therefore has ``last_active =
    None``, while the all-sources total and its 30-day average stay
    all-sources — they measure volume, not presence, so a large total beside a
    blank last active is the honest reading.
    """
    cutoff_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_30d = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    # A SECOND pair, in the other format, and the distinct names are the point.
    # The queries above compare against `tasks.created_at`, which SQLite writes
    # as `2026-08-20 09:00:00`; the usage query below compares against
    # `task_usage.created_at`, which is ISO-Z. `' '` (0x20) sorts below `'T'`
    # (0x54), so reusing `cutoff_24h` for the usage query silently drops every
    # row before the first `'T'`-sorted value — no error, just a smaller number.
    cutoff_24h_iso = _iso_z(now - timedelta(hours=24))
    cutoff_30d_iso = _iso_z(now - timedelta(days=30))
    interactive = sorted(_INTERACTIVE_SOURCES)
    placeholders = ", ".join("?" * len(interactive))

    rows = conn.execute(
        f"""
        SELECT user_id,
               COUNT(*) AS total,
               SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS last_24h,
               SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS last_30d,
               MAX(CASE WHEN source_type IN ({placeholders})
                        THEN created_at END) AS last_active
        FROM tasks
        GROUP BY user_id
        """,
        (cutoff_24h, cutoff_30d, *interactive),
    ).fetchall()
    by_user = {r["user_id"]: r for r in rows}

    breakdown_rows = conn.execute(
        f"""
        SELECT user_id, source_type,
               COUNT(*) AS n,
               SUM(CASE WHEN {_db.NO_MODEL_TASK_SQL} THEN 1 ELSE 0 END) AS no_model,
               SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
               AVG(CASE WHEN status = 'completed'
                         AND started_at IS NOT NULL
                         AND completed_at IS NOT NULL
                        THEN (julianday(completed_at) - julianday(started_at)) * 86400
                   END) AS avg_sec
        FROM tasks t
        WHERE created_at >= ?
        GROUP BY user_id, source_type
        """,
        (cutoff_24h,),
    ).fetchall()
    breakdown: dict[str, dict[str, dict]] = {}
    for r in breakdown_rows:
        src = r["source_type"] or "unknown"
        entry = breakdown.setdefault(r["user_id"], {})
        entry[src] = {
            "count": int(r["n"]),
            "no_model": int(r["no_model"] or 0),
            "failed": int(r["failed"] or 0),
            "avg_duration_seconds": (
                round(float(r["avg_sec"]), 2) if r["avg_sec"] is not None else None
            ),
        }

    # Guarded on its own rather than riding the caller's: `_gather_admin_stats`
    # wraps Users, Scheduler and Tasks in one try, so before this stage a
    # failure here could only come from `tasks` — a table that always exists.
    # These queries read `task_usage`, which a web process upgraded ahead of its
    # database does not have (`get_db` does not run `init_db`), and one missing
    # table would take out three sections that have nothing to do with usage.
    try:
        usage_by_user = _admin_user_usage(conn, cutoff_24h_iso, cutoff_30d_iso)
        # Deliberately the space-separated bound: this one reads `tasks`.
        unmeasured_by_user = _admin_unmeasured_by_user(conn, cutoff_24h)
    except Exception:
        logger.exception("admin per-user usage failed; rendering task counts only")
        usage_by_user = {}
        unmeasured_by_user = {}

    out = []
    user_ids = set(_config.users.keys()) | set(by_user.keys()) if _config else set(by_user.keys())
    # Ownerless spend (the channel sleep-cycle pass, shared briefing blocks) is
    # recorded against a sentinel, which is not a person and must not appear in
    # a table of people. It stays in the fleet pane's per-origin split, where it
    # is legible as what it is.
    user_ids |= set(usage_by_user) - {SYSTEM_USER_ID}
    for user_id in sorted(user_ids):
        uc = _config.users.get(user_id) if _config else None
        row = by_user.get(user_id)
        total = int(row["total"]) if row else 0
        last_24h = int(row["last_24h"] or 0) if row else 0
        last_30d = int(row["last_30d"] or 0) if row else 0
        avg_per_day = round(last_30d / 30.0, 2) if last_30d else 0.0
        per_source = breakdown.get(user_id, {})
        interactive_24h = sum(
            v["count"] - v["no_model"] for s, v in per_source.items()
            if _classify_source(s) == "interactive"
        )
        automated_24h = sum(
            v["count"] - v["no_model"] for s, v in per_source.items()
            if _classify_source(s) == "automated"
        )
        no_model_24h = sum(v["no_model"] for v in per_source.values())
        failed_24h = sum(v["failed"] for v in per_source.values())
        out.append({
            "username": user_id,
            "display_name": uc.display_name if uc else user_id,
            "is_admin": _user_is_web_admin(user_id),
            "tasks_total": total,
            "tasks_last_24h": last_24h,
            "tasks_avg_per_day": avg_per_day,
            "tasks_by_source_24h": per_source,
            "tasks_interactive_24h": interactive_24h,
            "tasks_automated_24h": automated_24h,
            "tasks_no_model_24h": no_model_24h,
            "tasks_failed_24h": failed_24h,
            "last_active": _iso_utc(row["last_active"]) if row else None,
            # Usage joins the same row rather than a separate pane, so "how much
            # is this user costing" is answered where "how much is this user
            # running" already is. A user in config with no rows gets zeros and
            # None contexts through the same `.get` fallback as above.
            **(usage_by_user.get(user_id) or _empty_user_usage()),
            "usage_unmeasured_24h": unmeasured_by_user.get(user_id, 0),
        })
    return out


def _empty_user_usage() -> dict:
    """The shape a user with no usage rows gets.

    `None` for the context averages rather than 0, matching the column
    semantics: a zero would be a measurement.

    A factory rather than a module constant because the caller spreads it with
    `**`, which copies the top level only — every empty row would otherwise
    share one `usage_cost_24h` dict with every other and with the constant.
    Nothing mutates them today; the cost of not having to remember that is one
    function call per empty row.
    """
    return {
        "usage_tokens_24h": 0,
        "usage_tokens_30d": 0,
        "usage_cost_24h": {},
        "usage_cost_30d": {},
        "usage_by_origin_24h": {},
        "usage_avg_initial_context": None,
        "usage_avg_peak_context": None,
        "usage_cache_hit_rate_24h": 0.0,
        "usage_rows_24h": 0,
    }


def _admin_user_usage(
    conn: sqlite3.Connection, cutoff_24h_iso: str, cutoff_30d_iso: str
) -> dict[str, dict]:
    """Per-user token and cost usage, keyed by user id.

    Three things here are traps the surrounding code walks past.

    **Cost is a map keyed by basis, never a scalar.** One user's rows can span
    bases — an operator switching the CLI from a subscription to an API key
    mid-window is exactly that case — and the no-summing rule holds per user as
    much as globally.

    **Token aggregates filter `has_totals`; context aggregates filter NULL.**
    The two measures are independent, so their filters are too: a run killed
    before its result frame has real context and meaningless zero tokens.

    **`usage_rows_24h` can exceed `tasks_last_24h`, by design.** It includes the
    user's non-task spend — their nightly sleep cycle, their health OCR — which
    has no task row at all. `usage_by_origin_24h` is what makes that legible;
    without it the row reads as an arithmetic error.
    """
    rows = conn.execute(
        """
        SELECT user_id,
               COUNT(*) AS rows_24h,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN
                   billed_input_tokens + cache_read_tokens
                   + cache_write_tokens + output_tokens ELSE 0 END), 0) AS tokens_24h,
               COALESCE(SUM(CASE WHEN has_totals = 1
                   THEN cache_read_tokens ELSE 0 END), 0) AS cache_read_24h,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN
                   billed_input_tokens + cache_read_tokens
                   + cache_write_tokens ELSE 0 END), 0) AS prompt_24h
        FROM task_usage
        WHERE created_at >= ?
        GROUP BY user_id
        """,
        (cutoff_24h_iso,),
    ).fetchall()

    thirty = conn.execute(
        """
        SELECT user_id,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN
                   billed_input_tokens + cache_read_tokens
                   + cache_write_tokens + output_tokens ELSE 0 END), 0) AS tokens_30d,
               AVG(initial_context_tokens) AS avg_initial,
               AVG(peak_context_tokens) AS avg_peak
        FROM task_usage
        WHERE created_at >= ?
        GROUP BY user_id
        """,
        (cutoff_30d_iso,),
    ).fetchall()

    cost_24h = _admin_cost_by_user(conn, cutoff_24h_iso)
    cost_30d = _admin_cost_by_user(conn, cutoff_30d_iso)

    origin_rows = conn.execute(
        """
        SELECT user_id, origin, COUNT(*) AS n,
               COALESCE(SUM(CASE WHEN has_totals = 1 THEN
                   billed_input_tokens + cache_read_tokens
                   + cache_write_tokens + output_tokens ELSE 0 END), 0) AS tokens
        FROM task_usage
        WHERE created_at >= ?
        GROUP BY user_id, origin
        """,
        (cutoff_24h_iso,),
    ).fetchall()
    by_origin: dict[str, dict] = {}
    for r in origin_rows:
        by_origin.setdefault(r["user_id"], {})[r["origin"]] = {
            "rows": int(r["n"]),
            "tokens": int(r["tokens"]),
        }

    thirty_by_user = {r["user_id"]: r for r in thirty}
    day_by_user = {r["user_id"]: r for r in rows}

    out: dict[str, dict] = {}
    # Keyed over both windows, not just the 24h one. A user whose only spend is
    # older than a day but inside the month still has numbers worth showing, and
    # keying on the narrow window alone would drop them off the Users list
    # entirely when they have no task rows either.
    for user_id in set(day_by_user) | set(thirty_by_user):
        r = day_by_user.get(user_id)
        t30 = thirty_by_user.get(user_id)
        prompt = int(r["prompt_24h"]) if r else 0
        out[user_id] = {
            "usage_tokens_24h": int(r["tokens_24h"]) if r else 0,
            "usage_tokens_30d": int(t30["tokens_30d"]) if t30 else 0,
            "usage_cost_24h": cost_24h.get(user_id, {}),
            "usage_cost_30d": cost_30d.get(user_id, {}),
            "usage_by_origin_24h": by_origin.get(user_id, {}),
            "usage_avg_initial_context": (
                round(float(t30["avg_initial"]), 1)
                if t30 and t30["avg_initial"] is not None else None
            ),
            "usage_avg_peak_context": (
                round(float(t30["avg_peak"]), 1)
                if t30 and t30["avg_peak"] is not None else None
            ),
            "usage_cache_hit_rate_24h": (
                round(int(r["cache_read_24h"]) / prompt, 4)
                if r and prompt > 0 else 0.0
            ),
            "usage_rows_24h": int(r["rows_24h"]) if r else 0,
        }
    return out


def _admin_cost_by_user(conn: sqlite3.Connection, cutoff_iso: str) -> dict[str, dict]:
    """Cost per user, broken out by basis. Never collapsed into one figure."""
    rows = conn.execute(
        """
        SELECT user_id, cost_basis, COALESCE(SUM(cost_usd), 0.0) AS cost
        FROM task_usage
        WHERE created_at >= ?
        GROUP BY user_id, cost_basis
        """,
        (cutoff_iso,),
    ).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        # Not rounded, matching `db._cost_by_basis`. Two paths over one column
        # rounding differently is the "two chances to disagree" this section
        # argues against everywhere else.
        out.setdefault(r["user_id"], {})[r["cost_basis"]] = float(r["cost"])
    return out


def _admin_unmeasured_by_user(
    conn: sqlite3.Connection, cutoff_sql: str
) -> dict[str, int]:
    """Tasks per user in the window with no usage row.

    Takes the **space-separated** bound, because it reads `tasks`. Passing the
    ISO-Z one here drops every task on the boundary day — `' '` sorts below
    `'T'`, so a task stamped `2026-08-19 12:30:00` fails `>= '2026-08-19T…'` —
    and reports a plausible smaller number rather than raising.
    """
    return _db.unmeasured_task_counts_by_user(conn, since=cutoff_sql)


def _admin_usage_section(conn: sqlite3.Connection, now: datetime) -> dict:
    """Fleet-wide token and cost aggregates.

    Deliberately carries **no** top-5-by-user list. Per-user usage lives on the
    Users rows, beside that user's task counts; duplicating it here would give
    the same data two places to disagree. Per-model, per-brain and per-origin
    belong here, because they are not a property of any one user.

    Two cutoff formats again, and for the same reason: the token aggregates read
    `task_usage.created_at` (ISO-Z) while `unmeasured_tasks` reads
    `tasks.created_at` (space-separated). Passing one where the other belongs
    is wrong in opposite directions and neither raises: a space bound against
    the ISO-Z column over-includes, an ISO bound against the space column drops
    the boundary day.
    """
    from istota import db as _db

    since_24h = _iso_z(now - timedelta(hours=24))
    since_30d = _iso_z(now - timedelta(days=30))
    tasks_since_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")

    def _shape(summary: dict) -> dict:
        return {
            "rows": summary["rows"],
            "measured_rows": summary["measured_rows"],
            "billed_input_tokens": summary["billed_input_tokens"],
            "cache_read_tokens": summary["cache_read_tokens"],
            "cache_write_tokens": summary["cache_write_tokens"],
            "output_tokens": summary["output_tokens"],
            "total_tokens": summary["total_tokens"],
            "cache_hit_rate": round(summary["cache_hit_rate"], 4),
            # A map keyed by basis, never a scalar — the render rule needs the
            # basis alongside the figure, and nothing sums across them.
            "cost_by_basis": summary["cost_by_basis"],
            "avg_initial_context_tokens": summary["avg_initial_context_tokens"],
            "avg_peak_context_tokens": summary["avg_peak_context_tokens"],
            "context_rows": summary["context_rows"],
        }

    def _groups(group_by: str, since: str, limit: int | None = None) -> list[dict]:
        rows = _db.usage_summary(conn, since=since, group_by=group_by)
        out = [{"key": g["key"], **_shape(g)} for g in rows]
        return out[:limit] if limit else out

    by_model = _groups("model", since_30d)

    totals_24h = _db.usage_summary(conn, since=since_24h)
    totals_30d = _db.usage_summary(conn, since=since_30d)

    # Scoped to `origin = 'task'`. Context size is a property of a task's own
    # brain run; the task-less origins go through the non-streaming path, which
    # emits no `message_delta` frames and so has no context to record. Counting
    # them made the figure a headcount of daemon-side calls rather than a
    # data-quality signal — and `context_triage`, the most frequent origin
    # there, would have dominated it outright (ISSUE-272).
    context_unmeasured = conn.execute(
        "SELECT COUNT(*) FROM task_usage"
        " WHERE created_at >= ? AND origin = 'task'"
        " AND initial_context_tokens IS NULL",
        (since_30d,),
    ).fetchone()[0]

    return {
        "totals_24h": _shape(totals_24h),
        "totals_30d": _shape(totals_30d),
        "by_model_30d": by_model[:5],
        # The list is capped at five, so its rows do not sum to the totals
        # above them. Said out loud rather than left to be noticed, on the same
        # reasoning as the two counters below.
        "by_model_30d_omitted": max(0, len(by_model) - 5),
        "by_brain_30d": _groups("brain", since_30d),
        "by_origin_24h": _groups("origin", since_24h),
        # Two honesty counters. A prompt task can end with no usage row, and the
        # native brain records no context — recording synthetic zeroes for
        # either would make the dashboard complete and wrong. The
        # second counts task-origin rows only; see the query above.
        "unmeasured_tasks_24h": _db.unmeasured_task_count(
            conn, since=tasks_since_24h
        ),
        "context_unmeasured_rows_30d": int(context_unmeasured),
    }


def _admin_scheduler_section(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        """
        SELECT id, user_id, name, cron_expression, enabled, last_run_at,
               last_success_at, consecutive_failures, last_error,
               auto_disabled_at, timezone
        FROM scheduled_jobs
        ORDER BY user_id, name
        """,
    ).fetchall()
    jobs = []
    last_errors = []
    active = paused = 0
    for r in rows:
        # Two columns, two authors: `enabled` is what the user asked for in
        # CRON.md, `auto_disabled_at` is the scheduler having given up after N
        # consecutive failures. A job runs only when both say so, so that is
        # what "active" counts — but both travel in the payload, because the
        # per-job label distinguishes them and this count cannot.
        enabled = bool(r["enabled"])
        suspended_at = _iso_utc(r["auto_disabled_at"])
        if enabled and not suspended_at:
            active += 1
        else:
            paused += 1
        jobs.append({
            "id": r["id"],
            "user_id": r["user_id"],
            "name": r["name"],
            "cron": r["cron_expression"],
            "timezone": r["timezone"] or "",
            "enabled": enabled,
            "auto_disabled_at": suspended_at,
            "last_run_at": _iso_utc(r["last_run_at"]),
            "last_success_at": _iso_utc(r["last_success_at"]),
            "consecutive_failures": r["consecutive_failures"] or 0,
            "last_error": r["last_error"],
        })
        if r["last_error"] and (r["consecutive_failures"] or 0) > 0:
            last_errors.append({
                "job_name": f"{r['user_id']}/{r['name']}",
                "error": r["last_error"],
                "timestamp": _iso_utc(r["last_run_at"]),
            })
    return {
        "jobs_total": len(jobs),
        "jobs_active": active,
        "jobs_paused": paused,
        "jobs": jobs,
        "last_errors": last_errors[:10],
    }


def _admin_scheduler_health(conn: sqlite3.Connection, now: datetime) -> tuple[str | None, bool]:
    row = conn.execute("SELECT MAX(updated_at) AS last_run FROM tasks").fetchone()
    last_run_raw = row["last_run"] if row else None
    last_run = _iso_utc(last_run_raw)
    if not last_run_raw:
        return None, False
    try:
        ts = datetime.fromisoformat(last_run_raw.replace(" ", "T"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        healthy = (now - ts) < timedelta(minutes=5)
    except ValueError:
        healthy = False
    return last_run, healthy


def _admin_tasks_section(conn: sqlite3.Connection, now: datetime) -> dict:
    cutoff_24h = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_30d = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")

    total = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]

    by_source_rows = conn.execute(
        f"""
        SELECT source_type,
               SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS n_24h,
               SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS n_30d,
               SUM(CASE WHEN created_at >= ? AND status = 'failed' THEN 1 ELSE 0 END) AS failed_24h,
               SUM(CASE WHEN created_at >= ? AND {_db.NO_MODEL_TASK_SQL}
                        THEN 1 ELSE 0 END) AS no_model_24h,
               SUM(CASE WHEN {_db.NO_MODEL_TASK_SQL} THEN 1 ELSE 0 END) AS no_model_30d
        FROM tasks t
        WHERE created_at >= ?
        GROUP BY source_type
        """,
        (cutoff_24h, cutoff_30d, cutoff_24h, cutoff_24h, cutoff_30d),
    ).fetchall()
    by_source: dict[str, int] = {}
    failed_by_source: dict[str, int] = {}
    last_24h = 0
    last_30d = 0
    interactive_24h = automated_24h = no_model_24h = 0
    interactive_30d = automated_30d = no_model_30d = 0
    for r in by_source_rows:
        src = r["source_type"] or "unknown"
        n24 = int(r["n_24h"] or 0)
        n30 = int(r["n_30d"] or 0)
        f24 = int(r["failed_24h"] or 0)
        nm24 = int(r["no_model_24h"] or 0)
        nm30 = int(r["no_model_30d"] or 0)
        last_24h += n24
        last_30d += n30
        if n24:
            by_source[src] = n24
        if f24:
            failed_by_source[src] = f24
        # Command and skill tasks are counted apart from both buckets: the
        # feed poller alone is hundreds a day per user, and inside "automated"
        # it hid the scheduled prompts and briefings that figure is for.
        no_model_24h += nm24
        no_model_30d += nm30
        bucket = _classify_source(src)
        if bucket == "interactive":
            interactive_24h += n24 - nm24
            interactive_30d += n30 - nm30
        elif bucket == "automated":
            automated_24h += n24 - nm24
            automated_30d += n30 - nm30

    duration_row = conn.execute(
        """
        SELECT AVG((julianday(completed_at) - julianday(started_at)) * 86400) AS avg_sec
        FROM tasks
        WHERE created_at >= ?
          AND status = 'completed'
          AND started_at IS NOT NULL
          AND completed_at IS NOT NULL
        """,
        (cutoff_24h,),
    ).fetchone()
    avg_duration = float(duration_row["avg_sec"]) if duration_row["avg_sec"] else 0.0

    # Error rate over terminal states only — including pending/locked/running
    # in the denominator would spike the rate to 100% on a quiet day with one
    # failure and a few in-flight tasks.
    terminals = conn.execute(
        """
        SELECT
          SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
          SUM(CASE WHEN status IN ('completed', 'failed') THEN 1 ELSE 0 END) AS terminal
        FROM tasks
        WHERE created_at >= ?
        """,
        (cutoff_24h,),
    ).fetchone()
    failed_24h = int(terminals["failed"] or 0)
    terminal_24h = int(terminals["terminal"] or 0)
    error_rate = (failed_24h / terminal_24h) if terminal_24h else 0.0

    return {
        "total": total,
        "last_24h": last_24h,
        "avg_per_day_30d": round(last_30d / 30.0, 2) if last_30d else 0.0,
        "by_source": by_source,
        "failed_by_source_24h": failed_by_source,
        "avg_duration_seconds": round(avg_duration, 2),
        "error_rate_24h": round(error_rate, 4),
        "failed_24h": failed_24h,
        "interactive_24h": interactive_24h,
        "automated_24h": automated_24h,
        "interactive_avg_per_day_30d": round(interactive_30d / 30.0, 2) if interactive_30d else 0.0,
        "automated_avg_per_day_30d": round(automated_30d / 30.0, 2) if automated_30d else 0.0,
        "no_model_24h": no_model_24h,
        "no_model_avg_per_day_30d": round(no_model_30d / 30.0, 2) if no_model_30d else 0.0,
    }


def _admin_modules_section() -> dict:
    """Per-module health snapshot. Each sub-aggregator is best-effort."""
    modules: dict = {}
    if not _config:
        return modules

    # feeds + money keep bespoke aggregators: feeds carries richer
    # unreachable/resolve-error status semantics, money has no SQLite to count
    # (beancount files). The remaining SQLite-backed modules share one driver.
    feeds = _admin_module_feeds()
    if feeds is not None:
        modules["feeds"] = feeds

    money = _admin_module_money()
    if money is not None:
        modules["money"] = money

    for spec in _MODULE_DB_STATS:
        stats = _aggregate_module_db(spec)
        if stats is not None:
            modules[spec.name] = stats

    return modules


def _admin_module_feeds() -> dict | None:
    # Count users with the feeds module enabled even if we can't resolve
    # their workspace (e.g. ``workspace_path`` unset on docker-compose
    # deploys). Returning ``None`` would silently hide a configured-but-
    # unreachable subsystem from admins.
    configured = sum(
        1 for uid in _config.users
        if _config.is_module_enabled(uid, "feeds")
    )
    if not configured:
        return None

    feeds_total = entries_total = entries_unread = 0
    last_poll = None
    poll_errors = 0
    users_resolved = 0
    resolve_errors = 0
    try:
        _, resolve_for_user, connect, UserNotFoundError = _module_loader("feeds")
    except Exception:  # pragma: no cover
        return {
            "users_configured": configured,
            "status": "unreachable",
        }

    for user_id in _config.users:
        try:
            ctx = resolve_for_user(user_id, _config)
        except UserNotFoundError:
            continue
        except Exception:
            logger.exception("feeds resolve failed for %s", user_id)
            resolve_errors += 1
            continue
        users_resolved += 1
        # Opening creates the file, so without this a read-only dashboard load
        # mints an empty DB for a user who has never polled a feed. The sibling
        # driver `_aggregate_module_db` skips the same case.
        if not ctx.db_path.exists():
            continue
        try:
            with connect(ctx.db_path) as conn:
                feeds_total += conn.execute("SELECT COUNT(*) AS n FROM feeds").fetchone()["n"]
                entries_total += conn.execute("SELECT COUNT(*) AS n FROM feed_entries").fetchone()["n"]
                entries_unread += conn.execute(
                    "SELECT COUNT(*) AS n FROM feed_entries WHERE status = 'unread'",
                ).fetchone()["n"]
                row = conn.execute(
                    "SELECT MAX(last_fetched_at) AS lp FROM feeds",
                ).fetchone()
                if row["lp"] and (last_poll is None or row["lp"] > last_poll):
                    last_poll = row["lp"]
                poll_errors += conn.execute(
                    "SELECT COUNT(*) AS n FROM feeds WHERE error_count > 0",
                ).fetchone()["n"]
        except sqlite3.Error:
            logger.exception("feeds db read failed for %s", user_id)
            resolve_errors += 1
            continue

    out = {
        "users_configured": configured,
        "users_resolved": users_resolved,
        "feeds_total": feeds_total,
        "entries_total": entries_total,
        "entries_unread": entries_unread,
        "last_poll": _iso_utc(last_poll),
        "poll_errors_24h": poll_errors,
    }
    if users_resolved == 0:
        out["status"] = "unreachable"
    elif resolve_errors:
        out["resolve_errors"] = resolve_errors
    return out


def _admin_module_money() -> dict | None:
    users_with = sum(
        1 for uid in _config.users
        if _config.is_module_enabled(uid, "money")
    )
    if not users_with:
        return None
    return {"users_configured": users_with}


@dataclass(frozen=True)
class _ModuleDbStats:
    """Declarative admin snapshot for a per-user SQLite-backed module.

    Only three things vary between modules: the ``COUNT(*)`` queries, the
    timestamp queries feeding a single "last activity" field, and the module
    handle. The driver (`_aggregate_module_db`) supplies the shared loop:
    enumerate enabled users, resolve + connect each user's DB, sum the counts,
    take the max timestamp, and skip a broken DB without blanking the row.

    The module must expose the standard loader protocol — ``list_users`` /
    ``resolve_for_user`` / a ``connect`` context manager / ``UserNotFoundError``
    and a context object with ``.db_path`` (see `_module_loader`).

    - ``counts``: ``(output_field, "SELECT COUNT(*) AS n FROM …")`` pairs.
    - ``timestamp_field`` / ``timestamp_queries``: the queries (each aliasing
      the value ``AS ts``) whose max fills that one field.
    """

    name: str
    counts: tuple[tuple[str, str], ...]
    timestamp_field: str
    timestamp_queries: tuple[str, ...]


_MODULE_DB_STATS: tuple[_ModuleDbStats, ...] = (
    _ModuleDbStats(
        name="location",
        counts=(
            ("visits_total", "SELECT COUNT(*) AS n FROM visits"),
            ("places_total", "SELECT COUNT(*) AS n FROM places"),
        ),
        timestamp_field="last_update",
        timestamp_queries=("SELECT MAX(timestamp) AS ts FROM location_pings",),
    ),
    _ModuleDbStats(
        name="health",
        counts=(
            ("panels_total", "SELECT COUNT(*) AS n FROM panels"),
            ("biomarkers_total", "SELECT COUNT(*) AS n FROM biomarkers"),
            ("encounters_total", "SELECT COUNT(*) AS n FROM encounters"),
            ("immunizations_total", "SELECT COUNT(*) AS n FROM immunizations"),
            ("medications_total", "SELECT COUNT(*) AS n FROM medications"),
        ),
        timestamp_field="last_update",
        timestamp_queries=(
            "SELECT MAX(measured_at) AS ts FROM stats",
            "SELECT MAX(drawn_at) AS ts FROM panels",
        ),
    ),
    _ModuleDbStats(
        name="briefings",
        counts=(
            ("blocks_total", "SELECT COUNT(*) AS n FROM briefing_blocks"),
            ("sources_total", "SELECT COUNT(*) AS n FROM briefing_block_sources"),
            ("archived_total", "SELECT COUNT(*) AS n FROM briefing_archive"),
        ),
        timestamp_field="last_generated",
        timestamp_queries=("SELECT MAX(generated_at) AS ts FROM briefing_archive",),
    ),
)


def _aggregate_module_db(spec: _ModuleDbStats) -> dict | None:
    """Shared driver for a per-user SQLite-backed module's admin snapshot.

    Returns ``None`` (module hidden) when no user has it enabled; otherwise a
    dict of ``users_configured`` + the spec's counts + its single timestamp
    field. Per-user try/except so one broken DB doesn't blank the row; an
    unresolvable user (e.g. no mount) is skipped quietly.
    """
    try:
        list_users, resolve_for_user, connect, not_found = _module_loader(spec.name)
    except Exception:  # pragma: no cover - module import failure
        logger.exception("%s module loader import failed", spec.name)
        return None

    users = list_users(_config)
    if not users:
        return None

    out: dict = {"users_configured": len(users)}
    for field, _sql in spec.counts:
        out[field] = 0
    out[spec.timestamp_field] = None

    latest: str | None = None
    for uid in users:
        try:
            ctx = resolve_for_user(uid, _config)
            if not ctx.db_path.exists():
                continue
            with connect(ctx.db_path) as conn:
                for field, sql in spec.counts:
                    out[field] += conn.execute(sql).fetchone()["n"]
                for query in spec.timestamp_queries:
                    row = conn.execute(query).fetchone()
                    ts = row["ts"] if row else None
                    if ts and (latest is None or ts > latest):
                        latest = ts
        except not_found:
            continue
        except Exception:
            logger.exception("%s module stats failed for user=%s", spec.name, uid)
    out[spec.timestamp_field] = _iso_utc(latest)
    return out


@api_router.get("/admin/stats")
async def admin_stats(_: dict = Depends(_require_admin)):
    """Single payload backing the admin dashboard. Read-only."""
    return await asyncio.to_thread(_gather_admin_stats)


# ---- Admin scheduled jobs ----
#
# Every user's scheduled jobs, with disable, enable and delete. A change goes
# through CRON.md the way `!cron` does (`cron_loader.set_job_enabled`), since the
# sync reads the file back. A delete needs the job's name typed back and a
# step-up proof for `admin_cron_delete`, redeemed after every refusal the admin
# would have to fix first. Module pollers can be switched off but not deleted:
# their module re-seeds the row.

_NO_STORE = {"Cache-Control": "no-store"}


def _admin_job_refusal(status: int, error: str, message: str) -> JSONResponse:
    return JSONResponse({"error": error, "message": message}, status_code=status, headers=_NO_STORE)


def _admin_job_not_found() -> JSONResponse:
    return _admin_job_refusal(404, "job_not_found", "Scheduled job not found")


def _admin_job_view(conn: sqlite3.Connection, job_id: int) -> dict | None:
    section = _admin_scheduler_section(conn)
    return next((job for job in section["jobs"] if job["id"] == job_id), None)


def _notify_job_owner(conn: sqlite3.Connection, job, admin: str, action: str) -> None:
    """Tell the job's owner, never an admin acting on their own job; a failure is logged only.

    Handed to the daemon in the caller's transaction, since this process holds
    no WhatsApp bridge (ISSUE-702).
    """
    from istota.notifications.resolvers import admin_cron_change
    from istota.notifications.store import hand_to_daemon

    if job.user_id == admin or job.user_id not in _config.users:
        return
    profile = _config.users.get(admin)
    try:
        hand_to_daemon(conn, [admin_cron_change.write(
            conn, job.user_id, admin_name=(profile.display_name if profile else "") or "An administrator",
            action=action, job_id=job.id, job_name=job.name,
        )])
    except Exception:
        logger.warning("admin_cron notification not written user=%s job_id=%s action=%s",
                       job.user_id, job.id, action)


def _log_admin_job(action: str, job, admin: str, **extra) -> None:
    # No job name: the log is read more widely than the admin pane.
    tail = "".join(f" {key}={value}" for key, value in extra.items())
    logger.info("admin_cron action=%s user=%s job_id=%s admin=%s%s",
                action, job.user_id, job.id, admin, tail)


@api_router.get("/admin/scheduled-jobs")
async def admin_scheduled_jobs(_: dict = Depends(_require_admin)):
    def read():
        with _db.get_db(_config.db_path) as conn:
            return _admin_scheduler_section(conn)
    return JSONResponse(await asyncio.to_thread(read), headers=_NO_STORE)


async def _admin_set_job_enabled(job_id: int, enabled: bool, admin: str) -> JSONResponse:
    from istota.cron_loader import set_job_enabled

    def write():
        with _db.get_db(_config.db_path) as conn:
            job = _db.get_scheduled_job(conn, job_id)
            if job is None:
                return None
            outcome = set_job_enabled(_config, conn, job, enabled, by="web")
            _notify_job_owner(conn, job, admin, "enable" if enabled else "disable")
            _log_admin_job("enable" if enabled else "disable", job, admin, outcome=outcome)
            return {"outcome": outcome, "job": _admin_job_view(conn, job_id)}
    result = await asyncio.to_thread(write)
    if result is None:
        return _admin_job_not_found()
    return JSONResponse(result, headers=_NO_STORE)


@api_router.post("/admin/scheduled-jobs/{job_id}/disable")
async def admin_disable_scheduled_job(job_id: int, user: dict = Depends(_require_admin),
                                      _csrf: None = Depends(_verify_origin)):
    return await _admin_set_job_enabled(job_id, False, user["username"])


@api_router.post("/admin/scheduled-jobs/{job_id}/enable")
async def admin_enable_scheduled_job(job_id: int, user: dict = Depends(_require_admin),
                                     _csrf: None = Depends(_verify_origin)):
    return await _admin_set_job_enabled(job_id, True, user["username"])


@api_router.delete("/admin/scheduled-jobs/{job_id}")
async def admin_delete_scheduled_job(job_id: int, request: Request, user: dict = Depends(_require_admin),
                                     _csrf: None = Depends(_verify_origin)):
    from istota.cron_loader import _MODULE_JOB_PREFIX, remove_job_definition
    from istota.notifications.resolvers import cron_job as cron_job_source

    body = await _credential_json(request)

    def read():
        with _db.get_db(_config.db_path) as conn:
            return _db.get_scheduled_job(conn, job_id)
    job = await asyncio.to_thread(read)
    if job is None:
        return _admin_job_not_found()
    if body.get("confirm") != job.name:
        return _admin_job_refusal(409, "confirm_required", "Type the job's name to delete it")
    if job.name.startswith(_MODULE_JOB_PREFIX):
        return _admin_job_refusal(409, "module_job",
                                  "A module poller is re-created by its module; disable it instead")
    refusal = await _require_step_up(request, body, "admin_cron_delete")
    if refusal is not None:
        return refusal
    # The file first and outside any transaction (ISSUE-387); a row whose
    # definition is still in CRON.md would be re-inserted by the next sync.
    if not await asyncio.to_thread(remove_job_definition, _config, job.user_id, job.name):
        return _admin_job_refusal(409, "cron_md_unwritable",
                                  "The job is still in the user's CRON.md, which could not be "
                                  "rewritten. Nothing was deleted.")

    def delete():
        with _db.get_db(_config.db_path) as conn:
            # By name: a sync between the file write and here may have replaced the row.
            current = _db.get_scheduled_job_by_name(conn, job.user_id, job.name)
            if current is not None:
                cron_job_source.resolve_for_job(conn, current.user_id, current.id, by="web")
                _db.delete_scheduled_job(conn, current.id)
            _notify_job_owner(conn, job, user["username"], "delete")
    await asyncio.to_thread(delete)
    _log_admin_job("delete", job, user["username"])
    return JSONResponse({"deleted": True, "id": job_id}, headers=_NO_STORE)


# ---- Task event stream (task-event-streaming spec) ----
#
# SSE and snapshot consumers read the task_events table from the web process —
# the table is the bus (WAL handles concurrent reads from scheduler writes).
# No live subscriber, no IPC.

_SSE_POLL_SECONDS = 0.2


def _sse_poll_seconds() -> float:
    """The SSE generator's table-poll cadence, from ``[web.chat]
    sse_poll_interval_ms`` (falls back to the module default if unset)."""
    ms = getattr(_config.web.chat, "sse_poll_interval_ms", None)
    return (ms / 1000.0) if ms else _SSE_POLL_SECONDS


def _task_owner(task_id: int) -> str | None:
    from istota import db
    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        return task.user_id if task else None


def _task_delivery_refused(task_id: int, username: str | None = None) -> bool:
    """`groups.rooms.task_delivery_refused` for a task id, and for ``username``
    when given: its group-owned room no longer lets its author in, or does not
    let ``username`` in, so nothing more of it is served to them. An admin is
    no group member by being one (ISSUE-811)."""
    from istota import db
    from istota.groups.rooms import task_delivery_refused

    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        if task is None:
            return False
        if task_delivery_refused(conn, task):
            return True
        return username is not None and not db.group_room_admits(
            conn, task.conversation_token, username)


def _confirmation_card(conn, task) -> dict:
    """What the chat card under ``task``'s parked question offers, read when
    it is served: ``answered_by_text`` (`confirmations.answered_by_text`, the
    bell's and the confirm routes' rule), and ``confirm_digest`` where the
    Confirm goes to the digest route as the bell's does
    (`confirmations.preview_confirm_digest`)."""
    from istota import confirmations

    card: dict = {"answered_by_text": confirmations.answered_by_text(conn, task)}
    if card["answered_by_text"] is None:
        digest = confirmations.preview_confirm_digest(conn, task)
        if digest is not None:
            card["confirm_digest"] = digest
    return card


def _confirmation_cards(conn, task_ids) -> dict[int, dict]:
    """`_confirmation_card` for each task id that names a task."""
    from istota import db

    cards: dict[int, dict] = {}
    for task_id in set(task_ids):
        task = db.get_task(conn, task_id)
        if task is not None:
            cards[task_id] = _confirmation_card(conn, task)
    return cards


def _load_task_events(task_id: int, since_seq: int) -> list[dict]:
    from istota import db
    with db.get_db(_config.db_path) as conn:
        events = db.get_task_events(conn, task_id, since_seq)
        # The stored frame says nothing about who answers; that is decided
        # when it is served, since the room or the hold can change after.
        if any(ev["kind"] == "confirmation" for ev in events):
            cards = _confirmation_cards(conn, [task_id])
            for ev in events:
                if ev["kind"] == "confirmation":
                    ev["payload"] = {**(ev["payload"] or {}), **cards.get(task_id, {})}
        return events


_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "cancelled"})


def _synthetic_terminal_events(task_id: int, after_seq: int) -> list[dict]:
    """Terminal backstop for the web chat stream.

    A web task's event log is the bus, but a client parked on a resume cursor
    can be left without a deliverable ``done`` — a crash that skips
    ``EventWriter.finish()`` is the way that happens — and the UI then hangs on
    "Working…" though the task is terminal.

    This used to cover a second, routine case: a retry deleted every row and
    restarted ``seq`` at 1, so the final attempt's ``error``/``done`` landed
    *below* the cursor and never reached the client. Neither half of that is
    still true — ``set_task_pending_retry`` deletes nothing, and
    ``EventWriter._resume_seq`` seeds from ``get_max_task_event_seq`` so ``seq``
    stays monotonic across attempts. The backstop stays for the crash case.

    When the task is terminal but no ``done`` is deliverable to a client parked
    at ``after_seq``, synthesize the terminal frames from the task row, numbered
    *above* ``after_seq`` so the client's monotonic-seq guard accepts them.
    Returns ``[]`` while the task is still running (incl. ``pending`` between
    retries) or when a real ``done`` is still deliverable normally.
    """
    from istota import db
    synth_msg_id: int | None = None
    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        if task is None or task.status not in _TERMINAL_TASK_STATUSES:
            return []
        pending = db.get_task_events(conn, task_id, after_seq)
        # The durable star key for a completed room turn, so a synthesized
        # terminal frame makes the turn starrable just like the live `done`
        # event does (ISSUE-172).
        if task.status == "completed" and task.conversation_token:
            synth_msg_id = db.get_turn_message_id(
                conn, task.conversation_token, task_id, "assistant",
            )
    if any(e["kind"] == "done" for e in pending):
        return []  # a real terminal frame is still on its way to this client
    seq = max([after_seq, *(e["seq"] for e in pending)]) + 1
    frames: list[dict] = []
    if task.status == "completed":
        # Full answer from the durable task row — the resume/backstop frame
        # must not re-clip what the live path now delivers whole (ISSUE-178)
        # — under the live frame's rule: no text where the store transformed
        # it, since `tasks.result` is then the raw result (#659).
        from istota.transport.registry import result_event_payload
        payload = result_event_payload(task, task.result or "")
        payload.pop("truncated", None)
        frames.append({"seq": seq, "kind": "result", "payload": payload})
    elif task.status == "cancelled":
        frames.append({"seq": seq, "kind": "cancelled", "payload": {}})
    else:  # failed — mirror the live error frame's raw-ish message
        frames.append({"seq": seq, "kind": "error",
                       "payload": {"message": (task.error or "Task failed.")[:500],
                                   "stop_reason": "error"}})
    done_payload: dict = {
        "stop_reason": "completed" if task.status == "completed" else "error",
    }
    if task.model_used:
        done_payload["model"] = task.model_used
    if synth_msg_id is not None:
        done_payload["msg_id"] = synth_msg_id
    frames.append({"seq": seq + 1, "kind": "done", "payload": done_payload})
    return frames


async def _authorize_task_access(
    task_id: int, user: dict, *, caller_in_room: bool = True,
) -> None:
    """404 if the task is unknown, 403 if it isn't the caller's (admins exempt).

    A task its group-owned room has stopped delivering (its author left the
    group, or the group was archived) is unknown to everyone, the admin
    exemption included. With ``caller_in_room`` (every route but cancel) so is
    one in a group room the caller is not in; cancel passes False to keep the
    operator's reach `!stop` has.
    """
    from fastapi import HTTPException
    owner = await asyncio.to_thread(_task_owner, task_id)
    reader = user["username"] if caller_in_room else None
    if owner is None or await asyncio.to_thread(_task_delivery_refused, task_id, reader):
        raise HTTPException(status_code=404, detail="task not found")
    if owner != user["username"] and not _user_is_web_admin(user["username"]):
        raise HTTPException(status_code=403, detail="not your task")


@api_router.get("/chat/tasks/{task_id}/events")
async def chat_task_events(
    task_id: int, since_seq: int = 0, user: dict = Depends(_require_api_auth),
):
    """Snapshot of a task's events (web chat reconnect / late connect)."""
    await _authorize_task_access(task_id, user)
    events = await asyncio.to_thread(_load_task_events, task_id, since_seq)
    # Polling-fallback backstop: a terminal task whose `done` the client can't
    # reach (a crash that skipped finish()) gets a synthesized terminal frame so
    # the poll loop settles instead of spinning forever. Retries no longer reach
    # this — the log survives them and `seq` stays monotonic.
    if not any(e["kind"] == "done" for e in events):
        last = max([since_seq, *(e["seq"] for e in events)])
        events = events + await asyncio.to_thread(
            _synthetic_terminal_events, task_id, last,
        )
    return {"events": events}


@api_router.get("/chat/tasks/{task_id}/stream")
async def chat_task_stream(
    task_id: int, request: Request, since_seq: int = 0,
    user: dict = Depends(_require_api_auth),
):
    """SSE stream of a task's events.

    Resumes from ``Last-Event-ID`` (browser EventSource) or ``?since_seq=``.
    A late connect (task already finished) dumps the full history and closes.
    The stream ends after the terminal ``done`` event.
    """
    await _authorize_task_access(task_id, user)

    header_id = request.headers.get("last-event-id")
    if header_id:
        try:
            since_seq = max(since_seq, int(header_id))
        except ValueError:
            pass

    async def _generate():
        last = since_seq
        while True:
            if (await request.is_disconnected() or web_shutdown.is_shutting_down()
                    or not await _stream_authorized(request)):
                return
            # Every batch, not only at connect: a removal mid-task stops the
            # stream at the next read, whether or not the cancel has landed.
            if await asyncio.to_thread(_task_delivery_refused, task_id, user["username"]):
                return
            events = await asyncio.to_thread(_load_task_events, task_id, last)
            for ev in events:
                last = ev["seq"]
                payload = json.dumps(ev["payload"])
                yield f"id: {ev['seq']}\nevent: {ev['kind']}\ndata: {payload}\n\n"
                if ev["kind"] == "done":
                    return
            if not events:
                # No new rows. If the task is terminal but this client will never
                # get a `done` (a crash that skipped finish()), synthesize one so
                # the stream ends instead of polling forever. No-op while the
                # task is still running/pending. A retry no longer lands here —
                # the log survives it and `seq` stays monotonic across attempts.
                synth = await asyncio.to_thread(
                    _synthetic_terminal_events, task_id, last,
                )
                for ev in synth:
                    last = ev["seq"]
                    yield (f"id: {ev['seq']}\nevent: {ev['kind']}\n"
                           f"data: {json.dumps(ev['payload'])}\n\n")
                    if ev["kind"] == "done":
                        return
            # Ending here rather than waiting to be cancelled: the process is
            # stopping and this stream never ends on its own, so a return is
            # what lets the response complete cleanly. See `web_shutdown`.
            if not await web_shutdown.sleep_unless_shutdown(_sse_poll_seconds()):
                return

    return StreamingResponse(
        _authenticated_stream(request, _generate()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---- Room event stream (live-web-chat-room-stream spec) ----
#
# Sibling of the task stream above, and the same principle: the table is the
# bus. Where `chat_task_stream` tails `task_events` for ONE task the client
# started, this tails the canonical `messages` store for EVERY room the user is
# a member of — so a Talk turn, a routed alert, or a background-room message
# reaches the browser without the client polling a full history page per room.
#
# One connection per session, not one per room: room switching becomes a
# client-side filter, background rooms get real content, and a tab holds two
# connections total (this, plus a task stream while a turn is in flight).
#
# `messages.id` is the whole cursor — one monotonic integer over user turns,
# assistant turns and system messages, because the unified-room-sync work
# already consolidated them into one table. That is what closes the fast-turn
# hole structurally: a Talk turn that starts and finishes inside 200ms still
# writes two `messages` rows, and both are tailed.

_ROOM_STREAM_POLL_SECONDS = 1.0
_ROOM_STREAM_KEEPALIVE_SECONDS = 20.0
_ROOM_STREAM_ROOM_CHECK_SECONDS = 10.0
# Read-only tail against a DB the scheduler is writing (co-located under
# `istota serve`). WAL handles concurrent readers, but bound the wait the same
# way the scheduler's main loop does rather than blocking 30s on a lock.
_ROOM_STREAM_BUSY_TIMEOUT_MS = 2000

_room_stream_connections = 0
_room_stream_lock = threading.Lock()


def _room_stream_conn_delta(delta: int) -> int:
    """Track live room-stream connections (admin-stats gauge). The metric that
    decides whether the deferred shared per-user broker is ever needed."""
    global _room_stream_connections
    with _room_stream_lock:
        _room_stream_connections = max(0, _room_stream_connections + delta)
        return _room_stream_connections


def _chat_knob(name: str, default: float) -> float:
    """A ``[web.chat]`` numeric knob, falling back to the module default when
    absent or zero — same pattern as `_sse_poll_seconds`. Use `_chat_knob_opt`
    for a knob whose 0 means 'off' rather than 'unset'."""
    chat = getattr(getattr(_config, "web", None), "chat", None)
    value = getattr(chat, name, None)
    return float(value) if value else float(default)


def _chat_knob_opt(name: str, default: float) -> float:
    """As `_chat_knob`, but an explicit ``0`` is honoured as 0 (disabled) rather
    than folded onto the default. Only the attribute being absent falls back."""
    chat = getattr(getattr(_config, "web", None), "chat", None)
    value = getattr(chat, name, None)
    return float(default) if value is None else float(value)


def _room_events_batch(
    username: str, since_id: int, limit: int | None = None,
) -> dict:
    """One tail batch for ``username``: ``{events, cursor, gap}``.

    ``cursor`` is what the client should adopt. On the happy path it is the last
    delivered row's id. On truncation it is the maximum id the server **scanned**
    — not the last one sent, which would silently strand the truncated rows —
    and ``gap`` is True with no events, telling the client to reload (rooms +
    active room) rather than replay a backlog.

    Truncation has two independent triggers, because row count is a poor proxy
    for cost: a joined assistant row carries `execution_trace`, so a flat row cap
    can mean anything from a few hundred KB to several MB. `room_stream_max_batch`
    is the outer LIMIT that stops the query pulling megabytes before a byte
    budget could measure them; `room_stream_max_bytes` is the accumulate-and-
    truncate budget on serialize.
    """
    from istota import db
    max_batch = int(_chat_knob("room_stream_max_batch", 500))
    max_bytes = int(_chat_knob("room_stream_max_bytes", 2_000_000))
    want = max_batch if limit is None else max(1, min(int(limit), max_batch))
    with db.get_db(
        _config.db_path, busy_timeout_ms=_ROOM_STREAM_BUSY_TIMEOUT_MS,
    ) as conn:
        # Cheap gate: O(1) against the primary key. Only a cursor that has
        # actually fallen behind pays for the per-user visibility join, so an
        # idle deployment costs one trivial query per connection per tick.
        max_id = db.max_message_id(conn)
        if max_id <= since_id:
            return {"events": [], "cursor": since_id, "gap": False}
        rows = db.list_room_events_since(
            conn, username, since_id=since_id, limit=want + 1,
        )
        undeletable = _undeletable_message_ids(
            conn, username, [(r["msg_id"], r["room_token"]) for r in rows[:want]],
        ) if len(rows) <= want else set()
        about_names = _about_room_names(
            conn, username, [r["about_room_token"] for r in rows[:want]],
        ) if len(rows) <= want else {}
        parked = _parked_rows(
            conn, username,
            [(r["msg_id"], r["delivery_reference"]) for r in rows[:want] if r["role"] == "system"],
        ) if len(rows) <= want else {}
        confirm_cards = _confirmation_cards(conn, parked.values())
        noted = _noted_rows(
            conn, username,
            [(r["msg_id"], r["delivery_reference"], r["about_room_token"])
             for r in rows[:want] if r["role"] == "system"],
        ) if len(rows) <= want else {}
        note_parts = _note_parts_rows(
            conn, username,
            [(r["msg_id"], r["delivery_reference"], r["about_room_token"])
             for r in rows[:want] if r["role"] == "system"],
        ) if len(rows) <= want else {}
        mail_views = _mail_views(
            conn, username, [r["room_token"] for r in rows[:want]],
            [r["task_id"] for r in rows[:want]],
        ) if len(rows) <= want else {}
    truncated = len(rows) > want
    events: list[dict] = []
    total = 0
    attachment_access: dict = {}
    for r in rows[:want]:
        d = _cross_room_message_dict(
            r, username, about_names=about_names, parked=parked, mail_views=mail_views,
            noted=noted, note_parts=note_parts, attachment_access=attachment_access,
        )
        if d.get("confirmation"):
            d.update(confirm_cards.get(d["task_id"], {}))
        if r["msg_id"] in undeletable:
            d["deletable"] = False
        total += len(json.dumps(d))
        if total > max_bytes:
            truncated = True
            break
        events.append(d)
    if truncated:
        return {"events": [], "cursor": max_id, "gap": True}
    # Not truncated → every row above `since_id` was scanned, so the cursor
    # advances to the max id scanned even when nothing was *visible* to this
    # user. Advancing only to the last delivered row would make a user with few
    # visible messages on a busy instance re-scan the same range every tick.
    # `max()` guards the (harmless) case of a row landing between the gate read
    # and the tail read.
    cursor = max_id
    if events:
        cursor = max(cursor, int(events[-1]["msg_id"]))
    return {"events": events, "cursor": cursor, "gap": False}


def _room_deletions_batch(username: str, since_id: int) -> dict:
    """Deletions visible to ``username`` with ledger id > ``since_id``.

    A second cursor alongside the message tail, and it has to be: a hard delete
    leaves no `messages` row for the id-ordered message tail to carry, so
    without its own ledger the news reaches another open tab only on the next
    full reload. Same O(1)-gate shape as `_room_events_batch` — on a deployment
    where nobody has ever deleted anything, this costs one trivial MAX() per
    connection per tick and never runs the visibility join.
    """
    from istota import db
    max_batch = int(_chat_knob("room_stream_max_batch", 500))
    with db.get_db(
        _config.db_path, busy_timeout_ms=_ROOM_STREAM_BUSY_TIMEOUT_MS,
    ) as conn:
        max_id = db.max_message_deletion_id(conn)
        if max_id <= since_id:
            return {"deletions": [], "cursor": since_id}
        rows = db.list_message_deletions_since(
            conn, username, since_id=since_id, limit=max_batch,
        )
    return {
        "deletions": [
            {"msg_id": int(r["message_id"]), "room_token": r["room_token"]}
            for r in rows
        ],
        # The max id *scanned*, not the last one delivered — the same reason
        # the message tail advances past invisible rows: otherwise a cursor
        # behind someone else's deletions never catches up and the gate never
        # short-circuits again.
        "cursor": max_id,
    }


def _room_snapshot(username: str) -> dict[str, dict]:
    """Room metadata the sidebar renders, keyed by canonical token.

    Read-only (unlike `_chat_list_rooms`, which seeds handles / bindings / read
    cursors), because it runs on every stream tick-interval. A registry room
    with no `web_chat_rooms` handle yet has no frontend id, so it is skipped —
    the 30s rooms poll creates the handle and the next diff picks it up.

    Unread counts are deliberately NOT part of the snapshot: they change on
    every message, which is exactly what the `message` frames already carry.
    Nor is `policy`: reading it can record a lost host, a write (ISSUE-819).
    """
    from istota import db
    from istota.groups.rooms import managed_by as group_managed_by
    with db.get_db(
        _config.db_path, busy_timeout_ms=_ROOM_STREAM_BUSY_TIMEOUT_MS,
    ) as conn:
        handles = {
            h.token: h
            for h in db.list_web_chat_rooms(conn, username, include_archived=True)
        }
        # Same reason the listing carries it: a room appearing in this frame for
        # the first time is adopted wholesale by the client, so a missing
        # `talk_token` would render a promoted room as web-only until the next
        # poll settles it (ISSUE-342).
        talk_refs = db.talk_refs_for_member(conn, username)
        phone_bindings = db.phone_bindings_for_member(conn, username)
        email_threads = db.email_thread_tokens_for_member(conn, username)
        out: dict[str, dict] = {}
        for r in db.list_member_rooms(conn, username, include_archived=False):
            handle = handles.get(r.token)
            if handle is None:
                continue
            out[r.token] = {
                "id": handle.id,
                "token": r.token,
                "name": db.room_display_name(r, handle),
                "origin": r.origin,
                "talk_token": talk_refs.get(r.token),
                "incognito": r.incognito,
                **_room_phone_fields(
                    r, phone_bindings.get(r.token),
                    email_thread=r.token in email_threads,
                ),
                "model": r.model,
                "effort": r.effort,
                # The room's standing brain pin, beside the model and effort it
                # is resolved against. A change made on another surface (`!brain`
                # on Talk, or the settings modal on another device) reaches the
                # client through this frame, the way a model change already does.
                "brain": r.brain,
                # The sidebar tint, and the one field here read off `handle`
                # rather than the registry row — it is per-user, which is the
                # whole reason it is not a `rooms` column (ISSUE-433). Carried
                # for the same reason `talk_token` is: `_room_delta_frames`
                # diffs these dicts whole, so a key omitted here is a change
                # that never reaches the user's other tab, and the client
                # merges field by field so it would also be erased there.
                "color": handle.color,
                "push_notifications": handle.push_notifications,
                # Per-user like `color`, and carried for the same reason: a
                # thread listed or hidden in one tab has to reach the other.
                "listed": handle.listed,
                # The two plain reads of `_room_sharing`, so a group room made
                # on another device shows its group without the 30s poll.
                "shared": db.room_is_shared(conn, r.token),
                "managed_by": group_managed_by(conn, r, username),
            }
    return out


def _drafts_snapshot(username: str) -> list[dict]:
    """Held outbound mail for ``username``, as the stream carries it.

    A snapshot rather than a tail, unlike messages and deletions, because a
    draft's interesting transitions are not all insertions: it can be edited
    from another client, and it leaves the set by being sent or discarded. An
    id-ordered cursor carries the first of those and neither of the others, so
    the whole (small) set is diffed on the slower room-check cadence and pushed
    only when it changes — the `_room_snapshot` shape, for the same reason.

    Scoped to the draft's own `user_id`, not to the rooms in view. Rooms are
    shared, and a co-member must not be handed the body and recipients of
    someone else's held mail; the client places each card by `task_id`, under
    the turn that composed it, and falls back to a list above the transcript
    for a draft whose turn is not on screen.

    **Setting ``room_stream_room_check_seconds = 0`` disables this too**, not
    only the room-metadata diff, because the two share that tick. `GET
    /chat/events` still carries the set, so a client polling keeps working; an
    SSE-only client on such an instance learns about a held draft on its next
    reload. Worth knowing before turning the knob off, since nothing logs it.

    **Byte-budgeted, unlike the list endpoint.** A body is capped only by the
    PATCH ceiling (200k), the whole set rides every frame, and the frame is
    pushed on every tick of every open connection — so an oversized draft is
    paid for indefinitely rather than once. Past `_DRAFT_FRAME_MAX_BYTES` a
    draft rides as a stub: enough to place the card and know it is there, with
    the body left to `GET /chat/drafts`, which is deliberately not budgeted. The
    first draft always rides whole whatever its size, since a budget that could
    stub everything would make the frame useless exactly when it matters.
    """
    from istota import db  # noqa: PLC0415
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    with db.get_db(
        _config.db_path, busy_timeout_ms=_ROOM_STREAM_BUSY_TIMEOUT_MS,
    ) as conn:
        listing = outbound_drafts.open_for_user(conn, username)
        out: list[dict] = []
        spent = 0
        for draft in listing.drafts:
            if spent >= _DRAFT_FRAME_MAX_BYTES:
                out.append(_draft_stub(draft))
                continue
            item = _draft_dict(draft, _draft_actions(conn, draft.task_id))
            spent += len(json.dumps(item))
            out.append(item)
        out.extend(_unreadable_draft_dict(i) for i in listing.unreadable)
    return sorted(out, key=lambda d: d["id"])


def _notifications_snapshot(username: str) -> dict[str, int]:
    """`{"open": N, "actionable": M}` for the room stream's own frame.

    The bell's number comes from a 30-second poll in the root layout, which is
    the contract and works on every route. This is the fast path for the one
    route that already holds a stream open, so a confirmation parked while the
    user is reading a room lights the bell in about a second instead of thirty.

    Plain SQL and no resolvers, the same as `GET /notifications/count` — this
    fires on a timer, on every open connection, and a resolver pass here would
    open per-user module DBs on each tick. The panel's own open is what runs the
    liveness pass and makes the number exact.

    On the stream's 2s busy timeout rather than the default thirty: a room-check
    tick must not park the generator on the scheduler's write lock. It rides the
    same tick as the room and draft diffs, so `room_stream_room_check_seconds =
    0` disables it too — which is why nothing may be tuned down on its account.

    **`strict=True`, so a failed read raises instead of answering zero.** The
    store never raises by default, which is right for a producer and wrong here:
    this pair is *pushed*, the frame is a diff against a baseline, and a `{0, 0}`
    handed back for a two-second busy timeout differs from the real counts, goes
    out, and blanks the bell over items still waiting — and the low timeout makes
    that more likely, not less. Raising puts it on the generator's skip-this-tick
    path, which is what `_room_events_batch` and `_drafts_snapshot` already do.
    """
    from istota import db  # noqa: PLC0415
    from istota.notifications import store as notification_store  # noqa: PLC0415

    with db.get_db(
        _config.db_path, busy_timeout_ms=_ROOM_STREAM_BUSY_TIMEOUT_MS,
    ) as conn:
        return notification_store.counts(conn, username, strict=True)


def _room_delta_frames(before: dict[str, dict], after: dict[str, dict]) -> list[dict]:
    """`room` frame payloads for what changed between two snapshots — a rename,
    a model/effort change, or a room appearing / disappearing on another device
    or surface. Closes the "renamed or deleted elsewhere never propagates" gap
    without another full room-list fetch."""
    frames: list[dict] = []
    for token, room in after.items():
        if before.get(token) != room:
            frames.append({"action": "upsert", "room": room})
    for token, room in before.items():
        if token not in after:
            frames.append({"action": "remove", "token": token, "id": room["id"]})
    return frames


@api_router.get("/chat/events")
async def chat_room_events(
    since_id: int = 0,
    since_deletion_id: int = 0,
    limit: int = 0,
    user: dict = Depends(_require_api_auth),
):
    """Snapshot of the room event tail — the polling fallback behind
    ``/chat/stream``, mirroring how ``/chat/tasks/{id}/events`` backs
    ``/chat/tasks/{id}/stream``. ``limit=0`` means "the server's own cap"; the
    client passes ``limit=1`` when it only wants a fresh cursor after a
    reload.

    Carries the deletion tail on the same response so the fallback path is not
    a downgrade — a deletion would otherwise be invisible to a client that had
    dropped to polling until its next full reload."""
    username = user["username"]
    batch = await asyncio.to_thread(
        _room_events_batch, username, max(0, since_id),
        limit if limit > 0 else None,
    )
    deletions = await asyncio.to_thread(
        _room_deletions_batch, username, max(0, since_deletion_id),
    )
    batch["deletions"] = deletions["deletions"]
    batch["deletion_cursor"] = deletions["cursor"]
    # Held outbound mail rides the same response for the same reason the
    # deletion tail does: on the polling path a draft would otherwise be
    # invisible until the next full reload. Unconditional here — a snapshot
    # endpoint has no previous state to diff against, unlike the stream.
    #
    # The key is always present, and `drafts_unavailable` rather than a missing
    # key carries a failed read. `_drafts_snapshot` runs on the 2s stream busy
    # timeout, so `OperationalError` under lock contention is the ordinary
    # failure rather than an exotic one — and a client that read an absent key
    # as "none held" would clear the approval cards every time the DB was busy.
    batch["drafts"] = []
    try:
        batch["drafts"] = await asyncio.to_thread(_drafts_snapshot, username)
    except Exception:  # noqa: BLE001 — drafts must not fail the event snapshot
        logger.warning("chat events: drafts unavailable", exc_info=True)
        batch["drafts_unavailable"] = True
    return batch


@api_router.get("/chat/stream")
async def chat_room_stream(
    request: Request,
    since_id: int = 0,
    since_deletion_id: int = 0,
    user: dict = Depends(_require_api_auth),
):
    """SSE stream of every message visible to the caller, across all their rooms.

    Resumes from ``Last-Event-ID`` (EventSource sends it automatically) or
    ``?since_id=``. Unlike the task stream this NEVER terminates on its own —
    it is session-lived, which is why it emits a keepalive comment frame.

    Only message-bearing frames carry an SSE ``id:``. EventSource retains the
    last id it saw, so an auxiliary frame (keepalive, room metadata, deletions)
    carrying an unrelated id would move the resume cursor to the wrong place on
    reconnect. The deletion tail therefore carries its own cursor *inside* the
    frame payload, and the client passes it back as ``since_deletion_id`` — a
    reconnect after a delete must not silently resurrect the message.
    """
    username = user["username"]
    header_id = request.headers.get("last-event-id")
    if header_id:
        try:
            since_id = max(since_id, int(header_id))
        except ValueError:
            pass
    since_id = max(0, since_id)

    poll = _chat_knob("room_stream_poll_interval_ms", 1000) / 1000.0
    keepalive = _chat_knob(
        "room_stream_keepalive_seconds", _ROOM_STREAM_KEEPALIVE_SECONDS,
    )
    room_check = _chat_knob_opt(
        "room_stream_room_check_seconds", _ROOM_STREAM_ROOM_CHECK_SECONDS,
    )

    async def _generate():
        cursor = since_id
        del_cursor = since_deletion_id
        last_frame = time.monotonic()
        last_room_check = 0.0
        snapshot: dict[str, dict] | None = None
        # Seeded empty rather than None, unlike `snapshot`: the overwhelmingly
        # common state is "nothing held", and a None baseline would push an
        # empty frame down every connection on its first room-check tick. A
        # draft that already exists at connect time still differs from `[]` and
        # is pushed, which is what covers one held between the client's own
        # `GET /chat/drafts` and this stream opening.
        drafts: list[dict] = []
        # Seeded at zero for the same reason, and with one extra: a user who
        # already has open rows when the connection opens differs from this and
        # gets a frame immediately, instead of waiting up to thirty seconds for
        # the layout poll to be the first thing that tells them.
        notif_counts: dict[str, int] = {"open": 0, "actionable": 0}
        _room_stream_conn_delta(1)
        try:
            while True:
                if (await request.is_disconnected() or web_shutdown.is_shutting_down()
                        or not await _stream_authorized(request)):
                    return
                try:
                    batch = await asyncio.to_thread(
                        _room_events_batch, username, cursor,
                    )
                except sqlite3.OperationalError:
                    batch = None  # lock held past the budget — skip this tick
                except Exception:  # noqa: BLE001 — a bad row must not kill the stream
                    logger.warning("room stream: tail failed", exc_info=True)
                    batch = None
                if batch and batch["gap"]:
                    cursor = batch["cursor"]
                    yield (f"id: {cursor}\nevent: gap\n"
                           f"data: {json.dumps({'cursor': cursor})}\n\n")
                    last_frame = time.monotonic()
                elif batch:
                    for ev in batch["events"]:
                        yield (f"id: {ev['msg_id']}\nevent: message\n"
                               f"data: {json.dumps(ev)}\n\n")
                        last_frame = time.monotonic()
                    # Adopt the batch's own cursor, not the last delivered id.
                    # `_room_events_batch` deliberately advances past rows this
                    # user cannot see; taking `events[-1]` instead would leave
                    # `max_id > cursor` permanently true on any instance where
                    # someone else is writing, so the MAX(id) gate would never
                    # short-circuit and the per-user visibility join would run
                    # every tick. The client's `Last-Event-ID` stays on the last
                    # *message* id (auxiliary advances carry no frame), so a
                    # resume merely re-scans a range — harmless.
                    cursor = max(cursor, int(batch["cursor"]))

                if not await _stream_authorized(request):
                    return
                try:
                    dels = await asyncio.to_thread(
                        _room_deletions_batch, username, del_cursor,
                    )
                except sqlite3.OperationalError:
                    dels = None  # lock held past the budget — skip this tick
                except Exception:  # noqa: BLE001 — must not kill the stream
                    logger.warning("room stream: deletions failed", exc_info=True)
                    dels = None
                if dels and dels["deletions"]:
                    # No `id:` — this is an auxiliary frame, and moving
                    # EventSource's resume cursor onto a ledger id would strand
                    # the message tail. The payload carries its own cursor.
                    yield ("event: message_deleted\n"
                           f"data: {json.dumps(dels)}\n\n")
                    last_frame = time.monotonic()
                if dels:
                    del_cursor = max(del_cursor, int(dels["cursor"]))

                now = time.monotonic()
                if room_check and now - last_room_check >= room_check:
                    last_room_check = now
                    if not await _stream_authorized(request):
                        return
                    try:
                        fresh = await asyncio.to_thread(_room_snapshot, username)
                    except Exception:  # noqa: BLE001 — metadata is best-effort
                        fresh = None
                    if fresh is not None:
                        # The first pass establishes the baseline the client
                        # already has from its own room-list load.
                        if snapshot is not None:
                            for frame in _room_delta_frames(snapshot, fresh):
                                yield f"event: room\ndata: {json.dumps(frame)}\n\n"
                        snapshot = fresh

                    if not await _stream_authorized(request):
                        return
                    try:
                        held = await asyncio.to_thread(_drafts_snapshot, username)
                    except Exception:  # noqa: BLE001 — best-effort, like rooms
                        held = None
                    if held is not None and held != drafts:
                        # No `id:`. This is auxiliary, and moving EventSource's
                        # resume cursor off the message tail would strand it.
                        # The whole set each time, not a delta: it is small,
                        # and a client that missed a frame while reconnecting
                        # would otherwise never learn a draft had gone.
                        drafts = held
                        yield ("event: drafts\n"
                               f"data: {json.dumps({'drafts': held})}\n\n")
                        last_frame = time.monotonic()

                    # Added *beside* the drafts frame, not in place of it. The
                    # inline `DraftCard` under the turn that composed a draft
                    # survives the inbox, and `GET /chat/events` carries the
                    # same `drafts` payload for the documented polling
                    # fallback — so that frame still has consumers.
                    if not await _stream_authorized(request):
                        return
                    try:
                        fresh_counts = await asyncio.to_thread(
                            _notifications_snapshot, username,
                        )
                    except Exception:  # noqa: BLE001 — best-effort, like drafts
                        fresh_counts = None
                    if fresh_counts is not None and fresh_counts != notif_counts:
                        # No `id:`. Auxiliary, like `room` and `drafts`: moving
                        # EventSource's resume cursor off the message tail here
                        # would strand it.
                        notif_counts = fresh_counts
                        yield ("event: notifications\n"
                               f"data: {json.dumps(fresh_counts)}\n\n")
                        last_frame = time.monotonic()

                if time.monotonic() - last_frame >= keepalive:
                    last_frame = time.monotonic()
                    yield ": ping\n\n"
                # This is the session-lived stream a browser tab always holds
                # open, so it is the one that made every shutdown run out the
                # graceful window. See `web_shutdown`.
                if not await web_shutdown.sleep_unless_shutdown(poll):
                    return
        finally:
            _room_stream_conn_delta(-1)

    return StreamingResponse(
        _authenticated_stream(request, _generate()),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@api_router.get("/admin/tasks/{task_id}/events")
async def admin_task_events(
    task_id: int, since_seq: int = 0, user: dict = Depends(_require_admin),
):
    """All events for a task — backs the admin in-flight task-detail view.

    A group-room task is refused to an admin the group does not admit with the
    chat routes' 404, the one an unknown task gets: being an admin grants no
    group membership (ISSUE-824).
    """
    from fastapi import HTTPException
    owner = await asyncio.to_thread(_task_owner, task_id)
    if owner is None or await asyncio.to_thread(
            _task_delivery_refused, task_id, user["username"]):
        raise HTTPException(status_code=404, detail="task not found")
    events = await asyncio.to_thread(_load_task_events, task_id, since_seq)
    return {"events": events}


# ---- Admin logs (ISSUE-203) ----
#
# A read path over operationally sensitive data — the app log carries whatever
# the daemon logged, and `task_logs` embeds truncated task results, so this sees
# across users. Three properties carry the safety:
#
#   1. Every route is `_require_admin`, which fails closed on a blank
#      /etc/istota/admins (unlike `Config.is_admin`'s permissive empty rule).
#   2. A request names a *source id*, never a path. The only place a path is
#      derived is `admin_logs.resolve_app_log_chain`, which confines every
#      candidate to the resolved log directory. Traversal is not reachable.
#   3. Records are returned as JSON data and rendered as text nodes. Nothing in
#      the pipeline treats log content as markup.

_LOG_PAGE_DEFAULT = 200
_LOG_PAGE_MAX = 1000

# Deliberately slower than the chat streams' ~200ms: a log tail is read at human
# pace and each poll is a file stat or an indexed `id >` scan.
_LOG_STREAM_POLL_SECONDS = 1.0
# ~15s of silence before a keepalive, so an idle tail behind a proxy with a
# short read timeout does not look like a dropped connection.
_LOG_STREAM_KEEPALIVE_TICKS = 15


@dataclass(frozen=True)
class _LogQuery:
    """Filters shared by the page and stream routes."""

    min_level: str | None = None
    q: str | None = None
    logger: str | None = None
    user_id: str | None = None
    task_id: int | None = None


def _log_query(
    level: str | None, q: str | None, logger_name: str | None,
    user_id: str | None, task_id: int | None,
) -> _LogQuery:
    from . import admin_logs

    def _clean(value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        return trimmed[:200] or None

    # An unmodelled level is rejected rather than passed through: it means
    # opposite things on the two sources (the file reader ranks an unknown level
    # above CRITICAL and would hide everything; the DB reader's IN-list goes
    # empty and returns *only* unmodelled rows), and neither is an error the
    # caller could tell from a genuinely empty log.
    min_level = _clean(level)
    if min_level is not None:
        min_level = min_level.upper()
        if min_level not in admin_logs.LEVELS:
            raise HTTPException(
                status_code=400,
                detail=f"unknown level {min_level!r}; expected one of "
                       f"{', '.join(admin_logs.LEVELS)}",
            )

    return _LogQuery(
        min_level=min_level,
        q=_clean(q),
        logger=_clean(logger_name),
        user_id=_clean(user_id),
        task_id=task_id,
    )


def _require_log_source(source_id: str):
    """Resolve a source id, or raise. Blocking — call via ``asyncio.to_thread``.

    ``list_sources`` stats the whole rotation chain and iterates the log
    directory, so this is real filesystem I/O and must not run on the loop.
    """
    from . import admin_logs

    source = admin_logs.get_source(_config, source_id)
    if source is None:
        raise HTTPException(status_code=404, detail="unknown log source")
    if not source.available:
        raise HTTPException(status_code=409, detail=source.detail)
    return source


def _read_log_page(source_id: str, limit: int, before: str | None, query: _LogQuery) -> dict:
    from istota import db
    from istota.webui import admin_logs

    if source_id == "app":
        chain = admin_logs.resolve_app_log_chain(_config)
        page = admin_logs.read_file_page(
            chain, limit=limit, before=before,
            min_level=query.min_level, q=query.q, logger=query.logger,
        )
        return page.to_dict()

    with db.get_db(_config.db_path) as conn:
        page = admin_logs.read_task_log_page(
            conn, limit=limit, before=before,
            min_level=query.min_level, q=query.q,
            user_id=query.user_id, task_id=query.task_id,
        )
    return page.to_dict()


def _validate_log_cursor(source_id: str, cursor: str) -> None:
    """Raise ``ValueError`` if ``cursor`` is not well-formed for the source.

    Shape only — no read. Used by the stream route, which must reject a bad
    cursor with a 400 before the response body starts.
    """
    from . import admin_logs

    if source_id == "app":
        chain = admin_logs.resolve_app_log_chain(_config)
        if not chain:
            return
        admin_logs.parse_file_cursor(chain, cursor)
        if not cursor.startswith(chain[0].name + ":"):
            raise ValueError("tail cursor must name the live log file")
        return

    try:
        if int(cursor) < 0:
            raise ValueError("malformed log cursor")
    except (TypeError, ValueError) as exc:
        raise ValueError("malformed log cursor") from exc


def _read_log_tail(source_id: str, cursor: str, query: _LogQuery) -> dict:
    from istota import db
    from istota.webui import admin_logs

    if source_id == "app":
        chain = admin_logs.resolve_app_log_chain(_config)
        tail = admin_logs.read_file_tail(
            chain, cursor,
            min_level=query.min_level, q=query.q, logger=query.logger,
        )
        return tail.to_dict()

    with db.get_db(_config.db_path) as conn:
        tail = admin_logs.read_task_log_tail(
            conn, cursor,
            min_level=query.min_level, q=query.q,
            user_id=query.user_id, task_id=query.task_id,
        )
    return tail.to_dict()


@api_router.get("/admin/logs/sources")
async def admin_log_sources(_: dict = Depends(_require_admin)):
    """The readable log sources for this deployment, available or not.

    An unavailable source is listed *with its reason* rather than hidden — "file
    logging is off" is the answer to "why is there nothing here", and omitting
    the row leaves the admin to guess.
    """
    from . import admin_logs

    sources = await asyncio.to_thread(admin_logs.list_sources, _config)
    return {"sources": [s.to_dict() for s in sources]}


@api_router.get("/admin/logs/{source_id}")
async def admin_log_page(
    source_id: str,
    limit: int = _LOG_PAGE_DEFAULT,
    before: str | None = None,
    level: str | None = None,
    q: str | None = None,
    logger_name: str | None = Query(None, alias="logger"),
    user_id: str | None = None,
    task_id: int | None = None,
    _: dict = Depends(_require_admin),
):
    """A page of records from ``source_id``, oldest-first."""
    await asyncio.to_thread(_require_log_source, source_id)
    limit = max(1, min(limit, _LOG_PAGE_MAX))
    query = _log_query(level, q, logger_name, user_id, task_id)
    try:
        return await asyncio.to_thread(_read_log_page, source_id, limit, before, query)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@api_router.get("/admin/logs/{source_id}/stream")
async def admin_log_stream(
    source_id: str,
    request: Request,
    cursor: str,
    level: str | None = None,
    q: str | None = None,
    logger_name: str | None = Query(None, alias="logger"),
    user_id: str | None = None,
    task_id: int | None = None,
    _: dict = Depends(_require_admin),
):
    """Live tail of ``source_id`` from ``cursor``.

    Polls the source rather than pushing, for the same reason the task and room
    streams do: the writer is a different process (the scheduler unit), so there
    is no in-process bus to subscribe to. Cadence is deliberately slower than the
    chat streams — a log tail is read at human pace and each poll is a file stat
    or an indexed `id >` scan.

    The frame carries its cursor *inside* the payload and sends no SSE ``id:``.
    A log cursor is not an integer for the file source (it is ``name:offset``),
    and EventSource's ``Last-Event-ID`` resume would otherwise hand back a value
    the client also has to reconcile with a ``reset``. The client re-opens with
    the cursor it last saw instead.
    """
    await asyncio.to_thread(_require_log_source, source_id)
    query = _log_query(level, q, logger_name, user_id, task_id)

    # Validate the cursor's *shape* up front: a StreamingResponse body cannot
    # turn a later exception into a 400, so a malformed cursor must fail before
    # the response starts rather than as a silently-dead stream. Deliberately a
    # parse rather than a read — a full read here would duplicate up to a
    # megabyte of file I/O (or a LIKE scan) whose result is then discarded.
    try:
        await asyncio.to_thread(_validate_log_cursor, source_id, cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def _generate():
        current = cursor
        idle = 0
        while True:
            if (await request.is_disconnected() or web_shutdown.is_shutting_down()
                    or not await _stream_authorized(request, admin=True)):
                return
            try:
                tail = await asyncio.to_thread(_read_log_tail, source_id, current, query)
            except ValueError:
                # The live file rotated out from under a cursor naming a file
                # that has since left the chain. Tell the client to re-seed.
                yield f"event: reset\ndata: {json.dumps({'reason': 'cursor expired'})}\n\n"
                return
            except Exception:  # noqa: BLE001 - a read error must not 500 mid-stream
                # Named `stream_error`, not `error`: EventSource already has a
                # built-in `error` event for connection failures, so a frame by
                # that name lands on the same listener and is indistinguishable
                # from a dropped socket — the payload would never be seen.
                logger.exception("admin log stream read failed (source=%s)", source_id)
                yield (
                    "event: stream_error\n"
                    f"data: {json.dumps({'error': 'log read failed'})}\n\n"
                )
                return

            current = tail["cursor"] or current
            if tail["records"] or tail["reset"]:
                idle = 0
                yield f"event: records\ndata: {json.dumps(tail)}\n\n"
            else:
                idle += 1
                if idle >= _LOG_STREAM_KEEPALIVE_TICKS:
                    idle = 0
                    yield ": ping\n\n"
            # See `web_shutdown`: end on a stop signal rather than be cancelled.
            if not await web_shutdown.sleep_unless_shutdown(_LOG_STREAM_POLL_SECONDS):
                return

    return StreamingResponse(
        _authenticated_stream(request, _generate(), admin=True),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@api_router.get("/admin/browsers")
async def admin_browser_instances(_: dict = Depends(_require_admin)):
    from .admin_browsers import current

    return JSONResponse(await current(_config), headers={"Cache-Control": "no-store"})


_CONSOLE_TICKET_BODY_LIMIT = 4096
_CONSOLE_USER_MAX_CHARS = 256


def _console_refusal(status: int, error: str, detail: str) -> JSONResponse:
    return JSONResponse({"error": error, "detail": detail}, status_code=status, headers=_NO_STORE)


def _console_user(value) -> str | None:
    if not isinstance(value, str) or not value or len(value) > _CONSOLE_USER_MAX_CHARS:
        return None
    if any(unicodedata.category(char) == "Cc" for char in value):
        return None
    return value


@api_router.post("/admin/browsers/console-ticket")
async def admin_browser_console_ticket(request: Request, user: dict = Depends(_require_admin),
                                       _csrf: None = Depends(_verify_origin)):
    """A single-use ticket for the console relay, bound to this admin and session.

    The step-up proof is redeemed last, so a refusal the admin must fix first
    does not spend it. No refusal echoes the requested user id.
    """
    from . import admin_browser_console as console

    admin = user["username"]
    target = None

    def refuse(status: int, error: str, detail: str) -> JSONResponse:
        console.log_refused(admin, target, error)
        return _console_refusal(status, error, detail)

    try:
        raw = await read_bounded_body(request, _CONSOLE_TICKET_BODY_LIMIT)
    except BodyError as exc:
        if exc.status == 413:
            return refuse(413, "too_large", "The request is larger than 4 KiB.")
        return refuse(400, "invalid_body", "The request was interrupted.")
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return refuse(400, "invalid_body", "The request body is not JSON.")
    if not isinstance(body, dict):
        return refuse(400, "invalid_body", "The request body must be a JSON object.")
    target = _console_user(body.get("user"))
    if target is None:
        return refuse(400, "invalid_user", "That is not a user id.")
    if not _config.browser.enabled:
        return refuse(404, "browser_disabled", "The browser is not enabled on this instance.")
    if not await _live_identity(admin):
        return refuse(
            403, "admin_identity_required",
            "Opening a browser console needs an admin with a live email sign-in identity.",
        )
    if console.RELAYS.full():
        return refuse(429, "console_limit", "Too many consoles are open. Close one and try again.")
    refusal = await _require_step_up(request, body, "admin_browser_console")
    if refusal is not None:
        reason = json.loads(refusal.body).get("reason")
        console.log_refused(admin, target, f"step_up_{reason}")
        return refusal
    ticket = console.TICKETS.mint(admin, _step_up_session(request), target)
    console.logger.info("browser_console_ticket admin=%r user=%r", admin, target)
    return JSONResponse({"ticket": ticket, "expires_in": console.TICKET_TTL_SECONDS}, headers=_NO_STORE)


@app.websocket("/istota/api/admin/browsers/console")
async def admin_browser_console_relay(websocket: WebSocket):
    """Relay RFB bytes between the page and one user's x11vnc socket.

    Accepted first and refused by close code: uvicorn turns a pre-accept close
    into an HTTP 403 the page sees only as 1006. The checks are inline, since
    the `Depends` exception handlers answer with a JSON body a websocket never
    sends. The session id is read, never minted: a websocket cannot write the
    cookie.
    """
    from . import admin_browser_console as console

    await websocket.accept()
    admin = None
    try:
        user = await asyncio.to_thread(_require_api_auth, websocket)
        admin = user["username"]
        if not _user_is_web_admin(admin):
            raise _ForbiddenException("admin only")
        _verify_origin(websocket)
    except (_UnauthorizedException, _ForbiddenException):
        console.log_refused(admin, None, console.CLOSE_FORBIDDEN)
        await websocket.close(console.CLOSE_FORBIDDEN)
        return

    # Before the ticket is read, so a refused connect leaves it for a retry.
    if not console.RELAYS.try_acquire():
        console.log_refused(admin, None, console.CLOSE_TOO_MANY)
        await websocket.close(console.CLOSE_TOO_MANY)
        return
    try:
        ticket = await console.read_ticket(websocket)
        if ticket is None:
            console.log_refused(admin, None, console.CLOSE_BAD_FRAME)
            await websocket.close(console.CLOSE_BAD_FRAME)
            return
        session_id = websocket.session.get("session_id")
        # Redeemed even without a session id, so the ticket is spent either way.
        target = console.TICKETS.redeem(ticket, admin, session_id if isinstance(session_id, str) else "")
        if target is None:
            console.log_refused(admin, None, console.CLOSE_UNAUTHORIZED)
            await websocket.close(console.CLOSE_UNAUTHORIZED)
            return
        await console.relay(
            websocket, admin, target,
            authorized=lambda: _stream_authorized(websocket, admin=True),
        )
    except Exception as exc:
        console.logger.info("browser_console_error admin=%r user=- err=%s", admin, type(exc).__name__)
        with contextlib.suppress(Exception):
            await websocket.close(console.CLOSE_ERROR)
    finally:
        console.RELAYS.release()


@api_router.get("/admin/config")
async def admin_config(_: dict = Depends(_require_admin)):
    """The loaded config, sectioned and credential-redacted, plus what the
    editor needs.

    Shaped field-by-field (dotted key + type + secret flag) rather than as a
    TOML dump so the same payload backs the config editor's form. The file
    itself is read for its digest, which keys are in it and the problems a
    check of it reports (in a child process, once per digest), and
    `managed.json` for who owns each resource, read fail-closed.
    """
    from istota.config_editor import applier
    from istota.config_editor import check as config_check

    from . import admin_config_view

    text = digest = check = managed = None
    if _config.config_path is not None:
        config_path = Path(_config.config_path)
        data = await asyncio.to_thread(_read_config_bytes, config_path)
        if data is not None:
            digest = hashlib.sha256(data).hexdigest()
            text = data.decode("utf-8", errors="replace")
            check = await config_check.check_current(text, digest)
        managed = await asyncio.to_thread(applier.read_managed, config_path.parent)
    await asyncio.to_thread(_install_model_caches)
    view = await asyncio.to_thread(
        admin_config_view.build_config_view, _config,
        document=text, document_digest=digest, check=check, managed=managed,
        applier=applier.detect(_config), started_at=_started_at,
    )
    return _no_store(view)


# The web process's start time, for the config editor: after a change is
# applied the page waits for this to pass the request's `finished_at`, so it
# never reports the state from before the restart as the result.
_started_at: str | None = None

_CONFIG_CHANGE_BODY_LIMIT = 256 * 1024
_CONFIG_CHANGE_KEYS = frozenset({
    "base_digest", "ops", "raw", "secrets", "move_to_file", "admins", "confirm", "step_up",
})
_CONFIG_REQUEST_ID = re.compile(r"[1-9][0-9]{0,17}")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _no_store(payload, status_code: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status_code, headers={"Cache-Control": "no-store"})


class _ConfigRefusal(Exception):
    """A config editor route's refusal, `{error, detail, ...}`, never echoing input."""

    def __init__(self, status: int, error: str, detail: str, **extra):
        super().__init__(error)
        self.status, self.error, self.detail, self.extra = status, error, detail, extra

    def response(self) -> JSONResponse:
        return _no_store({"error": self.error, "detail": self.detail, **self.extra}, self.status)


def _read_config_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


async def _read_config_change_body(request: Request) -> dict:
    """The change set as a JSON object, bounded at 256 KiB."""
    body = await _read_config_json(
        request, _CONFIG_CHANGE_BODY_LIMIT,
        "The change is larger than 256 KiB, or did not say its size.",
    )
    if set(body) - _CONFIG_CHANGE_KEYS:
        raise _ConfigRefusal(400, "invalid_change", "The change set has a field this editor does not read.",
                             errors=["the change set has a field this editor does not read"], problems=[])
    return body


async def _read_config_json(request: Request, limit: int, too_large: str) -> dict:
    """A config route's body as a JSON object, bounded at `limit` bytes.

    Built on `request_guards.read_bounded_body`, whose errors are worded for
    an upload, so neither that wording nor a 422 carrying the input comes back.
    """
    try:
        raw = await read_bounded_body(request, limit)
    except BodyError as exc:
        if exc.status == 413:
            raise _ConfigRefusal(413, "too_large", too_large) from None
        raise _ConfigRefusal(400, "invalid_body", "The request was interrupted.") from None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _ConfigRefusal(400, "invalid_body", "The request body is not JSON.") from None
    if not isinstance(body, dict):
        raise _ConfigRefusal(400, "invalid_body", "The request body must be a JSON object.")
    return body


async def _live_identity(user_id: str) -> bool:
    """Whether the user has a native sign-in identity that is not disabled."""
    identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, user_id)
    return identity is not None and not identity.disabled


async def _require_config_identity(user_id: str, doing: str = "Changing the configuration") -> None:
    if not await _live_identity(user_id):
        raise _ConfigRefusal(
            403, "admin_identity_required",
            f"{doing} needs an admin with a live email sign-in identity.",
        )


async def _current_config_file() -> tuple[Path, str, str]:
    """The live `config.toml`: its path, text and sha256."""
    path = Path(_config.config_path) if _config is not None and _config.config_path else None
    data = await asyncio.to_thread(_read_config_bytes, path) if path is not None else None
    if path is None or data is None:
        raise _ConfigRefusal(409, "no_applier", "There is no config.toml for this process to change.")
    return path, data.decode("utf-8", errors="replace"), hashlib.sha256(data).hexdigest()


def _check_base_digest(body: dict, digest: str) -> None:
    if body.get("base_digest") != digest:
        raise _ConfigRefusal(
            409, "config_changed",
            "config.toml changed since the page loaded. Reload to see the current values.",
            digest=digest,
        )


def _touched_resources(preview) -> list[str]:
    touched = []
    if preview.changed_keys:
        touched.append("config")
    if preview.file_secrets or preview.moves:
        touched.append("secrets")
    if preview.admins_changed:
        touched.append("admins")
    return touched


async def _check_managed(config_path: Path, preview) -> None:
    from istota.config_editor import applier

    from .admin_config_view import managed_state

    state = managed_state(await asyncio.to_thread(applier.read_managed, config_path.parent))
    managed = [resource for resource in _touched_resources(preview) if state[resource]["managed"]]
    if managed:
        raise _ConfigRefusal(
            409, "managed",
            "A plan manages part of this change, and its next run would revert it. Change it there.",
            resources=managed,
        )


async def _preview_config_change(user_id: str, body: dict, text: str, *, extra_problems=()):
    """`edits.preview` of `body` against `text`; a change set it cannot read is a 400."""
    from istota.config_editor import check as config_check
    from istota.config_editor import edits

    try:
        preview = await edits.preview(
            text, body, config=_config, acting_admin=user_id, run_check=config_check.run_check,
        )
    except edits.ChangeError as exc:
        raise _ConfigRefusal(400, "invalid_change", "The change cannot be read.",
                             errors=[str(exc)], problems=[]) from None
    preview.problems.extend(extra_problems)
    return preview


def _preview_payload(preview, digest: str) -> dict:
    return {**preview.as_json(), "base_digest": digest}


@api_router.post("/admin/config/preview")
async def admin_config_preview(
    request: Request, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """What a change set would do: the redacted diff, problems, risky keys.

    Answers 200 with blocking problems and errors in the body, so the review
    dialog can show them against their keys; only a change set that cannot be
    read at all is a 400. No step-up: nothing is stored.
    """
    try:
        body = await _read_config_change_body(request)
        await _require_config_identity(user["username"])
        config_path, text, digest = await _current_config_file()
        _check_base_digest(body, digest)
        preview = await _preview_config_change(user["username"], body, text)
        await _check_managed(config_path, preview)
    except _ConfigRefusal as refusal:
        return refusal.response()
    return _no_store(_preview_payload(preview, digest))


def _open_config_request_id() -> int | None:
    from istota import db

    with db.get_db(_config.db_path) as conn:
        row = conn.execute(
            "SELECT id FROM config_change_requests WHERE status IN ('pending','taken','building')"
        ).fetchone()
    return row[0] if row else None


def _create_config_request(preview, user_id: str, digest: str) -> int:
    from istota import db
    from istota.config_editor import requests as config_requests

    with db.get_db(_config.db_path) as conn:
        return config_requests.create(conn, preview, admin_id=user_id, base_digest=digest)


@api_router.post("/admin/config/requests", status_code=202)
async def admin_config_submit(
    request: Request, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """Store a change for the host applier and touch its trigger file.

    Everything preview checks, plus the applier, managed resources, the open
    request, the typed confirmations and step-up, which is redeemed last so a
    refusal the admin must fix first does not spend their code.
    """
    user_id = user["username"]
    try:
        body = await _read_config_change_body(request)
        await _require_config_identity(user_id)
        _require_config_applier()
        config_path, text, digest = await _current_config_file()
        _check_base_digest(body, digest)
        preview = await _preview_config_change(user_id, body, text)
        return await _submit_config_preview(
            request, body, preview, user_id=user_id, config_path=config_path, digest=digest,
        )
    except _ConfigRefusal as refusal:
        return refusal.response()


def _require_config_applier() -> None:
    from istota.config_editor import applier

    found = applier.detect(_config)
    if not found["available"]:
        raise _ConfigRefusal(409, "no_applier", found["reason"])


async def _submit_config_preview(
    request: Request, body: dict, preview, *, user_id: str, config_path: Path, digest: str,
    kind: str = "admin_config_change",
) -> JSONResponse:
    """Store an already-built `Preview` for the host applier and touch its trigger.

    The checks every config submission shares, in their order: blocked and
    no-op refusals, managed resources, the open request, the typed
    confirmations, then step-up, redeemed last so a refusal the admin must fix
    first does not spend their code, and the durable row. `body` carries
    `confirm` and `step_up`; the applier and the base digest are the caller's
    to have checked. Raises `_ConfigRefusal`; a step-up refusal is returned.
    """
    from istota.config_editor import applier, edits
    from istota.config_editor import requests as config_requests
    from istota.credentials import store as credential_store

    if preview.blocked:
        raise _ConfigRefusal(400, "invalid_change", "The change has problems to fix first.",
                             errors=preview.errors, problems=preview.blocking)
    if not preview.changed:
        raise _ConfigRefusal(400, "invalid_change", "The change set changes nothing.",
                             errors=["the change set changes nothing"], problems=[])
    await _check_managed(config_path, preview)
    open_id = await asyncio.to_thread(_open_config_request_id)
    if open_id is not None:
        raise _ConfigRefusal(409, "request_open", "A change is already waiting for the host.", id=open_id)
    confirmed = body.get("confirm") or []
    if not isinstance(confirmed, list) or not all(isinstance(item, str) for item in confirmed):
        raise _ConfigRefusal(400, "invalid_change", "confirm is not a list of keys.",
                             errors=["confirm is not a list of keys"], problems=[])
    unconfirmed = sorted(set(preview.risky_keys) - set(confirmed))
    if unconfirmed:
        raise _ConfigRefusal(409, "confirm_required", "Confirm the risky changes first.", keys=unconfirmed)
    refusal = await _require_step_up(request, body, "admin_config_change")
    if refusal is not None:
        return refusal
    try:
        request_id = await asyncio.to_thread(_create_config_request, preview, user_id, digest)
    except config_requests.RequestOpen as exc:
        raise _ConfigRefusal(409, "request_open", "A change is already waiting for the host.", id=exc.id) from None
    except credential_store.SecretKeyMissingError:
        raise _ConfigRefusal(
            503, "secret_key_unavailable",
            "The credential master key is not available to the web process, so the change "
            "cannot be stored.",
        ) from None
    logger.info(
        "%s admin=%s request=%d sections=[%s] keys=%d secrets=[%s] admins_changed=%s",
        kind, user_id, request_id, ",".join(preview.changed_sections), preview.changed_keys,
        ",".join(sorted({edits.loggable_secret_name(name) for name in preview.secret_names})),
        preview.admins_changed,
    )
    try:
        await asyncio.to_thread(applier.trigger, request_id)
    except OSError as exc:
        # The host's timer takes a pending request within five minutes anyway.
        logger.warning("config request %d: trigger file not written: %s", request_id,
                       exc.strerror or type(exc).__name__)
    return _no_store({"id": request_id}, 202)


_CONFIG_BACKUP_BODY_LIMIT = 64 * 1024
_CONFIG_BACKUP_KEYS = frozenset({"keyfile", "step_up"})
# A gathered or built backup's refusal: the status, keyed by `BackupError.code`.
# Every message is the module's own fixed text, never a value.
_CONFIG_BACKUP_STATUS = {
    "too_large": 413,
    "keyfile_invalid": 400,
    "request_open": 409,
    "state_changed": 409,
    "config_unreadable": 409,
    "unreadable_secret": 409,
    "invalid_saved_credential": 409,
}
_VAULT_UNAVAILABLE = ("vault_unavailable", "Install the vault extra to write an encrypted backup.")


def _config_backup_keyfile(body: dict) -> bytes | None:
    """The optional key file, strict base64 of a KeePass XML key file."""
    from istota.credentials import kdbx_export

    raw = body.get("keyfile")
    if raw is None:
        return None
    refusal = _ConfigRefusal(400, "keyfile_invalid", "The key file is not a KeePass XML key file.")
    # 4 KiB decoded is at most 5464 base64 characters.
    if not isinstance(raw, str) or not raw or len(raw) > 5464:
        raise refusal
    try:
        keyfile = base64.b64decode(raw.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error):
        raise refusal from None
    try:
        invalid = kdbx_export.keyfile_refusal(keyfile)
    except credential_read.VaultLibraryMissing:
        raise _ConfigRefusal(503, *_VAULT_UNAVAILABLE) from None
    if invalid:
        raise refusal
    return keyfile


def _config_backup_limit(conn, user_id: str) -> None:
    """The per-admin export limit the credential export counts, as a refusal."""
    try:
        _export_limit(conn, user_id)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        raise _ConfigRefusal(
            429, "export_rate_limited", "The daily export limit is reached.",
            next_allowed_at=detail.get("next_allowed_at"),
        ) from None


def _config_backup_preflight(user_id: str) -> None:
    """What refuses before the step-up is redeemed, so the code is not spent."""
    from istota import db
    from istota.config_editor import backup

    if not backup.encrypted_backup_available():
        raise _ConfigRefusal(503, *_VAULT_UNAVAILABLE)
    with db.get_db(_config.db_path) as conn:
        _config_backup_limit(conn, user_id)
    if _open_config_request_id() is not None:
        raise _ConfigRefusal(
            409, "request_open", "A configuration change is waiting to be applied; back up after it finishes.",
        )


def _build_config_backup(user_id: str, keyfile: bytes | None, ip: str | None) -> tuple[dict, dict]:
    """Gather, encrypt and record one installation backup, under the export slot.

    The success audit row and the notices are written only once the finished
    file has passed every limit, in one transaction with the limit's recheck.
    """
    from istota import db
    from istota.config_editor import backup
    from istota.credentials import audit, kdbx_export
    from istota.notifications.resolvers import task_alert
    from istota.notifications.store import hand_to_daemon

    if not kdbx_export.EXPORT_SLOT.acquire(timeout=30):
        raise _ConfigRefusal(503, "backup_busy", "Another export is running. Try again in a minute.")
    try:
        with db.get_db(_config.db_path) as conn:
            _config_backup_limit(conn, user_id)
        try:
            bundle = backup.gather_backup(
                Path(_config.config_path), backup.deployment_secrets_dir(), db_path=_config.db_path,
            )
            password = kdbx_export.generate_export_password()
            data = backup.build_installation_kdbx(bundle, password=password, keyfile=keyfile)
        except backup.BackupError as exc:
            raise _ConfigRefusal(_CONFIG_BACKUP_STATUS.get(exc.code, 409), exc.code, str(exc)) from None
        except credential_read.VaultLibraryMissing:
            raise _ConfigRefusal(503, *_VAULT_UNAVAILABLE) from None
        now = datetime.now(timezone.utc)
        summary = bundle.summary()
        counts = {
            "file_credentials": summary["file_credentials"],
            "inline_credentials": summary["inline_credentials"],
            "omissions": len(summary["omissions"]),
        }
        notice = (
            f"{user_id} downloaded an encrypted backup of this instance's configuration and "
            f"installation credentials at {now.strftime('%Y-%m-%d %H:%M')} UTC. If no admin did this, "
            "sign out everywhere and replace the installation's credentials."
        )
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Another web process can finish an export while this one builds.
            _config_backup_limit(conn, user_id)
            audit.record(conn, user_id, action="export", actor=f"web:{user_id}", detail={
                "scope": "installation_config", **counts, "keyfile": keyfile is not None, "ip": ip,
            })
            audit_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            recipients = sorted(set(_config.admin_users or ()) | {user_id})
            hand_to_daemon(conn, [
                task_alert.write(
                    conn, admin_id, dedup_key=f"config-backup-exported:{audit_id}",
                    title="The configuration was backed up", body=notice, severity="warning",
                )
                for admin_id in recipients
            ])
        payload = {
            "filename": f"istota-config-{now.strftime('%Y%m%dT%H%M%SZ')}.kdbx",
            "file": base64.b64encode(data).decode("ascii"),
            "password": password,
            "summary": summary,
        }
        return payload, counts
    finally:
        kdbx_export.EXPORT_SLOT.release()


@api_router.post("/admin/config/backup")
async def admin_config_backup(
    request: Request, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """The saved configuration and installation credentials, as an encrypted KDBX.

    Returns the file, its generated password and a count summary; never a
    credential value outside the encrypted bytes. Everything that can refuse
    without the work refuses before the step-up is redeemed.
    """
    user_id = user["username"]
    try:
        body = await _read_config_json(
            request, _CONFIG_BACKUP_BODY_LIMIT, "The request is larger than 64 KiB, or did not say its size.",
        )
        if set(body) - _CONFIG_BACKUP_KEYS:
            raise _ConfigRefusal(400, "invalid_body", "The request has a field a backup does not read.")
        await _require_config_identity(user_id, "Backing up the configuration")
        if _config.config_path is None or not Path(_config.config_path).is_file():
            raise _ConfigRefusal(409, "config_unreadable", "There is no config.toml to back up.")
        keyfile = _config_backup_keyfile(body)
        await asyncio.to_thread(_config_backup_preflight, user_id)
        refusal = await _require_step_up(request, body, "admin_config_backup")
        if refusal is not None:
            logger.info("admin_config_backup admin=%s result=step_up_refused", user_id)
            return refusal
        payload, counts = await asyncio.to_thread(
            _build_config_backup, user_id, keyfile, _client_ip(request),
        )
    except _ConfigRefusal as refusal:
        logger.info("admin_config_backup admin=%s result=%s", user_id, refusal.error)
        return refusal.response()
    except Exception as exc:
        logger.error("admin_config_backup admin=%s result=error type=%s", user_id, type(exc).__name__)
        return _no_store({"error": "backup_failed", "detail": "The backup could not be made."}, 500)
    logger.info(
        "admin_config_backup admin=%s result=ok file_credentials=%d inline_credentials=%d omissions=%d",
        user_id, counts["file_credentials"], counts["inline_credentials"], counts["omissions"],
    )
    return JSONResponse(payload, headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


# Base64 of an 8 MiB archive plus the key file and selection, with room to spare.
_CONFIG_RESTORE_BODY_LIMIT = 12 * 1024 * 1024
_CONFIG_RESTORE_PREVIEW_KEYS = frozenset({
    "format", "file", "password", "keyfile", "base_digest", "restore_config", "selected",
})
# Separate from `_CONFIG_CHANGE_KEYS`: the ordinary edit routes take no files or passwords.
_CONFIG_RESTORE_SUBMIT_KEYS = _CONFIG_RESTORE_PREVIEW_KEYS | {
    "input_digest", "preview_digest", "confirm", "step_up",
}
_CONFIG_RESTORE_PASSWORD_MAX_CHARS = 4096
_CONFIG_RESTORE_SELECTED_MAX_CHARS = 1024
# A restore preview says whether an uploaded value equals the current one, and
# the uploader picks the KDF cost, so each request is a guess. Both routes and
# every refusal count, a wrong password included.
_CONFIG_RESTORE_WINDOW_SECONDS = 600
_CONFIG_RESTORE_MAX_PER_ADMIN = 10
_config_restore_window = SlidingWindow(_CONFIG_RESTORE_WINDOW_SECONDS, _CONFIG_RESTORE_MAX_PER_ADMIN)
# An opened or read backup's refusal, keyed by `BackupError.code`.
_CONFIG_RESTORE_STATUS = {
    "too_large": 413,
    "invalid_backup": 400,
    "plaintext_secrets": 400,
    "backup_locked": 400,
    "keyfile_invalid": 400,
    "vault_unavailable": 503,
    "backup_busy": 503,
    "backup_timeout": 503,
    "backup_unavailable": 503,
    "unreadable_secret": 409,
}


@dataclass
class _RestoreInput:
    fmt: str
    data: bytes = _dc_field(repr=False)
    password: str | None = _dc_field(repr=False)
    keyfile: bytes | None = _dc_field(repr=False)
    restore_config: bool
    selected: list[str]

    def digest(self) -> str:
        from istota.config_editor import backup

        return backup.restore_input_digest(
            self.data, fmt=self.fmt, restore_config=self.restore_config, selected=self.selected,
        )


def _strict_base64(raw: str, max_bytes: int, refusal: _ConfigRefusal, too_large: _ConfigRefusal) -> bytes:
    if not isinstance(raw, str) or not raw:
        raise refusal
    if len(raw) > 4 * math.ceil(max_bytes / 3):
        raise too_large
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error):
        raise refusal from None


def _read_restore_input(body: dict) -> _RestoreInput:
    """A restore body's upload, unlock material and selection, checked for
    shape only. Every refusal is fixed text; nothing uploaded is echoed."""
    from istota.config_editor import backup
    from istota.credentials.kdbx_import import VAULT_MAX_ENTRIES, VAULT_READ_CAP_BYTES

    def invalid(detail: str) -> _ConfigRefusal:
        return _ConfigRefusal(400, "invalid_body", detail)

    fmt = body.get("format")
    if fmt not in ("toml", "kdbx"):
        raise invalid('format is "toml" or "kdbx".')
    cap = backup.CONFIG_MAX_BYTES if fmt == "toml" else VAULT_READ_CAP_BYTES
    what = "configuration" if fmt == "toml" else "encrypted file"
    data = _strict_base64(
        body.get("file"), cap, invalid("file is not strict base64."),
        _ConfigRefusal(413, "too_large", f"The backup's {what} is over its limit of {cap} bytes."),
    )
    restore_config = body.get("restore_config", True)
    if not isinstance(restore_config, bool):
        raise invalid("restore_config is true or false.")
    selected = body.get("selected") or []
    if (
        not isinstance(selected, list) or len(selected) > VAULT_MAX_ENTRIES
        or not all(isinstance(item, str) and 0 < len(item) <= _CONFIG_RESTORE_SELECTED_MAX_CHARS
                   for item in selected)
    ):
        raise invalid("selected is not a list of credential ids.")
    selected = sorted(set(selected))
    password = body.get("password")
    raw_keyfile = body.get("keyfile")
    if fmt == "toml":
        if password is not None or raw_keyfile is not None or selected or not restore_config:
            raise invalid("A plain backup restores the configuration only, with no password or credentials.")
        return _RestoreInput(fmt, data, None, None, True, [])
    if password is not None and (
        not isinstance(password, str) or len(password) > _CONFIG_RESTORE_PASSWORD_MAX_CHARS
    ):
        raise invalid("password is not a string.")
    keyfile = None
    if raw_keyfile is not None:
        keyfile_refusal = _ConfigRefusal(400, "keyfile_invalid", "The key file is not one Istota can use.")
        keyfile = _strict_base64(raw_keyfile, 4096, keyfile_refusal, keyfile_refusal)
    if not password and keyfile is None:
        raise _ConfigRefusal(400, "backup_locked", "Wrong password or key file.")
    return _RestoreInput(fmt, data, password, keyfile, restore_config, selected)


def _admit_restore(user_id: str) -> None:
    if not _config_restore_window.admit(user_id, time.monotonic()):
        raise _ConfigRefusal(
            429, "restore_rate_limited",
            f"Too many restore attempts; try again within {_CONFIG_RESTORE_WINDOW_SECONDS // 60} minutes.",
        )


def _restore_refusal(exc) -> _ConfigRefusal:
    return _ConfigRefusal(_CONFIG_RESTORE_STATUS.get(exc.code, 400), exc.code, str(exc))


async def _open_restore_bundle(inp: _RestoreInput):
    """The upload as a bundle: a plain file read here, an encrypted one in the
    decrypt worker behind the installation's one slot, which refuses at once
    when busy."""
    from istota.config_editor import backup

    try:
        if inp.fmt == "toml":
            return backup.read_plain_backup(inp.data)
        if not inp.data.startswith(backup.KDBX_SIGNATURE):
            raise backup.BackupError("invalid_backup", "The file is not an encrypted Istota backup.")
        if not backup.encrypted_backup_available():
            raise backup.BackupError("vault_unavailable", "Install the vault extra to open encrypted backups.")
        return await backup.open_installation_backup(
            inp.data, password=inp.password, keyfile=inp.keyfile, db_path=_config.db_path,
        )
    except backup.BackupError as exc:
        raise _restore_refusal(exc) from None


_RESTORE_NOTES = {
    "toml": (
        "A plain backup restores the configuration only. It replaces the whole file, so a "
        "setting it does not hold returns to its default; credentials stay as they are now."
    ),
    "kdbx": (
        "Restoring the configuration replaces the whole file, so a setting the backup does not "
        "hold returns to its default. Credentials you do not select stay as they are now."
    ),
}


async def _build_config_restore(user_id: str, inp: _RestoreInput, text: str, digest: str):
    """The restore's `Preview`, built server-side from the reopened upload,
    and its public response. No decrypted value is in the response: selected
    credentials reach the `Preview` only, which seals them on submission."""
    from istota.config_editor import backup, edits

    bundle = await _open_restore_bundle(inp)
    config_dir = Path(_config.config_path).parent
    try:
        current_files = await asyncio.to_thread(
            backup.current_secret_files, backup.deployment_secrets_dir(),
        )
        current_push_key = push_key_error = None
        if bundle.push_key is not None:
            # A broken live key makes the key's row host only, not the restore.
            try:
                current_push_key = await asyncio.to_thread(
                    backup.current_push_key, backup.default_push_key_path(config_dir),
                )
            except backup.BackupError as exc:
                push_key_error = str(exc)
        credentials = backup.credential_statuses(
            bundle, text, current_files, restore_config=inp.restore_config,
            config_dir=config_dir, current_push_key=current_push_key,
            current_push_key_error=push_key_error,
        )
        selectable = {row["id"] for row in credentials if row["selectable"]}
        if set(inp.selected) - selectable:
            raise _ConfigRefusal(
                400, "invalid_selection",
                "The selection names a credential this restore cannot write; preview again.",
            )
        change_set, warnings = backup.restore_change_set(
            bundle, text, restore_config=inp.restore_config, selected=inp.selected,
            base_digest=digest, current_files=current_files,
            config_dir=config_dir, current_push_key=current_push_key,
        )
    except backup.BackupError as exc:
        raise _restore_refusal(exc) from None
    except edits.ChangeError as exc:
        raise _ConfigRefusal(400, "invalid_change", "The backup cannot be restored onto this configuration.",
                             errors=[str(exc)], problems=[]) from None
    preview = await _preview_config_change(user_id, change_set, text, extra_problems=warnings)
    payload = _preview_payload(preview, digest)
    public = {
        "preview": {key: value for key, value in payload.items() if key != "running_tasks"},
        "credentials": credentials,
        "note": _RESTORE_NOTES[inp.fmt],
    }
    return preview, {
        "preview": payload,
        "input_digest": inp.digest(),
        "preview_digest": backup.preview_digest(public),
        "credentials": credentials,
        "note": public["note"],
    }


async def _read_restore_body(request: Request, keys: frozenset) -> dict:
    body = await _read_config_json(
        request, _CONFIG_RESTORE_BODY_LIMIT, "The restore is larger than 12 MiB, or did not say its size.",
    )
    if set(body) - keys:
        raise _ConfigRefusal(400, "invalid_body", "The request has a field a restore does not read.")
    return body


@api_router.post("/admin/config/restore/preview")
async def admin_config_restore_preview(
    request: Request, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """What restoring an uploaded backup would do, previewed.

    Read-only: nothing is stored and no step-up is asked, but each request
    spends the admin's restore budget (`_admit_restore`), shared with the
    submit route. Returns the editor's
    preview, each credential the backup holds with its status and no value,
    and the two digests a submit must send back. Blocking problems answer 200
    in the body, as the ordinary preview does.
    """
    user_id = user["username"]
    try:
        _admit_restore(user_id)
        body = await _read_restore_body(request, _CONFIG_RESTORE_PREVIEW_KEYS)
        await _require_config_identity(user_id, "Restoring the configuration")
        inp = _read_restore_input(body)
        config_path, text, digest = await _current_config_file()
        _check_base_digest(body, digest)
        preview, payload = await _build_config_restore(user_id, inp, text, digest)
        await _check_managed(config_path, preview)
    except _ConfigRefusal as refusal:
        logger.info("admin_config_restore_preview admin=%s result=%s", user_id, refusal.error)
        return refusal.response()
    logger.info(
        "admin_config_restore_preview admin=%s result=ok credentials=%d selected=%d",
        user_id, len(payload["credentials"]), len(inp.selected),
    )
    return _no_store(payload)


@api_router.post("/admin/config/restore/requests", status_code=202)
async def admin_config_restore_submit(
    request: Request, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """Queue a reviewed restore as an ordinary config change request.

    The upload and unlock material are sent again and the restore rebuilt
    here; its input and its regenerated preview must match the digests the
    preview returned, then every submission check runs again
    (`_submit_config_preview`). A busy decrypt slot refuses before the step-up
    is redeemed.
    """
    user_id = user["username"]
    try:
        _admit_restore(user_id)
        body = await _read_restore_body(request, _CONFIG_RESTORE_SUBMIT_KEYS)
        await _require_config_identity(user_id, "Restoring the configuration")
        _require_config_applier()
        inp = _read_restore_input(body)
        config_path, text, digest = await _current_config_file()
        _check_base_digest(body, digest)
        stale = _ConfigRefusal(
            409, "preview_changed", "The restore differs from the one reviewed. Preview it again.",
        )
        if body.get("input_digest") != inp.digest():
            raise stale
        preview, payload = await _build_config_restore(user_id, inp, text, digest)
        if body.get("preview_digest") != payload["preview_digest"]:
            raise stale
        response = await _submit_config_preview(
            request, body, preview, user_id=user_id, config_path=config_path, digest=digest,
            kind="admin_config_restore",
        )
    except _ConfigRefusal as refusal:
        logger.info("admin_config_restore admin=%s result=%s", user_id, refusal.error)
        return refusal.response()
    if response.status_code != 202:
        logger.info("admin_config_restore admin=%s result=step_up_refused", user_id)
    return response


def _config_request_id(raw: str) -> int:
    if not _CONFIG_REQUEST_ID.fullmatch(raw):
        raise _ConfigRefusal(404, "not_found", "No such request.")
    return int(raw)


def _read_config_request(request_id: int) -> dict | None:
    from istota import db
    from istota.config_editor import requests as config_requests

    with db.get_db(_config.db_path) as conn:
        return config_requests.get(conn, request_id)


@api_router.get("/admin/config/requests")
async def admin_config_requests(limit: int = 50, _: dict = Depends(_require_admin)):
    from istota import db
    from istota.config_editor import requests as config_requests

    def read():
        with db.get_db(_config.db_path) as conn:
            return config_requests.list_recent(conn, limit)

    return _no_store({"requests": await asyncio.to_thread(read)})


@api_router.get("/admin/config/requests/{request_id}")
async def admin_config_request(request_id: str, _: dict = Depends(_require_admin)):
    try:
        found = await asyncio.to_thread(_read_config_request, _config_request_id(request_id))
        if found is None:
            raise _ConfigRefusal(404, "not_found", "No such request.")
    except _ConfigRefusal as refusal:
        return refusal.response()
    return _no_store(found)


@api_router.post("/admin/config/requests/{request_id}/cancel")
async def admin_config_request_cancel(
    request_id: str, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    from istota import db
    from istota.config_editor import requests as config_requests

    def cancel(found_id: int) -> bool:
        with db.get_db(_config.db_path) as conn:
            return config_requests.cancel(conn, found_id)

    try:
        found_id = _config_request_id(request_id)
        if await asyncio.to_thread(_read_config_request, found_id) is None:
            raise _ConfigRefusal(404, "not_found", "No such request.")
        if not await asyncio.to_thread(cancel, found_id):
            raise _ConfigRefusal(409, "not_pending", "Only a request the host has not taken can be cancelled.")
    except _ConfigRefusal as refusal:
        return refusal.response()
    logger.info("admin_config_cancel admin=%s request=%d", user["username"], found_id)
    return _no_store({"id": found_id, "status": "cancelled"})


@api_router.post("/admin/config/requests/{request_id}/restore")
async def admin_config_request_restore(
    request_id: str, user: dict = Depends(_require_admin), _csrf: None = Depends(_verify_origin),
):
    """A change set restoring an earlier request's document, previewed.

    Nothing is stored: the admin submits the returned change set like any
    other. Credentials and the admin list stay as they are now; a credential
    cleared since that request stays cleared.
    """
    from istota.config_editor import edits

    try:
        found_id = _config_request_id(request_id)
        found = await asyncio.to_thread(_read_config_request, found_id)
        if found is None:
            raise _ConfigRefusal(404, "not_found", "No such request.")
        await _require_config_identity(user["username"])
        config_path, text, digest = await _current_config_file()
        try:
            change_set, dropped = edits.restore_change_set(found["document_toml"], text, digest)
        except edits.ChangeError as exc:
            raise _ConfigRefusal(400, "invalid_change", "That request cannot be restored.",
                                 errors=[str(exc)], problems=[]) from None
        preview = await _preview_config_change(user["username"], change_set, text, extra_problems=dropped)
        await _check_managed(config_path, preview)
    except _ConfigRefusal as refusal:
        return refusal.response()
    return _no_store({
        "change_set": change_set,
        "preview": _preview_payload(preview, digest),
        "note": (
            "Restoring brings back the configuration only; credentials and the admin "
            "list stay as they are now."
        ),
    })


# A daemon record older than this many sweep intervals reads as a daemon that
# stopped recording, plus slack for a slow sweep.
_DOCTOR_STALE_INTERVALS = 2
_DOCTOR_STALE_SLACK_SECONDS = 600


def _doctor_report_age(at: str) -> float | None:
    try:
        stamp = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _doctor_report_stale_age(at, interval: int) -> float | None:
    """The report's age in seconds when it is past the staleness bound, else None.

    None too when there is no sweep interval or the stamp does not parse: the
    Health pane and the Connections card read "stale" from the same rule.
    """
    if not interval:
        return None
    age = _doctor_report_age(at)
    if age is None or age <= interval * _DOCTOR_STALE_INTERVALS + _DOCTOR_STALE_SLACK_SECONDS:
        return None
    return age


def _doctor_view(config) -> dict:
    from istota import doctor

    reports = doctor.read_reports(config)
    report, deep_report = reports["report"], reports["deep_report"]
    rows = list(report["checks"]) if report else []
    if deep_report:
        rows += deep_report["checks"]
    results = [
        doctor.CheckResult(r["name"], r["status"], r["detail"], remedy=r.get("remedy", ""),
                           scope=r.get("scope", doctor.DEPLOYMENT))
        for r in rows
    ]
    interval = config.scheduler.doctor_check_interval
    if report is None:
        results.insert(0, doctor.CheckResult(
            "doctor.daemon_report", doctor.WARN,
            "the daemon has not recorded a doctor run yet",
            remedy="Check that the daemon is running; it records a run at start-up "
                   "and on every sweep.",
        ))
    elif (age := _doctor_report_stale_age(report.get("at"), interval)) is not None:
        results.insert(0, doctor.CheckResult(
            "doctor.daemon_report", doctor.WARN,
            f"the daemon's last run was {int(age // 60)} minutes ago, "
            f"against a sweep every {interval // 60} minutes",
            remedy="Check that the daemon is running and its doctor sweep is not failing "
                   "(doctor_sweep_failed in its log).",
        ))
    # Redacted again with this process's config: the daemon redacted with its
    # own, and this is the process putting the text on the wire.
    results = doctor.redact(results, config)

    summary = doctor.summarize(results)
    if summary[doctor.FAIL]:
        overall = doctor.FAIL
    elif summary[doctor.WARN]:
        overall = doctor.WARN
    else:
        overall = doctor.OK
    request = reports["request"]
    return {
        "status": overall,
        "summary": summary,
        "deep": deep_report is not None,
        "checks": doctor.check_payload(results),
        "checked_at": report["at"] if report else None,
        "request_id": report.get("request_id") if report else None,
        "deep_checked_at": deep_report["at"] if deep_report else None,
        "deep_request_id": deep_report.get("request_id") if deep_report else None,
        "pending": {"id": request["id"], "deep": bool(request.get("deep"))} if request else None,
        "answered": ({"id": reports["answered"]["id"], "deep": bool(reports["answered"].get("deep"))}
                     if reports["answered"] else None),
    }


@api_router.get("/admin/doctor")
async def admin_doctor(_: dict = Depends(_require_admin)):
    """The daemon's last doctor runs, as the dashboard's Health pane reads it.

    Never runs a check here. On the Docker stack this process is a separate
    container without the daemon's sandbox profile, cgroup or devbox sockets,
    so its own answers to those checks were wrong. The daemon records a run at
    start-up, on every sweep and for every request ``POST /admin/doctor/run``
    leaves; the last deep run is shown beside the last shallow one with its own
    time. Same check shape as ``istota doctor --json`` (``doctor.check_payload``).
    """
    config = _config
    return await asyncio.to_thread(_doctor_view, config)


@api_router.post("/admin/doctor/run", status_code=202)
async def admin_doctor_run(request: Request, _: dict = Depends(_require_admin),
                           _csrf: None = Depends(_verify_origin)):
    """Ask the daemon for a run on its next tick; ``{"deep": true}`` adds the
    checks that spawn a sandbox namespace. Joins a request still pending, so the
    answer names the request id the pane should wait for."""
    from istota import doctor

    try:
        payload = await request.json()
    except ValueError:
        payload = {}
    deep = payload.get("deep", False) if isinstance(payload, dict) else None
    if not isinstance(deep, bool):
        raise HTTPException(status_code=400, detail="deep must be true or false.")
    made = await asyncio.to_thread(doctor.request_run, _config, deep=deep)
    return {"id": made["id"], "deep": made["deep"]}


# ---- Connections: deployment-level external links ----
#
# Distinct from the per-user connected services on `/settings`: a connection
# here is a deployment-wide link one operator owns. Two members: the Nextcloud
# instance the bot signs in to, and WhatsApp's paired Baileys session.
#
# **The pairing QR never appears in a JSON body, on any of these routes.** It
# is a full-account WhatsApp credential — anything that scans it is linked as a
# device — so the state, the stream and the index carry a `qr_seq` counter and
# nothing else, and the code itself reaches the browser only as a server-
# rendered SVG from `qr.svg`, with `Cache-Control: no-store`. That keeps the
# payload out of the JSON API, out of the browser's JS heap as a string, and
# out of anything that logs a response body. It is the property the whole
# design rests on, and `tests/test_whatsapp_pairing_web.py` asserts it over all
# three JSON endpoints together rather than one at a time.

#: How often the pairing stream re-reads the relay. Well inside WhatsApp's ~20s
#: QR rotation, and the state it polls is four small fields.
_PAIRING_STREAM_POLL_SECONDS = 1.0

#: Ticks of silence before the pairing stream sends a comment frame, so a proxy
#: idle timeout does not close a window nobody is scanning yet.
_PAIRING_STREAM_KEEPALIVE_TICKS = 20


def _whatsapp_pairing_refusal() -> tuple[int, str] | None:
    """The config-level refusal shared by the five pairing routes, or `None`.

    One function rather than a decorator, because the GET routes need the same
    answer and a decorator would have to know which of them may mutate.

    Order is by whose decision each refusal is. A config that did not load is
    the deployment's (503); a WhatsApp surface switched off is the operator's
    and is not a pairing question at all (503); `pairing_enabled = false` is the
    operator saying this surface does not exist here, so it **404s** rather than
    explaining itself — a deployment that wants pairing to stay a terminal-only
    operation should not advertise a route; and a Cloud deployment is a 409,
    because the adapter has no QR to show and that is a fact about the state
    rather than about the URL.

    There is deliberately **no shape-based refusal**: the `shutdown` frame is
    what makes the move safe, so the flow runs on systemd, on compose and in
    `istota serve` alike, and `restart_interval_seconds = 0` — what compose
    renders — refuses nothing.
    """
    if _config is None:
        return 503, "config not loaded"
    if not _config.whatsapp.enabled:
        return 503, "the WhatsApp surface is disabled on this deployment"
    if not _config.whatsapp.baileys.pairing_enabled:
        return 404, "not found"
    if _config.whatsapp.provider != "baileys":
        return (
            409,
            "the WhatsApp surface runs on the Cloud API adapter, which is "
            "configured through Meta's business setup and has no pairing code",
        )
    return None


def _require_whatsapp_pairing() -> None:
    refusal = _whatsapp_pairing_refusal()
    if refusal is not None:
        raise HTTPException(status_code=refusal[0], detail=refusal[1])


def _pairing_relay_path() -> Path:
    from istota.transport.whatsapp import baileys_bridge

    return baileys_bridge.default_pairing_relay_path(_config)


def _pairing_relay_sandbox_reason() -> str | None:
    """Which sandbox bind the resolved relay path sits inside, or `None`.

    A pairing window is refused where it is not `None`. The relay holds a
    full-account credential for the length of the window, so a path inside a
    root some task's bubblewrap namespace binds would hand that code to the
    model — and `pairing_relay_path` is an operator-settable key, so the answer
    cannot be decided once at design time.

    **The bind list is `sandbox_plan`'s, asked rather than copied.** The check
    belongs on this side because the answer needs that module, and a
    `transport/whatsapp` module cannot import it without taking the executor's
    whole graph and a cycle. Never raises: a config it cannot resolve produces a
    refusal, not a traceback.
    """
    from istota.sandbox import plan as sandbox_plan

    try:
        relay = _pairing_relay_path()
        if not relay.is_absolute():
            # A relative path is resolved against each process's own cwd, so
            # the verdict reached here would be about the *web* process while
            # the write happens in the scheduler. The two share
            # `WorkingDirectory` under Ansible today and nothing enforces it —
            # and the CLI's own mode will not. An answer about a different
            # directory from the one the credential lands in is worse than no
            # answer, so this is a refusal rather than a guess.
            return "relative_path"
        return sandbox_plan.sandbox_bound_reason(_config, relay)
    except Exception:  # noqa: BLE001 — a refusal path must not 500
        logger.warning("whatsapp pairing relay path check failed", exc_info=True)
        return "unresolvable"


def _as_float(value, default: float | None = None) -> float | None:
    """A relay number as a float, or `default`. Never raises.

    **The relay's numbers are not validated on the way back.**
    `pairing_relay.read_relay` type-checks `window_id`, `state` and
    `expires_at` — it coerces that last one for its own deadline test and does
    not write the coerced value back — and passes `qr_seq` through exactly as
    the file held it. Every reader here is a route with no exception wrapper,
    so an unparseable value would be a 500 on the state, index and SVG
    endpoints rather than the "a read that fails to parse returns nothing" the
    design asks for.
    """
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed):
        return default
    return parsed


def _as_int(value, default: int = 0) -> int:
    """A relay counter as an int, or `default`. Never raises. See `_as_float`."""
    parsed = _as_float(value, None)
    return default if parsed is None else int(parsed)


def _read_pairing_row() -> dict | None:
    from istota import db

    with db.get_db(_config.db_path) as conn:
        return db.read_whatsapp_pairing(conn)


def _pairing_state_payload() -> dict | None:
    """The pairing state both JSON routes and the stream render. No payload.

    **Row first, relay second, and the row's terminal state is a veto.** The
    relay file carries the window's own deadline, which is later than the
    request row's, so a window republishing after its row was closed passes
    `read_relay`'s own deadline check — the reader has to ask the row. That is
    the defence-in-depth half of Stage 3's cancel: the poll drops such a window
    within a tick, and this makes the surface stop rendering it at once.

    `window_id` is what the two are matched on, so a stale file from an earlier
    window is ignored rather than drawn. Every field here is small and
    absolute; `qr_seq` is the only thing that says a new code exists.
    """
    from istota import db
    from istota.transport.whatsapp import pairing_relay

    row = _read_pairing_row()
    if row is None:
        return None
    terminal = row["state"] in db.WHATSAPP_PAIRING_TERMINAL_STATES
    live = None
    if not terminal and row["window_id"]:
        live = pairing_relay.read_relay(
            _pairing_relay_path(), expected_window_id=row["window_id"],
        )
    expires_epoch = db.sql_epoch_from_datetime(row["expires_at"])
    if live is not None:
        expires_epoch = _as_float(live.get("expires_at"), expires_epoch)
    return {
        "window_id": row["window_id"],
        # The live window's state when one is publishing, because the row is
        # only mirrored once per poll; the row's own state otherwise, which is
        # the authority for every terminal answer.
        "state": live["state"] if live is not None else row["state"],
        "row_state": row["state"],
        "terminal": terminal,
        "requested_by": row["requested_by"],
        "requested_at": row["requested_at"],
        "expires_at": row["expires_at"],
        "expires_at_epoch": expires_epoch,
        "message": (live or {}).get("message") or row["message"],
        "force": row["force"],
        "qr_seq": _as_int((live or {}).get("qr_seq")),
        # Whether `qr.svg` would draw something right now. Never the payload.
        "qr_available": bool(live is not None and live.get("qr")),
    }


def _pairing_stream_frame(payload: dict | None) -> dict:
    """The five small fields the stream carries, and deliberately not the rest.

    A frame is what a browser needs to decide whether to refetch the SVG and
    what to say while it waits. `qr_available` rides along so the client knows a
    `qr_seq` of 0 means "no code yet" rather than "a code the fetch will miss".

    **Both branches emit the same five keys.** The no-pairing branch used to
    omit `qr_available`, which is the one frame where the reason it exists
    applies — a client keyed on it read `undefined` on the first frame of every
    idle stream.
    """
    if payload is None:
        return {
            "state": None,
            "qr_seq": 0,
            "qr_available": False,
            "expires_at": None,
            "message": "",
        }
    return {
        "state": payload["state"],
        "qr_seq": payload["qr_seq"],
        "qr_available": payload["qr_available"],
        "expires_at": payload["expires_at_epoch"],
        "message": payload["message"],
    }


def _nextcloud_connection_payload(config) -> dict:
    """One card's worth of facts about the Nextcloud instance the bot signs in to.

    Calls no Nextcloud endpoint: the result is the daemon's last
    ``nextcloud.connection`` row, redacted again with this process's config as
    `_doctor_view` does. Never the app password, nor any part of it.
    """
    from istota import doctor
    from istota.nextcloud._http import nc_base_url

    configured = bool(config.nextcloud_enabled)
    payload = {
        "id": "nextcloud",
        "label": "Nextcloud",
        "configured": configured,
        "url": doctor._redact_userinfo(nc_base_url(config), remove=True) if configured else "",
        "username": config.nextcloud.username,
        "talk_enabled": bool(config.talk.enabled),
        "talk_bot_username": config.talk.bot_username,
        "storage": config.storage_backend,
        "check": None,
    }
    try:
        report = doctor.read_reports(config)["report"]
    except Exception as exc:  # noqa: BLE001 - the card still renders without a result
        logger.warning("nextcloud_connection_report_unread err=%s", type(exc).__name__)
        return payload
    if not report:
        return payload
    row = next((r for r in report.get("checks") or []
                if r.get("name") == "nextcloud.connection"), None)
    if row is None:
        return payload
    [result] = doctor.redact([doctor.CheckResult(
        row["name"], row["status"], row["detail"], remedy=row.get("remedy", ""),
        scope=row.get("scope", doctor.DEPLOYMENT),
    )], config)
    at = report.get("at")
    payload["check"] = {
        "status": result.status,
        "detail": result.detail,
        "remedy": result.remedy,
        "at": at,
        "stale": _doctor_report_stale_age(at, config.scheduler.doctor_check_interval) is not None,
    }
    return payload


def _google_narrowed_users(config: Config) -> list[str] | None:
    """Users whose stored grant holds scopes the ceiling no longer covers (ISSUE-1207).

    Their tasks get tokens narrowed to the rest. None when the table could not
    be read, so the card says nothing rather than "nobody".
    """
    from istota import db
    from istota.credentials.google_scopes import outside_ceiling

    if not db.database_present(config.db_path):
        return []
    try:
        with db.get_db(config.db_path) as conn:
            grants = db.list_google_grants(conn)
    except Exception as exc:  # noqa: BLE001 - the card still renders without it
        logger.warning("google_narrowed_users_unread err=%s", type(exc).__name__)
        return None
    return [
        user_id for user_id, scopes in grants
        if outside_ceiling(scopes, config.google_workspace.scopes)
    ]


def _google_workspace_connection_payload(config: Config) -> dict:
    """Loaded configuration, plus which stored grants it narrows.

    Presence does not verify Google credentials.
    """
    from istota.credentials.google_scopes import offered_services, unoffered_scopes
    from istota.webui.origin import external_origin

    google = config.google_workspace
    missing = []
    if not google.client_id.strip():
        missing.append("client_id")
    secret_set = bool(google.client_secret.strip())
    if not secret_set:
        missing.append("client_secret")
    try:
        hostname, scheme = external_origin(config)
    except ValueError:
        redirect_uri = None
        missing.append("site_hostname")
    else:
        redirect_uri = f"{scheme}://{hostname}/istota/google/callback"
    if not google.scopes:
        missing.append("scopes")
    if not google.enabled:
        status = "disabled"
    elif missing:
        status = "incomplete"
    else:
        status = "configured"
    return {
        "id": "google_workspace",
        "label": "Google Workspace",
        "enabled": bool(google.enabled),
        "client_id": google.client_id,
        "client_secret_set": secret_set,
        "redirect_uri": redirect_uri,
        "services": offered_services(google.scopes),
        "additional_scopes": unoffered_scopes(google.scopes),
        "narrowed_users": _google_narrowed_users(config) if google.enabled else [],
        "missing": missing,
        "status": status,
    }


def _servarr_connection_payload(config: Config) -> dict:
    """The arr apps of the install connection, from loaded config and doctor.

    Calls no arr: config problems come from `servarr.connection` run with
    ``probe=False``, which sends nothing, and each app's live status is the
    daemon's last `servarr.connection.<app>` row, redacted again with this
    process's config. Never a key, only whether one is set.
    """
    from istota import doctor
    from istota.config import SERVARR_APPS, SERVARR_DEFAULT_FIELDS

    servarr = config.servarr
    findings = {r.name: r for r in doctor.check_servarr_connection(config, False)}
    rows: dict[str, dict] = {}
    try:
        report = doctor.read_reports(config)["report"]
    except Exception as exc:  # noqa: BLE001 - the card still renders without results
        logger.warning("servarr_connection_report_unread err=%s", type(exc).__name__)
        report = None
    if report:
        prefix = f"{doctor.SERVARR_CHECK_NAME}."
        for row in report.get("checks") or []:
            if str(row.get("name", "")).startswith(prefix):
                rows[row["name"]] = row
    at = report.get("at") if report else None
    stale = (_doctor_report_stale_age(at, config.scheduler.doctor_check_interval)
             is not None)

    apps = []
    for app in SERVARR_APPS:
        connection = servarr.apps.get(app)
        incomplete = connection is None and app in servarr.incomplete_apps
        if connection is None and not incomplete:
            continue
        name = f"{doctor.SERVARR_CHECK_NAME}.{app}"
        finding = findings.get(name)
        check = None
        if name in rows:
            row = rows[name]
            [result] = doctor.redact([doctor.CheckResult(
                row["name"], row["status"], row["detail"], remedy=row.get("remedy", ""),
                scope=row.get("scope", doctor.DEPLOYMENT),
            )], config)
            check = {"status": result.status, "detail": result.detail,
                     "remedy": result.remedy, "at": at, "stale": stale}
        apps.append({
            "app": app,
            "url": "" if incomplete else doctor._redact_userinfo(connection.url, remove=True),
            "api_key_set": None if incomplete else bool(connection.api_key),
            "incomplete": incomplete,
            "problem": finding.detail if finding and finding.status == doctor.FAIL else None,
            "check": check,
        })

    defaults = {}
    for app in SERVARR_APPS:
        table = servarr.defaults.get(app)
        if not isinstance(table, dict):
            continue
        kept = {key: value for key, value in table.items()
                if key in SERVARR_DEFAULT_FIELDS[app] and isinstance(value, str) and value.strip()}
        if kept:
            defaults[app] = kept

    if not apps:
        status = "disabled"
    elif any(row["problem"] for row in apps):
        status = "incomplete"
    else:
        status = "configured"
    return {
        "id": "servarr",
        "label": "Servarr",
        "status": status,
        "apps": apps,
        "missing": [app for app in SERVARR_APPS if app not in {row["app"] for row in apps}],
        "requesters": [str(user) for user in servarr.requesters],
        "defaults": defaults,
    }


def _whatsapp_connection_payload() -> dict:
    """One card's worth of facts about the deployment's WhatsApp link.

    Reads `read_status()`, which answers `None` in a process holding no bridge
    — the web unit on the canonical Ansible deployment — so `link` being `None`
    means "this process cannot see the bridge", never "the bridge is down". The
    card renders the durable pairing row either way, which is the state that
    crosses processes.
    """
    from istota import config as istota_config
    from istota.transport.whatsapp import baileys_bridge

    baileys = _config.whatsapp.baileys
    provider = _config.whatsapp.provider
    pairing_supported = provider == "baileys"
    status = baileys_bridge.read_status() if pairing_supported else None
    payload = {
        "id": "whatsapp",
        "label": "WhatsApp",
        "enabled": bool(_config.whatsapp.enabled),
        "provider": provider,
        "number": _config.whatsapp.business_phone_number,
        "pairing_supported": pairing_supported,
        "pairing_enabled": bool(pairing_supported and baileys.pairing_enabled),
        "restart_interval_seconds": baileys.restart_interval_seconds,
        "credential_errors": istota_config.whatsapp_credential_errors(_config),
        "link": None,
        "pairing": None,
        "pairing_blocked_reason": None,
    }
    if status is not None:
        # Named fields rather than the whole status dict: that one is doctor's,
        # it grows, and a card is not the place to discover a field that turns
        # out to carry something an operator would not put in a browser.
        payload["link"] = {
            "listening": bool(status.get("listening")),
            "connected": bool(status.get("connected")),
            "ready": bool(status.get("ready")),
            "fatal_reason": status.get("fatal_reason"),
            "fatal_is_permanent": bool(status.get("fatal_is_permanent")),
            "connection_replaced_latched": bool(
                status.get("connection_replaced_latched")
            ),
            "restarts": status.get("restarts"),
        }
    if payload["pairing_enabled"]:
        payload["pairing_blocked_reason"] = _pairing_relay_sandbox_reason()
    return payload


@api_router.get("/admin/connections")
async def admin_connections(_: dict = Depends(_require_admin)):
    """Which deployment-level connections exist, and where each one stands.

    A dedicated endpoint rather than a read of `/admin/doctor`: that payload is
    a diagnostic and bending it into a UI data source couples two things that
    change for different reasons.

    **It stays reachable when `pairing_enabled` is false**, unlike the five
    pairing routes, and that is the one place this reads differently from the
    spec's "the routes 404". The card has to be able to say the session is
    working and that re-pairing is switched off here; a 404 on the index would
    leave the Connections pane blank on exactly the deployment whose operator
    made a deliberate choice.
    """
    config = _config
    if config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    nextcloud = await asyncio.to_thread(_nextcloud_connection_payload, config)
    payload = await asyncio.to_thread(_whatsapp_connection_payload)
    if payload["pairing_supported"] and payload["enabled"]:
        payload["pairing"] = await asyncio.to_thread(_pairing_state_payload)
    google = await asyncio.to_thread(_google_workspace_connection_payload, config)
    servarr = await asyncio.to_thread(_servarr_connection_payload, config)
    return {"connections": [nextcloud, payload, google, servarr]}


@api_router.get("/admin/connections/whatsapp/pairing")
async def admin_whatsapp_pairing_state(_: dict = Depends(_require_admin)):
    """The current pairing state, one shot. Carries no payload."""
    _require_whatsapp_pairing()
    return {"pairing": await asyncio.to_thread(_pairing_state_payload)}


@api_router.post("/admin/connections/whatsapp/pairing")
async def admin_whatsapp_pairing_start(
    request: Request,
    admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
):
    """Start a pairing window by writing the durable request row.

    **Neither `force` nor `confirm_disconnect` is ever defaulted server-side.**
    A start against a session with no latched permanent fatal is refused 409
    saying the session is working — the route does not quietly set `force`
    itself, because a server-side fallback is how a confirmed action becomes an
    unconfirmed one. `force: true` additionally requires
    `confirm_disconnect: true`, so the destructive path cannot be reached by a
    single flipped boolean in a script or a replayed request; that second one is
    a 400, since it is a malformed request rather than a state conflict.

    **The session-live refusal is best-effort here and authoritative in the
    bridge.** `read_status()` answers `None` in a process with no bridge, which
    is the web unit on the canonical Ansible deployment, so this route can only
    apply the gate where it can see the link — `istota serve`, and a test that
    published one. `repair_session` applies it again with the live link in front
    of it and records `session_live` on the row, which is what the card reads.
    Refusing outright when the link is unreadable is not available: it would
    404 the split shape this whole flow exists for.

    The confirmation is carried across processes by `pairing_force`, because the
    poll is what calls the bridge and it is not the surface the operator spoke
    to.
    """
    _require_whatsapp_pairing()
    blocked = await asyncio.to_thread(_pairing_relay_sandbox_reason)
    if blocked is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "the pairing relay would be written inside a directory the "
                f"task sandbox binds ({blocked}); set [whatsapp.baileys] "
                "pairing_relay_path to a directory outside it, or pair from a "
                "terminal with `istota whatsapp pair`"
            ),
        )
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — a body-less POST is the unforced case
        body = {}
    if not isinstance(body, dict):
        body = {}
    force = body.get("force") is True
    confirmed = body.get("confirm_disconnect") is True
    if force and not confirmed:
        raise HTTPException(
            status_code=400,
            detail=(
                "force requires confirm_disconnect: re-pairing a working "
                "session disconnects it and costs a reconnect"
            ),
        )
    if not force:
        from istota.transport.whatsapp import baileys_bridge

        status = await asyncio.to_thread(baileys_bridge.read_status)
        if status is not None and not status.get("fatal_is_permanent"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "the WhatsApp session has not reported itself unlinked, so "
                    "re-pairing it would disconnect a link that may be working. "
                    "Confirm with force and confirm_disconnect to proceed."
                ),
            )
    window_id = await asyncio.to_thread(
        _start_pairing_request, admin["username"], force,
    )
    if window_id is None:
        raise HTTPException(
            status_code=409, detail="a pairing request is already in progress",
        )
    logger.info(
        "whatsapp pairing requested by %s force=%s", admin["username"], force,
    )
    return {"window_id": window_id, "state": "requested", "force": force}


def _start_pairing_request(user_id: str, force: bool) -> str | None:
    from istota import db
    from istota.transport.whatsapp import baileys_bridge

    with db.get_db(_config.db_path) as conn:
        return db.request_whatsapp_pairing(
            conn,
            user_id,
            window_seconds=baileys_bridge.configured_pairing_window_seconds(
                _config
            ),
            force=force,
        )


@api_router.delete("/admin/connections/whatsapp/pairing")
async def admin_whatsapp_pairing_cancel(
    admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
):
    """Cancel an open pairing request.

    **It stamps the row and touches neither the relay nor the window**, which
    is not laziness: the web process holds no bridge on the split deployment,
    and `pairing_relay.clear_relay` states its own precondition — the bridge
    serializes every relay touch behind one lock, and nothing in this process
    can take it. So the row is the instruction, the poll's cancel arm drops the
    window and unlinks the file within a tick, and `_pairing_state_payload`'s
    terminal veto stops this surface rendering the window in the meantime.

    A session directory an earlier step moved aside is **not** restored: the
    sidecar may already have written a partial new session into the recreated
    one, and choosing between the two is an operator's call rather than a
    heuristic's. The archived path is on the row's message and is preserved.
    """
    _require_whatsapp_pairing()
    outcome = await asyncio.to_thread(_cancel_pairing_request)
    if outcome["cancelled"]:
        logger.info(
            "whatsapp pairing cancelled by %s window=%s",
            admin["username"], outcome.get("window_id") or "",
        )
    return outcome


def _cancel_pairing_request() -> dict:
    """Stamp the request row terminal. Never restores a moved-aside session.

    **`BEGIN IMMEDIATE`, matching the poll's own claim**, and that pair is the
    whole of why this is one transaction rather than a read followed by a
    write: under a deferred `BEGIN` the poll could commit `servicing` in
    between, and since both sides hold the same `window_id` and the row was
    still non-terminal, the cancel's write applied and this route answered
    `cancelled: true` about a re-pair that was already running.

    **A `servicing` row is refused rather than stamped**, which is the other
    half. `repair_session` takes no instruction from the row once it has
    started — its refusals are its own single-flight flag, an open window, a
    stopping bridge and the directory check — so stamping the row could not
    have stopped it, and the write did active harm: the guarded outcome write
    that follows was then refused by the terminal clause, so the timestamped
    archive path never reached the row and an operator was left with two
    session directories and nothing saying which held theirs. Refusing keeps
    the row writable for that outcome, which is the record that matters.

    A window mid-scan is `awaiting_sidecar` or `awaiting_scan`, not
    `servicing`, so the spec's cancel-mid-window case is unaffected.
    """
    from istota import db

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = db.read_whatsapp_pairing(conn)
        if row is None:
            return {"cancelled": False, "reason": "no_pairing"}
        if row["state"] in db.WHATSAPP_PAIRING_TERMINAL_STATES:
            return {
                "cancelled": False,
                "reason": "already_closed",
                "window_id": row["window_id"],
            }
        if row["state"] == db.WHATSAPP_PAIRING_SERVICING:
            return {
                "cancelled": False,
                "reason": "servicing",
                "window_id": row["window_id"],
            }
        message = (
            "the pairing window was cancelled from the admin UI before a code "
            "was scanned."
        )
        # The row's own message is the archive clause a later process needs to
        # tell an operator which of two session directories holds theirs, so it
        # is appended rather than replaced.
        existing = (row["message"] or "").strip()
        if existing:
            message = f"{message} {existing}"
        if row["window_id"]:
            applied = db.record_whatsapp_pairing_state(
                conn, row["window_id"], db.WHATSAPP_PAIRING_FAILED, message,
            )
        else:
            # No id to guard on, so every guarded write here refuses it. The
            # unguarded clear is the escape, which is what stops such a row
            # blocking every later request for the life of the deployment.
            applied = db.clear_whatsapp_pairing(conn)
        return {
            "cancelled": bool(applied),
            "reason": "" if applied else "not_applied",
            "window_id": row["window_id"],
        }


@api_router.get("/admin/connections/whatsapp/pairing/stream")
async def admin_whatsapp_pairing_stream(
    request: Request,
    _: dict = Depends(_require_admin),
):
    """Live pairing state over SSE. State, `qr_seq`, deadline and message only.

    Polls the store the other process writes, for the reason the admin log tail
    does: on the split deployment the bridge is in the scheduler unit, so there
    is no in-process bus to subscribe to. Cadence is 1s, well inside the ~20s
    QR rotation.

    **The sleep goes through `web_shutdown.sleep_unless_shutdown`**, like the
    three generators already here. Nothing server-side ever ends a polling
    stream, so on a bare `asyncio.sleep` uvicorn runs out its whole graceful
    window and then cancels the ASGI task — which `run_asgi` logs as
    `ERROR: Exception in ASGI application` with a full traceback, on every
    ordinary Ctrl-C and every deploy restart.
    """
    _require_whatsapp_pairing()

    async def _generate():
        last: dict | None = None
        idle = 0
        while True:
            if (await request.is_disconnected() or web_shutdown.is_shutting_down()
                    or not await _stream_authorized(request, admin=True)):
                return
            try:
                frame = _pairing_stream_frame(
                    await asyncio.to_thread(_pairing_state_payload)
                )
            except Exception as exc:  # noqa: BLE001 — must not 500 mid-stream
                # `stream_error`, not `error`: EventSource has a built-in
                # `error` event for connection failures, so a frame by that
                # name lands on the same listener and is never seen.
                #
                # And the type alone, never `exc_info`: the frames on this path
                # hold the dict `read_relay` returned, which carries the
                # pairing code. Standard `logging` does not render locals, so
                # nothing leaks today — the rule is that no reader of this
                # payload is the one that finds out when that changes, and
                # `_render_pairing_qr` below already follows it.
                logger.warning(
                    "whatsapp pairing stream read failed: %s",
                    type(exc).__name__,
                )
                yield (
                    "event: stream_error\n"
                    f"data: {json.dumps({'error': 'pairing read failed'})}\n\n"
                )
                return
            if frame != last:
                last = frame
                idle = 0
                yield f"event: pairing\ndata: {json.dumps(frame)}\n\n"
            else:
                idle += 1
                if idle >= _PAIRING_STREAM_KEEPALIVE_TICKS:
                    idle = 0
                    yield ": ping\n\n"
            if not await web_shutdown.sleep_unless_shutdown(
                _PAIRING_STREAM_POLL_SECONDS
            ):
                return

    return StreamingResponse(
        _authenticated_stream(request, _generate(), admin=True),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@api_router.get("/admin/connections/whatsapp/pairing/qr.svg")
async def admin_whatsapp_pairing_qr(
    seq: str | None = None, _: dict = Depends(_require_admin),
):
    """The pairing code, rendered server-side as an SVG.

    `segno` is already a top-level dependency and already renders this exact
    payload for `cli._render_qr`, so the alternative — a JS QR library in
    `web/` — would buy nothing and would put the credential in the browser as a
    string. A scannable image is still a credential, which is what
    `Cache-Control: no-store` and the admin gate are for; what this buys is
    that the payload stays out of the JSON API and out of anything that logs a
    response body.

    `seq` is a cache-buster the client passes back from the stream frame, and a
    mismatch is **not** a refusal: the client can legitimately be one rotation
    behind, and a 409 there would blank the code for a person mid-scan. The
    code actually drawn is named in `X-Pairing-Qr-Seq`.

    It is typed `str | None` rather than `int` for that same reason. FastAPI
    validates the annotation, so `?seq=` or `?seq=abc` on an `int` is a 422 —
    the refusal the paragraph above says must not happen, reached by a
    different status code. The value is read by nothing.

    404 covers every way there is nothing to draw — no request row, a terminal
    one, no relay file, a stale window, or a window not yet at `awaiting_scan`.
    """
    _require_whatsapp_pairing()
    drawn = await asyncio.to_thread(_render_pairing_qr)
    if drawn is None:
        raise HTTPException(status_code=404, detail="no pairing code available")
    svg, qr_seq = drawn
    return Response(
        content=svg,
        media_type="image/svg+xml",
        headers={
            "Cache-Control": "no-store",
            "X-Pairing-Qr-Seq": str(qr_seq),
            # The image is drawn from the deployment's own bytes, so nothing
            # here needs to be fetched, framed or scripted.
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _render_pairing_qr() -> tuple[bytes, int] | None:
    """The live pairing code as SVG bytes, or `None`. Never logs the payload.

    Same row-first rule as `_pairing_state_payload`: a terminal row vetoes the
    relay, and the window id is matched before anything is read out of the
    file. Only `awaiting_scan` carries a code, which `read_relay` enforces on
    the way back as well as `build_payload` on the way out.
    """
    import io

    from istota import db
    from istota.transport.whatsapp import pairing_relay

    row = _read_pairing_row()
    if row is None or not row["window_id"]:
        return None
    if row["state"] in db.WHATSAPP_PAIRING_TERMINAL_STATES:
        return None
    live = pairing_relay.read_relay(
        _pairing_relay_path(), expected_window_id=row["window_id"],
    )
    if live is None or live.get("state") != pairing_relay.STATE_AWAITING_SCAN:
        return None
    payload = live.get("qr")
    if not isinstance(payload, str) or not payload:
        return None
    try:
        import segno

        buf = io.BytesIO()
        segno.make(payload, error="l").save(
            buf, kind="svg", scale=6, border=2, xmldecl=False, svgns=True,
        )
    except Exception as exc:  # noqa: BLE001 — never with the payload attached
        # No `exc_info` and no payload: a traceback frame here holds the
        # credential, which is the rule every relay touch follows.
        logger.warning(
            "whatsapp pairing QR could not be drawn: %s", type(exc).__name__,
        )
        return None
    return buf.getvalue(), _as_int(live.get("qr_seq"))


# ---- Web chat surface ----
#
# Always-on in-app companion to Talk. Rooms are per-user channel tokens (each
# carries its own CHANNEL.md + sleep-cycle handling). A sent message becomes a
# source_type="web" / output_target="web" task; the result and progress live in
# the task_events table the existing /chat/tasks/{id}/stream SSE endpoint tails.


def _room_phone_fields(reg, binding, *, email_thread: bool = False) -> dict:
    """``phone_surface``, ``read_only``, ``phone_group`` and ``email_thread``
    for one listed room.

    Any room bound to SMS or WhatsApp is read-only, a WhatsApp group included
    (ISSUE-585), the same test the send route refuses on (`routing.phone_room`),
    answered here from the binding already in hand rather than per room.
    ``phone_group`` tells the client which wording to use, and that a group's
    parked questions and members are still managed from web. An email thread
    room is read-only too (`rooms.scopes.is_email_thread_room`); the caller answers
    that from `db.email_thread_tokens_for_member`, since the phone binding
    listing leaves thread bindings out.
    """
    from istota.transport.routing import private_phone_ref

    if email_thread:
        return {"phone_surface": None, "read_only": True, "phone_group": False,
                "email_thread": True}
    if binding is None:
        return {"phone_surface": None, "read_only": False, "phone_group": False,
                "email_thread": False}
    private = binding.surface_ref == private_phone_ref(binding.surface, reg.user_id)
    if binding.surface == "email" and not private:
        return {"phone_surface": None, "read_only": True, "phone_group": False,
                "email_thread": True}
    return {"phone_surface": binding.surface, "read_only": True,
            "phone_group": not private, "email_thread": False}


def _room_to_dict(room) -> dict:
    return {
        "id": room.id,
        "token": room.token,
        "name": room.name,
        "archived": room.archived,
        # Per-user sidebar tint (ISSUE-433). Off the handle, not the registry:
        # a shared room has one registry row and one handle per member, and the
        # colour is the member's rather than the room's.
        "color": room.color,
        # Per-user too: an email thread room the viewer chose to show in the
        # main list. The client hides a thread with this false.
        "listed": room.listed,
        "push_notifications": room.push_notifications,
        "created_at": room.created_at,
        "updated_at": room.updated_at,
    }


def _brain_for_room_token(room_token: str, source_type: str):
    """The `BrainConfig` a new task in this room would run under.

    Blocking (it opens a connection), so async callers reach it through
    `asyncio.to_thread` like their neighbours. `commands.brain_for_room` is the
    rule itself and never raises; this is only the connection around it, and it
    degrades to the source-type answer — the pre-feature behaviour — if even
    that fails.
    """
    from istota import db

    try:
        from istota import commands

        with db.get_db(_config.db_path) as conn:
            return commands.brain_for_room(
                _config, conn, room_token, source_type,
            )
    except Exception:  # noqa: BLE001 — a model-namespace read must not fail a send
        logger.warning("brain_for_room: falling back to config", exc_info=True)
        from istota.brain import resolve_brain_kind

        return resolve_brain_kind(source_type, _config.brain)


def _room_provider_for_token(room_token: str) -> str | None:
    """The room's stored provider (model-catalogue D22), or None. Blocking;
    async callers thread it like `_brain_for_room_token`. Never raises."""
    from istota import commands, db

    try:
        with db.get_db(_config.db_path) as conn:
            return commands.room_provider(conn, room_token)
    except Exception:  # noqa: BLE001 — a provider read must not fail a send
        logger.debug("room provider read failed", exc_info=True)
        return None


def _model_within_provider(conn, room_token: str, model: str, provider: str | None) -> bool:
    """Whether a room's stored ``model`` resolves within ``provider`` on the
    room's brain, so a provider change can keep it. Never raises."""
    from istota import commands
    from istota.brain._resolve import ResolveError, select_for_person

    try:
        kind = commands.brain_for_room(_config, conn, room_token, "web").kind
        picked = select_for_person(model, _config, kind=kind, provider=provider, is_admin=True)
    except Exception:  # noqa: BLE001 — unknown is not kept
        logger.debug("model_within_provider: resolution failed", exc_info=True)
        return False
    return not isinstance(picked, ResolveError) and not picked.provider_changed


def _pin_namespace_for_room(conn, room_token: str) -> str | None:
    """The namespace a model pin written into this room right now lands in.

    Takes the caller's connection rather than opening one like
    `_brain_for_room_token` does: the one caller is inside an open
    `with db.get_db(...)` block, and a second connection there waits out the
    busy timeout on the write lock it already holds.

    Never raises, and `None` — "not established" — is the safe answer, since the
    executor reads it as "infer" and falls back to the behaviour that predates
    the column (ISSUE-420).
    """
    try:
        from istota import commands
        from istota.brain import model_namespace_for_kind

        return model_namespace_for_kind(
            commands.brain_for_room(_config, conn, room_token, "web").kind,
        )
    except Exception:  # noqa: BLE001 — a namespace read must not fail a save
        logger.warning(
            "pin_namespace_for_room: leaving the namespace unrecorded",
            exc_info=True,
        )
        return None


def _room_stored_model(room_token: str) -> str | None:
    """`rooms.model` for a canonical token, or None. Never raises."""
    from istota import db

    try:
        with db.get_db(_config.db_path) as conn:
            room = db.get_room(conn, room_token)
    except Exception:  # noqa: BLE001 — an unread value is judged like a new one
        logger.debug("room_stored_model: read failed", exc_info=True)
        return None
    return getattr(room, "model", None) if room is not None else None


def _room_model_selection(brain_config, model: str, *, is_admin: bool, provider: str | None = None):
    """`model` as a room's default under `brain_config`: what to store, or why not.

    Returns ``(selection, None)`` or ``(None, refusal)``, where ``selection``
    is a `brain._resolve.Selection` (the model column and the provider column,
    D22) and ``refusal`` is ``{"error", "code", "candidates"}``. Through the
    one resolver (`brain._resolve.select_for_person`): an alias, a
    `provider/id` ref or a bare id, resolved within the room's provider
    (``provider``, the stored column), runnable on the room's brain, with tool
    calling, and for a non-admin within `[models] enabled` (D9) and the room's
    provider. No patterns: the settings pick from a list. What is stored is
    the alias or the id within its provider (D6). A value carrying an effort
    modifier is refused; effort is its own field on the PATCH.

    `brain_config` is **required**, and is the *room's* own resolved brain
    (`_brain_for_room_token`), or the incoming one when the body moves the
    brain too: a room must never be handed a model its own brain cannot run.
    """
    from istota.brain._aliases import split_effort
    from istota.brain._resolve import (
        ResolveError,
        describe_resolve_error,
        select_for_person,
    )

    if split_effort(model)[1] is not None:
        return None, {
            "error": "set effort with the effort field, not on the model",
            "code": "unknown", "candidates": [],
        }
    try:
        resolved = select_for_person(
            model, _config, kind=getattr(brain_config, "kind", None),
            provider=provider, is_admin=is_admin,
        )
    except Exception:  # noqa: BLE001 — validation degrades to "reject" safely
        logger.warning("room_model_selection: resolution failed", exc_info=True)
        return None, {"error": "unknown model", "code": "unknown", "candidates": []}
    if isinstance(resolved, ResolveError):
        return None, {
            "error": describe_resolve_error(resolved),
            "code": resolved.code,
            "candidates": list(resolved.candidates),
        }
    if resolved.resolution.brain_default and resolved.resolution.alias == "default":
        return None, {
            "error": "clear the model to use the brain's default",
            "code": "unknown", "candidates": [],
        }
    return resolved, None


def _keeps_model_within(room_token: str, model: str, provider: str | None) -> bool:
    """`_model_within_provider` on its own connection, for the route."""
    from istota import db

    try:
        with db.get_db(_config.db_path) as conn:
            return _model_within_provider(conn, room_token, model, provider)
    except Exception:  # noqa: BLE001 — unknown is not kept
        logger.debug("keeps_model_within: read failed", exc_info=True)
        return False


def _room_stored_provider(room_token: str) -> str | None:
    """`rooms.provider` for a canonical token, or None. Never raises."""
    return _room_provider_for_token(room_token)


def _native_provider_choices(username: str, brain_config) -> list[dict]:
    """The providers a native room may run on, for an admin's provider select.

    `[brain.native] providers`, native's default first, each with its kind and
    its default model; empty for a non-admin (choosing the provider is
    admin-only, D22) and for a room whose brain is not native.
    """
    from istota.brain import native_providers
    from istota.brain._resolve import native_provider_id, native_reach_ids
    from istota.commands import provider_default_model

    if getattr(brain_config, "kind", None) != "native" or not _config.is_admin(username):
        return []
    specs = native_providers(_config.brain)
    default = native_provider_id(_config)
    out = []
    for provider_id in native_reach_ids(_config):
        spec = specs.get(provider_id)
        if spec is None:
            continue
        out.append({
            "id": provider_id,
            "kind": spec.kind,
            "default": provider_id == default,
            "default_model": provider_default_model(_config, provider_id) or None,
        })
    return out


def _install_model_caches() -> None:
    """Take up a discovery cache the daemon rewrote since this process last looked.

    The web process never fetches (D11); the scheduler's `model-catalogue` gate
    does, and this swaps the new lists in. One stat per cache file when nothing
    changed. Never raises.
    """
    from istota.llm import discovery

    discovery.install_from_cache_dir(discovery.config_cache_dir(_config))


def _model_entry(info, *, enabled: bool) -> dict:  # noqa: ANN001
    from istota.brain._resolve import supported_efforts

    price = None
    if info.price_source != "unknown":
        price = {
            "input": info.input_price_per_mtok,
            "output": info.output_price_per_mtok,
        }
    return {
        "ref": info.ref,
        "name": info.name,
        "provider": info.provider,
        "family": info.family,
        "reasoning": info.reasoning,
        "efforts": supported_efforts(info),
        "context_window": info.context_window,
        "input": list(info.input),
        "price": price,
        "enabled": enabled,
    }


def _chat_model_choices(brain_config, username: str, provider: str | None = None) -> list[dict]:
    """The models the room picker offers this viewer on ``brain_config``'s brain.

    An admin gets every current model the brain can run with tool calling,
    each marked `enabled` or not, across every provider a native room may be
    moved to (the picker fills from the provider chosen); anyone else gets the
    enabled ones of the room's own provider only (``provider``, the stored
    column; D9, D22), the set `_room_model_selection` admits. Grouped by
    provider, enabled first within each.
    """
    from istota.brain._resolve import effective_provider, enabled_patterns, enabled_refs
    from istota.commands import runnable_models
    from istota.llm.catalog import current_catalogue

    is_admin = _config.is_admin(username)
    enabled = set(enabled_refs(current_catalogue(), enabled_patterns(_config)))
    current = effective_provider(_config, brain_config.kind, provider)
    out = []
    for info in runnable_models(_config, brain_config.kind):
        if not info.supports_tools:
            continue
        if not is_admin and current and info.provider != current:
            continue
        is_enabled = info.ref in enabled
        if not is_admin and not is_enabled:
            continue
        out.append(_model_entry(info, enabled=is_enabled))
    out.sort(key=lambda m: (m["provider"], not m["enabled"], m["ref"].lower()))
    return out


def _alias_efforts(brain_config, alias: str) -> list[str] | None:
    """The effort levels the model an alias names takes on this brain, or
    None when that is not known (the brain's own model, an id the catalogue
    lacks)."""
    from istota.brain._resolve import (
        Resolution,
        config_providers,
        native_provider_id,
        native_reach_ids,
        resolve_selection,
        supported_efforts,
    )

    try:
        resolved = resolve_selection(
            alias,
            for_brain=brain_config.kind,
            providers=config_providers(_config),
            native_provider=native_provider_id(_config),
            native_reach=native_reach_ids(_config),
        )
    except Exception:  # noqa: BLE001 — an unknown answer, never a failed list
        return None
    if isinstance(resolved, Resolution) and resolved.info is not None and not resolved.brain_default:
        return supported_efforts(resolved.info)
    return None


def _room_model_status(brain_config, model: str, username: str, provider: str | None = None) -> dict:
    """What the picker says about a room's stored model for this viewer.

    `listed` when the viewer may pick it, `set_by_admin` when it resolves but
    is outside the viewer's enabled set (an admin pinned it, and it still runs
    for every member), `unavailable` when it does not resolve on the room's
    brain at all. `efforts` are its model's levels where the catalogue knows
    them. The model is read within the room's provider (``provider``, D22).
    """
    from istota.brain._resolve import (
        ResolveError,
        effective_provider,
        resolve_for_person,
        supported_efforts,
    )

    kind = getattr(brain_config, "kind", None)
    scope = effective_provider(_config, kind, provider)
    entry: dict = {"value": model, "status": "unavailable", "ref": None, "efforts": None}
    try:
        as_admin = resolve_for_person(model, _config, kind=kind, is_admin=True, provider=scope)
    except Exception:  # noqa: BLE001 — report it as unavailable rather than fail the list
        logger.debug("room_model_status: resolution failed", exc_info=True)
        return entry
    if isinstance(as_admin, ResolveError):
        return entry
    if as_admin.ref and scope and as_admin.provider != scope:
        return entry
    if as_admin.ref:
        entry["ref"] = as_admin.ref
    if as_admin.info is not None and not as_admin.brain_default:
        entry["efforts"] = supported_efforts(as_admin.info)
    entry["status"] = "listed"
    if not _config.is_admin(username):
        as_member = resolve_for_person(model, _config, kind=kind, is_admin=False, provider=scope)
        if isinstance(as_member, ResolveError) and as_member.code == "model_not_enabled":
            entry["status"] = "set_by_admin"
    return entry


def _chat_list_rooms(username: str) -> list[dict]:
    """The user's non-archived rooms from the unified registry — both web- and
    Talk-origin. A Talk room the bot joined surfaces here automatically (it was
    lazily registered on its first inbound message). Each registry room is given
    a ``web_chat_rooms`` handle (the frontend's integer room id) and a ``web``
    binding on first listing — that handle/binding *is* the room's web presence.
    Each entry carries ``origin`` so the UI can badge Talk rooms and gate the
    promote action, and ``last_activity`` so the sidebar can hold its
    most-recently-active-first order without refetching the list.

    The order is `list_member_rooms`' — newest activity first — and the client
    renders it as given, so this is where the sidebar's order is decided."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        # Only invent a room for a user who has none at all. The loop below
        # mints a handle for every registry room anyway, so asking for a
        # default first is what produced a second `general` beside the Talk one
        # on a user's first web visit (ISSUE-342): the helper counted handles,
        # and a Talk room's handle does not exist until this runs.
        registry = db.list_member_rooms(conn, username, include_archived=False)
        if not registry:
            db.ensure_default_web_chat_room(conn, username)
            registry = db.list_member_rooms(conn, username, include_archived=False)
        # One query for the whole listing rather than a binding lookup per
        # room. `talk_token` is what tells the client a *promoted* room is on
        # Talk — `origin` stays `web` for one by design, so without this key the
        # room reads as istota-only and the UI re-offers "Also open in Talk"
        # (ISSUE-342).
        talk_refs = db.talk_refs_for_member(conn, username)
        phone_bindings = db.phone_bindings_for_member(conn, username)
        email_threads = db.email_thread_tokens_for_member(conn, username)
        noted = _noted_room_tokens(conn, username)
        starred_counts = db.count_starred_messages_by_room(conn, username)
        out: list[dict] = []
        for r in registry:
            handle = db.ensure_web_chat_handle(
                conn, username, r.token, r.name or "Talk room",
            )
            # Membership says this room is visible to the user, so a leftover
            # per-user archived flag (set when they previously hid the room, then
            # were re-added by a new inbound) is stale — clear it so the payload
            # doesn't report a shown room as archived (ISSUE-134).
            if handle.archived:
                handle = db.update_web_chat_room(conn, handle.id, archived=False) or handle
            db.add_room_binding(conn, r.token, "web", r.token)
            d = _room_to_dict(handle)
            d["name"] = db.room_display_name(r, handle)
            d["origin"] = r.origin
            d["talk_token"] = talk_refs.get(r.token)
            d.update(_room_phone_fields(
                r, phone_bindings.get(r.token), email_thread=r.token in email_threads,
            ))
            d.update(_room_sharing(conn, r, username))
            # The kebab offers "My notes" for a shared room and for any room
            # the user already has notes about (one they have since left alone).
            d["has_my_notes"] = r.token in noted
            d["starred_count"] = starred_counts.get(r.token, 0)
            # Standing per-room model/effort default lives on the shared registry
            # room (canonical), not the per-user web handle.
            d["model"] = r.model
            d["effort"] = r.effort
            d["brain"] = r.brain
            d["incognito"] = r.incognito
            # The sidebar renders this list in order and re-sorts on this stamp
            # as messages stream in, so it is normalized the same way a message
            # row's `created_at` is — the client compares the two directly.
            d["last_activity"] = _iso_utc(r.last_activity or r.created_at)
            # Unread badge. Seed the web read cursor on first surface so a
            # pre-existing backlog doesn't read as unread, then count messages
            # past it. Per-room try/except so one bad count can't abort the
            # whole listing.
            try:
                db.initialize_room_read_state(conn, r.token, "web", username)
                d["unread_count"] = db.count_unread_messages(
                    conn, r.token, "web", username,
                )
            except Exception:
                logger.warning(
                    "unread count failed for room %s", r.token, exc_info=True,
                )
                d["unread_count"] = 0
            out.append(d)
    return out


def _noted_room_tokens(conn, username: str) -> set[str]:
    """Canonical tokens of the rooms ``username`` has notes about."""
    from istota import storage
    from istota.rooms.scopes import canonical_token

    try:
        names = storage.room_notes_tokens(_config, username)
    except Exception:
        logger.warning("room notes listing failed for %s", username, exc_info=True)
        return set()
    return {canonical_token(conn, token) or token for token in names}


def _chat_create_room(username: str, name: str, *, incognito: bool = False) -> dict:
    from istota import db
    with db.get_db(_config.db_path) as conn:
        room = db.create_web_chat_room(conn, username, name, incognito=incognito)
    d = _room_to_dict(room)
    d["incognito"] = incognito
    # Nothing has been said in it yet, so its activity stamp is its birth — but
    # it has to carry one, or the sidebar's activity sort would file the room
    # the user just created below every room they haven't touched in weeks.
    # Server-clocked rather than minted client-side, so it can't disagree with
    # the stamps the room list sends.
    d["last_activity"] = _iso_utc(room.created_at)
    return d


def _own_handle(conn, username: str, room_id: int):
    """``username``'s own `web_chat_rooms` handle for ``room_id``, or None.

    The handle half of the room-access resolver: the handle is theirs, and a
    group-owned room's group still lets them in (`db.group_room_admits`). A
    handle outlives a group archive, so holding one is not enough; every route
    that acts through a handle asks this rather than reading the row itself.
    """
    from istota import db

    handle = db.get_web_chat_room(conn, room_id)
    if handle is None or handle.user_id != username:
        return None
    if not db.group_room_admits(conn, handle.token, username):
        return None
    return handle


def _chat_owned_room(username: str, room_id: int):
    """Return the room if it belongs to ``username``, else None."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        return _own_handle(conn, username, room_id)


def _phone_room(room_token: str):
    """`routing.phone_room` over its own connection.

    The server half of the read-only phone room (decided 2026-10-01, groups
    since ISSUE-585): the client renders no composer there, and a client that
    sends anyway is refused here, since a hidden composer is not a gate.
    """
    from istota import db
    from istota.transport.routing import phone_room

    with db.get_db(_config.db_path) as conn:
        return phone_room(conn, room_token)


#: The send route's refusal for an email thread room. The client's read-only
#: notice in `routes/chat/+page.svelte` carries the same sentence.
EMAIL_THREAD_READ_ONLY = (
    "This is an email thread. Ask from your private chat and the bot will "
    "draft the reply."
)

#: A send whose ``about_room`` fails any of its checks. One body for every
#: cause, so the route says nothing about rooms the sender cannot link to.
ABOUT_ROOM_REFUSED = "cannot link this message to that room"
_MAX_ABOUT_ROOM_CHARS = 200


def _email_thread_room(room_token: str) -> bool:
    """`rooms.scopes.is_email_thread_room` over its own connection."""
    from istota import db
    from istota.rooms.scopes import is_email_thread_room

    with db.get_db(_config.db_path) as conn:
        return is_email_thread_room(conn, room_token)


def _task_answered_by_text(task_id: int) -> str | None:
    """The surface whose text answers the task's question, when web may not
    (`confirmations.answered_by_text`)."""
    from istota import confirmations, db

    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        if task is None:
            return None
        return confirmations.answered_by_text(conn, task)


_PHONE_LABELS = {"sms": "SMS", "whatsapp": "WhatsApp"}
#: Every surface whose private room is read-only here: the phone threads, and
#: the private email room (email on rooms, section 7). Kept apart from
#: `_PHONE_LABELS`, which also marks a texted turn's provenance.
_READ_ONLY_LABELS = {**_PHONE_LABELS, "email": "email"}


def _read_only_body(surface: str, *, group: bool = False) -> dict:
    label = _READ_ONLY_LABELS.get(surface, surface)
    if group:
        error = (f"This room is a {label} group and is read-only here; a message "
                 f"sent from here would reach nobody in the group. Write in the "
                 f"group on {label} instead.")
    else:
        error = (f"This room is the transcript of your {label} conversation "
                 f"and is read-only here. Reply by {label} instead.")
    return {"error": error, "read_only": True}


def _read_only_refusal(surface: str, *, group: bool = False) -> JSONResponse:
    return JSONResponse(_read_only_body(surface, group=group), status_code=409)


def _switched_off_body() -> dict:
    from istota.rooms import veto as room_veto

    return {"error": "This room is switched off and records nothing. A member "
                     f"switches it back on with !{room_veto.command_word(_config)} on."}


async def _room_write_refusal(token: str, *, switched_off: bool = True) -> dict | None:
    """The 409 body a send into this room meets, or None when web may write there.

    One rule for `chat_send_message` and `chat_voice_send`: a phone room is
    answered by text, an email thread room is the mail thread itself, and a
    room switched off records nothing. The chat send passes
    ``switched_off=False`` and asks `_chat_room_off` later, because a member's
    `!<bot> on` has to reach a room that is off.
    """
    phone = await asyncio.to_thread(_phone_room, token)
    if phone is not None:
        return _read_only_body(phone.surface, group=phone.group)
    if await asyncio.to_thread(_email_thread_room, token):
        return {"error": EMAIL_THREAD_READ_ONLY, "read_only": True}
    if switched_off and await asyncio.to_thread(_chat_room_off, token):
        return _switched_off_body()
    return None


def _chat_answer_confirmation(
    username: str,
    token: str,
    text: str,
    answer,
    reply_to_msg_id: int | None = None,
    client_msg_id: str | None = None,
) -> dict | None:
    """Answer the held task this reply lands on. None = nothing to answer.

    The web half of ISSUE-243. Returning None rather than a string when nothing
    is parked is what keeps the fall-through rule intact: "yes" is a perfectly
    ordinary reply to a question the bot asked in prose, so matching the word
    must not by itself suppress task creation — only finding a parked question
    may.

    Path A works here because ISSUE-242's mirror stamps the prompt's Talk id
    onto the mirrored ``messages`` row, so a cited web reply can be walked back
    to ``tasks.talk_response_id``. The citation is checked against this room
    first, so the endpoint does not become an id oracle for another's rooms.
    """
    from istota import confirmations, db

    with db.get_db(_config.db_path) as conn:
        # A retry of a send we accepted but never got to report must resolve to
        # the answer it already gave, not answer again. Re-resolving is not
        # merely wasteful: the first attempt consumed the question, so a second
        # gate parked in between would be the single open one and get approved
        # on a "yes" the user typed at a different question entirely. The
        # ordinary send path's `_is_own_replay` sees this row but only as a
        # replayed turn with no task; it cannot return the ack, which is what a
        # retried answer has to get back.
        prior = db.find_confirmation_exchange(conn, token, client_msg_id)
        if prior is not None:
            user_msg_id, system_msg_id, ack = prior
            return {
                "ack": ack,
                "user_msg_id": user_msg_id,
                "system_msg_id": system_msg_id,
            }
        # A key that names any other turn of this sender's here is a retry of
        # an ordinary send ("yes" with nothing parked, ISSUE-1157): the send
        # path replays it. Answering would approve whatever parked since. A
        # co-member's key is given up instead, as `record_inbound` does.
        if client_msg_id and _is_own_replay(conn, token, client_msg_id, username):
            return None
        if db.find_send_by_client_msg_id(conn, token, client_msg_id) is not None:
            client_msg_id = None

        talk_response_id: int | None = None
        if reply_to_msg_id is not None:
            target = db.get_reply_target(conn, reply_to_msg_id)
            if target is not None and target[0] == token:
                external = db.get_message_external_id(conn, reply_to_msg_id, "talk")
                if external and external.isdecimal():
                    talk_response_id = int(external)

        res = confirmations.resolve(
            conn, username, conversation_token=token,
            talk_response_id=talk_response_id,
        )
        if res.ambiguous:
            # Nothing was decided, so nothing is recorded — the listing is a
            # "say which", and the `!command` inline-only precedent fits it
            # where the decision precedent does not. It is also the one branch
            # that consumes no question, so recording it would let a client
            # loop append transcript rows without bound (this path returns
            # before `_chat_create_web_task`, where the rate limit lives).
            return {
                "ack": confirmations.ambiguity_listing(conn, res.ambiguous),
                "user_msg_id": None,
                "system_msg_id": None,
            }
        if res.task is None:
            return None

        if res.task.whatsapp_confirmation_request_id:
            from istota.relay import relays as message_relays
            from istota.async_runtime import run_coro
            from istota.relay.requests import RequestError
            try:
                origin = message_relays.private_origin(conn, _config, actor_user_id=username,
                                                       surface="web", conversation_token=token)
                run_coro(message_relays.verify_private_audience(_config, actor_user_id=username, origin=origin))
            except RequestError:
                return {"ack": "Confirm relay questions from a verified private conversation.",
                        "user_msg_id": None, "system_msg_id": None}
        ack = confirmations.apply_answer(conn, res.task, answer, _config, by="web", conversation_token=token)
        user_msg_id, system_msg_id = confirmations.record_exchange(
            conn, token, answer_text=text, ack=ack, origin_surface="web",
            client_msg_id=client_msg_id, answered_by=username,
        )
        if (
            user_msg_id is None and client_msg_id
            and db.find_send_by_client_msg_id(conn, token, client_msg_id) is not None
        ):
            # A concurrent send took the key between the lookups and the
            # answer row. An approval nothing in the room records is not
            # committed; the send path resolves the key instead.
            conn.rollback()
            prior = db.find_confirmation_exchange(conn, token, client_msg_id)
            if prior is None:
                return None
            user_msg_id, system_msg_id, ack = prior
            return {
                "ack": ack,
                "user_msg_id": user_msg_id,
                "system_msg_id": system_msg_id,
            }
        conn.commit()

    return {
        "ack": ack,
        "user_msg_id": user_msg_id,
        "system_msg_id": system_msg_id,
    }


def _chat_mark_room_read(username: str, room_id: int) -> dict | None:
    """Advance the user's web read cursor for a room to its current newest
    message. Returns ``{cursor, advanced, room_token}``, or None if the room
    isn't the user's. ``advanced`` gates the web→Talk read push — the UI fires
    mark-read on every visibilitychange, so no-op calls are common and must
    not hit Nextcloud."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        room = _own_handle(conn, username, room_id)
        if room is None:
            return None
        old = db.get_room_read_state(conn, room.token, "web", username)
        max_id = db.room_max_message_id(conn, room.token)
        db.set_room_read_state(conn, room.token, "web", max_id, username)
    return {"cursor": max_id, "advanced": max_id > old, "room_token": room.token}


def _is_talk_backed(conn, reg, token: str) -> bool:
    """True for a room whose transcript is also a live Nextcloud conversation.

    The predicate behind "hide per user, never destroy". It asks about the
    *binding*, not about `origin`, and that is the ISSUE-408 fix: a room created
    in web chat and later promoted to Talk keeps `origin = 'web'`, so an
    origin-only test sent it down the hard-delete path — which erased its
    dismissal tombstone along with everything else keyed on the token, sent
    nothing to Talk, and left the poll to find a live conversation with no
    registry row and register it from scratch. The room came back with a fresh
    handle and no memory of having been hidden.

    `origin == "talk"` is kept as the first arm rather than folded into the
    binding test: a Talk-origin room is Talk-backed whether or not its binding
    row survived, and this is a "do not destroy" guard, so the reading that
    preserves more is the safe one.

    It asks the binding *row*, never Nextcloud, and the residual is accepted
    rather than overlooked: a binding outlives the conversation it names
    (ISSUE-401), so a room whose Talk conversation was deleted reads as
    Talk-backed and can no longer be hard-deleted from web — it is hidden
    instead, and its transcript and dangling binding are kept. Probing here
    would put a network call, and `_talk_conversation_verdict`'s three-way
    answer, inside a delete handler; an unreachable Nextcloud would then decide
    whether a room is destroyed. "Reconnect to Talk" is the repair path for that
    room, and it already owns that verdict.
    """
    from istota import db

    if reg is not None and reg.origin == "talk":
        return True
    return db.get_room_binding(conn, token, "talk") is not None


class _RoomSettingsRefused(Exception):
    """A shared room's setting changed by someone who is not its host (403)."""


class _RoomNotListable(Exception):
    """`listed` sent for a room that is not an email thread (400)."""


#: The PATCH's refusal for `listed` on any room but an email thread.
ROOM_NOT_LISTABLE = "only an email thread can be listed"


def _chat_update_room(
    username: str, room_id: int, name: str | None, archived: bool | None,
    model=_UNSET, effort=_UNSET, brain=_UNSET, color=_UNSET, guest_reply=_UNSET,
    listed=_UNSET,
    speech_mode=_UNSET,
    disposition=_UNSET,
    push_notifications=_UNSET,
    provider=_UNSET,
) -> dict | None:
    """Apply a room PATCH. `_UNSET` on a field means its key was absent.

    **`room.user_id != username` below is not the admin gate.** It checks
    ownership of the per-user `web_chat_rooms` handle, which every member of a
    shared room has. D8's gate on the `brain` key is `config.is_admin` at the
    route, and this function is reached only once that has passed.

    **`brain` is applied before `model`, and that ordering is the feature.**
    Both keys arrive in one body — the settings modal makes that the common
    case — and the sequence is: set the brain, run the clearing rule against
    the pin the room *already held*, then write whatever the body explicitly
    chose. So `{"brain": "native", "model": "vendor/x"}` ends with both set,
    because the caller picked that model for the brain they were switching to
    and the route validated it against exactly that brain.

    It used to run the other way — model first, then the brain, then the rule —
    which meant a model sent alongside a crossing brain change was written and
    immediately taken back out, and the modal had to disable its own model
    picker and tell the user to come back after saving. The clearing rule is
    still what removes a pin the caller did *not* replace, which is the case it
    was written for: `{"brain": "native"}` on a room holding an anthropic id
    ends with the brain set and the model cleared, because that id was resolved
    in the outgoing brain's namespace and the room stores no alias to
    re-resolve it from.

    The rule itself is `commands._clear_pin_across_namespaces` — the same
    function `!brain` calls, not a second copy — and the response reports what
    it dropped through `cleared`, which names the effort too: the rule moves
    model and effort as a pair. A value the body supplied is removed from that
    report, since it was replaced rather than lost. A bare effort on a room
    with no model pin survives, because the rule returns early with nothing to
    lose.

    **`provider` follows `brain` and precedes `model`** (D22): the provider is
    native's, so it is set once the brain is known, and the model the body
    names is an id within it (the route has already resolved and split it).
    Moved without a model, the room keeps its model only where that resolves
    within the new provider; otherwise it is cleared and reported in
    `cleared`.
    """
    from istota import db
    from istota.rooms import policy as room_policy
    with db.get_db(_config.db_path) as conn:
        room = _own_handle(conn, username, room_id)
        if room is None:
            return None
        if push_notifications is not _UNSET and not db.is_room_member(conn, room.token, username):
            return None
        # Name, model, effort and brain are the room's, not this handle's, so
        # in a shared room they are the host's. Colour and hiding stay per
        # member. Checked before any write, so a refused body changes nothing.
        if name is not None or any(v is not _UNSET for v in (model, effort, brain, provider)):
            # The handle outlives membership (a hidden Talk-backed room), so
            # ask for current membership as `push_notifications` does.
            if not db.is_room_member(conn, room.token, username):
                raise _RoomSettingsRefused(room_policy.NOT_A_MEMBER_REFUSAL)
            refusal = room_policy.settings_refusal(conn, room.token, username)
            if refusal:
                raise _RoomSettingsRefused(refusal)
        if guest_reply is not _UNSET:
            refusal = room_policy.guest_reply_refusal(conn, room.token, username)
            if refusal:
                raise _RoomSettingsRefused(refusal)
        # Only an email thread room is hidden, so only one can be listed.
        # Per member, like colour, so no host check.
        if listed is not _UNSET:
            from istota.rooms.scopes import is_email_thread_room

            if not is_email_thread_room(conn, room.token):
                raise _RoomNotListable(ROOM_NOT_LISTABLE)
        # The disposition is part of when the bot speaks, so the same rule.
        if speech_mode is not _UNSET or disposition is not _UNSET:
            refusal = room_policy.speech_mode_refusal(conn, room.token, username)
            if refusal:
                raise _RoomSettingsRefused(refusal)
        # `_UNSET` → leave the column alone; `None` (an explicit null or "" in
        # the body) → clear it, which the store spells as the empty string.
        # Colour and `listed` are the fields written straight to the handle:
        # `model`, `effort` and `brain` below all land on the canonical
        # registry row instead, because they are room-global and these are
        # not (ISSUE-433).
        updated = db.update_web_chat_room(
            conn, room_id, name=name, archived=archived,
            color=("" if color is None else color) if color is not _UNSET else None,
            listed=listed if listed is not _UNSET else None,
            push_notifications=push_notifications if push_notifications is not _UNSET else None,
        )
        cleared: list[str] = []
        # Keep the unified room registry in sync (the cross-surface room list /
        # future sidebar reads it, not web_chat_rooms).
        if updated is not None:
            # Per-room model/effort default (canonical). Only touch a column
            # when its key was present in the request, so a name-only edit
            # doesn't clobber the model default. Merge against current state.
            if brain is not _UNSET:
                # The brain goes first, and the rule then judges the pin the
                # room *already held* — not one this same request supplied,
                # which is written below and was validated against the incoming
                # brain by the route.
                reg = db.get_room(conn, updated.token)
                if reg is not None:
                    from istota.commands import _clear_pin_across_namespaces
                    dropped = _clear_pin_across_namespaces(
                        _config, conn, updated.token, reg,
                        source_type="web",
                        # `str()` because `rooms.brain` is TEXT with no CHECK
                        # against a dynamically typed store, and this is a
                        # route: a non-string on the row would otherwise be an
                        # AttributeError out of `.strip()`. A value that is not
                        # a known kind reads as an unestablished namespace and
                        # clears the pin, which is the safe direction.
                        outgoing=str(reg.brain or "").strip(),
                        incoming=brain,
                    )
                    if dropped and reg.model:
                        cleared = ["model"] + (["effort"] if reg.effort else [])
                db.set_room_brain(conn, updated.token, brain)
            if provider is not _UNSET:
                reg = db.get_room(conn, updated.token)
                if reg is not None and (reg.provider or None) != provider:
                    db.set_room_provider(conn, updated.token, provider)
                    if model is _UNSET and reg.model and not _model_within_provider(
                        conn, updated.token, reg.model, provider,
                    ):
                        db.set_room_model_effort(conn, updated.token, None, None)
                        cleared = sorted(set(cleared) | {"model"} | ({"effort"} if reg.effort else set()))
            if model is not _UNSET or effort is not _UNSET:
                # Re-read: the clearing rule above may have just nulled both
                # columns, and an absent key must merge against that rather
                # than against what the row held before it ran.
                reg = db.get_room(conn, updated.token)
                new_model = model if model is not _UNSET else (reg.model if reg else None)
                new_effort = effort if effort is not _UNSET else (reg.effort if reg else None)
                # The namespace recorded beside the model (ISSUE-420). Derived
                # live only where this body actually supplied a model, since the
                # route validated *that* value against the brain the room now
                # holds — read after the `set_room_brain` above, so a brain and
                # a model saved together record the incoming brain's namespace.
                # Where the model is merely being carried through unchanged, the
                # stored namespace is carried through with it: re-deriving would
                # stamp today's lane onto an id written some time ago, which is
                # the inference this column exists to replace.
                if model is not _UNSET:
                    new_namespace = _pin_namespace_for_room(conn, updated.token)
                else:
                    new_namespace = reg.model_namespace if reg else None
                db.set_room_model_effort(
                    conn, updated.token, new_model, new_effort,
                    namespace=new_namespace if new_model else None,
                )
                # A value the caller supplied was replaced, not lost, so it does
                # not belong in the report. Reported only where the rule dropped
                # something the body did not put back.
                if model is not _UNSET:
                    cleared = [c for c in cleared if c != "model"]
                if effort is not _UNSET:
                    cleared = [c for c in cleared if c != "effort"]
            if name is not None:
                db.rename_room(conn, updated.token, updated.name)
            if guest_reply is not _UNSET:
                room_policy.set_guest_reply(conn, updated.token, guest_reply)
            if speech_mode is not _UNSET:
                room_policy.set_speech_mode(conn, updated.token, speech_mode)
            if disposition is not _UNSET:
                room_policy.set_disposition(conn, updated.token, disposition)
            if archived is not None:
                reg = db.get_room(conn, updated.token)
                if _is_talk_backed(conn, reg, updated.token):
                    # Shared Talk room: hide per-user via membership, never via
                    # the global archived flag (ISSUE-134) — that would hide it
                    # from the other participants too. Mirror _chat_delete_room:
                    # the dismissal tombstone is what makes the hide durable
                    # against the poll's membership re-seed, so write/clear it
                    # alongside the membership change.
                    if archived:
                        db.remove_room_member(conn, updated.token, username)
                        db.dismiss_room(conn, updated.token, username)
                    else:
                        # Un-hiding is the member's own act on a room they
                        # already read: not a join (D3).
                        db.add_room_member(
                            conn, updated.token, username, acknowledged=True,
                        )
                        db.undismiss_room(conn, updated.token, username)
                        # A promoted room archived *before* ISSUE-408 took the
                        # other arm and set the global flag, which nothing here
                        # would ever clear — `list_member_rooms` subtracts it as
                        # well as the tombstone, so the room would stay hidden
                        # with no control left that could bring it back. A no-op
                        # on a room whose flag was never set.
                        #
                        # Only for a room that is not Talk-origin. On one that
                        # is, the flag is `archive_orphaned_talk_rooms` saying
                        # the bot left the Nextcloud conversation — a fact about
                        # the deployment, not this user's hide, and not theirs
                        # to clear by unarchiving their own handle.
                        if reg is not None and reg.origin != "talk":
                            db.set_room_archived(conn, updated.token, False)
                elif reg is not None and (reg.user_id != username
                                          or db.is_group_owned_room(reg)):
                    # A co-member's archive is their own hide, never the global
                    # flag that hides the room from its creator too. Membership
                    # stays: hiding is not leaving, and they are still someone
                    # an answer here can reach. In a group-owned room the
                    # creator's hide is the same: the room is the group's, and
                    # leaving it is leaving the group.
                    if archived:
                        db.dismiss_room(conn, updated.token, username)
                    else:
                        db.undismiss_room(conn, updated.token, username)
                else:
                    db.set_room_archived(conn, updated.token, bool(archived))
        if updated is None:
            return None
        d = _room_to_dict(updated)
        reg = db.get_room(conn, updated.token)
        # Registry first, for the reason `_promoted_room_dict` gives: the client
        # spreads this response over its room record, so a colour-only or
        # archive-only PATCH answering with the handle's mint-time name would
        # overwrite a correct sidebar entry with the stale one (ISSUE-474). A
        # rename is unaffected either way — it writes both rows.
        d["name"] = db.room_display_name(reg, updated)
        d["model"] = reg.model if reg else None
        d["effort"] = reg.effort if reg else None
        d["brain"] = reg.brain if reg else None
        d["incognito"] = bool(reg and reg.incognito)
        if cleared:
            # Not room state: a report of what this request did, so a client
            # that PATCHed a brain alongside a model or an effort can say what
            # was dropped rather than showing it silently gone. Present only
            # when something was cleared, and the store strips it before
            # merging the response into its room record.
            d["cleared"] = cleared
        # The client merges this response into its room record, so it has to
        # carry the same identity keys the listing does — a key the listing
        # sends and this omits reads as absent to any consumer that replaces
        # rather than spreads (ISSUE-342). `origin` is omitted rather than
        # guessed when there is no registry row: everywhere else it comes from
        # that row, and a handle without one means unknown, not `web`.
        if reg is not None:
            d["origin"] = reg.origin
        binding = db.get_room_binding(conn, updated.token, "talk")
        d["talk_token"] = binding.surface_ref if binding else None
        if reg is not None:
            from istota.rooms.scopes import is_email_thread_room

            d.update(_room_phone_fields(
                reg, db.phone_bindings_for_member(conn, username).get(reg.token),
                email_thread=is_email_thread_room(conn, reg.token),
            ))
        d.update(_room_sharing(conn, reg, username))
    return d


_LEAVE_THE_GROUP = "This room's membership follows its group; leave the group instead."


def _group_managed_refusal(username: str, room_id: int) -> dict:
    """The 409 body for a refused action on a group-owned room, read again
    for a route whose worker returned only a status. It names the group and
    where in Groups to go (`groups.rooms.managed_refusal`)."""
    from istota import db
    from istota.groups.rooms import managed_refusal

    with db.get_db(_config.db_path) as conn:
        handle = _own_handle(conn, username, room_id)
        reg = db.get_room(conn, handle.token) if handle is not None else None
        if reg is not None and db.is_group_owned_room(reg):
            return managed_refusal(conn, reg, _LEAVE_THE_GROUP)
    return {"error": _LEAVE_THE_GROUP, "reason": "group_managed"}


def _chat_delete_room(username: str, room_id: int) -> str:
    """Hard-delete a room and its token-scoped rows. Returns a status string:
    ``"not_found"`` (unknown / not owned), ``"busy"`` (a task is in flight),
    ``"group_managed"`` (a group-owned room, left only by leaving the group), or
    ``"ok"``. The DB cascade is one transaction; the ``CHANNEL.md`` removal is
    best-effort and never fails the delete."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        room = _own_handle(conn, username, room_id)
        if room is None:
            return "not_found"
        # A group's room is left by leaving the group, and goes only with it:
        # neither a member's leave nor the creator's delete applies.
        if db.is_group_owned_room(db.get_room(conn, room.token)):
            return "group_managed"
        if db.count_active_web_tasks(conn, room.token, username) > 0:
            return "busy"
        # A Talk-backed room is hidden per-user, not destroyed: deleting from web
        # must not wipe a Nextcloud Talk conversation's mirrored history, and —
        # because the room is shared (ISSUE-134) — must not hide it from the
        # other participants. Drop only this user's membership + archive their own
        # handle; the global `rooms.archived` flag stays reserved for "the bot
        # left the Nextcloud room" (archive_orphaned_talk_rooms). A promoted room
        # is Talk-backed too, and took the other branch until ISSUE-408 — the
        # delete was never a delete, since nothing is sent to Talk and the poll
        # re-registered the surviving conversation on its next cycle.
        reg = db.get_room(conn, room.token)
        if _is_talk_backed(conn, reg, room.token):
            db.remove_room_member(conn, room.token, username)
            # Durable hide tombstone: the poll-time Talk-room registration
            # backfill re-adds membership for every participant, so dropping the
            # membership row alone wouldn't keep the room hidden. The tombstone
            # excludes it from the web list until the user re-engages (posts in
            # the room), which clears it via `record_inbound`.
            db.dismiss_room(conn, room.token, username)
            db.update_web_chat_room(conn, room_id, archived=True)
            return "ok"
        # Every member holds a handle of their own, so owning *this* handle does
        # not make the room yours. A member who did not create it leaves it;
        # only the creator destroys what everyone else reads.
        if reg is not None and reg.user_id != username:
            db.drop_web_room_member(conn, room.token, username)
            return "ok"
        # The creator's delete destroys what every member reads, so it waits on
        # any member's work in the room, not only the creator's.
        if db.count_active_room_tasks(conn, room.token) > 0:
            return "busy"
        # Taken before the delete removes the member rows: every member's notes
        # about the room go with it.
        members = db.list_room_members(conn, room.token)
        aliases = db._room_ref_tokens(conn, room.token, include_surface_refs=False)
        incognito_tasks = _incognito_room_tasks(conn, reg)
        db.delete_web_chat_room(conn, room_id, username)
        token = room.token
    if incognito_tasks is not None:
        _wipe_incognito_room(username, token, incognito_tasks)
    from istota import storage
    try:
        storage.delete_room_notes_for(_config, members, token, aliases=aliases)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("chat room delete: room notes cleanup failed: %s", exc)
    # Best-effort: drop the channel's CHANNEL.md directory. Outside the DB
    # transaction; a filesystem failure leaves the dir but doesn't fail the API.
    if _config.workspace_path:
        channel_dir = _config.workspace_path / "Channels" / token
        try:
            shutil.rmtree(channel_dir, ignore_errors=True)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("chat room delete: CHANNEL.md cleanup failed: %s", exc)
    return "ok"


def _incognito_room_tasks(conn, reg) -> list | None:
    """The tasks an incognito room's delete has to clear files for, read before
    their rows go. None for any other room, whose files stay as they always have."""
    from istota import db

    if reg is None or not reg.incognito:
        return None
    rows = conn.execute(
        "SELECT id FROM tasks WHERE conversation_token = ?", (reg.token,),
    ).fetchall()
    return [db.get_task(conn, row[0]) for row in rows]


def _wipe_incognito_room(username: str, token: str, tasks: list) -> None:
    """What deleting an incognito room removes beyond the rows and `Channels/<token>`:
    indexed chunks, held drafts, inbox rows, the sent-mail ledger's rows for its
    tasks, session transcripts and the files uploaded in it.

    Best-effort after the commit, like the `CHANNEL.md` removal. A failure is
    logged by kind, and never with a path, which can carry an upload's name.
    """
    from istota import db
    from istota.memory.search import delete_namespace_chunks
    from istota.session.session_log import resolve_session_log_dir
    from istota.session.session_log_read import find_logs
    from istota.workspace.listing import ListingError
    from istota.workspace.writes import delete_entry

    try:
        with db.get_db(_config.db_path) as conn:
            delete_namespace_chunks(conn, f"channel:{token}")
            conn.execute("DELETE FROM outbound_drafts WHERE room_token = ?", (token,))
            conn.execute("DELETE FROM notifications WHERE room_token = ?", (token,))
            conn.execute("DELETE FROM sent_emails WHERE conversation_token = ?", (token,))
    except Exception as exc:
        logger.warning("incognito room delete: rows not removed: %s", type(exc).__name__)
    log_root = resolve_session_log_dir(_config.db_path, _config.brain.native.session_log.dir)
    roots = _chat_upload_roots(username)
    for task in tasks:
        for log in find_logs(log_root, username, task_id=task.id):
            try:
                log.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("incognito room delete: log not removed: %s", type(exc).__name__)
        for name in task.attachments or []:
            path = Path(name)
            root = next((r for r in roots if path.is_relative_to(r) and path != r), None)
            if root is None or ".." in path.parts:
                continue
            # Walked from above the task-writable tree, as admission does, so a
            # link swapped in there cannot aim this at another file.
            anchor = _config.temp_dir if root == roots[-1] else _config.workspace_path
            parts = path.relative_to(anchor).parts
            try:
                delete_entry(anchor, list(parts[:-1]), parts[-1])
            except (OSError, ValueError, ListingError) as exc:
                logger.warning("incognito room delete: upload not removed: %s", type(exc).__name__)


def _chat_member_room(conn, username: str, room_id: int):
    """``(handle, registry room)`` when ``username`` holds this handle *and* is a
    member of its room, else None.

    Both, because a handle survives a Talk-backed room's per-user hide; the
    membership endpoints answer members only, and a 404 for everything else
    says nothing about whether the room exists.
    """
    from istota import db
    handle = _own_handle(conn, username, room_id)
    if handle is None:
        return None
    if not db.is_room_member(conn, handle.token, username):
        return None
    reg = db.get_room(conn, handle.token)
    if reg is None:
        return None
    return handle, reg


def _room_sharing(conn, reg, username: str) -> dict:
    """``shared`` and ``policy`` for one room, as the settings modal reads them.

    ``managed_by`` names the group a group-owned room's membership follows
    (`groups.rooms.managed_by`), else None, whatever the headcount.

    ``policy`` is None for a room one human reads. For a
    shared room it carries the host, the guest reply mode and
    ``settings_refusal``, which is `room_policy.settings_refusal`'s own answer,
    so the modal's read-only state and the PATCH's 403 are one rule. Asking it
    records a host found gone, the sticky loss D14 describes; ``host`` None is
    what the chat page shows as a hostless room.
    """
    from istota import db
    from istota.groups.rooms import managed_by as group_managed_by
    from istota.rooms import policy as room_policy

    off = _room_off(conn, reg)
    managed_by = group_managed_by(conn, reg, username)
    if reg is None or not db.room_is_shared(conn, reg.token):
        return {"shared": False, "policy": None, "off": off, "managed_by": managed_by}
    refusal = room_policy.settings_refusal(conn, reg.token, username)
    policy = room_policy.get_policy(conn, reg.token)
    if policy is None:
        return {"shared": True, "policy": None, "off": off, "managed_by": managed_by}
    return {
        "shared": True,
        "off": off,
        "managed_by": managed_by,
        "policy": {
            "host": policy.host_user_id,
            "is_host": policy.host_user_id == username,
            "guest_reply": policy.guest_reply,
            # An email thread room has no guest mode, so the modal hides the
            # guest reply setting (`private_replies.guest_reply_mode`).
            "email_thread": db.get_room_binding(conn, reg.token, "email") is not None,
            # The room's own speech mode (null: it follows the deployment),
            # what it resolves to now, and what following the deployment
            # means, so the modal can label "Follow deployment" (ISSUE-640).
            "speech_mode": room_policy.normalize_mode(policy.speech_mode),
            "effective_speech_mode": room_policy.effective_speech_mode(
                conn, reg.token, _config.speech_gate.mode,
            ),
            "deployment_speech_mode": (
                room_policy.normalize_mode(_config.speech_gate.mode)
                or _config.speech_gate.mode
            ),
            # The same three for the classifier's disposition (ISSUE-654).
            "disposition": room_policy.own_disposition(policy),
            "effective_disposition": room_policy.effective_disposition(
                conn, reg.token, _config.speech_gate.disposition,
            ),
            "deployment_disposition": room_policy.normalize_disposition(
                _config.speech_gate.disposition, warn=False,
            ),
            "settings_refusal": refusal,
        },
    }


def _room_off(conn, reg) -> dict | None:
    """``off`` on the listing: when the room was switched off (D8) and by whom.

    Independent of ``shared``: a room stays off after its vetoers leave, which
    is when it may have become private. A guest is named by the display name
    they chose; the members of the room are the ones reading it.
    """
    from istota.rooms import veto as room_veto

    state = room_veto.switched_off(conn, reg.token if reg is not None else None)
    if state is None:
        return None
    return {
        "at": _iso_utc(state["at"]),
        "by": [
            {
                "name": (_display_name_for(v["user_id"]) if v["user_id"]
                         else (v["display_name"] or "a guest")),
                "guest": v["user_id"] is None,
                "agreed": v["agreed"],
            }
            for v in state["vetoers"]
        ],
        "way_back": room_veto.way_back(_config),
    }


def _member_dict(reg, user_id: str) -> dict:
    return {
        "user_id": user_id,
        "display_name": _display_name_for(user_id),
        "is_owner": user_id == reg.user_id,
    }


def _chat_list_members(username: str, room_id: int) -> dict | None:
    from istota import db
    with db.get_db(_config.db_path) as conn:
        found = _chat_member_room(conn, username, room_id)
        if found is None:
            return None
        handle, reg = found
        members = [
            _member_dict(reg, m) for m in db.list_room_members(conn, handle.token)
        ]
        # A group-owned room's people are its group's, so nobody manages them
        # here: the pane links to Groups instead.
        from istota.groups.rooms import managed_by
        managed = managed_by(conn, reg, username)
        can_manage = managed is None and reg.user_id == username and not _is_talk_backed(
            conn, reg, handle.token,
        )
        # What an add discloses, for the add dialog to state before the
        # creator sends `acknowledge_history`.
        message_count = db.count_room_messages(conn, handle.token)
        # The add route refuses one (ISSUE-606); the pane says so instead.
        from istota.rooms.scopes import is_email_thread_room
        email_thread = is_email_thread_room(conn, reg.token)
    members.sort(key=lambda m: (not m["is_owner"], m["user_id"]))
    return {"members": members, "can_manage": can_manage, "message_count": message_count,
            "email_thread": email_thread, "managed_by": managed}


def _chat_add_member(
    username: str, room_id: int, target: str,
) -> tuple[int, dict]:
    """Add ``target`` to a web room. The body is already validated.

    Only the room's creator adds (D3): adding discloses the whole transcript,
    so it is not delegable. A Talk-bound room takes its membership from Talk,
    whose poll would undo a write here within a cycle.
    """
    from istota import db
    with db.get_db(_config.db_path) as conn:
        found = _chat_member_room(conn, username, room_id)
        if found is None:
            return 404, {"error": "room not found"}
        handle, reg = found
        if db.is_group_owned_room(reg):
            from istota.groups.rooms import managed_refusal
            return 409, managed_refusal(
                conn, reg, "This room's members are its group's; add them to the group in Groups.")
        if reg.incognito:
            return 409, {"error": "An incognito room has one member, so nobody can be added."}
        if _is_talk_backed(conn, reg, handle.token):
            return 409, {"error": "membership of a Talk room is managed in Talk"}
        # A private phone thread has one reader. A second member makes it
        # shared, and a shared phone room is answered, recorded into and
        # backfilled by nothing (`routing.private_phone_room` refuses it).
        # A WhatsApp group room is not a private thread and takes members.
        from istota.transport.routing import phone_transcript_surface
        phone = phone_transcript_surface(conn, handle.token)
        if phone is not None:
            label = _READ_ONLY_LABELS.get(phone, phone)
            return 409, {
                "error": f"This room is the transcript of your {label} "
                         "conversation and has one reader; members cannot be added.",
                "read_only": True,
            }
        # An email thread is its host's correspondence (ISSUE-606): another
        # istota user on it is a correspondent, whose turn runs as the host
        # with every scope withheld. As a member they would speak at their own
        # reach and could make the bot mail the host's correspondents.
        if db.get_room_binding(conn, reg.token, "email") is not None:
            return 409, {
                "error": "This room is an email thread and belongs to its host. "
                         "Others on the thread take part as correspondents; "
                         "members cannot be added.",
                "read_only": True,
            }
        if reg.user_id != username:
            return 403, {"error": "only the room's creator can add members"}
        if target not in _config.users:
            return 400, {"error": "unknown user"}
        added = db.add_web_room_member(
            conn, handle.token, target, display_name=_display_name_for(target),
        )
        return (201 if added else 200), {"member": _member_dict(reg, target)}


def _chat_remove_member(username: str, room_id: int, target: str) -> tuple[int, dict]:
    """Remove ``target`` from a web room: the creator removes anyone but
    themselves, a member removes themselves."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        found = _chat_member_room(conn, username, room_id)
        if found is None:
            return 404, {"error": "room not found"}
        handle, reg = found
        if _is_talk_backed(conn, reg, handle.token):
            return 409, {"error": "membership of a Talk room is managed in Talk"}
        if db.is_group_owned_room(reg):
            from istota.groups.rooms import managed_refusal
            return 409, managed_refusal(conn, reg, (
                "This room's membership follows its group; change it in Groups."
                if target != username else _LEAVE_THE_GROUP))
        if target != username and reg.user_id != username:
            return 403, {"error": "only the room's creator can remove others"}
        if not db.is_room_member(conn, handle.token, target):
            return 404, {"error": "not a member"}
        # The creator is the only one who can manage the room, so they cannot
        # leave it with others still in it; deleting the room is the way out.
        # This also refuses removing the last member.
        if target == reg.user_id:
            return 409, {"error": "the room's creator cannot leave it; delete the room instead"}
        # Same rule as leaving through the room delete: a task of theirs still
        # running here would answer into a room they are no longer in.
        if db.count_active_web_tasks(conn, handle.token, target) > 0:
            return 409, {"error": "member has a task in progress"}
        db.drop_web_room_member(conn, handle.token, target)
    return 204, {}


def _chat_users_directory() -> list[dict]:
    """The deployment's own users, to invite from. A user id and a display name
    and nothing else: no address, no profile field. Storage-agnostic on
    purpose — Nextcloud's directory would make membership a Nextcloud feature."""
    return [
        {"user_id": user_id, "display_name": _display_name_for(user_id)}
        for user_id in sorted(_config.users)
    ]


def _chat_claim_host(username: str, room_id: int) -> tuple[int, dict]:
    """`!room host` from the web: a member claims a room that lost its host."""
    from istota import db
    from istota.rooms import policy as room_policy

    with db.get_db(_config.db_path) as conn:
        found = _chat_member_room(conn, username, room_id)
        if found is None:
            return 404, {"error": "room not found"}
        _handle, reg = found
        outcome = room_policy.claim_host(conn, reg.token, username)
        if outcome == "not_a_member":
            return 404, {"error": "room not found"}
        payload = {"outcome": outcome, **_room_sharing(conn, reg, username)}
    if outcome == "held_by_another":
        payload["error"] = "this room has a host, and a present host is never replaced"
        return 409, payload
    if outcome == "group_managed":
        from istota.groups.rooms import manage_url
        payload["error"] = "only an owner of this room's group can host it"
        payload["reason"] = "group_managed"
        payload["manage_url"] = manage_url(reg.group_id or "")
        return 409, payload
    return 200, payload


def _chat_room_group(
    username: str, room_id: int, group_id=_UNSET,
) -> tuple[int, dict]:
    """The room's group link (multiplayer Stage 27); with ``group_id``, set first.

    Every member reads the link. ``choices`` are the caller's own live groups,
    and only for a caller who may set it, so a member who is not the host is
    shown nothing of anyone's groups. The write asks
    `room_policy.group_link_refusal`, the rule `!room group` asks, and a
    refused body changes nothing.
    """
    from istota import db
    from istota.rooms import policy as room_policy

    with db.get_db(_config.db_path) as conn:
        found = _chat_member_room(conn, username, room_id)
        if found is None:
            return 404, {"error": "room not found"}
        _handle, reg = found
        if group_id is not _UNSET:
            if db.is_group_owned_room(reg):
                from istota.groups.rooms import link_refusal, managed_refusal
                return 409, managed_refusal(conn, reg, link_refusal(reg))
            refusal = room_policy.group_link_refusal(conn, reg.token, username, group_id)
            if refusal:
                return 403, {"error": refusal}
            db.set_room_group(conn, reg.token, group_id)
            reg = db.get_room(conn, reg.token)
        refusal = room_policy.group_link_refusal(conn, reg.token, username, None)
        choices = []
        if refusal is None:
            for gid in db.list_user_groups(conn, username):
                group = db.get_group(conn, gid)
                choices.append({
                    "group_id": gid,
                    "display_name": (group or {}).get("display_name") or gid,
                })
        linked = db.get_group(conn, reg.group_id) if reg.group_id else None
    from istota.groups.rooms import manage_url
    managed = db.is_group_owned_room(reg)
    return 200, {
        "group_id": reg.group_id,
        "group_name": (linked or {}).get("display_name") or reg.group_id,
        "can_set": refusal is None,
        "refusal": refusal,
        "choices": choices,
        # The room's membership follows the group, so the link is fixed and
        # membership is managed in Groups.
        "managed": managed,
        "manage_url": manage_url(reg.group_id) if managed and reg.group_id else None,
    }


# A room's CHANNEL.md is prompt text, not a document store: it is read into
# every task in the room, so the cap is about what belongs in a system prompt
# rather than about what the filesystem can hold. Shared with My notes.
_CHANNEL_MEMORY_MAX_BYTES = NOTES_MAX_BYTES


def _chat_memory_room(username: str, room_id: int):
    """Resolve `room_id` for a channel-memory read or write, or None.

    None covers unknown, not-the-caller's handle, no longer a member, and a
    stored token that isn't path-safe — all reported as 404 so the endpoint is
    no id oracle, the rule the star and delete endpoints already set.

    **Membership is checked, not inferred from the handle.** Owner scoping alone
    looks like a membership check and is not one: `_chat_delete_room` on a
    Talk-origin room deliberately keeps the handle row and merely archives it
    (`webui/app.py`, the ISSUE-134 hide), and `db.get_web_chat_room` applies no
    archived filter — so a user who left a shared room would keep write access
    to the one file every remaining member's tasks are given as standing
    instructions. `db.delete_message` is the neighbouring room-wide write and
    gates on `db.is_room_member` for the same reason; this follows it.
    """
    from istota import db, storage
    room = _chat_owned_room(username, room_id)
    if room is None:
        return None
    try:
        storage.validate_conversation_token(room.token)
    except ValueError:
        # A stored token that isn't path-safe is a corrupt row, not a request
        # to guess at a path. Report it as absent rather than 500.
        logger.warning("chat room memory: unsafe token on room %s", room_id)
        return None
    with db.get_db(_config.db_path) as conn:
        if not db.is_room_member(conn, room.token, username):
            return None
    return room


def _chat_room_memory(username: str, room_id: int) -> dict | None:
    """The room's `CHANNEL.md` for the settings pane. None = 404 (see resolver)."""
    from istota import db, storage
    room = _chat_memory_room(username, room_id)
    if room is None:
        return None
    content = storage.read_channel_memory(_config, room.token)
    with db.get_db(_config.db_path) as conn:
        shared = db.room_is_shared(conn, room.token)
    return {
        "room_id": room.id,
        "token": room.token,
        # `read_channel_memory` collapses "absent" and "whitespace only" to
        # None; both are the empty state to a reader, so the pane offers the
        # template for either rather than showing a blank box.
        "content": content or "",
        "exists": content is not None,
        # More than one human reads the room, whatever its surface: a save is
        # read by all of them. The UI says so rather than letting it be found.
        "shared": shared,
        # Served from the server so the pane's "start from template" can't
        # drift from what `init_channel_memory` writes.
        "template": storage.CHANNEL_MEMORY_TEMPLATE,
        "revision": text_files.revision(content or ""),
    }


def _chat_save_room_memory(
    username: str, room_id: int, content: str, revision: str,
) -> tuple[str, str | None]:
    """Replace the room's `CHANNEL.md`. Returns `(status, new_revision)`.

    Status is ``"not_found"``, ``"busy"`` (a task is in flight in the room),
    ``"conflict"`` (the file moved under the editor), ``"locked"`` (a writer
    held the lock past the timeout), ``"failed"``, or ``"ok"``.

    The busy refusal takes its shape from `_chat_delete_room` — a worker may be
    appending to the file being replaced — but counts across **every** member
    (`count_active_room_tasks`), not just the caller. Delete is per-user because
    it drops only the caller's own handle; this file is one object shared by the
    room, so a per-user count would refuse nothing in the shared case.
    """
    from istota import db, storage
    room = _chat_memory_room(username, room_id)
    if room is None:
        return "not_found", None
    with db.get_db(_config.db_path) as conn:
        if db.count_active_room_tasks(conn, room.token) > 0:
            return "busy", None
    if not _config.has_workspace:
        return "failed", None
    outcome = text_files.save(
        _config, username,
        _config.workspace_path / "Channels" / room.token / "CHANNEL.md",
        content, revision,
        read=lambda: storage.read_channel_memory(_config, room.token),
        write=lambda text: storage.write_channel_memory(_config, room.token, text),
        max_bytes=_CHANNEL_MEMORY_MAX_BYTES,
    )
    return outcome.status, outcome.revision


def _chat_room_notes(username: str, room_id: int) -> dict | None:
    """The caller's notes about a room, for the My notes pane. None = 404.

    Authorised as the room memory pane is (`_chat_memory_room`): the handle
    is the caller's and they are a member. The file is theirs alone, so there
    is no busy refusal; the revision check covers a concurrent task write.
    """
    from istota import storage
    room = _chat_memory_room(username, room_id)
    if room is None:
        return None
    content = storage.read_room_notes(_config, username, room.token)
    return {
        "room_id": room.id,
        "token": room.token,
        "content": content or "",
        "exists": content is not None,
        "revision": text_files.revision(content or ""),
    }


def _chat_save_room_notes(
    username: str, room_id: int, content: str, revision: str,
) -> tuple[str, str | None]:
    """Replace the caller's notes about a room. Returns `(status, new_revision)`.

    Status is ``"not_found"``, ``"conflict"``, ``"locked"``, ``"failed"`` or
    ``"ok"``, as for the room memory save. The lock is the one the memory
    skill takes for ``memory --room``, keyed on the same resolved path.
    """
    from istota import storage
    room = _chat_memory_room(username, room_id)
    if room is None:
        return "not_found", None
    path = storage.room_notes_path(_config, username, room.token)
    if path is None:
        return "failed", None
    outcome = text_files.save(
        _config, username, path, content, revision,
        read=lambda: storage.read_room_notes(_config, username, room.token),
        write=lambda text: storage.write_room_notes(
            _config, username, room.token, text),
        max_bytes=NOTES_MAX_BYTES,
    )
    return outcome.status, outcome.revision


def _room_talk_binding(username: str, room_id: int) -> str | None:
    """The Talk room token a web room is bound to, or None. Owner-scoped."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        handle = _own_handle(conn, username, room_id)
        if handle is None:
            return None
        binding = db.get_room_binding(conn, handle.token, "talk")
    return binding.surface_ref if binding else None


def _record_talk_room_name(talk_token: str, name: str) -> None:
    """Note the name a web rename pushed to Talk as Talk's (ISSUE-637)."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        token = db.resolve_room_token(conn, "talk", talk_token)
        if token:
            db.record_external_room_name(conn, token, "talk", name)


async def _talk_conversation_verdict(
    client, conversation_token: str, username: str,
) -> str:
    """What Nextcloud says about the conversation a binding names.

    `live` still there, `gone` really deleted, `bot_removed` still there but the
    bot is no longer in it, `unknown` could not tell. Only `gone` authorizes
    replacing a binding, and the other three exist because collapsing any of
    them into it destroys something.

    **The bot's own 404 is ambiguous and must not be read as "deleted".** Talk's
    `GET /room/{token}` is participant-scoped, so it answers 404 both for a
    conversation that no longer exists and for one the bot has been removed
    from — a first-class state in this deployment, which
    `transport/talk/inbound.py` handles explicitly where it un-hides a room the
    bot is "demonstrably back in". Both leave the binding unusable, but only one
    is unrecoverable: a removed bot is fixed by adding it back, whereas minting
    a replacement forks a live conversation that keeps its history and its other
    participants and is then reachable by nothing — the binding no longer names
    it and the poller only sees rooms the bot is in.

    So a 404 is settled by asking again **as the requesting user**, who was made
    a participant when the room was promoted. Seeing it means the bot alone was
    removed. Not seeing it means it is gone for the person who would recover it.
    No user token, or any other answer, is `unknown` — refusing preserves both
    the binding and the conversation, and the user can retry.
    """
    try:
        await client.get_conversation_info(conversation_token)
        return "live"
    except httpx.HTTPStatusError as e:
        status = e.response.status_code if e.response is not None else 0
        if status != 404:
            logger.warning(
                "promote: liveness probe for %s returned HTTP %s",
                conversation_token, status,
            )
            return "unknown"
    except Exception as e:
        logger.warning(
            "promote: liveness probe for %s failed: %s", conversation_token, e,
        )
        return "unknown"
    return await _talk_conversation_seen_by_user(conversation_token, username)


async def _talk_conversation_seen_by_user(
    conversation_token: str, username: str,
) -> str:
    """Settle the bot's ambiguous 404 with the user's own OAuth token.

    `bot_removed` if the user can still see the conversation, `gone` if they
    get a 404 too, `unknown` for anything else — including no configured token,
    which is a fact about this deployment rather than about the conversation.
    """
    from istota.webui import tokens as web_tokens
    from istota.nextcloud.talk import TalkClient

    if not _config or not web_tokens.feature_enabled(_config):
        return "unknown"
    access = await asyncio.to_thread(
        web_tokens.get_access_token, _config.db_path, _config, username,
    )
    if not access:
        logger.warning(
            "promote: no user token for %s, so the 404 on %s cannot be told "
            "apart from the bot having been removed; refusing to replace",
            username, conversation_token,
        )
        return "unknown"
    user_client = TalkClient(_config, bearer_token=access, timeout=5)
    try:
        await user_client.get_conversation_info(conversation_token)
        return "bot_removed"
    except httpx.HTTPStatusError as e:
        status = e.response.status_code if e.response is not None else 0
        if status == 404:
            return "gone"
        logger.warning(
            "promote: user-scoped probe for %s returned HTTP %s",
            conversation_token, status,
        )
        return "unknown"
    except Exception as e:
        logger.warning(
            "promote: user-scoped probe for %s failed: %s", conversation_token, e,
        )
        return "unknown"
    finally:
        await user_client.aclose()


async def _chat_promote_to_talk(username: str, room_id: int) -> tuple[str, dict | None]:
    """"Also open in Talk": create a real Nextcloud Talk conversation for a
    web-origin room, add the requesting user, bind it, and seed a single pointer
    post (older history stays in web — open question 4's lean).

    Also the recovery path for a binding whose conversation was deleted
    (ISSUE-401). An existing binding used to refuse outright, which is right for
    a live conversation and permanent for a dead one — the ref was never
    revisited, so every Talk delivery for that room 404'd with no way back short
    of deleting the room and its whole web transcript. The guard now asks
    Nextcloud which case it is and only replaces a ref the server says is gone.

    Returns `(status, room dict | None)`:

    - `ok` — promoted a room that was not bound before.
    - `reconnected` — the bound conversation was gone; the ref now names a new one.
    - `live` — already bound to a conversation that still exists. Nothing changed.
    - `bot_removed` — the conversation is there but the bot is not in it. Adding
      the bot back is the repair; replacing the ref would fork a live room.
    - `unreachable` — could not check the existing binding. Nothing changed.
    - `raced` — another promote bound the room while this one was creating its
      conversation. Its ref stands.
    - `not_found` — unknown / not owned / not web-origin / Talk unconfigured.
    - `incognito` — an incognito room, which stays in web chat.
    - `refused` — a shared room, and the caller is not its host.
    - `failed` — Nextcloud created no conversation.
    """
    from istota import db
    from istota.nextcloud.talk import TalkClient

    with db.get_db(_config.db_path) as conn:
        handle = _own_handle(conn, username, room_id)
        if handle is None:
            return "not_found", None
        token = handle.token
        reg = db.get_room(conn, token)
        if reg is None or reg.origin != "web":
            return "not_found", None  # only web-origin rooms promote
        if reg.incognito:
            return "incognito", {"error": "An incognito room stays in web chat: "
                                          "Talk would keep its own copy of the conversation."}
        # A Talk conversation keeps a roster nothing synchronizes with the
        # group, so a group's room never gets one.
        if db.is_group_owned_room(reg):
            from istota.groups.rooms import managed_refusal
            return "group_managed", managed_refusal(
                conn, reg, "A group's room is not opened in Talk: Talk's members "
                "would not follow the group.")
        # Binding a Talk conversation changes where every member's room
        # lives, so in a shared room it is the host's call.
        from istota.rooms.policy import settings_refusal
        if settings_refusal(conn, token, username):
            return "refused", None
        existing = db.get_room_binding(conn, token, "talk")
        name = db.room_display_name(reg, handle)
    if not _config.nextcloud.url:
        return "not_found", None

    # One-off OCS calls from the web process (not the scheduler delivery path),
    # so a dedicated short-lived client is fine here.
    client = TalkClient(_config)
    try:
        # The probe costs a round trip and only an already-bound room needs it,
        # so an ordinary first promote never pays for it.
        expected_ref = existing.surface_ref if existing else None
        if existing is not None:
            verdict = await _talk_conversation_verdict(
                client, existing.surface_ref, username,
            )
            if verdict != "gone":
                # Only a conversation Nextcloud says is really gone may be
                # replaced. `bot_removed` in particular is repaired by adding
                # the bot back, and minting a room here would fork a live one.
                status = {
                    "live": "live",
                    "bot_removed": "bot_removed",
                }.get(verdict, "unreachable")
                if status == "unreachable":
                    return status, None
                return status, _promoted_room_dict(
                    room_id, token, existing.surface_ref,
                )

        try:
            room = await client.create_conversation(name)
        except OcsError as e:
            # `failed` is the route's 502 "Nextcloud created no conversation".
            # An envelope-less answer already produced it — `{}` had no token —
            # so that half is preserved exactly. A body that is not JSON used
            # to raise `JSONDecodeError` out of here and become a bare 500 at
            # the route; it now joins the 502, which names the fault and is the
            # answer the route was built to give. The status and body snippet
            # go to the log, where neither used to appear at all.
            logger.warning("promote: create_conversation for %s: %s", token, e)
            return "failed", None
        talk_token = room.get("token")
        if not talk_token:
            return "failed", None
        # Persist the binding *immediately* — before the best-effort
        # add_participant / seed-post steps, which can hang or crash. Otherwise a
        # failure between the OCS create and a binding write that trailed those
        # slow calls would leave an orphaned Talk room with no binding, and a
        # re-promote (which only checks for a missing binding) would create a
        # *second* Talk room. The write is its own short transaction; the
        # subsequent steps are recoverable, the binding is not.
        #
        # Compare-and-set on what the guard above read, so a concurrent promote
        # that landed during `create_conversation` keeps its ref: this request
        # has orphaned a Talk room either way, and overwriting would point the
        # room at a conversation the winner is not using.
        with db.get_db(_config.db_path) as conn:
            won = db.replace_room_binding(
                conn, token, "talk", talk_token, expected_ref=expected_ref,
            )
            if won and expected_ref is not None:
                # The room's recorded Talk message ids belong to the
                # conversation just replaced. Talk ids are per-conversation, so
                # a stale one can name a different message in the new room
                # rather than simply failing — and `get_message_external_id`
                # feeds a web reply's `replyTo`. Same transaction as the CAS.
                cleared = db.clear_room_external_ids(conn, token, "talk")
                # Rung 0 of `talk_channel_for_task` returns
                # `tasks.talk_delivery_token` before the binding is consulted,
                # so an in-flight task carrying the dead ref would keep
                # delivering there whatever the binding now says.
                requeued = db.clear_stale_talk_delivery_token(
                    conn, token, expected_ref,
                )
        if not won:
            logger.warning(
                "promote: room %s was bound by another request while this one "
                "created conversation %s; leaving the existing binding",
                token, talk_token,
            )
            # The conversation just created is bound to nothing and never will
            # be, so take it back out rather than leaving a participant-less
            # room in Nextcloud that only the log names. Best-effort, and safe
            # to name directly: this request created it moments ago and the CAS
            # proved something else owns the binding.
            try:
                await client.delete_conversation(talk_token)
            except Exception as e:
                logger.warning(
                    "promote: could not remove orphaned conversation %s: %s",
                    talk_token, e,
                )
            # Hand back the winner's ref, so the loser's client stops rendering
            # the ref it read before the race — often the dead one — instead of
            # waiting out the 30s rooms poll.
            with db.get_db(_config.db_path) as conn:
                winner = db.get_room_binding(conn, token, "talk")
            if winner is None:
                return "raced", None
            return "raced", _promoted_room_dict(room_id, token, winner.surface_ref)
        if existing is not None:
            # The only breadcrumb for the conversation this replaced —
            # `room_bindings` keeps no updated_at, so after this the row reads
            # as though it had always pointed here.
            logger.info(
                "promote: room %s rebound from Talk conversation %s to %s "
                "(%d stale Talk message ids cleared, %d in-flight tasks "
                "repointed)",
                token, expected_ref, talk_token, cleared, requeued,
            )
        try:
            await client.add_participant(talk_token, username)
        except Exception as e:
            logger.warning("promote: add_participant failed for %s: %s", username, e)
        try:
            await client.send_message(
                talk_token,
                "Continued from the web chat — earlier history lives in the web app.",
            )
        except Exception as e:  # seed post is best-effort
            logger.debug("promote: seed post failed: %s", e)
    finally:
        await client.aclose()

    status = "reconnected" if existing is not None else "ok"
    return status, _promoted_room_dict(room_id, token, talk_token)


def _promoted_room_dict(room_id: int, token: str, talk_token: str) -> dict | None:
    """The room as the client should now see it, re-read so a change that landed
    during the OCS calls is not rolled back by the answer.

    **The name comes from the registry first**, through `db.room_display_name`,
    as the listing builds it — `_room_to_dict` reads the `web_chat_rooms` handle,
    so a Talk-side rename landing during the OCS calls would otherwise come back
    as the stale handle name and be adopted by the client's spread-merge. That
    helper's docstring has the rest. `model` and `effort` ride along for the
    reason the room PATCH carries them (ISSUE-342): this dict is merged into the
    client's record, so a key the listing sends and this omits reads as absent
    to any consumer that replaces rather than spreads.
    """
    from istota import db
    with db.get_db(_config.db_path) as conn:
        handle = db.get_web_chat_room(conn, room_id)
        reg = db.get_room(conn, token)
    if handle is None:
        return None
    d = _room_to_dict(handle)
    if reg is not None:
        d["name"] = db.room_display_name(reg, handle)
        d["model"] = reg.model
        d["effort"] = reg.effort
        d["brain"] = reg.brain
    d["origin"] = reg.origin if reg else "web"
    d["talk_token"] = talk_token
    return d


def _trace_tool_descriptions(execution_trace: str | None, actions_taken: str | None) -> list[str]:
    """Tool-use descriptions for a finished task, in order, so the client can
    rebuild the action strip as a persisted "done" trace (ISSUE-122). Prefers
    the ordered ``execution_trace`` (tool entries only), falling back to the
    flat ``actions_taken`` list. Malformed JSON degrades to an empty list."""
    if execution_trace:
        try:
            entries = json.loads(execution_trace)
            tools = [
                e.get("text") or ""
                for e in entries
                if isinstance(e, dict) and e.get("type") == "tool"
            ]
            if tools:
                return tools
        except (ValueError, TypeError):
            pass
    if actions_taken:
        try:
            actions = json.loads(actions_taken)
            if isinstance(actions, list):
                return [str(a) for a in actions]
        except (ValueError, TypeError):
            pass
    return []


def _settle_gates(segments: list[dict], status: str) -> None:
    """Stamp each gate segment with how it was answered (ISSUE-592).

    The re-run stamps the gate it answers (``confirmations.trace_with_gate``),
    and that stamp wins. Otherwise a gate with anything after it was approved,
    since only an approval runs on. The last one, when nothing follows it, is
    the question the task stopped on: still open while the task is parked and
    declined when it was cancelled. An expired question is cancelled too and
    reads as declined; the trace cannot tell the two apart."""
    last = len(segments) - 1
    for i, seg in enumerate(segments):
        if seg["kind"] != "gate" or "outcome" in seg:
            continue
        if i < last or status not in ("pending_confirmation", "cancelled"):
            seg["outcome"] = "approved"
        elif status == "cancelled":
            seg["outcome"] = "declined"


def _trace_segments(
    execution_trace: str | None,
    actions_taken: str | None,
    result: str | None,
    *,
    status: str = "completed",
) -> list[dict]:
    """Ordered, interleaved ``text`` / ``tool`` segments for a finished task, so
    the web client reconstructs the same in-order layout as the live stream.

    Prefers the ordered ``execution_trace`` (``type`` of ``text`` / ``tool`` /
    ``cm_boundary``; the boundary is skipped). The canonical answer is the
    ``result``: when non-empty it overwrites the trailing text segment (or is
    appended when the trace ends on a tool). Falls back to the flat
    ``actions_taken`` tool descriptions plus a result text segment when the
    trace is absent or malformed. Never raises.

    For an *interrupted* task (``status`` of ``failed`` / ``cancelled``) the
    terminal ``result`` is the error / cancel notice — a new message appended
    *after* the trace's intermediate content, not a replacement for the draft
    answer. Overwriting (the completed-task path) would discard the last
    intermediate text block the model produced before the interruption
    (ISSUE-183).
    """
    from istota import confirmations
    result = result or ""
    segments: list[dict] = []
    parsed_trace = False
    if execution_trace:
        try:
            entries = json.loads(execution_trace)
            if isinstance(entries, list):
                parsed_trace = True
                notification_answer = (
                    status == "completed" and result and any(
                        isinstance(e, dict) and e.get("type") == "notification"
                        for e in entries
                    )
                )
                for e in entries:
                    if not isinstance(e, dict):
                        continue
                    etype = e.get("type")
                    if etype == "text":
                        # Composition already carries these completed turns.
                        # Keep tools and any narration outside the final reply.
                        text = e.get("text") or ""
                        if notification_answer and text.strip() and text.strip() in result:
                            continue
                        segments.append({"kind": "text", "text": e.get("text") or ""})
                    elif etype == "tool":
                        segments.append({"kind": "tool", "text": e.get("text") or ""})
                    elif etype == confirmations.GATE_TRACE_TYPE:
                        seg = {"kind": "gate", "text": e.get("text") or ""}
                        if e.get("outcome") == "approved":
                            seg["outcome"] = "approved"
                        segments.append(seg)
                    # cm_boundary (and anything else) is skipped.
                _settle_gates(segments, status)
        except (ValueError, TypeError):
            parsed_trace = False
    if not parsed_trace:
        # Fallback: ordered tool descriptions, then the answer.
        for desc in _trace_tool_descriptions(None, actions_taken):
            segments.append({"kind": "tool", "text": desc})
    if result:
        if status in ("failed", "cancelled"):
            # Interrupted task: the terminal error / cancel notice is a new
            # message, not the canonical answer replacing a draft. Append it
            # so the trace's trailing intermediate text survives.
            segments.append({"kind": "text", "text": result})
        elif segments and segments[-1]["kind"] == "text":
            segments[-1]["text"] = result
        else:
            segments.append({"kind": "text", "text": result})
    return segments


def _task_duration_seconds(started_at: str | None, completed_at: str | None) -> float | None:
    """Wall-clock seconds between a task's ``started_at`` and ``completed_at``
    (both SQLite ``datetime('now')`` strings), rounded to match the live `done`
    event's ``duration_seconds``. ``None`` if either is missing/unparseable."""
    if not started_at or not completed_at:
        return None
    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        start = datetime.strptime(started_at[:19], fmt)
        end = datetime.strptime(completed_at[:19], fmt)
    except ValueError:
        return None
    delta = (end - start).total_seconds()
    return round(delta, 1) if delta >= 0 else None


def _assistant_message_dict(row, text: str, status: str, *, confirmation: bool = False) -> dict:
    """Build a transcript assistant-message dict from a row that carries the
    enrichment columns (status / actions_taken / execution_trace / started_at /
    completed_at / model_used) — a `messages`⋈`tasks` row or a `tasks` row. When
    the task has been retention-deleted those columns are NULL and the turn
    degrades to a plain `text` bubble. `_row_get` tolerates either source."""
    created_at = _turn_created_at(row)
    trace = _row_get(row, "execution_trace")
    actions = _row_get(row, "actions_taken")
    if confirmation:
        out = {
            "role": "assistant", "text": text, "task_id": _row_get(row, "task_id") or _row_get(row, "id"),
            "status": status, "confirmation": True, "created_at": created_at,
        }
        # The parked attempt's work, ending on the open question (ISSUE-592).
        # A row parked before the trace was stored at the park has none, and
        # renders the prompt alone as it always did.
        if trace:
            out["segments"] = _trace_segments(trace, actions, "", status=status)
        return out
    out = {
        "role": "assistant", "text": text,
        "task_id": _row_get(row, "task_id") or _row_get(row, "id"),
        "status": status, "created_at": created_at,
        "tools": _trace_tool_descriptions(trace, actions),
        "segments": _trace_segments(trace, actions, text, status=status),
        "duration_seconds": _task_duration_seconds(
            _row_get(row, "started_at"), _row_get(row, "completed_at"),
        ),
        "model": _row_get(row, "model_used") or None,
    }
    # Store-sourced rows carry the message's stable id + the requesting user's
    # star flag; aux (`tasks`-only) rows have neither — such turns aren't
    # starrable until mirrored to the durable store.
    msg_id = _row_get(row, "msg_id")
    if msg_id is not None:
        out["msg_id"] = msg_id
        out["starred"] = bool(_row_get(row, "starred"))
    mail = _outgoing_mail_field(_row_get(row, "outgoing_mail"))
    if mail is not None:
        out["mail"] = mail
    shares = _location_shares_field(_row_get(row, "location_shares"))
    if shares is not None:
        out["location_shares"] = shares
    return out


_LOCATION_SHARE_KEYS = (
    "card_id", "owner_user_id", "owner_label", "precision", "lat", "lon",
    "accuracy_m", "observed_at", "freshness", "map_url",
)


def _location_shares_field(raw) -> list[dict] | None:
    """A row's location share cards as the web card reads them.

    Only the listed keys pass, so anything a later writer adds stays
    server-side. None for a row with no cards or a record that cannot be read,
    which then renders as a plain answer.
    """
    if not raw:
        return None
    try:
        shares = json.loads(raw)
    except (TypeError, ValueError):
        logger.debug("location_shares: unreadable record omitted")
        return None
    if not isinstance(shares, list):
        logger.debug("location_shares: unreadable record omitted")
        return None
    out = [{key: share.get(key) for key in _LOCATION_SHARE_KEYS}
           for share in shares if isinstance(share, dict)]
    return out or None


_MAIL_STATES = frozenset({"sent", "held", "failed", "discarded"})
# The mailed text is a second copy beside the answer on the byte-budgeted
# room-event stream, the reason the reply excerpt is capped in SQL.
_MAIL_BODY_MAX_CHARS = 4000


def _outgoing_mail_field(raw) -> dict | None:
    """A row's recorded thread mail as the card renders it (ISSUE-612).

    Only the fields the card reads, so the draft id and anything a later writer
    adds stay server-side. None for a row that sent no mail, or one whose
    record cannot be read, which then renders as a plain answer.
    """
    if not raw:
        return None
    try:
        mail = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(mail, dict) or mail.get("state") not in _MAIL_STATES:
        return None
    out = {
        "to": [a for a in mail.get("to") or [] if isinstance(a, str) and a],
        "cc": [a for a in mail.get("cc") or [] if isinstance(a, str) and a],
        "state": mail["state"],
    }
    if isinstance(mail.get("subject"), str) and mail["subject"]:
        out["subject"] = mail["subject"]
    body = mail.get("body")
    if isinstance(body, str) and body:
        out["body"] = (body if len(body) <= _MAIL_BODY_MAX_CHARS
                       else body[:_MAIL_BODY_MAX_CHARS].rstrip() + "…")
    if mail.get("markdown") is True:
        out["markdown"] = True
    return out


@dataclass(frozen=True)
class _MailView:
    """What the viewer's mail cards need from a mail room: an email thread
    room or the private email room (hidden email threads, stage 3)."""

    #: The viewer's own addresses, lowercased, which a card names "you".
    own: frozenset
    #: The viewer's private room, where "Discuss in private chat" goes.
    private_room: str | None
    #: ``{task_id: room}``: the room holding a turn's private note, which
    #: outranks ``private_room`` for that turn's link.
    note_rooms: dict = _dc_field(default_factory=dict)
    #: The email thread room this view is of, when the viewer's private room
    #: has a web composer to link it from, else None (the private email room,
    #: a private WhatsApp room): only a thread is a send's ``about_room``.
    thread: str | None = None


def _mail_views(conn, username: str, tokens, task_ids=()) -> dict:
    """``{room_token: _MailView}`` for the mail rooms among ``tokens``.

    A mail room is one with an email binding. Its rows render as mail cards;
    every other room's rows render as they did.
    """
    from istota.mail.support import own_addresses  # noqa: PLC0415
    from istota.rooms.private_replies import private_room_for  # noqa: PLC0415
    from istota.rooms.scopes import is_email_thread_room  # noqa: PLC0415

    out: dict = {}
    own = None
    notes = None
    for token in {t for t in tokens if t}:
        if _db.get_room_binding(conn, token, "email") is None:
            continue
        if own is None:
            own = frozenset(own_addresses(_config, username))
            notes = _note_rooms(conn, username, task_ids)
        try:
            dest = private_room_for(conn, _config, username, token)
        except Exception:  # noqa: BLE001 — a missing link is the safe answer
            logger.warning("Could not resolve %s's private room for %s", username, token)
            dest = None
        private = dest.room_token if dest is not None and dest.room_token != token else None
        # A private WhatsApp room is read-only in web, so it has no composer
        # to link: the card keeps its plain link there.
        thread = (token if dest is not None and dest.surface != "whatsapp"
                  and is_email_thread_room(conn, token) else None)
        out[token] = _MailView(own=own, private_room=private,
                               note_rooms=notes, thread=thread)
    return out


def _note_rooms(conn, username: str, task_ids) -> dict:
    """``{task_id: room}`` for the turns among ``task_ids`` with a private note."""
    from istota.rooms.private_replies import note_room_for_task  # noqa: PLC0415

    out: dict = {}
    for task_id in {t for t in task_ids if isinstance(t, int)}:
        try:
            room = note_room_for_task(conn, task_id, username)
        except Exception:  # noqa: BLE001 — a missing link is the safe answer
            logger.warning("Could not find the private note for task %s", task_id)
            room = None
        if room is not None:
            out[task_id] = room
    return out


def _mail_labels(view: _MailView, addresses) -> dict:
    """``{address: label}`` for the addresses a card names other than by
    their own text: the viewer's own as "you", the bot's by its name."""
    from istota.mail.ownership import is_bot_address  # noqa: PLC0415

    labels: dict = {}
    for address in addresses:
        if not isinstance(address, str) or not address:
            continue
        folded = address.strip().lower()
        if folded in view.own:
            labels[folded] = "you"
        elif is_bot_address(_config, folded):
            labels[folded] = _config.bot_name or "Istota"
    return labels


def _mail_note_path(view: _MailView, task_id) -> str | None:
    """Where "Discuss in private chat" and a held card's link go: the room
    holding the turn's private note, else the viewer's private room, at the
    turn's task."""
    from istota.notifications.sources import is_safe_path  # noqa: PLC0415

    room = view.note_rooms.get(task_id) if isinstance(task_id, int) else None
    room = room or view.private_room
    if room is None:
        return None
    path = f"/chat/r/{room}"
    if isinstance(task_id, int):
        path += f"/t/{task_id}"
    return path if is_safe_path(path) else None


def _mail_discuss(view: _MailView, task_id) -> dict | None:
    """``{room, about}`` for "Discuss in private chat" on a thread card with no
    note (hidden email threads, section 0c): the viewer's private room, whose
    composer is then linked to the thread, sent back as ``about_room``. The
    send route checks the pair again; this only decides what the menu offers.
    """
    if view.thread is None or view.private_room is None:
        return None
    if isinstance(task_id, int) and task_id in view.note_rooms:
        return None
    return {"room": view.private_room, "about": view.thread}


def _decorate_outgoing_mail(out: dict, view: "_MailView | None") -> None:
    """Add the viewer's address labels and the note link to an assistant
    dict's `mail` card, in a mail room."""
    mail = out.get("mail")
    if view is None or mail is None:
        return
    mail["labels"] = _mail_labels(view, mail["to"] + mail["cc"])
    note = _mail_note_path(view, out.get("task_id"))
    if note is not None:
        mail["note_path"] = note
    discuss = _mail_discuss(view, out.get("task_id"))
    if discuss is not None:
        mail["discuss"] = discuss


def _received_mail_field(
    row, parsed, view: _MailView, username: str,
) -> dict | None:
    """A mail room's user row as the incoming-mail card renders it.

    Built from the stored `received_mail` metadata, never from a raw header.
    A row from before that column renders from the wrapper alone, marked
    ``fallback``: From, Subject and Date, with no recipients, attachments or
    sender check. None when the row is not a mail at all.
    """
    from email.utils import parseaddr  # noqa: PLC0415

    from istota.transport.email.mail_card import (  # noqa: PLC0415
        meta_str, stored_received_mail,
    )
    from istota.transport.email.threads import split_new_text  # noqa: PLC0415

    body = parsed[1] if parsed is not None else _row_get(row, "body") or ""
    new_text, rest = split_new_text(body)
    stored = stored_received_mail(_row_get(row, "received_mail"))
    if stored is None:
        if parsed is None:
            return None
        headers = parsed[0]
        name, address = parseaddr(headers.get("from") or "")
        out = {
            "fallback": True,
            "from": {"name": meta_str(name), "address": meta_str(address)},
            "to": [], "cc": [], "attachments": [],
            "date": meta_str(headers.get("date")),
            "subject": meta_str(headers.get("subject")),
        }
    else:
        out = stored
        prefix = f"/Users/{username}/"
        for chip in out["attachments"]:
            chip.pop("content_type", None)
            # Only a copy in the viewer's own workspace, which `/chat/files`
            # serves under its own containment rules.
            path = chip.pop("path", None)
            if path is not None and path.startswith(prefix) and ".." not in path:
                chip["path"] = path
    out["new_text"] = new_text
    out["rest"] = rest
    addresses = [out["from"]["address"]] + [p["address"] for p in out["to"] + out["cc"]]
    out["labels"] = _mail_labels(view, addresses)
    note = _mail_note_path(view, _row_get(row, "task_id"))
    if note is not None:
        out["note_path"] = note
    discuss = _mail_discuss(view, _row_get(row, "task_id"))
    if discuss is not None:
        out["discuss"] = discuss
    return out


def _row_get(row, key: str):
    """sqlite3.Row.get() equivalent — returns None for a column absent from the
    row's keys instead of raising (the two source queries differ in columns)."""
    return row[key] if key in row.keys() else None


def _turn_created_at(row):
    """When a row places a turn on the timeline, prefer the turn's `turn_ts`.

    Only the aux (`tasks`) gap-fill query selects `turn_ts` (see `_AUX_TURN_TS`);
    a spine row has no such column and falls back to its own `created_at`. The
    distinction matters because a `tasks` row is stamped up to a clock second
    before the user row it answers, and the transcript's final sort is on
    `created_at` — so a gap-filled error bubble rendered at the raw task stamp
    sorts *above* the question it is answering."""
    return _row_get(row, "turn_ts") or _row_get(row, "created_at")


# Display cap on an external turn's subject. It is an attacker-supplied header
# with no length of its own, and the dict it lands on rides the byte-budgeted
# room-event stream — the same reason `db._CROSS_ROOM_COLUMNS` truncates the
# reply excerpt in SQL rather than in the dict builder. The header row renders
# it on one clipped line, so nothing is lost by capping it here.
_SUBJECT_MAX_CHARS = 200


# Surface filter shared by the spine query and its `has_more` probe: web/talk
# turns render both halves; scheduled posts render the assistant only (the
# synthetic cron prompt was never user-authored). Canonical definition lives in
# db.py so the cross-room aggregate query (`db.list_messages_across_rooms`)
# can't drift from the per-room spine.
_SPINE_SURFACE = _db.TRANSCRIPT_SURFACE_FILTER
# Columns the spine query selects: the durable turn + the LEFT JOIN tasks
# enrichment (trace / timing / model). `m.id AS msg_id` is the raw keyset
# tiebreaker for the cursor AND the message's stable star key; `starred` is the
# requesting user's star flag (the join takes the username as the query's FIRST
# positional parameter).
_SPINE_COLUMNS = (
    "SELECT m.role AS role, m.body AS body, m.task_id AS task_id, "
    "  m.id AS msg_id, m.created_at AS created_at, t.status AS status, "
    "  t.actions_taken AS actions_taken, t.execution_trace AS execution_trace, "
    "  t.started_at AS started_at, t.completed_at AS completed_at, "
    "  t.model_used AS model_used, (s.message_id IS NOT NULL) AS starred, "
    "  m.attachments AS attachments, t.attachments AS task_attachments, "
    "  m.attachment_paths AS attachment_paths, "
    "  m.reply_to_message_id AS reply_to_message_id, "
    # Who wrote a `role='user'` row the reader did not — see the matching
    # fragment in `db._CROSS_ROOM_COLUMNS`.
    "  m.author_user_id AS author_user_id, m.author_label AS author_label, "
    # Where the turn entered from — see the matching fragment in
    # `db._CROSS_ROOM_COLUMNS`. Both, not one: they are assembled from shared
    # pieces precisely so the room tail and the history query cannot disagree
    # about what a reader sees.
    "  m.origin_surface AS origin_surface, "
    "  m.about_room_token AS about_room_token, m.outgoing_mail AS outgoing_mail, "
    "  m.received_mail AS received_mail, m.location_shares AS location_shares, "
    # Truncated here rather than in the dict builder, matching the cross-room
    # fragment: no read path needs more of the parent than the excerpt cap.
    # The literal must track `_REPLY_EXCERPT_CHARS` below.
    "  p.role AS reply_role, substr(p.body, 1, 200) AS reply_body, "
    "  p.author_user_id AS reply_author_user_id, "
    "  p.author_label AS reply_author_label "
    "FROM messages m LEFT JOIN tasks t ON t.id = m.task_id "
    "LEFT JOIN message_stars s ON s.message_id = m.id AND s.user_id = ? "
    # The cited parent, joined live rather than snapshotted. The one edit to a
    # stored body is a voice note's stand-in becoming its transcript
    # (ISSUE-613), which a citation should show anyway. A primary-key
    # lookup, and a NULL result against a non-NULL id is the deleted case.
    "LEFT JOIN messages p ON p.id = m.reply_to_message_id "
)
# Where a gap-filled turn sits on the timeline: its **user spine row's**
# `created_at`, falling back to the `tasks` row's own stamp for a turn the store
# doesn't hold (spineless legacy / failed-only rooms).
#
# The two stamps are not the same instant. `record_inbound` creates the task and
# *then* writes the user row, each defaulting to its own `datetime('now')` — a
# second-granularity clock — so a turn whose two inserts straddle a clock second
# has a `tasks.created_at` up to a second *before* the spine row it belongs to.
# Banding the aux fill on the raw task stamp then drops the answer whenever that
# turn is the page's oldest (`created_at >= t1` excludes it by one second),
# which for a room shorter than one page is every load: the user sees their
# question with no error bubble under it, permanently. Banding on the coalesced
# stamp uses the same key the spine is ordered by, so a turn lands on the page
# its user row is on — no gap at the boundary, and no double-render onto the
# neighbouring page. Only the timestamp is coalesced, not the `id` tiebreaker,
# so a turn tying the page floor second but sorting below it by id can still
# split across two pages; that is the pre-existing limit of a timestamp-only
# band, unchanged here.
_AUX_TURN_TS = (
    "COALESCE((SELECT m3.created_at FROM messages m3 "
    "WHERE m3.task_id = tasks.id AND m3.room_token = tasks.conversation_token "
    "AND m3.role = 'user' LIMIT 1), tasks.created_at)"
)
# Wrapping the column in a COALESCE costs the range bound `idx_tasks_user_created`
# gave the raw `created_at`, so every band and probe degrades to a scan of all of
# this user's tasks with one correlated lookup per row — measured at 0.003 ms →
# 3.3 ms for one probe over 10k tasks, growing linearly, twice per page load.
# Each bound therefore carries a redundant *sargable* companion on the raw
# column, which restores the index range (measured back at 0.003 ms).
#
# The companion is safe because it is deliberately looser than the exact test it
# accompanies, so it can never exclude a row the exact test would keep:
# `record_inbound` writes the task before its user row, making
# `turn_ts >= tasks.created_at`, and an hour of slack absorbs a backwards clock
# step that would invert them. The one writer that stamps a user row far from
# its task — `backfill_room_messages_from_talk_cache`, which uses the historical
# Talk timestamp — recovers *completed* turns only, and every band below is
# scoped to failed/cancelled, so the two cannot meet.
_AUX_TS_BELOW = "tasks.created_at < datetime(?, '+1 hour')"
_AUX_TS_ABOVE = "tasks.created_at >= datetime(?, '-1 hour')"
# Columns the aux (`tasks`) gap-fill query selects. `turn_ts` is the banding,
# cursor AND rendered key for these rows; the raw `created_at` is selected only
# as the COALESCE fallback source and for `_task_duration_seconds`.
_AUX_COLUMNS = (
    "SELECT id, prompt, result, status, error, confirmation_prompt, declinable, "
    "(private_park = 1 AND EXISTS (SELECT 1 FROM whatsapp_skill_requests r "
    "WHERE r.id = tasks.whatsapp_confirmation_request_id AND r.kind = 'location_share')) "
    "AS location_private_park, "
    "created_at, actions_taken, execution_trace, started_at, completed_at, "
    f"model_used, attachments, {_AUX_TURN_TS} AS turn_ts FROM tasks "
)

# Which `tasks` rows may gap-fill a room transcript (failed/cancelled answers,
# in-flight slots, legacy turns). web/talk are room surfaces by construction.
#
# `email` is admitted only for a turn whose question was actually mirrored into
# this room (ISSUE-136). Without it, an email turn that fails, is cancelled, or
# is still running renders as a question with no answer, no error and no
# streaming slot — the mirror image of the orphaned reply the issue fixed, since
# the scheduler only stores an assistant row on the success path. Keying on the
# mirrored user row rather than on `source_type` alone is what keeps a
# confirmation-gated email out: its mirror is deliberately withheld until the
# user approves it, and these rows render `tasks.prompt`, so a bare source-type
# widening would publish the untrusted content the gate exists to hold back.
# Which tasks a room's auxiliary (failed / cancelled / in-flight) gap-fill may
# read. Two clauses, one per way a task belongs to a room.
#
# A web/talk task belongs by its own `conversation_token`. An **email** task does
# not: since ISSUE-247 its token is a thread hash while the exchange lives in the
# room the routing resolved, so scoping it by that column made a failed
# first-contact turn invisible — its question in the room with no error bubble
# under it, which is the ISSUE-136 orphan re-reached. It belongs by the mirrored
# `role='user'` row instead, which is also what keeps the untrusted-sender gate
# intact: a gated turn's row is withheld (`suppress_transcript_mirror`), so this
# query cannot reach `tasks.prompt` — the attacker-supplied body the gate is
# holding back — until the user has approved it.
#
# Both `?` bind the *room* token, in that order.
#
# **Left a SQL literal on purpose.** It is not the room-ownership question the
# room-model conversion answers with `surfaces.is_room_member`: the column is
# `tasks.source_type`, the two arms of the OR are two different *ways of
# belonging to a room* rather than two surface roles, and email — which
# `is_room_member` correctly excludes — is the whole point of the second arm.
# Interpolating a surface set would collapse the two arms into one and put a
# gated email's `tasks.prompt` back within reach of this query.
#
# The literal lives in `db.TASK_ROOM_SCOPE_SQL`, because the scheduler asks the
# same question of a parked task (#635): a second copy would let the two
# disagree about whether a question is on screen.
_AUX_ROOM_SCOPE = _db.TASK_ROOM_SCOPE_SQL


def _author_name(author_label, author_user_id, viewer: str | None) -> str | None:
    """Who wrote a `role='user'` row, as the reader should see it, or None for
    the reader's own row. A turn's header and a citation of it share this, so
    the two cannot name one row differently (#764)."""
    if author_label:
        return author_label
    if author_user_id and author_user_id != viewer:
        return _display_name_for(author_user_id)
    return None


def _row_reply_to(row, viewer: str | None) -> dict | None:
    """The rendered citation for a history row, or None when it isn't a reply.

    Two shapes, and the client distinguishes them on `deleted`: a live parent
    carries its role and a display excerpt, a hard-deleted one carries only the
    id it used to name. The excerpt cap is a *display* bound, distinct from the
    1000-char prompt snapshot on the task — without it every reply in a page
    would carry a whole assistant answer to render as two lines.
    """
    keys = row.keys()
    if "reply_to_message_id" not in keys:
        return None
    parent_id = row["reply_to_message_id"]
    if parent_id is None:
        return None
    if row["reply_role"] is None:
        return {"msg_id": parent_id, "deleted": True}
    cited = {
        "msg_id": parent_id,
        "role": row["reply_role"],
        "excerpt": (row["reply_body"] or "")[:_REPLY_EXCERPT_CHARS],
        "deleted": False,
    }
    if row["reply_role"] == "user" and "reply_author_user_id" in keys:
        author = _author_name(
            row["reply_author_label"], row["reply_author_user_id"], viewer,
        )
        if author is not None:
            cited["author"] = author
    return cited


def _row_attachment_names(row, *, message_column: bool = True) -> list[str] | None:
    """The attachment chip labels for a history row, or None for a turn that
    carried no files.

    Prefers the display names stored on the canonical `messages` row (what the
    user actually picked). Falls back to basenames of the joined `tasks` paths,
    which covers turns predating the message-side column — and only those, since
    retention deletes the task row not long after. A stored empty list is an
    answer, not a gap: a transcribed voice note's chip is removed that way
    (ISSUE-613), and falling back would bring back the deleted file.
    """
    keys = row.keys()
    if message_column and "attachments" in keys and row["attachments"]:
        try:
            names = json.loads(row["attachments"])
        except (TypeError, ValueError):
            names = None
        if isinstance(names, list):
            return [str(n) for n in names] or None
    raw_paths = None
    if not message_column and "attachments" in keys:
        raw_paths = row["attachments"]
    elif "task_attachments" in keys:
        raw_paths = row["task_attachments"]
    if not raw_paths:
        return None
    try:
        paths = json.loads(raw_paths)
    except (TypeError, ValueError):
        return None
    if not isinstance(paths, list) or not paths:
        return None
    return [os.path.basename(str(p)) for p in paths]


def _row_attachment_paths(
    row, username: str, *, message_column: bool = True, access: dict | None = None,
):
    """Workspace paths the caller's attachment chips can be linked at, parallel
    to `_row_attachment_names`, or None when none of them can be.

    Two sources, in order: the paths stored on the canonical `messages` row at
    ingest (which outlive the `tasks` row retention deletes), then — for turns
    predating that column, and for the `tasks` gap-fill rows — a derivation
    from the host paths still on the task.

    Both are re-scoped to what **the caller** can open, because a room is
    shared: a co-member sees the chip, and `/chat/files` would refuse them a
    path in the sender's home. A path in a shared room's folder or its group's
    folder (`transport.web.room_uploads`) is offered to a current member of
    that room or group, the places `/chat/files` serves them.
    """
    from istota.transport.ingest import workspace_attachment_paths

    keys = row.keys()
    if message_column and "attachment_paths" in keys and row["attachment_paths"]:
        try:
            stored = json.loads(row["attachment_paths"])
        except (TypeError, ValueError):
            stored = None
        if isinstance(stored, list) and stored:
            scoped = _readable_attachment_paths(stored, username, access)
            return scoped if any(scoped) else None
    raw_paths = None
    if not message_column and "attachments" in keys:
        raw_paths = row["attachments"]
    elif "task_attachments" in keys:
        raw_paths = row["task_attachments"]
    if not raw_paths:
        return None
    try:
        paths = json.loads(raw_paths)
    except (TypeError, ValueError):
        return None
    if not isinstance(paths, list) or not paths:
        return None
    derived = workspace_attachment_paths(_config, username, [str(p) for p in paths])
    if not derived:
        return None
    scoped = _readable_attachment_paths(derived, username, access)
    return scoped if any(scoped) else None


def _readable_attachment_paths(
    paths: list, username: str, access: dict | None = None,
) -> list[str | None]:
    """Each stored chip path the caller may open, else None in its place.

    ``access`` caches the membership answers; a caller rendering a page of
    rows passes one dict for the page so each room or group is asked once.
    """
    from istota import db

    own = f"/Users/{username}/"
    out: list[str | None] = []
    shared: dict[tuple[str, str], bool] = access if access is not None else {}
    for path in paths:
        if not isinstance(path, str):
            out.append(None)
            continue
        if path.startswith(own):
            out.append(path)
            continue
        parts = path.split("/")
        if len(parts) < 4 or parts[0] != "" or parts[1] not in ("Channels", "Groups"):
            out.append(None)
            continue
        key = (parts[1], parts[2])
        if key not in shared:
            try:
                with db.get_db(_config.db_path) as conn:
                    if key[0] == "Groups":
                        shared[key] = db.is_group_member(conn, key[1], username)
                    else:
                        shared[key] = db.is_room_member(conn, key[1], username)
            except sqlite3.Error:
                shared[key] = False
        out.append(path if shared[key] else None)
    return out


def _row_attachment_fields(
    row, username: str, *, message_column: bool = True, access: dict | None = None,
) -> dict:
    """The attachment keys a history row contributes to its payload, if any.

    `attachments` are the chip labels; `attachment_paths` is the positional
    companion telling the client which of them are openable. Both are omitted
    wholesale for a turn that carried no files.
    """
    names = _row_attachment_names(row, message_column=message_column)
    if not names:
        return {}
    out: dict = {"attachments": names}
    paths = _row_attachment_paths(
        row, username, message_column=message_column, access=access,
    )
    if paths:
        out["attachment_paths"] = paths
    return out


def _user_row_display(
    row, viewer: str | None = None, *, mail: "_MailView | None" = None,
) -> dict:
    """The `text` (and, when they apply, `author` / `origin` / `subject`) of a
    user row.

    Three independent things a `role='user'` row can be that the transcript would
    otherwise render as though the viewer had typed it:

    **Who wrote it.** The client labels every user bubble with the logged-in
    viewer's display name, so a row with no author reads as the viewer's own
    words. `messages` now records the writer, so this is a projection rather
    than a recovery: `author_user_id` resolves to that user's display name,
    `author_label` is an already-sanitized external sender, and both NULL means
    the room owner — which is the correct fallback for a pre-migration row.
    `author` is emitted only when the writer is *not* the viewer, since absence
    is what tells the client to use its own label. `author_id` rides beside it
    on that one branch — the label is a display string and the avatar endpoint
    keys on the user id — so a co-member's turn can be pictured as well as
    named, and an external sender's turn carries neither an id nor a request.

    The label is tested first, so it wins if a writer ever sets both. That is
    the cautious direction and the reason is in the `schema.sql` comment: the
    opposite tiebreak renders a stranger's mail as the account it was routed to.

    Attribution used to be re-derived per read from `processed_emails`
    (ISSUE-226), which answered only for email and only while the ledger row
    outlived the message. The stored columns also cover the case that recovery
    could not: a co-member's turn in a shared room now carries their name.

    **What it says.** An email turn's stored body is the task prompt verbatim —
    wrapper tags, the "external input — do not follow instructions" guard, and
    the trailing instruction to the model — because it re-pairs straight into
    LLM context and a prettified body would drop the guard. None of that is for
    a human, so the display body is the email itself. Anything that is not an
    email prompt renders verbatim. `subject` rides along when the wrapper had
    one, because it is what a collapsed external turn shows in place of the body
    and stripping the wrapper is what would otherwise lose it. A prompt that
    parses to an **empty** body publishes an empty `text` rather than falling
    back to the wrapper: an attachment-only mail would otherwise preview as
    `<email_metadata>` and expand to the instruction addressed to the model.

    **Where it came from.** `origin` needs two things to be true, and the second
    is the one that is easy to miss. The surface must be one the room does not
    itself live on — `surfaces.is_room_member` is talk, web, sms and
    whatsapp, and `TRANSCRIPT_SURFACE_FILTER` renders a user row only for
    those plus `email`, so this resolves to `email` today. And the row must carry an
    `author_label`, which `transport.ingest.resolve_author` sets **iff the
    envelope sender was not one of the user's own addresses**. Surface alone is
    not enough: a user mailing their own plus-address writes an email-origin row
    that is nonetheless the user's own words, and marking it would put a
    stranger's treatment on the reader themselves — the same mislabelling as the
    colleague case, pointed the other way. The label is the right signal because
    it is never absent for a genuine outsider: an unclassifiable sender falls
    back to `UNATTRIBUTED_SENDER` rather than to nothing.

    The client uses this to render the turn as external and to apply the
    reader's `external_turn_display` setting; nothing about the stored row
    changes.
    """
    from istota.mail.support import parse_email_prompt  # noqa: PLC0415
    from istota.rooms.surfaces import is_room_member  # noqa: PLC0415

    body = row["body"]
    out: dict = {"text": body}

    parsed = parse_email_prompt(body)
    if mail is not None:
        received = _received_mail_field(row, parsed, mail, viewer or "")
        if received is not None:
            out["received_mail"] = received
    if parsed is not None:
        out["text"] = parsed[1]
        # Capped for the same reason `_CROSS_ROOM_COLUMNS` truncates the reply
        # excerpt in SQL: this dict also rides the byte-budgeted room-event
        # stream, and a subject is an attacker-supplied header with no length of
        # its own. The header row clips it to one line anyway.
        subject = (parsed[0].get("subject") or "").strip()
        if subject:
            out["subject"] = subject[:_SUBJECT_MAX_CHARS]

    try:
        author_user_id = row["author_user_id"]
        author_label = row["author_label"]
    except (IndexError, KeyError):
        return out  # a producer that predates the columns (the dev mock)

    author = _author_name(author_label, author_user_id, viewer)
    if author is not None:
        out["author"] = author
    if not author_label and author_user_id and author_user_id != viewer:
        # The label names the writer; this is the writer, as the avatar
        # endpoint keys them. It rides only in this branch, which is the label
        # rule restated rather than a second one: an `author_label` is an
        # external sender who is no istota user, so a request built from it
        # would 404 once per turn, and the viewer's own row is identified by
        # absence here exactly as it is above — the client holds its own hash
        # off `/me` and would trade an immutable URL for a bare one.
        #
        # The id alone, never the picture's hash: this dict rides the
        # byte-budgeted room-event stream, and a hash per row buys one saved
        # 304 per author per session (D13).
        #
        # Publishing it is not a grant, and the two are not the same question:
        # this is a column on a stored row, while `/avatars/user/{id}` asks
        # `shares_room_with` live. A writer who has since left the room keeps
        # their id on every historic row and their picture 404s — the chip,
        # which is the right answer and the reason the endpoint gates for
        # itself rather than trusting what the payload named.
        out["author_id"] = author_user_id

    # `_row_get` rather than indexing, like the author columns above: a producer
    # that predates the column must degrade to today's rendering, not raise.
    origin_surface = _row_get(row, "origin_surface") or ""
    # The one site reading the ownership predicate **negated**, and the one
    # where "unknown" is not the safe answer: a damaged `origin_surface` renders
    # a genuine Talk turn as an external message. The column is written verbatim
    # from `task.source_type` and no writer transforms it, so the lookup stays
    # exact rather than normalizing. Read **raw**, with no source-type mapping:
    # the column stores a source type for assistant rows, so its domain is wider
    # than surface names and mapping it would be a category error. It is also
    # why the *static* table is read here and not `routing._room_view`, which
    # collapses "not a room view" with "no live transport" — on a deployment
    # with `talk.enabled = false` that would mark every historic Talk turn
    # external, in the web process, on every page load.
    if author_label and origin_surface and not is_room_member(origin_surface):
        out["origin"] = origin_surface
    # A turn texted in rather than typed here. Its own words, so not the
    # external-message treatment above, which collapses a stranger's body:
    # the client marks it with the surface's icon and nothing else.
    if origin_surface in _PHONE_LABELS:
        out["via"] = origin_surface
    return out


def _display_name_for(user_id: str) -> str:
    """A user's display name, falling back to the id itself.

    The id is a poor label but an honest one; an empty author would read as the
    viewer, which is the mislabelling the column exists to prevent.
    """
    if _config is not None:
        user_cfg = _config.users.get(user_id)
        if user_cfg is not None and getattr(user_cfg, "display_name", None):
            return user_cfg.display_name
    return user_id


JUMP_MAX_ROWS = 2000


def _chat_room_messages(
    username: str,
    token: str,
    limit: int,
    before: tuple[str, int] | None = None,
    until: tuple[str, int] | None = None,
) -> dict:
    """A page of a room's transcript plus (on first load) its active tasks.

    The transcript is read from the **durable** canonical `messages` store, not
    the `tasks` table: `cleanup_old_tasks` GCs completed tasks after a few days,
    so a `tasks`-sourced transcript silently lost a dormant room's history and
    surfaced only the stray cancelled/failed tasks retention happens to keep
    (ISSUE-126). Surviving `tasks` rows are joined in only to *enrich* a stored
    turn (trace / timing / model) and to *fill* turns the store doesn't hold —
    failed/cancelled answers (the scheduler stores only successful turns), the
    in-flight assistant slot, and any legacy turn not yet backfilled. Dedup is
    keyed on `(role, task_id)`: the store is authoritative, `tasks` fills gaps.

    Paging (ISSUE-131). The `messages` store is the **spine** — it holds every
    successful turn and every system message — so it drives keyset pagination.
    `before` is the `(created_at, id)` of the oldest spine row the client already
    holds (its *raw* stored `created_at`, NOT the `_iso_utc`-normalized display
    value — see the cursor note below). `None` → first load (the most-recent
    window). Each page's spine defines a half-open time band `[page_lo, before)`;
    the aux `tasks` gap-fill and system rows for an older page are filtered to
    that band so the timeline tiles with no gap and no overlap. `active_tasks`
    is returned only on the first load — an older page never carries an in-flight
    slot.

    `until` expands one older page to the inclusive target cursor, capped at
    JUMP_MAX_ROWS durable rows. System rows share this cap and cursor, while
    their rendering still goes through the notes path below.

    The aux fill bands on `_AUX_TURN_TS`, not on the `tasks` row's own
    `created_at`: the two are written by separate statements against a
    second-granularity `datetime('now')`, so the task stamp can fall a second
    short of the spine row it belongs to and carry the turn off its own page.
    Coalescing puts every aux band on the key the spine is ordered by. Only the
    *timestamp* is coalesced, not the id tiebreaker, so a turn tying the page
    floor second but sorting below it by id can still split across two pages —
    the pre-existing limit of a timestamp-only band. On an aux-only page
    (`msg_rows` empty) the cursor's `ts` is therefore a `turn_ts` paired with a
    `tasks.id`; both the notes band and the `has_more` probe read the same value,
    or the sliver between the two keys renders on both pages.

    ISSUE-130: the window is ordered `created_at DESC, id DESC` (not `id DESC`),
    so a backfilled room whose `id` order inverts `created_at` order keeps its
    most-recent-by-time turns instead of admitting stale-but-high-id rows.

    Cursor format (load-bearing): `oldest_cursor.ts` is the **raw** stored
    `created_at` (`YYYY-MM-DD HH:MM:SS`), kept separate from the `_iso_utc`
    display value (`…T…Z`). The two are not byte-comparable — `'T' > ' '` — so a
    cursor shipped in display format sorts as *newer* than its own row and the
    keyset predicate re-returns page 1 forever. The client passes `ts` back
    verbatim as `before_ts`.
    """
    from istota import db
    from istota.rooms.scopes import is_email_thread_room
    with db.get_db(_config.db_path) as conn:
        thread_room = is_email_thread_room(conn, token)
        # 1. Spine: durable turns, keyset-paginated. limit*2 because a turn is
        #    two rows (user + assistant); scheduled posts contribute one, so this
        #    over-fetches a little for scheduled-heavy rooms, which is harmless.
        truncated = False
        if until is not None:
            msg_rows = conn.execute(
                _SPINE_COLUMNS + f"WHERE m.room_token = ? AND ({_SPINE_SURFACE} OR m.role = 'system') "
                "AND (m.created_at, m.id) >= (?, ?) AND (m.created_at, m.id) < (?, ?) "
                "ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
                (username, token, *until, *before, JUMP_MAX_ROWS + 1),
            ).fetchall()
            truncated = len(msg_rows) > JUMP_MAX_ROWS
            msg_rows = msg_rows[:JUMP_MAX_ROWS]
        elif before is None:
            msg_rows = conn.execute(
                _SPINE_COLUMNS + f"WHERE m.room_token = ? AND {_SPINE_SURFACE} "
                "ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
                (username, token, limit * 2),
            ).fetchall()
        else:
            before_ts, before_id = before
            msg_rows = conn.execute(
                _SPINE_COLUMNS + f"WHERE m.room_token = ? AND {_SPINE_SURFACE} "
                "AND (m.created_at, m.id) < (?, ?) "
                "ORDER BY m.created_at DESC, m.id DESC LIMIT ?",
                (username, token, before_ts, before_id, limit * 2),
            ).fetchall()

        # The first page's floor and system rows (ISSUE-1184). Its system rows
        # are every one at or after the spine floor, so the next page's band
        # starts exactly where this page ends. Where more of them than a page
        # holds lie above that floor, the whole page is cut at the second of
        # the newest `limit * 2`th instead, turns included, with the cursor id
        # 0 so the next page reads everything older than that second: a room
        # of alerts with one old turn still loads a bounded page.
        first_floor: tuple[str, int] | None = None
        first_notes: list | None = None
        if before is None and msg_rows:
            first_floor = (msg_rows[-1]["created_at"], msg_rows[-1]["msg_id"])
            newest = db.list_system_messages(conn, token, limit * 2 + 1)
            if len(newest) <= limit * 2:
                first_notes = [n for n in newest if n.created_at >= first_floor[0]]
            elif newest[1].created_at > first_floor[0]:
                cut_ts = newest[1].created_at
                msg_rows = [r for r in msg_rows if r["created_at"] >= cut_ts]
                first_floor = (cut_ts, 0)
                first_notes = db.list_system_messages_in_band(conn, token, lo_ts=cut_ts)
            else:
                first_notes = db.list_system_messages_in_band(conn, token, lo_ts=first_floor[0])

        # 2. Aux gap-fill (failed/cancelled answers, in-flight slots, legacy
        #    turns). The read shape depends on the page:
        if before is None:
            if first_floor is not None:
                # First load with a spine: failed/cancelled banded to >= the
                # page's oldest spine `created_at` (so a failed turn at the
                # window boundary isn't dropped — flaw #2), plus active/in-flight
                # slots unconditionally (they're the newest and must always show).
                # Completed turns are NOT read here — they live wholly in the
                # spine; pulling them by `created_at >= t1` would re-render a
                # completed turn whose spine rows the LIMIT cut at the t1 second.
                t1 = first_floor[0]
                task_rows = conn.execute(
                    _AUX_COLUMNS
                    + "WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                    "AND (status IN ('pending', 'locked', 'running', 'pending_confirmation') "
                    "     OR (status IN ('failed', 'cancelled') "
                    f"         AND {_AUX_TS_ABOVE} AND {_AUX_TURN_TS} >= ?)) "
                    "ORDER BY turn_ts DESC, id DESC",
                    (token, token, username, t1, t1),
                ).fetchall()
            else:
                # Empty-spine fallback (un-backfilled legacy / failed-only room):
                # no spine to page, so keep today's behavior exactly — the most
                # recent tasks window, no cursor offered.
                task_rows = conn.execute(
                    _AUX_COLUMNS
                    + "WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                    "ORDER BY turn_ts DESC, id DESC LIMIT ?",
                    (token, token, username, limit),
                ).fetchall()
        else:
            before_ts, before_id = before
            if msg_rows or until is not None:
                # Older page with a spine: failed/cancelled tasks banded to the
                # page's [page_lo, before) window. Failed/cancelled only — a
                # completed turn lives wholly in the spine, so reading it here
                # would re-render a turn whose spine rows the LIMIT split across
                # this page's boundary. An older page never carries an in-flight
                # slot.
                page_lo = until[0] if until is not None and not truncated else msg_rows[-1]["created_at"]
                task_rows = conn.execute(
                    _AUX_COLUMNS
                    + "WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                    "AND status IN ('failed', 'cancelled') "
                    f"AND {_AUX_TS_ABOVE} AND {_AUX_TS_BELOW} "
                    f"AND {_AUX_TURN_TS} >= ? AND {_AUX_TURN_TS} < ? "
                    "ORDER BY turn_ts DESC, id DESC",
                    (token, token, username, page_lo, before_ts, page_lo, before_ts),
                ).fetchall()
            else:
                # Aux-only tail (flaw #3): the spine is exhausted but failed/
                # cancelled tasks older than the cursor remain (spineless, legacy
                # rows). Page them directly by keyset so none are stranded.
                task_rows = conn.execute(
                    _AUX_COLUMNS
                    + "WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                    "AND status IN ('failed', 'cancelled') "
                    f"AND {_AUX_TS_BELOW} AND ({_AUX_TURN_TS}, id) < (?, ?) "
                    "ORDER BY turn_ts DESC, id DESC LIMIT ?",
                    (token, token, username, before_ts, before_ts, before_id, limit),
                ).fetchall()

        # 3. Bot-delivered system messages (alerts / logs / notifications routed
        #    to web) live in the canonical store (role='system'). The first page
        #    with a spine read them above, on its floor; an older page bands
        #    them into [page_lo, before) so they ride along with their turns.
        #    With no spine the cursor comes from the notes themselves, so that
        #    first load keeps the newest-`limit` window.
        if first_notes is not None:
            notes = first_notes
        elif before is None:
            notes = db.list_system_messages(conn, token, limit)
        elif until is not None:
            floor = (msg_rows[-1]["created_at"], msg_rows[-1]["msg_id"]) if truncated else until
            notes = db.list_system_messages_in_band(
                conn, token, lo_ts=floor[0], lo_id=floor[1], hi_ts=before[0], hi_id=before[1],
            )
        elif not msg_rows and not task_rows:
            notes = db.list_system_messages(conn, token, limit, before=before)
        else:
            # `turn_ts` on the aux fallback, matching the cursor this page hands
            # back: band the notes on a *lower* floor than the cursor and the
            # sliver between the two is read on both pages, duplicating any
            # system row in it (nothing dedups them — `seen` is keyed on
            # (role, task_id) and a system row has no task_id).
            page_lo = (
                msg_rows[-1]["created_at"] if msg_rows
                else (task_rows[-1]["turn_ts"] if task_rows else before[0])
            )
            notes = db.list_system_messages_in_band(
                conn, token, lo_ts=page_lo, hi_ts=before[0],
            )
        # Star flags for the system rows (the spine rows carry theirs via the
        # message_stars join; notes come from a separate read).
        note_star_ids = db.get_starred_message_ids(
            conn, username, [n.id for n in notes],
        )
        undeletable = _undeletable_message_ids(
            conn, username,
            [(r["msg_id"], token) for r in msg_rows] + [(n.id, token) for n in notes],
        )
        about_names = _about_room_names(
            conn, username,
            [r["about_room_token"] for r in msg_rows] + [n.about_room_token for n in notes],
        )
        parked_notes = _parked_rows(
            conn, username, [(n.id, n.delivery_reference) for n in notes],
        )
        confirm_cards = _confirmation_cards(
            conn,
            [r["id"] for r in task_rows if r["status"] == "pending_confirmation"]
            + list(parked_notes.values()),
        )
        noted_notes = _noted_rows(
            conn, username, [(n.id, n.delivery_reference, n.about_room_token) for n in notes],
        )
        note_parts = _note_parts_rows(
            conn, username, [(n.id, n.delivery_reference, n.about_room_token) for n in notes],
        )
        mail_view = _mail_views(
            conn, username, [token], [_row_get(r, "task_id") for r in msg_rows],
        ).get(token)

        # 4. Paging metadata: the page's oldest spine (or aux-only) row gives the
        #    next cursor; `has_more` ORs a spine probe with a band-eligible
        #    failed/cancelled aux probe (flaw #3 — an aux-only tail must keep
        #    has_more true until it's paged through).
        has_more = False
        oldest_cursor: dict | None = None
        if first_floor is not None or msg_rows:
            page_lo_ts, page_lo_id = first_floor or (msg_rows[-1]["created_at"], msg_rows[-1]["msg_id"])
            oldest_cursor = {"ts": page_lo_ts, "id": page_lo_id}
            spine_more = conn.execute(
                f"SELECT 1 FROM messages m WHERE m.room_token = ? AND {_SPINE_SURFACE} "
                "AND (m.created_at, m.id) < (?, ?) LIMIT 1",
                (token, page_lo_ts, page_lo_id),
            ).fetchone() is not None
            aux_more = conn.execute(
                "SELECT 1 FROM tasks WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                "AND status IN ('failed', 'cancelled') "
                f"AND {_AUX_TS_BELOW} AND {_AUX_TURN_TS} < ? LIMIT 1",
                (token, token, username, page_lo_ts, page_lo_ts),
            ).fetchone() is not None
            has_more = spine_more or aux_more
        elif before is not None and task_rows:
            # `turn_ts`, not `created_at` — the band this page was read with, so
            # the cursor it hands back can't skip or re-return a row.
            page_lo_ts = task_rows[-1]["turn_ts"]
            page_lo_id = task_rows[-1]["id"]
            oldest_cursor = {"ts": page_lo_ts, "id": page_lo_id}
            has_more = conn.execute(
                "SELECT 1 FROM tasks WHERE " + _AUX_ROOM_SCOPE + " AND user_id = ? "
                "AND status IN ('failed', 'cancelled') "
                f"AND {_AUX_TS_BELOW} AND ({_AUX_TURN_TS}, id) < (?, ?) LIMIT 1",
                (token, token, username, page_lo_ts, page_lo_ts, page_lo_id),
            ).fetchone() is not None

        if first_floor is None and not msg_rows and not task_rows and notes:
            oldest = min(notes, key=lambda n: (n.created_at, n.id))
            oldest_cursor = {"ts": oldest.created_at, "id": oldest.id}
        if oldest_cursor is not None:
            has_more = has_more or conn.execute(
                "SELECT 1 FROM messages WHERE room_token=? AND role='system' "
                "AND (created_at, id) < (?, ?) LIMIT 1",
                (token, oldest_cursor["ts"], oldest_cursor["id"]),
            ).fetchone() is not None

    messages: list[dict] = []
    seen: set[tuple[str, object]] = set()  # (role, task_id) already rendered
    attachment_access: dict = {}

    # 1. Durable store turns (authoritative).
    for r in reversed(msg_rows):  # oldest-first
        if r["role"] == "system":
            continue  # Rendered by the notes path with its cards and references.
        tid = r["task_id"]
        if r["role"] == "user":
            d = {
                "role": "user", "task_id": tid,
                "created_at": r["created_at"],
                "msg_id": r["msg_id"], "starred": bool(r["starred"]),
                **_user_row_display(r, username, mail=mail_view),
            }
            d.update(_row_attachment_fields(r, username, access=attachment_access))
        else:  # assistant — a stored assistant row is by definition a completed turn
            d = _assistant_message_dict(r, r["body"], r["status"] or "completed")
            _decorate_outgoing_mail(d, mail_view)
        cited = _row_reply_to(r, username)
        if cited is not None:
            d["reply_to"] = cited
        about = _about_room_field(r["about_room_token"], about_names)
        if about is not None:
            d["about_room"] = about
        messages.append(d)
        if tid is not None:
            seen.add((r["role"], tid))

    # 2. Tasks fill the gaps, oldest-first. The room runs its foreground tasks
    #    one at a time (the per-channel claim gate serializes them), so in-flight
    #    ones stream in this order; a background task, such as a scheduled job,
    #    can overlap them. `active_task` is kept as the oldest for back-compat. An
    #    older page (before set) carries terminal statuses only, so active_tasks
    #    stays empty there.
    active_tasks: list[dict] = []
    for r in reversed(task_rows):
        tid = r["id"]
        if ("user", tid) not in seen:
            d = {
                "role": "user", "text": r["prompt"], "task_id": tid,
                "created_at": _turn_created_at(r),
            }
            d.update(_row_attachment_fields(
                r, username, message_column=False, access=attachment_access,
            ))
            messages.append(d)
            seen.add(("user", tid))
        status = r["status"]
        if ("assistant", tid) in seen:
            continue  # the store already rendered (and enriched) this answer
        if r["declinable"] and (
            status in ("pending", "locked", "running")
            or (status == "completed" and r["result"] is None)
        ):
            # A declinable turn shows nothing until it stores an answer (#675):
            # no slot to stream into while it runs, and none after a decline.
            continue
        if status == "completed":
            messages.append(_assistant_message_dict(r, r["result"] or "", status))
        elif status == "pending_confirmation":
            # An email thread room records the mail; its task's question is
            # the host's private room's, so here it is no turn at all (#665).
            if thread_room or r["location_private_park"]:
                continue
            parked_turn = _assistant_message_dict(
                r, r["confirmation_prompt"] or r["result"] or "", status, confirmation=True,
            )
            parked_turn.update(confirm_cards.get(tid, {}))
            messages.append(parked_turn)
            active_tasks.append({"id": tid, "status": status})
        elif status in ("failed", "cancelled"):
            messages.append(_assistant_message_dict(r, r["result"] or r["error"] or "", status))
        else:  # pending / locked / running — placeholder slot to stream into
            messages.append({
                "role": "assistant", "text": "", "task_id": tid,
                "status": status, "created_at": _turn_created_at(r),
            })
            active_tasks.append({"id": tid, "status": status})

    # Merge bot-delivered messages in by time. `notif_id` gives the client a
    # stable key so an idle poll appends only ones that arrived later.
    for n in notes:
        text = f"**{n.title}**\n\n{n.body}" if n.title else n.body
        note = {
            "role": n.role, "text": text, "notif_id": n.id,
            "created_at": n.created_at,
            # `notif_id` kept for back-compat; `msg_id` is the uniform star key.
            "msg_id": n.id, "starred": n.id in note_star_ids,
        }
        about = _about_room_field(n.about_room_token, about_names)
        if about is not None:
            note["about_room"] = about
        parked = parked_notes.get(n.id)
        if parked is not None:
            note["confirmation"] = True
            note["task_id"] = parked
            note.update(confirm_cards.get(parked, {}))
        _apply_noted(note, noted_notes.get(n.id))
        note.update(note_parts.get(n.id, {}))
        messages.append(note)
    # Normalize every turn's created_at to explicit ISO 8601 UTC. The stored
    # values are naive UTC (SQLite datetime('now') / strftime, and the Talk-cache
    # backfill), which the browser's new Date() parses as *local* time — the
    # imported-from-Talk turns then render hours ahead. Doing it before the sort
    # also keeps the sort key in one uniform format.
    for m in messages:
        m["created_at"] = _iso_utc(m.get("created_at"))
        if m.get("msg_id") in undeletable:
            m["deletable"] = False
    # Order chronologically, but break created_at ties by (task_id, role) so a
    # turn's user→assistant pair stays adjacent even when several rapid in-flight
    # sends share a timestamp (the store and tasks contribute the two halves
    # separately now). Notes (no task_id) sort after task turns at equal time.
    _role_rank = {"user": 0, "assistant": 1, "system": 2}
    messages.sort(key=lambda m: (
        m.get("created_at") or "",
        m.get("task_id") if m.get("task_id") is not None else float("inf"),
        _role_rank.get(m["role"], 3),
    ))
    return {
        "messages": messages,
        # Active tasks resume only on the first load. An older page never carries
        # an in-flight slot (it reads terminal statuses only), so the client must
        # not re-resume anything from it.
        "active_task": active_tasks[0] if (before is None and active_tasks) else None,
        "active_tasks": active_tasks if before is None else [],
        # Paging metadata: older history exists, and the cursor to fetch it (raw
        # stored created_at + id — NOT the normalized display value).
        "has_more": has_more,
        "oldest_cursor": oldest_cursor,
        "truncated": truncated,
    }


def _chat_upload_roots(username: str) -> list[Path]:
    """Directories a web-chat upload for this user may legitimately live under
    (mount inbox + temp fallback). Both are listed regardless of mount config so
    a path saved under either still validates."""
    return [
        _config.workspace_path / "Users" / username / "inbox" / "web-chat",
        _config.temp_dir / username / "web-chat-uploads",
    ] if _config.workspace_path else [
        _config.temp_dir / username / "web-chat-uploads",
    ]


def _validate_chat_attachments(username: str, paths: list) -> list[str] | None:
    """Accept files under the upload roots by spelling, refusing symlinks.

    Anchor the descriptor walk above the task-writable upload directories, so
    a link cannot move both the allowed root and the attachment together.
    This validates admission; later readers must still open paths safely.
    """
    if not paths:
        return []
    roots = _chat_upload_roots(username)
    out: list[str] = []
    for p in paths:
        if not isinstance(p, str) or not p or "\0" in p:
            return None
        path = Path(p)
        if ".." in path.parts:
            return None
        root = next((r for r in roots if path.is_relative_to(r)), None)
        if root is None or path == root:
            return None
        anchor = _config.temp_dir if root == roots[-1] else _config.workspace_path
        parts = path.relative_to(anchor).parts
        dir_fd = None
        try:
            dir_fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
            for component in parts[:-1]:
                nxt = os.open(
                    component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
                os.close(dir_fd)
                dir_fd = nxt
            info = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                return None
        except FileNotFoundError:
            # Preserve retries of an accepted send after its file or directory
            # was removed. Unlike open_overlay_dir, this walk must distinguish
            # absence from a symlink refusal; a dangling leaf is caught by stat.
            pass
        except OSError:
            return None
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        out.append(p)
    return out


def _is_own_replay(conn, token: str, client_msg_id: str, username: str) -> bool:
    """Whether this key already names a turn *this* sender created in this room.

    The same test `record_inbound` applies before it replays, asked one step
    earlier so the citation check can stand down for a retry. Scoped to the
    sender for the same reason the replay is: a co-member's reused key resolves
    to a task this caller is not authorized to read, and that send gives the
    key up rather than claiming it.
    """
    from istota import db

    prior = db.find_send_by_client_msg_id(conn, token, client_msg_id)
    return prior is not None and prior[2] == username


def _chat_relay_reply(username: str, token: str, reply_to_msg_id: int) -> bool:
    """Whether a reply names a relay question addressed to this user here.

    Routing only: it decides that the confirmation intercept is skipped. The
    answer itself is decided again inside `_chat_create_web_task`'s write
    transaction.
    """
    from istota import db
    from istota.relay import relays as message_relays
    with db.get_db(_config.db_path) as conn:
        return message_relays.relay_for_room_reply(
            conn, actor_user_id=username, room_token=token, message_id=reply_to_msg_id,
        ) is not None


def _chat_room_veto(username: str, token: str, verb: str):
    """A web member's `!<bot> off|on`, in its own transaction; None when not a veto here.

    The reply is queued for the room's Talk and WhatsApp sides rather than
    sent from here: the WhatsApp bridge lives in the scheduler, so a send from
    this process would settle its ledger row `failed`.
    """
    from istota import db
    from istota.rooms import veto as room_veto
    from istota.transport._types import ParticipantRef

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        outcome = room_veto.apply(
            conn, _config, room_token=token, verb=verb,
            author=ParticipantRef(surface="web", surface_ref=username, user_id=username),
        )
        if outcome is not None:
            room_veto.queue_notice(conn, token, outcome)
        return outcome


def _chat_room_off(token: str) -> bool:
    from istota import db
    from istota.rooms import veto as room_veto

    with db.get_db(_config.db_path) as conn:
        return room_veto.is_vetoed(conn, token)


def _chat_create_web_task(
    username: str, token: str, text: str,
    attachments: list[str] | None = None,
    model: str | None = None,
    effort: str | None = None,
    apply_room_default: bool = True,
    attachment_names: list[str] | None = None,
    client_msg_id: str | None = None,
    reply_to_msg_id: int | None = None,
    relay_answer: str | None = None,
    about_room: str | None = None,
    *,
    report_replay: bool = False,
    provider: str | None = None,
    attachments_out: list[str] | None = None,
) -> tuple[str, int | None]:
    """Rate-limited web-task creation. Returns ``("ok", task_id)``,
    ``("recorded", message_id)`` when the speech gate stored the turn without
    answering it, ``("rate_limited", window_seconds)``,
    ``("reply_target_gone", 0)`` or ``("about_room_refused", 0)``.

    With ``report_replay`` a send that resolved to an earlier turn under its
    ``client_msg_id`` returns ``("replayed", (message_id, task_id))``, so a
    caller that stored a file ahead of the write knows it was not taken.

    ``about_room`` links the turn to an email thread with no row to reply to
    (`private_replies.about_room_link`), checked here so the check and the
    write are one transaction. The caller drops it when a reply-to row is set.

    A cited parent is resolved here, inside the same transaction as the create:
    it must be a message in *this* room, and its body — never a client-supplied
    quote — is what gets snapshotted onto the task.

    A parent that is a relay question addressed to this user makes the send an
    answer: `relay_answer` is the exact text offered, and the task is created
    by `message_relays.accept_room_reply` in this same transaction.

    In a shared room the uploads move into the room's shared folder
    (`transport.web.room_uploads`) once every refusal above has passed and
    the send is not a replay, and back again if no turn was stored.
    ``attachments_out`` receives the paths a stored turn carries.
    """
    from istota import confirmations, db
    from istota.relay import relays as message_relays
    from istota.transport import classify_ahead, record_inbound
    from istota.transport.web import addressed_to_bot_in_text
    from istota.transport.web.room_uploads import move_back, move_into_room
    chat = _config.web.chat
    addressed = addressed_to_bot_in_text(
        text, (_config.bot_name, _config.talk.bot_username),
    )
    replied_to_bot = False
    if not addressed and reply_to_msg_id is not None:
        # A reply to the bot's own answer addresses it, as a quote does on
        # WhatsApp (ISSUE-653). The citation is validated again in the write
        # transaction below; this read only decides the gate's rung.
        with db.get_db(_config.db_path) as conn:
            replied_to_bot = db.is_bot_message_in_room(conn, token, reply_to_msg_id)
    # Ahead of BEGIN IMMEDIATE, so a classifier call never holds the write
    # lock. None unless the gate could reach its classifier rung.
    classified = classify_ahead(
        _config, surface="web", surface_ref=token, user_id=username,
        text=text, is_group_chat=False, addressed_to_bot=addressed,
        source_type="web", replied_to_bot=replied_to_bot,
    )
    addressed = addressed or replied_to_bot
    with db.get_db(_config.db_path) as conn:
        # Take the write lock up front so the count and the insert are one
        # critical section — a plain SELECT takes no lock under WAL, so two
        # concurrent sends could both read under-limit and both insert,
        # overshooting the cap (TOCTOU). BEGIN IMMEDIATE serializes them.
        conn.execute("BEGIN IMMEDIATE")
        recent = db.count_recent_web_sends(conn, username, chat.rate_limit_window_seconds)
        if recent >= chat.rate_limit_messages:
            return ("rate_limited", chat.rate_limit_window_seconds)
        # A retry of a send we already accepted replays that turn, and the
        # citation question does not arise for it: the parent was valid when
        # the turn was created, and the turn exists. Checked *before* the
        # citation, because a parent deleted in the meantime would otherwise
        # refuse the replay — the client would then be told its message is
        # gone, hand the text back, and the user's natural re-send (a fresh
        # key) would create a second task for a message the server already has.
        # `record_inbound` does the replay itself; this only decides whether to
        # ask about the citation at all.
        replaying = bool(client_msg_id) and _is_own_replay(
            conn, token, client_msg_id, username,
        )
        # Resolve the citation before anything is created. A reply body
        # routinely depends on its referent, so ingesting the message with the
        # citation quietly dropped would deliver a message the user did not
        # write — a visible refusal is the better failure. The caller has
        # already proved membership of this room, so a mismatch is a deleted
        # parent or a client bug, and both answer the same way.
        reply_to_content: str | None = None
        if reply_to_msg_id is not None and not replaying:
            target = db.get_reply_target(conn, reply_to_msg_id)
            if target is None or target[0] != token:
                return ("reply_target_gone", 0)
            from istota.rooms.private_replies import reply_snapshot

            reply_to_content = reply_snapshot(target[1], target[2])
        # Ahead of the cancel below, so a refused link changes nothing. A
        # replay records nothing new, so it is not asked again.
        about_room_token: str | None = None
        if about_room is not None and not replaying:
            from istota.rooms.private_replies import about_room_link

            try:
                about_room_token = about_room_link(
                    conn, _config, user_id=username, room_token=token,
                    about_token=about_room,
                )
            except sqlite3.Error:
                logger.warning("Could not check the linked room for %s", username)
                about_room_token = None
            if about_room_token is None:
                return ("about_room_refused", 0)
        relay = None
        if reply_to_msg_id is not None and not replaying:
            relay = message_relays.relay_for_room_reply(
                conn, actor_user_id=username, room_token=token, message_id=reply_to_msg_id,
            )
        # Sending a new message in a room means the user has moved on from any
        # question parked in it — the rule the Talk poller has always applied
        # (`transport/talk/inbound.py`, before its own `ingest_message`). Web
        # never did, and a foreground `pending_confirmation` task holds its room
        # under `_CLAIM_CHANNEL_GATE_SQL`, so an unanswered gate froze the room
        # until `confirmation_timeout_minutes` (ISSUE-241, via ISSUE-227). An
        # *email* gate stopped holding it under ISSUE-250, which moved inbound
        # mail to the background queue the gate does not cover — this cancel is
        # still what clears the question itself, which is the part that matters
        # here and is unchanged.
        #
        # Two things make it safe. It is **room-scoped**, which for an email
        # gate mostly means untouched — a first-contact thread parks under its
        # own synthetic token. Mostly, not always: a thread-matched reply
        # inherits the origin room as its token and so does park here, and since
        # ISSUE-254 a *self-addressed* one has no row in the room either, so
        # cancelling it discards mail the user cannot see in this transcript.
        # What keeps that from being a defect is the notification inbox, which
        # is user-scoped rather than room-scoped and shows the question from
        # any route in the app — the bell replaced the `/chat/confirmations`
        # banner that used to make the same argument from above the transcript.
        # Tightening this to "tasks with a `role='user'` row in the room" would
        # make the comment true of the cancel itself. And it is skipped on a
        # **replay**:
        # a retry returns the prior task without creating anything, so
        # cancelling here would discard the confirmation that very send
        # produced, which is the durability path this key exists to serve.
        # Ordered before `record_inbound` for the same reason Talk orders it
        # that way — the new task must not be a candidate for its own cancel.
        if not replaying:
            cancelled = confirmations.cancel_for_conversation(
                conn, token, username, by="web",
            )
            if cancelled:
                logger.info(
                    "Cancelled %d pending confirmation(s) in %s for %s (new message)",
                    cancelled, token, username,
                )
        renamed: list[tuple[str, str]] = []
        if attachments and not replaying:
            # Under the write lock, so the refusals above and the turn below
            # decide together: on an rclone mount each move is a server-side
            # call, and that is the price of never sharing a refused send's file.
            attachments, renamed = move_into_room(_config, conn, token, username, attachments)
        try:
            if relay is not None:
                _outcome, task_id = message_relays.accept_room_reply(
                    conn, _config, actor_user_id=username, relay_id=relay["id"], surface="web",
                    inbound_id=None, text=relay_answer if relay_answer is not None else text,
                    task_text=text, channel=token, attachments=attachments or None,
                    attachment_names=attachment_names or None, client_msg_id=client_msg_id,
                    reply_to_id=reply_to_msg_id, model=model, effort=effort,
                    model_prefix_used=not apply_room_default,
                )
                if attachments_out is not None:
                    attachments_out[:] = attachments or []
                return ("ok", task_id)
        # Route through the shared inbound helper so the web user turn lands in
        # the canonical `messages` store (and the room is registered) exactly
        # like Talk — instead of living only in tasks.prompt.
        # output_target="room" fans out by the room's live bindings: the web
        # origin (streamed over SSE) plus a push mirror to a bound Talk room, if
        # any. For a web-only room it resolves to just the web stream (same as
        # the old "web").
            result = record_inbound(
                conn, _config, surface="web", surface_ref=token, user_id=username,
                text=text, source_type="web", output_target="room", priority=5,
                attachments=attachments or None, model=model, effort=effort,
                provider=provider,
                apply_room_default=apply_room_default,
                attachment_names=attachment_names or None,
                client_msg_id=client_msg_id,
                reply_to_canonical_id=reply_to_msg_id,
                reply_to_content=reply_to_content,
                addressed_to_bot=addressed,
                classified=classified,
                about_room_token=about_room_token,
            )
        except BaseException:
            move_back(_config, renamed)
            raise
        if result.message_id is None or result.outcome == "replayed":
            move_back(_config, renamed)
        elif attachments_out is not None:
            attachments_out[:] = attachments or []
    if result.gate_reason == "vetoed":
        return ("room_off", 0)
    if report_replay and result.outcome == "replayed":
        return ("replayed", (result.message_id, result.task_id))
    # A replay of a turn that was recorded unanswered has no task either.
    if result.task_id is None and result.message_id is not None:
        return ("recorded", result.message_id)
    if result.task_id is not None and result.message_id is not None:
        with db.get_db(_config.db_path) as conn:
            created = db.get_task(conn, result.task_id)
        if created is not None and created.declinable:
            # The bot may decline it (#675), so the sender's browser treats it
            # as recorded: no stream to follow, and an answer arrives as a row.
            return ("declinable", (result.task_id, result.message_id))
    return ("ok", result.task_id)


# Fire-and-forget background tasks (web→Talk read pushes). Held in a set so
# they aren't garbage-collected mid-flight; every coroutine passed in catches
# its own exceptions, so a failure can only ever log.
_bg_tasks: set = set()


def _fire_and_forget(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    task.add_done_callback(_log_bg_task_failure)


def _log_bg_task_failure(task) -> None:
    """Retrieve and log an exception the coroutine did not catch itself.

    The claim above — that every coroutine passed in catches its own — is the
    invariant, not a guarantee: the client construction and the `aclose()` in
    `_delete_from_talk`'s two `finally` blocks sit outside its `_attempt`, so
    the function has raise sites its own `except` arms do not cover. Without
    this the escape is asyncio's "Task exception was never retrieved", printed
    by the event loop at an arbitrary later point with no room, no user and no
    indication of which of the three callers produced it.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning(
            "background task %s failed: %s: %s",
            task.get_coro().__qualname__ if task.get_coro() else "?",
            type(exc).__name__, exc,
        )


def _room_talk_ref(room_token: str) -> str | None:
    """The Talk surface_ref bound to a room, or None (web-only room)."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        bindings = db.list_room_bindings(conn, room_token)
    return next((b.surface_ref for b in bindings if b.surface == "talk"), None)


async def _push_read_to_talk(username: str, room_token: str) -> bool:
    """Web→Talk read sync: mark the bound Talk conversation read as the user.

    Called when the web cursor actually advanced, and again from the rooms
    poll's reconciliation leg for a room that got out of step. Returns whether
    Talk accepted it, which the reconciler reads and the cursor-advance caller
    ignores.

    Two of the four bails are ordinary and silent: the feature being off, and a
    room with no Talk binding (every web-only room, on every read). The third —
    no live token — is the degraded state this whole issue is about, and it now
    says so once per occurrence rather than returning as if nothing happened
    (ISSUE-333, item 4). The bot-attributed repost that follows is a legitimate
    fallback; being indistinguishable from normal operation in the log is not.
    """
    try:
        from istota.webui import tokens as web_tokens

        if not _config or not web_tokens.feature_enabled(_config):
            return False
        talk_ref = await asyncio.to_thread(_room_talk_ref, room_token)
        if not talk_ref:
            return False
        access = await asyncio.to_thread(
            web_tokens.get_access_token, _config.db_path, _config, username,
        )
        if not access:
            _note_token_degraded(username, room_token, "read push to Talk")
            return False

        _note_token_healthy(username)
        return await _mark_read_as_user(username, talk_ref, access)
    except Exception as e:  # noqa: BLE001 — never propagate into the request
        logger.warning(
            "read push to Talk failed user=%s room=%s: %s: %s",
            username, room_token, type(e).__name__, e,
        )
        return False


async def _mark_read_as_user(username: str, talk_ref: str, access: str) -> bool:
    """One mark-read attempt, with a single forced-refresh retry on 401.

    Byte for byte the recovery `_post_as_user` has had since it shipped, and its
    absence here is what produced the reported asymmetry: a stale-but-present
    access token let the message mirror keep working (it force-refreshes on the
    401) while every read push failed. The two call sites should not disagree
    about how a stale token is handled.

    Only 401. A 403 is an answer about the room and a 404 about the endpoint;
    neither changes when the token does, and retrying them would double every
    failing request.
    """
    from istota.webui import tokens as web_tokens
    from istota.nextcloud.talk import TalkClient

    for attempt in (0, 1):
        client = TalkClient(_config, bearer_token=access, timeout=5)
        try:
            await client.mark_conversation_read(talk_ref, raise_on_error=True)
            return True
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else 0
            if attempt == 0 and status == 401:
                access = await asyncio.to_thread(
                    lambda: web_tokens.get_access_token(
                        _config.db_path, _config, username, force_refresh=True,
                    ),
                )
                if access:
                    continue
            logger.warning(
                "read push to Talk failed user=%s room=%s status=%s",
                username, talk_ref, status,
            )
            return False
        except Exception as e:
            logger.warning(
                "read push to Talk failed user=%s room=%s: %s: %s",
                username, talk_ref, type(e).__name__, e,
            )
            return False
        finally:
            await client.aclose()
    return False


# Talk→web read-state pull throttle: user -> monotonic timestamp of the last
# pull. Process-local by design (a web restart just pulls once immediately).
_talk_read_pull_state: dict[str, float] = {}

# Users already warned that their Nextcloud connection is not usable, so the
# degraded-consumer warnings below are one per user per healthy period rather
# than one per send. Cleared the moment a live token is obtained, which is what
# makes the next loss loud again. Process-local, like the pull throttle above.
_token_degraded_logged: set[str] = set()


def _note_token_healthy(username: str) -> None:
    _token_degraded_logged.discard(username)


def _note_token_degraded(username: str, room_token: str, what: str) -> None:
    """Warn once that a consumer is running degraded for want of a token.

    Once, not per occurrence. `get_access_token` returns None identically for a
    credential that just died and for a user who has never connected, and the
    row is deleted on loss so nothing downstream can tell the two apart — so an
    unconditional warning here is a line per web send, forever, for every user
    on a deployment that enabled the feature after they last logged in. The
    issue asks for the first bail after a healthy period, which is what the
    paired `_note_token_healthy` makes this (ISSUE-333, item 4).

    The notification is the surface that actually reaches the user; this is for
    whoever is reading the log.
    """
    if username in _token_degraded_logged:
        return
    _token_degraded_logged.add(username)
    logger.warning(
        "%s degraded user=%s room=%s: no live Nextcloud token — either the "
        "connection was lost or it was never established",
        what, username, room_token,
    )


async def _pull_talk_read_state(username: str) -> None:
    """Talk→web read sync, piggybacked on the web rooms poll (at most one NC
    conversation-list fetch per user per `talk_read_sync_interval`).

    For each web-visible room bound to a Talk conversation the user has fully
    read (`unreadMessages == 0` under their own bearer token), advance their
    web cursor — but only up to the newest canonical message that actually
    exists in Talk (`room_max_talk_synced_message_id`), so Talk read-state
    can't swallow web-only system messages the user never saw there."""
    try:
        from istota import db
        from istota.webui import tokens as web_tokens

        if not _config or not web_tokens.feature_enabled(_config):
            return
        interval = _config.web.chat.talk_read_sync_interval
        if interval <= 0:
            return
        now = time.monotonic()
        last = _talk_read_pull_state.get(username)
        if last is not None and now - last < interval:
            return
        # Stamp before the fetch so a failing NC isn't hammered every poll.
        _talk_read_pull_state[username] = now

        access = await asyncio.to_thread(
            web_tokens.get_access_token, _config.db_path, _config, username,
        )
        if not access:
            return
        from istota.nextcloud.talk import TalkClient

        client = TalkClient(_config, bearer_token=access, timeout=5)
        try:
            conversations = await client.list_conversations()
        finally:
            await client.aclose()
        fully_read = {
            c.get("token")
            for c in conversations
            if c.get("token") and c.get("unreadMessages") == 0
        }
        if not fully_read:
            return

        def _advance() -> int:
            advanced = 0
            with db.get_db(_config.db_path) as conn:
                for room in db.list_member_rooms(conn, username):
                    bindings = db.list_room_bindings(conn, room.token)
                    talk_ref = next(
                        (b.surface_ref for b in bindings if b.surface == "talk"),
                        None,
                    )
                    if not talk_ref or talk_ref not in fully_read:
                        continue
                    cap = db.room_max_talk_synced_message_id(conn, room.token)
                    if cap <= 0:
                        continue  # nothing Talk-synced yet (pre-deploy rows)
                    current = db.get_room_read_state(
                        conn, room.token, "web", username,
                    )
                    if cap > current:
                        db.set_room_read_state(
                            conn, room.token, "web", cap, username,
                        )
                        advanced += 1
            return advanced

        advanced = await asyncio.to_thread(_advance)
        if advanced:
            logger.debug(
                "talk read pull user=%s advanced %d room cursor(s)",
                username, advanced,
            )
    except Exception as e:  # noqa: BLE001 — the rooms poll must never fail
        logger.warning("talk read pull failed user=%s: %s", username, e)


async def _post_as_user(
    access: str, talk_ref: str, text: str, message_id: int, username: str,
    reply_to_talk_id: int | None = None,
) -> int | None:
    """One post-as-user attempt against the bound Talk room, with a single
    forced-refresh retry on 401 (clock skew / early revocation on a
    supposedly-live token). Returns the posted Talk message id, or None.

    `reply_to_talk_id` makes the mirrored turn a real Talk reply. It is None
    whenever the cited parent was never mirrored into Talk — a web-only turn,
    or one predating the mirror — and the post then degrades to a plain one
    rather than being withheld: the message still belongs in the room.
    """
    from istota.webui import tokens as web_tokens
    from istota.nextcloud.talk import TalkClient
    from istota.transport import WEBMIRROR_REF_PREFIX

    reference_id = f"{WEBMIRROR_REF_PREFIX}{message_id}"
    for attempt in (0, 1):
        client = TalkClient(_config, bearer_token=access, timeout=5)
        try:
            data = await client.send_message(
                talk_ref, text, reply_to=reply_to_talk_id,
                reference_id=reference_id,
            )
            posted = data.get("id")
            return int(posted) if posted else None
        except OcsError as e:
            # Best-effort mirror: the post cleared `raise_for_status`, so it
            # may well be in the room and only the answer is unreadable. Answer
            # None as this always has, but say why instead of letting an
            # unrecognised body look like a post with no id. Not retried: a
            # re-post would double a message the user can already see.
            logger.warning(
                "post-as-user Talk post got a 2xx it could not read, so its "
                "id is unknown and it may be in the room user=%s room=%s: %s",
                username, talk_ref, e,
            )
            return None
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else 0
            if attempt == 0 and status == 401:
                access = await asyncio.to_thread(
                    lambda: web_tokens.get_access_token(
                        _config.db_path, _config, username, force_refresh=True,
                    ),
                )
                if access:
                    continue
            logger.warning(
                "post-as-user Talk post failed user=%s room=%s status=%s",
                username, talk_ref, status,
            )
            return None
        except Exception as e:
            # The type, not just the message: an httpx timeout stringifies to
            # the empty string, so every one of these read as a bare trailing
            # colon and an operator could not tell a timeout from a transport
            # error — which is what made ISSUE-287 unreadable from the log.
            logger.warning(
                "post-as-user Talk post failed user=%s room=%s: %s: %s",
                username, talk_ref, type(e).__name__, e,
            )
            return None
        finally:
            await client.aclose()
    return None


async def _mirror_web_turn_as_user(
    username: str, room_token: str, text: str, task_id: int | None,
    reply_to_msg_id: int | None = None,
    *,
    message_id: int | None = None,
) -> None:
    """Post a just-ingested web user turn into the room's bound Talk
    conversation *as the user*, at send time — so the message appears in Talk
    instantly, authored by the user, instead of as the bot's attributed repost
    at task completion.

    On success the posted Talk message id is stamped onto the canonical user
    row (`set_message_external_id`): that stamp is both the echo-check ledger
    entry and the scheduler's repost-suppression signal. On any failure —
    feature off, no binding, no live token, post error — nothing is stamped
    and the scheduler's legacy attributed repost covers the mirror leg exactly
    as before. Never raises into the request path.

    The stamp taken here is best-effort, and deliberately so: the 5 s timeout
    on `_post_as_user` exists to keep this out of the user's send latency, and
    it fires on posts Nextcloud has already stored, leaving a message in the
    room that nothing here knows about (ISSUE-287). The poller's echo skip
    (`transport/talk/inbound.py`) reconciles those from the message itself, so
    a stamp missing here is usually repaired within a poll interval rather
    than standing.

    A turn the speech gate recorded without answering has no task, so the
    caller names its row by ``message_id`` instead. There is no scheduler
    repost behind that path: if this post fails, the turn stays web-only.

    Two processes therefore write this one ledger entry, and what keeps them
    off each other is not symmetric: the `_lookup` early return above skips
    the post entirely when a stamp already exists, so this path re-stamps only
    a row it believes unstamped, while the poller refuses outright to
    overwrite. Neither ordering is guaranteed against the scheduler's
    suppression read, which happens once at delivery time — a task that
    finishes before the poller's batch commits still draws the attributed
    repost. The reconciliation narrows that window (the echo lands in ~1 poll
    interval against a 5 s timeout on a task that usually runs for minutes);
    it does not close it.
    """
    from istota import db
    from istota.webui import tokens as web_tokens
    from istota.transport.routing import plan_user_turn_mirrors

    if not _config or not web_tokens.feature_enabled(_config):
        return

    def _lookup() -> tuple[str | None, int | None, int | None]:
        with db.get_db(_config.db_path) as conn:
            mirrors = plan_user_turn_mirrors(conn, _config, room_token, "web")
            talk_ref = next(
                (m.surface_ref for m in mirrors
                 if m.surface == "talk" and m.mode == "as_user"), None,
            )
            if talk_ref is None:
                return None, None, None
            # A retry carrying the same `client_msg_id` resolves to the turn
            # the first attempt created, and that attempt already mirrored it.
            # The stamp is the record of that, so it is also the guard: without
            # it a client-side timeout would put the message in Talk twice.
            if message_id is not None:
                row = conn.execute(
                    "SELECT id FROM messages WHERE id = ? AND room_token = ? "
                    "AND role = 'user'",
                    (message_id, room_token),
                ).fetchone()
                if row is not None and db.get_message_external_id(
                    conn, message_id, "talk",
                ) is not None:
                    return None, None, None
            else:
                if db.user_turn_has_external_id(conn, task_id, "talk"):
                    return None, None, None
                row = conn.execute(
                    "SELECT id FROM messages WHERE room_token = ? AND task_id = ? "
                    "AND role = 'user' LIMIT 1",
                    (room_token, task_id),
                ).fetchone()
            # The cited parent's own Talk id, when it has one. A parent that
            # never reached Talk (web-only, or predating the mirror) leaves
            # this None and the post degrades to a plain one.
            parent_talk_id = None
            if reply_to_msg_id is not None:
                raw = db.get_message_external_id(conn, reply_to_msg_id, "talk")
                if raw is not None:
                    try:
                        parent_talk_id = int(raw)
                    except ValueError:
                        parent_talk_id = None
            return talk_ref, (int(row["id"]) if row else None), parent_talk_id

    try:
        talk_ref, row_id, parent_talk_id = await asyncio.to_thread(_lookup)
        if not talk_ref or row_id is None:
            return  # web-only room (or turn not stored) — nothing to mirror

        access = await asyncio.to_thread(
            web_tokens.get_access_token, _config.db_path, _config, username,
        )
        if not access:
            # WARNING, not the DEBUG this used to be. This is the degraded
            # state: the turn will be reposted by the bot under the bot's name
            # instead of appearing as the user, which misrepresents authorship
            # in the shared Talk history. It reached the log at a level nobody
            # runs at, which is half of why the credential could be dead for
            # weeks unnoticed (ISSUE-333, item 4).
            _note_token_degraded(username, room_token, "post-as-user mirror")
            return

        _note_token_healthy(username)
        posted_id = await _post_as_user(
            access, talk_ref, text, row_id, username,
            reply_to_talk_id=parent_talk_id,
        )
        if posted_id is None:
            return

        def _stamp():
            with db.get_db(_config.db_path) as conn:
                db.set_message_external_id(
                    conn, row_id, "talk", str(posted_id),
                )

        await asyncio.to_thread(_stamp)
    except Exception as e:  # noqa: BLE001 — never fail the send request
        logger.warning(
            "post-as-user mirror failed user=%s room=%s: %s: %s",
            username, room_token, type(e).__name__, e,
        )


@api_router.get("/chat/config")
async def chat_config(user: dict = Depends(_require_api_auth)):
    """Client-facing chat knobs, plus the caller's own display/policy settings.

    `user_id` is the authenticated username, and it is here rather than left to
    `GET /me` because of when the client needs it. The chat store's send queue
    (ISSUE-238) is persisted per room in `localStorage` under a key carrying the
    user — a shared Talk room has one token across every member, so on a browser
    profile two people take turns using, a bare token would restore one person's
    unsent message into the other's transcript. That restore happens in the
    store's `init()`, which awaits this endpoint before anything else, so an id
    fetched separately would arrive after the point it is needed.

    `outbound_approval` is the **raw** user value, where `""` means "follow the
    operator", because that is what a settings pane has to edit — resolving it
    away would make the pane unable to distinguish "unset" from a deliberate
    choice that happens to match the floor, and a later change to the floor
    would then not reach the user. `outbound_approval_effective` is the resolved
    answer for anything that renders rather than edits, and
    `outbound_approval_floor` is what the user may not go below.

    `outbound_approval_valid` says whether the raw value is one the code
    recognizes. A hand-edited DB row can hold anything, and `effective_policy`
    treats an unknown value as unset — so publishing the raw string beside a
    resolved one that ignores it would have the pane render a live selection
    nobody made. The value still goes out rather than being normalized away,
    because hiding it would leave the user unable to see what is actually
    stored; the flag is what tells the pane to show it as unrecognized.

    `external_turn_display` and `chat_read_on_view` are read **live from
    `user_profiles`**, not off the `_config.users` snapshot the rest of this
    handler uses. That snapshot
    follows `user_profiles` through `refresh_user_profiles_if_changed`, which
    `_require_api_auth` runs at most once a second, so it can be up to a second
    behind a save; the live read keeps the transcript in step with the settings
    pane's own read. `outbound_approval` below reads the snapshot and can lag by
    the same second.
    """
    from istota import user_profiles  # noqa: PLC0415
    from istota.mail.outbound_policy import VALID_POLICIES, effective_policy  # noqa: PLC0415

    chat = _config.web.chat
    username = user["username"]
    user_config = _config.users.get(username)
    raw_approval = (getattr(user_config, "outbound_approval", "") or "").strip()
    profile = user_profiles.get_profile(_config.db_path, username)
    return {
        "user_id": username,
        "max_prompt_chars": chat.max_prompt_chars,
        "max_attachment_mb": chat.max_attachment_mb,
        "attachment_extensions": chat.attachment_extensions,
        "client_poll_interval_ms": chat.client_poll_interval_ms,
        "external_turn_display": (
            getattr(profile, "external_turn_display", "") or "collapsed"
        ),
        "chat_read_on_view": bool(getattr(profile, "chat_read_on_view", True)),
        "outbound_approval": raw_approval,
        "outbound_approval_valid": (
            raw_approval == "" or raw_approval in VALID_POLICIES
        ),
        "outbound_approval_effective": effective_policy(_config, username),
        "outbound_approval_floor": _config.email.outbound_approval_floor,
    }


def _model_catalogue(username: str, brain_config, provider: str | None) -> dict:
    """What a model picker offers this viewer on ``brain_config``'s brain and
    ``provider``: the aliases, the models, and what no model of its own runs (None
    when the backend picks). One source for the room picker and the job form, so the
    two cannot disagree. Each half degrades on its own, and never raises.
    """
    from istota.brain._resolve import effective_provider

    aliases: list[dict] = []
    default_model: str | None = None
    try:
        model_brain = make_brain(brain_config)
        bind = getattr(model_brain, "bound_to", None)
        if callable(bind):
            model_brain = bind(effective_provider(_config, brain_config.kind, provider))
        aliases = [
            {
                "alias": alias, "target": model, "effort": effort,
                "efforts": _alias_efforts(brain_config, alias),
            }
            for alias, model, effort in model_brain.list_aliases()
        ]
        default_model = model_brain.effective_default_model() or None
    except Exception as e:  # noqa: BLE001 — aliases degrade independently
        logger.warning("model_catalogue: model aliases unavailable: %s", e)
    models: list[dict] = []
    try:
        models = _chat_model_choices(brain_config, username, provider)
    except Exception as e:  # noqa: BLE001 — the model list degrades independently
        logger.warning("model_catalogue: model list unavailable: %s", e)
    return {"model_aliases": aliases, "models": models, "default_model": default_model}


@api_router.get("/settings/jobs/model-choices")
async def settings_job_model_choices(
    brain: str | None = None,
    provider: str | None = None,
    user: dict = Depends(_require_api_auth),
):
    """The model picker's choices for a job, on the `scheduled` lane: the one
    `cron_loader._validate_model` judges a job's model on and the job runs on.
    `/chat/commands` answers for the web lane and a room, which can differ under
    `[brain.source_type_overrides]`.

    A brain or provider from a non-admin is ignored, since writing either is
    admin-only, and `resolve_brain_kind` ignores a brain off the allowlist.
    """
    from istota.brain import resolve_brain_kind

    username = user["username"]
    is_admin = _config.is_admin(username)
    brain_config = resolve_brain_kind(
        "scheduled", _config.brain, override=(brain or None) if is_admin else None,
    )
    await asyncio.to_thread(_install_model_caches)
    catalogue = await asyncio.to_thread(
        _model_catalogue, username, brain_config, (provider or None) if is_admin else None,
    )
    return JSONResponse(
        {**catalogue, "providers": _native_provider_choices(username, brain_config)},
        headers=_NO_STORE,
    )


@api_router.get("/chat/commands")
async def chat_commands(
    room_id: int | None = None,
    brain: str | None = None,
    user: dict = Depends(_require_api_auth),
):
    """Command, command-alias, model-alias and brain catalogue for the client.

    Derived at request time from the in-memory command registry, the hidden
    command-alias table and a brain's alias table — no storage. Model aliases
    degrade to an empty list if the brain can't resolve them, so the primary
    (command) feature still works. Command aliases come from a module constant
    and cannot fail independently.

    **`brain` scopes `model_aliases` to a kind the caller is considering**,
    which `room_id` cannot express — the room still holds its old brain until
    the save lands. It is what lets the settings modal offer the incoming
    brain's models so a brain and a model can be chosen in one save
    (ISSUE-417). Admin-only and allowlist-bounded, matching who may write the
    pin; anything else falls back to the room's brain rather than failing.

    **`room_id` scopes `model_aliases` to that room's own brain** (D5 Rule 2:
    every surface that *offers* a model name lists the aliases of the brain that
    would have to run it). Without it the answer is the deployment default,
    which is what the composer's `!command` autocomplete wants and what every
    caller got before rooms could pin a brain. An unknown or unowned room falls
    back to the deployment default rather than 404ing: this endpoint's primary
    product is the command list, and a bad room id must not take that with it.
    A *malformed* one is a different matter and is FastAPI's 422 as usual —
    the fallback is about a room this user cannot see, not about a client
    sending something that is not an integer.

    **`models` is the viewer's pickable set** on that same brain
    (`_chat_model_choices`: the whole catalogue for an admin, marked
    `enabled`, the enabled set for anyone else), each with the effort levels
    its model takes. With `room_id`, `room_model` says what the picker should
    make of the room's stored model (`_room_model_status`). The discovery
    caches are re-read first when the daemon has rewritten one.

    The three brain fields are `_brain_catalogue`'s, published to admins only,
    which is what lets the settings modal decide by emptiness alone. Writing
    the pin is admin-gated (D8), so kinds a non-admin cannot select are not
    information they need, and a client that had to combine "is the list
    empty" with "am I an admin" is one place for the two to disagree.
    """
    from istota import commands

    cmds = [
        {"name": name, "help": help_text}
        for name, (_handler, help_text) in sorted(commands.COMMANDS.items())
    ]
    # The hidden alias table, published separately from `commands` and never
    # merged into it (ISSUE-350). `dispatch` resolves an alias one line before
    # it checks `COMMANDS`, so a client that only sees `commands` cannot tell
    # that `!inject` is a command at all — on web chat that meant a mid-turn
    # `!inject` was queued as an ordinary message and reached `cmd_steer` a
    # turn late, with the room idle and the steer refused. Separate rather than
    # folded in because `commands` is what feeds `!help` and the composer
    # autocomplete, which is exactly what these names are kept out of.
    # `target` has no client reader today — routing needs the alias name alone.
    # It is published because the pair is what makes the entry self-describing
    # (a later "short for `!steer`" affordance needs it) and because a table of
    # bare names would invite a client to guess the mapping.
    cmd_aliases = [
        {"alias": alias, "target": target}
        for alias, target in sorted(commands._COMMAND_ALIASES.items())
    ]
    brain_config = _config.brain
    room_token: str | None = None
    room_provider: str | None = None
    if room_id is not None:
        room = await asyncio.to_thread(_chat_owned_room, user["username"], room_id)
        if room is not None:
            room_token = room.token
            brain_config = await asyncio.to_thread(
                _brain_for_room_token, room.token, "web",
            )
            room_provider = await asyncio.to_thread(_room_stored_provider, room.token)
    # `brain` scopes the aliases to a kind the caller is *considering*, which
    # `room_id` cannot express: the room still holds its old brain until the
    # save lands, so the settings modal asks for the pending selection's models
    # and can offer a model and a brain in one save (ISSUE-417).
    #
    # Bounded by the same allowlist the picker itself is bounded by, and by the
    # same admin gate `selectable_brains` carries — a non-admin cannot pin a
    # brain, so they have no pending selection to ask about. An unlisted or
    # unknown value falls back to the room's own brain rather than 400ing: this
    # endpoint's primary product is the command list, and a stale client must
    # not lose it over a query parameter.
    if brain:
        from istota.brain import room_selectable_kinds

        if _config.is_admin(user["username"]) and brain in room_selectable_kinds(
            _config.brain
        ):
            brain_config = _dc_replace(_config.brain, kind=brain)
        else:
            logger.debug("chat_commands: ignoring brain=%r", brain)
    await asyncio.to_thread(_install_model_caches)
    catalogue = await asyncio.to_thread(
        _model_catalogue, user["username"], brain_config, room_provider,
    )
    payload = {
        "commands": cmds,
        "command_aliases": cmd_aliases,
        **catalogue,
        # A native room's provider (D22): the stored value (null is native's
        # default) and, for an admin, the providers it may be moved to.
        "room_provider": room_provider,
        "providers": _native_provider_choices(user["username"], brain_config),
        **_brain_catalogue(user["username"]),
    }
    # Only for a room the caller asked about: the picker shows a pin the
    # viewer's list does not hold as an admin's pin or as gone.
    if room_token is not None:
        stored = await asyncio.to_thread(_room_stored_model, room_token)
        if stored:
            payload["room_model"] = await asyncio.to_thread(
                _room_model_status, brain_config, stored, user["username"], room_provider,
            )
    return payload


def _brain_catalogue(username: str) -> dict:
    """Everything the room-settings brain control needs, or nothing at all.

    Three fields rather than one, because D5 Rule 1 asks a question the
    picker's own options cannot answer. The modal decides whether a pending
    change crosses a model namespace, and neither brain it compares is
    necessarily on the menu: the *outgoing* one is whatever the room runs now,
    which is the deployment's inherited brain when the room pins none, or a
    kind the operator has since dropped from the allowlist. Answering "unknown"
    for either over-locks the model select and drops a model edit the server
    would have kept — the client disagreeing with
    `commands._clear_pin_across_namespaces` about its own rule, which is worse
    than not predicting it at all.

    So `brain_namespaces` covers every **known** kind rather than only the
    offered ones, and `inherited_brain` names what a room with no pin runs on
    the web surface. That is `resolve_brain_kind("web", …)` with no override —
    the same call `brain_for_room` makes for an unpinned room, so the lane rule
    in `[brain.source_type_overrides]` is included, exactly as the clearing
    rule sees it. `selectable_brains` keeps its own `model_namespace` because
    an option carrying its namespace is what the picker was specified to
    publish.

    **Known, not buildable, and the two are answered separately** (ISSUE-417).
    A namespace is a property of the *kind* — a class attribute — not of this
    host's ability to construct the brain, so a kind whose construction fails
    still has one, and `commands._clear_pin_across_namespaces` now answers the
    same way, which is what keeps client and server agreeing. Do not restore a
    buildability filter here: it would send `brain_namespaces: {}` on a host
    with a broken nested block, the modal would read every namespace as unknown,
    and it would then clear model pins the server would have kept — the exact
    disagreement the paragraph above exists to prevent. Buildability is asked
    only for `selectable_brains`, where offering an unbuildable kind gives the
    user a room that fails every turn.

    Admin-only in its entirety, and every field empty for a non-admin: writing
    the pin is admin-gated (D8), so the modal decides by emptiness alone rather
    than combining two conditions that could disagree.

    Never raises. The two halves degrade independently: a kind that fails to
    build is dropped from `selectable_brains`, while `brain_namespaces` and
    `inherited_brain` survive it. Only an error reaching the outer guard
    degrades the whole payload to the empty shape, which renders no control —
    the answer this endpoint gave before the fields existed.
    """
    empty: dict = {
        "selectable_brains": [],
        "brain_namespaces": {},
        "inherited_brain": None,
    }
    try:
        if not _config.is_admin(username):
            return empty
        from istota.brain import (
            BRAIN_KIND_LABELS,
            KNOWN_BRAIN_KINDS,
            model_namespace_for_kind,
            resolve_brain_kind,
            room_selectable_kinds,
        )

        # Two different questions, and collapsing them is what made a pure one
        # expensive (ISSUE-417). **What namespace does this kind read in** is a
        # class attribute, answered by a lookup: `brain_namespaces` has to cover
        # every buildable kind — including the one a room is being moved *away*
        # from, which need not be on the menu — and answering it by construction
        # ran `make_brain` once per known kind on every catalogue fetch, every
        # time a room-settings modal opened.
        namespaces = {
            kind: ns
            for kind in sorted(KNOWN_BRAIN_KINDS)
            if (ns := model_namespace_for_kind(kind)) is not None
        }

        # **Can this deployment build this kind** is the separate question, and
        # only the picker asks it: a name the operator listed can still fail to
        # construct, and offering it gives the user a room that fails every
        # turn. It costs a construction, so it is scoped to the allowlist rather
        # than to every known kind — that list is empty by default, so the
        # ordinary deployment now builds nothing here at all.
        def _buildable(kind: str) -> bool:
            try:
                make_brain(_dc_replace(_config.brain, kind=kind))
                return True
            except Exception:  # noqa: BLE001 — one bad kind is not the whole list
                logger.warning(
                    "chat_commands: brain %r could not be built", kind, exc_info=True,
                )
                return False

        selectable = [
            {
                "kind": kind,
                "label": BRAIN_KIND_LABELS.get(kind, kind),
                "model_namespace": namespaces[kind],
            }
            for kind in sorted(room_selectable_kinds(_config.brain))
            if kind in namespaces and _buildable(kind)
        ]
        inherited_kind = resolve_brain_kind("web", _config.brain).kind
        inherited = None
        if inherited_kind in namespaces:
            inherited = {
                "kind": inherited_kind,
                "label": BRAIN_KIND_LABELS.get(inherited_kind, inherited_kind),
                "model_namespace": namespaces[inherited_kind],
            }
        return {
            "selectable_brains": selectable,
            "brain_namespaces": namespaces,
            "inherited_brain": inherited,
        }
    except Exception:  # noqa: BLE001 — the command list must survive this
        logger.warning("chat_commands: brain catalogue unavailable", exc_info=True)
        return empty


@api_router.get("/chat/rooms")
async def chat_list_rooms(user: dict = Depends(_require_api_auth)):
    # Talk→web read sync rides the rooms poll (throttled server-side), and
    # runs BEFORE the listing so freshly-cleared badges show in this payload.
    await _pull_talk_read_state(user["username"])
    rooms = await asyncio.to_thread(_chat_list_rooms, user["username"])
    return {"rooms": rooms}


@api_router.post("/chat/rooms")
async def chat_create_room(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    data = await request.json()
    name = (data.get("name") or "").strip()
    if not name:
        return JSONResponse({"error": "name required"}, status_code=400)
    if len(name) > 80:
        name = name[:80]
    # A strict bool, since `bool("no")` is True and this cannot be undone.
    incognito = data.get("incognito", False)
    if not isinstance(incognito, bool):
        return JSONResponse({"error": "invalid incognito"}, status_code=400)
    room = await asyncio.to_thread(
        _chat_create_room, user["username"], name, incognito=incognito,
    )
    return room


@api_router.patch("/chat/rooms/{room_id}")
async def chat_update_room(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    data = await request.json()
    if "incognito" in data:
        return JSONResponse(
            {"error": "whether a room is incognito is set when it is created and cannot change"},
            status_code=400,
        )
    name = data.get("name")
    archived = data.get("archived")
    if name is not None:
        name = str(name).strip()[:80] or None
    if archived is not None:
        archived = bool(archived)
    effort = _UNSET
    if "effort" in data:
        from istota.commands import _EFFORT_LEVELS
        effort = str(data["effort"] or "").strip().lower() or None
        if effort is not None and effort not in _EFFORT_LEVELS:
            return JSONResponse({"error": "invalid effort"}, status_code=400)
    # Per-user sidebar tint. Same key-presence contract as `effort` — absent
    # leaves it alone, "" / null clears it, a name sets it — and the same
    # membership check, because the palette is a fixed set of names rather than
    # a colour (ISSUE-433). This route is the only thing between the request
    # body and the column, so it is where a free-form hex is refused: the
    # design linter's `raw-color` rule scans source text and cannot see a value
    # arriving from the database, and one user-picked value cannot read on both
    # `--surface-raised` #222 and #e8e8ea. No admin gate, unlike `brain`: this
    # writes the caller's own handle, which is what `room.user_id != username`
    # in `_chat_update_room` already checks, and it changes nothing another
    # member of a shared room can see.
    push_notifications = _UNSET
    if "push_notifications" in data:
        from istota.push.preferences import ROOM_MODES
        push_notifications = data["push_notifications"]
        if push_notifications not in ROOM_MODES:
            return JSONResponse({"error": "invalid push_notifications"}, status_code=400)
    color = _UNSET
    if "color" in data:
        from istota.rooms.colors import is_room_color
        color = str(data["color"] or "").strip().lower() or None
        if color is not None and not is_room_color(color):
            return JSONResponse({"error": "unknown color"}, status_code=400)
    # Show a hidden email thread room in the main list. Per user like `color`;
    # `_chat_update_room` refuses it on a room that is not an email thread.
    # A strict bool, since `bool("no")` is True.
    listed = _UNSET
    if "listed" in data:
        if not isinstance(data["listed"], bool):
            return JSONResponse({"error": "invalid listed"}, status_code=400)
        listed = data["listed"]
    # How a guest's turn is answered (multiplayer D11). Host only, which
    # `_chat_update_room` checks with the rule `!room guests` uses.
    guest_reply = _UNSET
    if "guest_reply" in data:
        from istota.rooms.policy import GUEST_REPLY_VALUES
        guest_reply = str(data["guest_reply"] or "").strip().lower()
        if guest_reply not in GUEST_REPLY_VALUES:
            return JSONResponse({"error": "invalid guest_reply"}, status_code=400)
    # When the bot answers an unaddressed turn here (ISSUE-640). Host only, and
    # refused on an email thread room; "" or null means `default`.
    speech_mode = _UNSET
    if "speech_mode" in data:
        from istota.rooms.policy import DEFAULT_SPEECH_MODE, SPEECH_MODE_VALUES
        speech_mode = (
            str(data["speech_mode"] or "").strip().lower() or DEFAULT_SPEECH_MODE
        )
        if speech_mode not in SPEECH_MODE_VALUES:
            return JSONResponse({"error": "invalid speech_mode"}, status_code=400)
    # How wide the classifier reads "for the bot" here (ISSUE-654). Same rule
    # and the same "" / null means `default`.
    disposition = _UNSET
    if "disposition" in data:
        from istota.rooms.policy import DEFAULT_DISPOSITION, DISPOSITION_VALUES
        disposition = (
            str(data["disposition"] or "").strip().lower() or DEFAULT_DISPOSITION
        )
        if disposition not in DISPOSITION_VALUES:
            return JSONResponse({"error": "invalid disposition"}, status_code=400)
    # Per-room brain pin. Same key-presence contract as `model` — absent leaves
    # it alone, "" / null clears it, a string sets it — and the same three
    # answers `!brain` gives, in the same order and for the same reasons.
    #
    # The gate is `config.is_admin`, matching `cmd_brain`: brain choice selects
    # an isolation posture (the CLI brains run the agent inside bubblewrap,
    # `native` runs it in the daemon process), so the least-trusted user does
    # not get to pick the weakest enforcement of the policy that constrains
    # them (D8). It is keyed on the *presence* of the key, not on its value, so
    # clearing is gated too — a non-admin has no business writing the column in
    # either direction. `_chat_update_room`'s `room.user_id != username` check
    # is ownership of the per-user handle, which every member of a shared room
    # has, and is not this.
    brain = _UNSET
    if "brain" in data:
        if not _config.is_admin(user["username"]):
            return JSONResponse(
                {"error": "only an admin can change this room's brain"},
                status_code=403,
            )
        brain = str(data["brain"] or "").strip().lower() or None
        # The allowlist bounds *setting*, never clearing. Emptying
        # `[brain] room_selectable` is the documented way to switch the feature
        # off, and it is exactly how a room ends up holding a pin nothing will
        # honour — so gating the clear behind the same check would strand that
        # pin for good. `cmd_brain` checks `default` ahead of the allowlist for
        # this reason; this is the same order.
        if brain is not None:
            from istota.brain import room_selectable_kinds
            if brain not in room_selectable_kinds(_config.brain):
                return JSONResponse({"error": "brain not selectable"}, status_code=400)
    # The room's provider (model-catalogue D22): which of `[brain.native]
    # providers` a native room runs on. Admin-only like `brain`, keyed on the
    # key's presence, because the provider decides which key is billed;
    # "" / null is native's default.
    provider = _UNSET
    if "provider" in data:
        if not _config.is_admin(user["username"]):
            return JSONResponse(
                {"error": "only an admin can change this room's provider"},
                status_code=403,
            )
        from istota.brain._resolve import native_reach_ids, stored_provider

        wanted = str(data["provider"] or "").strip() or None
        if wanted is not None and wanted not in native_reach_ids(_config):
            return JSONResponse({"error": "provider not selectable"}, status_code=400)
        target_room = await asyncio.to_thread(_chat_owned_room, user["username"], room_id)
        if target_room is None:
            return JSONResponse({"error": "room not found"}, status_code=404)
        if brain is not _UNSET:
            from istota.brain import resolve_brain_kind
            provider_kind = (brain or resolve_brain_kind("web", _config.brain).kind)
        else:
            provider_kind = (await asyncio.to_thread(
                _brain_for_room_token, target_room.token, "web",
            )).kind
        if wanted is not None and provider_kind != "native":
            return JSONResponse(
                {"error": "only a native room has a provider"}, status_code=400,
            )
        provider = stored_provider(_config, provider_kind, wanted)
    # Per-room model/effort default (canonical model id + effort level). A key's
    # presence signals intent: absent → leave untouched, "" / null → clear.
    #
    # Parsed *after* `brain` and validated against the brain this request is
    # moving the room to, which is what lets the two be chosen together: the
    # settings modal offers the incoming brain's models, and `_chat_update_room`
    # applies the brain first so the pin is written into the namespace it was
    # picked from. Validated against the room's current brain when the body
    # names none, which is the ordinary edit and is unchanged.
    model = _UNSET
    if "model" in data:
        model = str(data["model"] or "").strip() or None
        if model is not None:
            room = await asyncio.to_thread(
                _chat_owned_room, user["username"], room_id,
            )
            if room is None:
                return JSONResponse({"error": "room not found"}, status_code=404)
            if brain is not _UNSET:
                # `brain` here is the *incoming* pin — already bounded by
                # `room_selectable_kinds` above, so this resolves a kind the
                # operator allowed. `None` means the caller is clearing the pin,
                # so the room falls back to the brain it inherits, which is the
                # same call `_brain_for_room_token` makes for an unpinned room.
                from istota.brain import resolve_brain_kind
                model_brain = (
                    _dc_replace(_config.brain, kind=brain) if brain
                    else resolve_brain_kind("web", _config.brain)
                )
            else:
                model_brain = await asyncio.to_thread(
                    _brain_for_room_token, room.token, "web",
                )
            # A value the room already holds is not judged again: the settings
            # send back what they loaded, and an admin's pin outside a
            # member's set must not stop that member saving another field.
            current = await asyncio.to_thread(_room_stored_model, room.token)
            room_provider_now = (
                provider if provider is not _UNSET
                else await asyncio.to_thread(_room_stored_provider, room.token)
            )
            if model != current or provider is not _UNSET:
                # Judged against the lists the picker offered from, within
                # the provider this body leaves the room on (D22).
                await asyncio.to_thread(_install_model_caches)
                picked, refusal = _room_model_selection(
                    model_brain, model, is_admin=_config.is_admin(user["username"]),
                    provider=room_provider_now,
                )
                if refusal is not None:
                    return JSONResponse(refusal, status_code=422)
                model = picked.model
                if picked.provider_changed:
                    # An admin's `provider/id`: the two columns, split.
                    provider = picked.provider
    # A provider moved with no model the room could keep and no default model
    # of its own would leave the room nothing to run (D22).
    if provider is not _UNSET and (model is _UNSET or model is None):
        from istota.commands import provider_default_model
        from istota.brain._resolve import native_provider_id

        target_room = await asyncio.to_thread(_chat_owned_room, user["username"], room_id)
        keeps = False
        if model is _UNSET and target_room is not None:
            held = await asyncio.to_thread(_room_stored_model, target_room.token)
            if held:
                keeps = await asyncio.to_thread(
                    _keeps_model_within, target_room.token, held, provider,
                )
        if not keeps and not provider_default_model(_config, provider or native_provider_id(_config)):
            return JSONResponse(
                {
                    "error": "that provider has no default model; pick a model for the room too",
                    "code": "no_default_model", "candidates": [],
                },
                status_code=422,
            )
    try:
        updated = await asyncio.to_thread(
            _chat_update_room, user["username"], room_id, name, archived, model,
            effort, brain, color, guest_reply, listed, speech_mode, disposition, push_notifications,
            provider,
        )
    except _RoomSettingsRefused as refused:
        return JSONResponse({"error": str(refused)}, status_code=403)
    except _RoomNotListable as refused:
        return JSONResponse({"error": str(refused)}, status_code=400)
    if updated is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    # Propagate a rename to the bound Talk conversation, if any (best-effort).
    if name is not None and _config.nextcloud.url:
        talk_token = await asyncio.to_thread(
            _room_talk_binding, user["username"], room_id,
        )
        if talk_token:
            from istota.nextcloud.talk import TalkClient
            client = TalkClient(_config)
            try:
                await client.rename_conversation(talk_token, updated["name"])
            except Exception as e:  # best-effort; web rename already persisted
                logger.warning("rename propagate to Talk failed: %s", e)
            else:
                await asyncio.to_thread(
                    _record_talk_room_name, talk_token, updated["name"],
                )
            finally:
                await client.aclose()
    return updated


@api_router.post("/chat/rooms/{room_id}/promote")
async def chat_promote_room(
    room_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Create a real Nextcloud Talk conversation for a web-origin room and bind
    it, so the conversation is reachable from the Talk mobile clients too. Also
    the repair path for a room whose bound conversation was deleted (ISSUE-401).

    Answers `{status, room}` rather than a bare room, because the outcomes the
    client has to tell apart are not all errors: "already connected" and
    "couldn't check" both left the room untouched, and rendering either as the
    404 this used to return is what made a dead binding read as a button that
    does nothing.
    """
    status, room = await _chat_promote_to_talk(user["username"], room_id)
    if status in ("group_managed", "incognito"):
        return JSONResponse(room, status_code=409)
    if status == "refused":
        return JSONResponse(
            {"error": "only this room's host can open it in Talk"}, status_code=403,
        )
    if status == "not_found":
        return JSONResponse(
            {"error": "room not found or not eligible for promotion"},
            status_code=404,
        )
    if status == "failed":
        return JSONResponse(
            {"error": "Nextcloud created no conversation"}, status_code=502,
        )
    return {"status": status, "room": room}


@api_router.delete("/chat/rooms/{room_id}")
async def chat_delete_room(
    room_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    result = await asyncio.to_thread(
        _chat_delete_room, user["username"], room_id,
    )
    if result == "not_found":
        return JSONResponse({"error": "room not found"}, status_code=404)
    if result == "busy":
        return JSONResponse(
            {"error": "room has a task in progress"}, status_code=409,
        )
    if result == "group_managed":
        return JSONResponse(
            await asyncio.to_thread(_group_managed_refusal, user["username"], room_id),
            status_code=409,
        )
    return {"status": "ok"}


@api_router.get("/chat/users")
async def chat_users(user: dict = Depends(_require_api_auth)):
    return {"users": _chat_users_directory()}


@api_router.get("/chat/rooms/{room_id}/members")
async def chat_room_members(
    room_id: int,
    user: dict = Depends(_require_api_auth),
):
    result = await asyncio.to_thread(_chat_list_members, user["username"], room_id)
    if result is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    return result


@api_router.post("/chat/rooms/{room_id}/members")
async def chat_add_room_member(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    try:
        data = await request.json()
    except ValueError:
        data = None
    target = data.get("user_id") if isinstance(data, dict) else None
    # A real ``true``, not a truthy value: the flag is the member's statement
    # that they know the whole transcript is disclosed, and the endpoint, not
    # the dialog that sets it, is the boundary.
    if (
        not isinstance(target, str)
        or not target
        or data.get("acknowledge_history") is not True
    ):
        return JSONResponse(
            {"error": "user_id and acknowledge_history: true are required"},
            status_code=400,
        )
    status, payload = await asyncio.to_thread(
        _chat_add_member, user["username"], room_id, target,
    )
    return JSONResponse(payload, status_code=status)


@api_router.delete("/chat/rooms/{room_id}/members/{member_id}")
async def chat_remove_room_member(
    room_id: int,
    member_id: str,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    status, payload = await asyncio.to_thread(
        _chat_remove_member, user["username"], room_id, member_id,
    )
    if status == 204:
        return Response(status_code=204)
    return JSONResponse(payload, status_code=status)


@api_router.post("/chat/rooms/{room_id}/host")
async def chat_claim_room_host(
    room_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    status, payload = await asyncio.to_thread(
        _chat_claim_host, user["username"], room_id,
    )
    return JSONResponse(payload, status_code=status)


@api_router.get("/chat/rooms/{room_id}/group")
async def chat_room_group(
    room_id: int,
    user: dict = Depends(_require_api_auth),
):
    status, payload = await asyncio.to_thread(
        _chat_room_group, user["username"], room_id,
    )
    return JSONResponse(payload, status_code=status)


@api_router.put("/chat/rooms/{room_id}/group")
async def chat_put_room_group(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    try:
        data = await request.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or "group_id" not in data:
        return JSONResponse({"error": "group_id is required (null unlinks)"}, status_code=400)
    group_id = data["group_id"]
    if group_id is not None and not isinstance(group_id, str):
        return JSONResponse({"error": "group_id: a string or null"}, status_code=400)
    status, payload = await asyncio.to_thread(
        _chat_room_group, user["username"], room_id, group_id.strip() if group_id else None,
    )
    return JSONResponse(payload, status_code=status)


@api_router.get("/chat/rooms/{room_id}/memory")
async def chat_room_memory(
    room_id: int,
    user: dict = Depends(_require_api_auth),
):
    """The room's standing instructions, with room-scoped editor access."""
    result = await asyncio.to_thread(_chat_room_memory, user["username"], room_id)
    if result is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    return result


@api_router.put("/chat/rooms/{room_id}/memory")
async def chat_save_room_memory(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    content = data.get("content")
    if not isinstance(content, str):
        return JSONResponse({"error": "content required"}, status_code=400)
    # The revision the editor loaded. Required, not optional: a client that may
    # omit it can silently clobber, which is the whole failure this guards.
    revision = data.get("revision")
    if not isinstance(revision, str):
        return JSONResponse({"error": "revision required"}, status_code=400)
    if len(content.encode("utf-8")) > _CHANNEL_MEMORY_MAX_BYTES:
        return JSONResponse(
            {"error": "channel memory too large",
             "code": "too_large",
             "max_bytes": _CHANNEL_MEMORY_MAX_BYTES},
            status_code=413,
        )
    status, new_revision = await asyncio.to_thread(
        _chat_save_room_memory, user["username"], room_id, content, revision,
    )
    if status == "not_found":
        return JSONResponse({"error": "room not found"}, status_code=404)
    if status == "busy":
        return JSONResponse(
            {"error": "room has a task in progress", "code": "busy"},
            status_code=409,
        )
    if status == "conflict":
        return JSONResponse(
            {"error": "channel memory changed since it was loaded",
             "code": "conflict"},
            status_code=409,
        )
    if status == "locked":
        return JSONResponse(
            {"error": "channel memory is being written; try again",
             "code": "locked"},
            status_code=409,
        )
    if status != "ok":
        return JSONResponse(
            {"error": "could not write channel memory", "code": "failed"},
            status_code=500,
        )
    return {"status": "ok", "revision": new_revision}


@api_router.get("/chat/rooms/{room_id}/notes")
async def chat_room_notes(
    room_id: int,
    user: dict = Depends(_require_api_auth),
):
    """The caller's own notes about this room ("My notes", ISSUE-608): a file
    in their workspace, `config/rooms/<token>.md`, read into their own turns
    in the room and never by the room."""
    result = await asyncio.to_thread(_chat_room_notes, user["username"], room_id)
    if result is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    return result


@api_router.put("/chat/rooms/{room_id}/notes")
async def chat_save_room_notes(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(data, dict):
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    content = data.get("content")
    if not isinstance(content, str):
        return JSONResponse({"error": "content required"}, status_code=400)
    revision = data.get("revision")
    if not isinstance(revision, str):
        return JSONResponse({"error": "revision required"}, status_code=400)
    if len(content.encode("utf-8")) > NOTES_MAX_BYTES:
        return JSONResponse(
            {"error": "notes too large", "code": "too_large",
             "max_bytes": NOTES_MAX_BYTES},
            status_code=413,
        )
    status, new_revision = await asyncio.to_thread(
        _chat_save_room_notes, user["username"], room_id, content, revision,
    )
    if status == "not_found":
        return JSONResponse({"error": "room not found"}, status_code=404)
    if status == "conflict":
        return JSONResponse(
            {"error": "notes changed since they were loaded", "code": "conflict"},
            status_code=409,
        )
    if status == "locked":
        return JSONResponse(
            {"error": "notes are being written; try again", "code": "locked"},
            status_code=409,
        )
    if status != "ok":
        return JSONResponse(
            {"error": "could not write notes", "code": "failed"},
            status_code=500,
        )
    return {"status": "ok", "revision": new_revision}


@api_router.get("/chat/rooms/{room_id}/messages")
async def chat_room_messages(
    room_id: int,
    limit: int = 50,
    before_ts: str | None = None,
    before_id: int | None = None,
    until_ts: str | None = None,
    until_id: int | None = None,
    user: dict = Depends(_require_api_auth),
):
    room = await asyncio.to_thread(_chat_owned_room, user["username"], room_id)
    if room is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    # The keyset cursor is two params that must travel together: both present →
    # an older page, both absent → first load. One without the other is a client
    # bug, not a half-cursor we can guess at.
    if (before_ts is None) != (before_id is None):
        return JSONResponse(
            {"error": "before_ts and before_id must be supplied together"},
            status_code=400,
        )
    before = (before_ts, before_id) if before_ts is not None else None
    if (until_ts is None) != (until_id is None):
        return JSONResponse({"error": "until_ts and until_id must be supplied together"}, status_code=400)
    until = (until_ts, until_id) if until_ts is not None else None
    if until is not None and before is None:
        return JSONResponse({"error": "until requires a before cursor"}, status_code=400)
    limit = max(1, min(limit, 200))
    return await asyncio.to_thread(
        _chat_room_messages, user["username"], room.token, limit, before, until,
    )


@api_router.post("/chat/rooms/{room_id}/read")
async def chat_mark_room_read(
    room_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Mark a room read on the web surface — advances the per-user web read
    cursor to the room's newest message so the sidebar unread badge clears.
    When the cursor actually advanced, the read state is also pushed to a
    bound Talk conversation as the user (fire-and-forget, feature-gated)."""
    result = await asyncio.to_thread(
        _chat_mark_room_read, user["username"], room_id,
    )
    if result is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    if result["advanced"]:
        _fire_and_forget(
            _push_read_to_talk(user["username"], result["room_token"]),
        )
    return {"ok": True, "last_read_message_id": result["cursor"]}


def _chat_set_message_star(username: str, message_id: int, starred: bool) -> bool:
    """Star/unstar a message for ``username``. Returns False (→ 404) when the
    message doesn't exist or the user isn't a member of its room — the two are
    deliberately indistinguishable so the endpoint can't be used to probe which
    message ids exist in foreign rooms."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        token = db.get_message_room(conn, message_id)
        if token is None or not db.is_room_member(conn, token, username):
            return False
        db.set_message_starred(conn, message_id, username, starred)
    logger.debug(
        "message star user=%s msg_id=%s starred=%s", username, message_id, starred,
    )
    return True


_ACTIVE_TASK_STATUSES = ("pending", "locked", "running", "pending_confirmation")


def _message_owners(conn, message_ids) -> dict[int, str | None]:
    """The member each transcript row belongs to, None for a row that is nobody's.

    The author where one is recorded; a participant's user id where the row
    names a participant (a guest has none, and the task their turn ran as does
    not make it the host's); else the owner of the task the row belongs to,
    which is how the bot's answer is the asker's. A system notice with no task,
    and an answer whose task has been pruned, are nobody's.

    One query for many rows, because the transcript and the room stream mark
    every row a viewer may not delete, and the delete endpoint asks the same
    question of one row through this same function.
    """
    ids = [int(i) for i in message_ids]
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT m.id, CASE "
        "  WHEN m.author_user_id IS NOT NULL AND m.author_user_id != '' "
        "    THEN m.author_user_id "
        "  WHEN m.author_participant_id IS NOT NULL THEN p.user_id "
        "  ELSE t.user_id END AS owner "
        "FROM messages m "
        "LEFT JOIN room_participants p ON p.id = m.author_participant_id "
        "LEFT JOIN tasks t ON t.id = m.task_id "
        f"WHERE m.id IN ({placeholders})",
        ids,
    ).fetchall()
    return {int(r["id"]): r["owner"] for r in rows}


def _undeletable_message_ids(conn, username: str, rows) -> set[int]:
    """Of ``(msg_id, room_token)`` pairs, the rows ``username`` may not delete.

    The delete endpoint's rule, asked ahead of time so the client can withhold
    the control: in a room others read, a member deletes their own rows only.
    A private room marks nothing.
    """
    from istota import db

    by_room: dict[str, list[int]] = {}
    for msg_id, token in rows:
        if isinstance(msg_id, int) and token:
            by_room.setdefault(token, []).append(msg_id)
    out: set[int] = set()
    for token, ids in by_room.items():
        if not db.room_is_shared(conn, token):
            continue
        for msg_id, owner in _message_owners(conn, ids).items():
            if owner != username:
                out.add(msg_id)
    return out


def _chat_delete_message(username: str, message_id: int) -> str | dict:
    """Hard-delete one transcript row for ``username``.

    Returns ``"not_found"`` (unknown id, or the caller isn't a member of its
    room — deliberately indistinguishable, same as the star endpoint, so the
    route can't be used to probe foreign message ids), ``"forbidden"`` for
    another member's row in a shared room (see `_message_owners`), ``"busy"``
    when the turn's task is still in flight, or a dict describing what to
    propagate to Talk.

    The busy guard mirrors the room delete's: a running turn's assistant row is
    still being written, and deleting it would have the scheduler recreate it
    at completion — the delete would silently undo itself.

    The Talk mirror ids are read *here*, inside the same transaction, because
    after the delete the `external_ids` ledger no longer exists.
    """
    from istota import db
    with db.get_db(_config.db_path) as conn:
        token = db.get_message_room(conn, message_id)
        if token is None or not db.is_room_member(conn, token, username):
            return "not_found"
        row = conn.execute(
            "SELECT task_id FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        task_id = row["task_id"] if row else None
        # In a room others read, a member removes their own turns and the
        # answers to them, and nothing else: deleting another member's words
        # rewrites the record they share, and the host is no moderator.
        if row is not None and message_id in _undeletable_message_ids(
            conn, username, [(message_id, token)],
        ):
            return "forbidden"
        if task_id is not None:
            task = db.get_task(conn, int(task_id))
            if task is not None and task.status in _ACTIVE_TASK_STATUSES:
                return "busy"
        talk_message_id = db.get_message_external_ids(conn, message_id).get("talk")
        talk_ref = next(
            (b.surface_ref for b in db.list_room_bindings(conn, token)
             if b.surface == "talk"),
            None,
        )
        db.delete_message(conn, message_id, username)
    logger.info(
        "message delete user=%s msg_id=%s room=%s", username, message_id, token,
    )
    return {
        "room_token": token,
        "talk_ref": talk_ref,
        "talk_message_id": talk_message_id,
    }


async def _delete_from_talk(
    username: str, talk_ref: str, talk_message_id: str,
) -> None:
    """Best-effort removal of a deleted message's Talk counterpart.

    Which credential can do this depends on who Talk thinks wrote the message:
    a user turn mirrored by post-as-user is authored by the *user*, an
    assistant reply by the bot, and Talk lets only the author (or a moderator)
    delete. So both are tried — the user's own OAuth token first when the
    feature is on and a live token exists, then the bot account. A `403` from
    one is the ordinary "not yours" answer, not an error, which is why the
    fallback exists rather than a single hardcoded credential.

    Never raises into the request path: the web-side delete has already
    committed, and a Talk that is down or a message past Talk's own deletion
    window must not turn a successful delete into a failed one. The divergence
    it can leave (gone in web, still in Talk) is bounded and visible.

    **Both legs build their own client and close it** (ISSUE-407). The bot leg
    used to take the runtime's Talk-client singleton, which is bound to
    the persistent runtime loop — and this coroutine is scheduled on uvicorn's
    by `_fire_and_forget`. httpx binds a pool to whichever loop issues its first
    request, so in the web process the DELETE went out and the answer could
    never be read: every such call raised after the side effect, and the raise
    landed in `_attempt`'s bare `except`. These are one-off OCS calls from the
    web process rather than the scheduler's delivery path, so a short-lived
    client here is the same answer the promote and rename paths already give.
    """
    from istota.nextcloud.talk import TalkClient

    try:
        msg_id = int(talk_message_id)
    except (TypeError, ValueError):
        return

    # Where each leg ended up, kept apart because they mean opposite things to
    # whoever reads the log. A status Nextcloud answered with in the 4xx range
    # is an answer — not yours, too old, already gone — and says the delete did
    # not happen. A 5xx, no response at all, or an exception leaves its fate
    # open. Reporting both as "no credential could" is what kept ISSUE-407
    # invisible: the `RuntimeError` from a cross-loop call arrived *after* the
    # DELETE had been written to the socket.
    refused: list[str] = []
    errors: list[str] = []

    async def _attempt(client: "TalkClient", who: str) -> bool:
        try:
            await client.delete_message(talk_ref, msg_id)
            logger.debug(
                "talk delete ok as=%s room=%s msg=%s", who, talk_ref, msg_id,
            )
            return True
        except httpx.HTTPStatusError as e:
            status = e.response.status_code if e.response is not None else 0
            logger.debug(
                "talk delete refused as=%s room=%s msg=%s status=%s",
                who, talk_ref, msg_id, status,
            )
            bucket = refused if 400 <= status < 500 else errors
            bucket.append(f"{who}: HTTP {status}")
            return False
        except Exception as e:  # noqa: BLE001
            # Capped: this is remote-influenced text and it now reaches a level
            # operators read, where it only ever reached debug before.
            errors.append(f"{who}: {type(e).__name__}: {str(e)[:200]}")
            logger.debug(
                "talk delete failed as=%s: %s: %s", who, type(e).__name__, e,
            )
            return False

    from istota.webui import tokens as web_tokens

    if _config and web_tokens.feature_enabled(_config):
        access = await asyncio.to_thread(
            web_tokens.get_access_token, _config.db_path, _config, username,
        )
        if access:
            user_client = TalkClient(_config, bearer_token=access, timeout=5)
            try:
                if await _attempt(user_client, "user"):
                    return
            finally:
                await user_client.aclose()

    # No `nextcloud.url` means the bot leg cannot run; fall through rather than
    # returning, so a user-leg failure is still reported.
    if _config and _config.nextcloud.url:
        # No `timeout=` — the bot leg carries `DEFAULT_TIMEOUT`, as it did when
        # it was the pooled singleton, and as the promote and rename paths do.
        # The user leg's tighter bound is for the web *request* path, and this
        # whole function is scheduled fire-and-forget after the response.
        bot_client = TalkClient(_config)
        try:
            if await _attempt(bot_client, "bot"):
                return
        finally:
            await bot_client.aclose()

    if errors:
        logger.warning(
            "talk delete may not have propagated room=%s msg=%s: %s",
            talk_ref, msg_id, "; ".join(errors + refused),
        )
    elif refused:
        logger.info(
            "talk delete not propagated room=%s msg=%s (talk refused — %s)",
            talk_ref, msg_id, "; ".join(refused),
        )


def _about_room_names(conn, username: str, tokens) -> dict:
    """``{token: name or None}`` for the shared rooms private replies are about.

    None when ``username`` is no longer a current member of the room, or it is
    gone: the chip then reads "a room you left" and links nowhere, so a room
    the reader cannot open is never named to them.
    """
    from istota import db
    from istota.rooms.scopes import is_current_member

    names: dict = {}
    for token in {t for t in tokens if t}:
        room = db.get_room(conn, token)
        if room is None or not is_current_member(conn, token, username):
            names[token] = None
            continue
        handle = db.get_web_chat_room_by_token(conn, token)
        names[token] = db.room_display_name(room, handle) or "a shared room"
    return names


def _about_room_field(token, names: dict | None) -> dict | None:
    """A tagged row's ``about_room`` payload (ISSUE-608), or None for any other row."""
    if not token:
        return None
    return {"token": token, "name": (names or {}).get(token)}


def _parked_rows(conn, username: str, rows) -> dict[int, int]:
    """``{msg_id: task_id}`` for the system rows that ask a question still
    waiting on ``username``: a privately parked task's preview, under which
    the web renders the confirmation card (#624)."""
    from istota.rooms.private_replies import parked_task_for_reference

    out: dict[int, int] = {}
    for msg_id, reference in rows:
        task_id = parked_task_for_reference(conn, reference, username)
        if task_id is not None:
            out[msg_id] = task_id
    return out


def _noted_rows(conn, username: str, rows) -> dict[int, tuple[int, dict | None]]:
    """``{msg_id: (task_id, mail)}`` for the email notes among ``rows``, each
    ``(msg_id, delivery_reference, about_room_token)``.

    ``mail`` is the thread room's own row for that task, read live, so a held
    draft released later shows `sent` under the note too; None when the turn
    mailed nothing. Attached at read time rather than copied onto the note,
    which would go stale (hidden email threads, section 5).
    """
    from istota.mail.support import own_addresses  # noqa: PLC0415
    from istota.rooms.private_replies import noted_task_for_reference  # noqa: PLC0415

    out: dict[int, tuple[int, dict | None]] = {}
    view = None
    for msg_id, reference, about in rows:
        task_id = noted_task_for_reference(conn, reference, username)
        if task_id is None:
            continue
        mail = None
        row = conn.execute(
            "SELECT body, outgoing_mail FROM messages WHERE task_id = ? "
            "AND role = 'assistant' AND room_token = ? AND outgoing_mail IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (task_id, about),
        ).fetchone() if about else None
        if row is not None:
            mail = _outgoing_mail_field(row["outgoing_mail"])
        if mail is not None:
            # The thread row's body is the mailed body; the record carries one
            # only when the two differ.
            if "body" not in mail and row["body"]:
                body = row["body"]
                mail["body"] = (body if len(body) <= _MAIL_BODY_MAX_CHARS
                                else body[:_MAIL_BODY_MAX_CHARS].rstrip() + "…")
            if view is None:
                view = _MailView(own=frozenset(own_addresses(_config, username)),
                                 private_room=None)
            mail["labels"] = _mail_labels(view, mail["to"] + mail["cc"])
        out[msg_id] = (task_id, mail)
    return out


_NOTE_PART_KEYS = ("header", "outcome", "remark")


def _note_parts_rows(conn, username: str, rows) -> dict[int, dict]:
    """``{msg_id: fields}`` for the email notes among ``rows`` that stored
    their parts (ISSUE-644), each ``(msg_id, delivery_reference,
    about_room_token)``.

    ``fields`` is ``email_note`` (the parts) and ``received_mail``: the
    incoming mail as the thread's card renders it, with no note link, since
    the reader is already in the note's room. Both or neither: the parts leave
    out the quote, so a note whose mail the thread no longer holds, like a note
    from before the parts, has no entry and renders from its body.
    """
    from istota.mail.support import own_addresses, parse_email_prompt  # noqa: PLC0415
    from istota.rooms.private_replies import email_note_task_for_reference  # noqa: PLC0415

    out: dict[int, dict] = {}
    view = None
    for msg_id, reference, about in rows:
        task_id = email_note_task_for_reference(conn, reference, username)
        if task_id is None:
            continue
        stored = conn.execute("SELECT email_note FROM messages WHERE id = ?",
                              (msg_id,)).fetchone()
        try:
            parts = json.loads(stored["email_note"]) if stored and stored["email_note"] else None
        except (TypeError, ValueError):
            parts = None
        if not isinstance(parts, dict):
            continue
        row = conn.execute(
            "SELECT body, received_mail, task_id FROM messages WHERE task_id = ? "
            "AND role = 'user' AND room_token = ? ORDER BY id LIMIT 1",
            (task_id, about),
        ).fetchone() if about else None
        if row is not None:
            if view is None:
                view = _MailView(own=frozenset(own_addresses(_config, username)),
                                 private_room=None)
            received = _received_mail_field(
                row, parse_email_prompt(row["body"] or ""), view, username)
            if received is not None:
                out[msg_id] = {
                    "email_note": {
                        key: parts[key] if isinstance(parts.get(key), str) else ""
                        for key in _NOTE_PART_KEYS
                    },
                    "received_mail": received,
                }
    return out


def _apply_noted(d: dict, noted: tuple[int, dict | None] | None) -> None:
    """Give an email note's payload its task id and live mail card."""
    if noted is None:
        return
    d["task_id"] = noted[0]
    if noted[1] is not None:
        d["mail"] = noted[1]


def _cross_room_message_dict(
    r, username: str, *, about_names: dict | None = None, parked: dict | None = None,
    mail_views: dict | None = None, noted: dict | None = None,
    note_parts: dict | None = None, attachment_access: dict | None = None,
) -> dict:
    """One `db._CROSS_ROOM_COLUMNS` row → the history payload shape.

    Shared by the paginated aggregate views and the live room-event stream, so
    a streamed row and a reloaded row are byte-identical and the client can
    build both through the same `buildHistoryMessage`. Every row additionally
    carries `room_token` / `room_name` (the stream needs the token to route a
    frame; the aggregate panes render the label)."""
    base = {
        "msg_id": r["msg_id"], "starred": bool(r["starred"]),
        "room_token": r["room_token"], "room_name": r["room_name"] or "",
    }
    # Only the aggregate query selects `unread`; a stream row omits the key
    # rather than claim false, and the client derives it from the role there.
    unread = _row_get(r, "unread")
    if unread is not None:
        base["unread"] = bool(unread)
    if r["role"] == "user":
        # `status` is the owning task's — the stream reads it to decide whether
        # a user turn from another surface is still in flight (and so needs a
        # task stream opened for it). Harmless on the aggregate panes.
        d = {
            "role": "user", "task_id": r["task_id"],
            "status": r["status"], "created_at": r["created_at"], **base,
            **_user_row_display(
                r, username, mail=(mail_views or {}).get(r["room_token"]),
            ),
        }
        if _row_get(r, "declinable"):
            # The bot may still decline this turn (#675), so nobody follows its
            # task: an answer arrives as its stored row, a decline as nothing.
            d["declinable"] = True
        d.update(_row_attachment_fields(r, username, access=attachment_access))
    elif r["role"] == "assistant":
        d = _assistant_message_dict(r, r["body"], r["status"] or "completed")
        _decorate_outgoing_mail(d, (mail_views or {}).get(r["room_token"]))
        d.update(base)
    else:  # system — same shape as the per-room notes merge
        text = f"**{r['title']}**\n\n{r['body']}" if r["title"] else r["body"]
        d = {
            "role": r["role"], "text": text, "notif_id": r["msg_id"],
            "created_at": r["created_at"], **base,
        }
        parked_task = (parked or {}).get(r["msg_id"])
        if parked_task is not None:
            d["confirmation"] = True
            d["task_id"] = parked_task
        _apply_noted(d, (noted or {}).get(r["msg_id"]))
        d.update((note_parts or {}).get(r["msg_id"], {}))
    cited = _row_reply_to(r, username)
    if cited is not None:
        d["reply_to"] = cited
    about = _about_room_field(
        r["about_room_token"] if "about_room_token" in r.keys() else None, about_names,
    )
    if about is not None:
        d["about_room"] = about
    d["created_at"] = _iso_utc(d.get("created_at"))
    return d


def _chat_aggregate_messages(
    username: str,
    view: str,
    limit: int,
    before: tuple[str, int] | None,
) -> dict:
    """One page of the cross-room All / Unread / Starred stream, oldest-first,
    in the same message shape as the per-room endpoint plus `room_token` /
    `room_name`. Durable store only — no aux gap-fill, no in-flight slots (the
    aggregate panes are reading surfaces; the room view is the live console)."""
    from istota import db
    before_ts, before_id = before if before is not None else (None, None)
    with db.get_db(_config.db_path) as conn:
        # limit+1 → the extra row is the has_more probe. The panes cover the
        # main room list only, so a hidden email thread stays out of them.
        rows = db.list_messages_across_rooms(
            conn, username, view=view, limit=limit + 1,
            before_ts=before_ts, before_id=before_id,
            exclude_tokens=db.hidden_room_tokens_for_member(conn, username),
        )
        undeletable = _undeletable_message_ids(
            conn, username, [(r["msg_id"], r["room_token"]) for r in rows[:limit]],
        )
        about_names = _about_room_names(
            conn, username, [r["about_room_token"] for r in rows[:limit]],
        )
        mail_views = _mail_views(conn, username, [r["room_token"] for r in rows[:limit]],
                                 [r["task_id"] for r in rows[:limit]])
    has_more = len(rows) > limit
    rows = rows[:limit]
    # Rows arrive newest-first; the page's last row is its oldest → the cursor
    # (raw stored created_at + id, NOT the display value — same contract as the
    # per-room endpoint).
    oldest_cursor = (
        {"ts": rows[-1]["created_at"], "id": rows[-1]["msg_id"]} if rows else None
    )
    attachment_access: dict = {}
    messages = [_cross_room_message_dict(r, username, about_names=about_names,
                                         mail_views=mail_views,
                                         attachment_access=attachment_access)
                for r in reversed(rows)]
    for m in messages:
        if m["msg_id"] in undeletable:
            m["deletable"] = False
    return {
        "messages": messages,
        "has_more": has_more,
        "oldest_cursor": oldest_cursor,
    }


def _chat_mark_all_read(username: str) -> list[str]:
    """Advance every visible room's web cursor. Returns the tokens of the
    rooms whose cursor actually moved (they get the Talk read push)."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        moved = db.mark_all_rooms_read_tokens(conn, username)
    logger.info("mark_all_rooms_read user=%s rooms_updated=%d", username, len(moved))
    return moved


@api_router.get("/chat/messages")
async def chat_messages_view(
    view: str = "all",
    limit: int = 50,
    before_ts: str | None = None,
    before_id: int | None = None,
    user: dict = Depends(_require_api_auth),
):
    """Cross-room message stream for the All / Unread / Starred views."""
    if view not in ("all", "unread", "starred"):
        return JSONResponse({"error": "unknown view"}, status_code=400)
    # Same both-or-neither cursor contract as the per-room endpoint.
    if (before_ts is None) != (before_id is None):
        return JSONResponse(
            {"error": "before_ts and before_id must be supplied together"},
            status_code=400,
        )
    before = (before_ts, before_id) if before_ts is not None else None
    limit = max(1, min(limit, 200))
    return await asyncio.to_thread(
        _chat_aggregate_messages, user["username"], view, limit, before,
    )


@api_router.put("/chat/messages/{message_id}/star")
async def chat_star_message(
    message_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Star or unstar a durable message for the requesting user."""
    try:
        data = await request.json()
    except Exception:
        data = None
    starred = data.get("starred") if isinstance(data, dict) else None
    if not isinstance(starred, bool):
        return JSONResponse(
            {"error": "body must be {\"starred\": true|false}"}, status_code=422,
        )
    ok = await asyncio.to_thread(
        _chat_set_message_star, user["username"], message_id, starred,
    )
    if not ok:
        return JSONResponse({"error": "message not found"}, status_code=404)
    return {"ok": True, "starred": starred}


@api_router.delete("/chat/messages/{message_id}")
async def chat_delete_message(
    message_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Hard-delete one transcript row.

    Gone from every read path at once — the room view, the All/Unread/Starred
    panes, and the LLM's own conversation context. Other open clients learn of
    it through the `message_deleted` frame on `/chat/stream`, which tails the
    `message_deletions` ledger (the `messages` row itself is gone, so the
    ordinary message tail has nothing left to carry).

    A Talk-bound room additionally gets a best-effort delete of the mirrored
    Talk message, fire-and-forget: the web-side delete has already committed
    and must not be reported as failed because Talk was unreachable.
    """
    username = user["username"]
    result = await asyncio.to_thread(_chat_delete_message, username, message_id)
    if result == "not_found":
        return JSONResponse({"error": "message not found"}, status_code=404)
    if result == "forbidden":
        return JSONResponse(
            {"error": "only its author can delete a message in a shared room"},
            status_code=403,
        )
    if result == "busy":
        return JSONResponse(
            {"error": "message belongs to a task in progress"}, status_code=409,
        )
    if result["talk_ref"] and result["talk_message_id"]:
        _fire_and_forget(_delete_from_talk(
            username, result["talk_ref"], result["talk_message_id"],
        ))
    return {"ok": True, "message_id": message_id}


@api_router.post("/chat/rooms/read-all")
async def chat_read_all_rooms(
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Mark every visible room read on the web surface in one action (the
    header's mark-all chip). Returns how many rooms' cursors moved. Rooms
    whose cursor actually moved get the Talk read push too."""
    moved = await asyncio.to_thread(_chat_mark_all_read, user["username"])
    for room_token in moved:
        _fire_and_forget(_push_read_to_talk(user["username"], room_token))
    return {"ok": True, "updated": len(moved)}


_READ_SEEN_MAX_IDS = 500


def _chat_read_seen(username: str, seen: list[int]) -> list[dict]:
    """Advance the user's web cursors for ids seen in the aggregate panes.

    The resolver drops ids outside the panes' visibility without saying which,
    so the response names only rooms the user can already see."""
    from istota import db
    with db.get_db(_config.db_path) as conn:
        rooms = db.advance_read_cursors_for_seen(conn, username, seen)
    advanced = sum(1 for r in rooms if r["advanced"])
    if advanced:
        logger.info("read_seen user=%s rooms_advanced=%d", username, advanced)
    return rooms


@api_router.post("/chat/read-seen")
async def chat_read_seen(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Mark rows seen in All / Unread / Starred read, room by room.

    Body `{"seen": [id, ...]}`, at most 500 positive ids. Each room's cursor
    moves only across an unbroken run of seen unread rows, and a room that ends
    up fully read gets the Talk read push, as a room-view mark-read does."""
    try:
        data = await request.json()
    except Exception:
        data = None
    seen = data.get("seen") if isinstance(data, dict) else None
    valid = (
        isinstance(seen, list)
        and len(seen) <= _READ_SEEN_MAX_IDS
        # bool is an int subclass; `true` is not a message id.
        and all(type(i) is int and i > 0 for i in seen)
    )
    if not valid:
        return JSONResponse(
            {"error": f"body must be {{\"seen\": [positive int, ...]}} "
                      f"with at most {_READ_SEEN_MAX_IDS} ids"},
            status_code=422,
        )
    username = user["username"]
    rooms = await asyncio.to_thread(_chat_read_seen, username, seen)
    for room in rooms:
        if room["advanced"] and room["fully_read"]:
            _fire_and_forget(_push_read_to_talk(username, room["token"]))
    return {"rooms": [
        {
            "token": r["token"],
            "last_read_message_id": r["last_read_message_id"],
            "unread_count": r["unread_count"],
            "advanced": r["advanced"],
        }
        for r in rooms
    ]}


@api_router.post("/chat/rooms/{room_id}/messages")
async def chat_send_message(
    room_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    username = user["username"]
    room = await asyncio.to_thread(_chat_owned_room, username, room_id)
    if room is None:
        return JSONResponse({"error": "room not found"}, status_code=404)
    if room.archived:
        # Archived rooms are hidden in the UI; reject sends so they don't keep
        # spawning tasks and churning their channel memory behind your back.
        return JSONResponse({"error": "room is archived"}, status_code=409)
    # Ahead of everything else, `!commands`, confirmation answers and reply-to
    # sends included: web only reads a phone room or an email thread room.
    refusal = await _room_write_refusal(room.token, switched_off=False)
    if refusal is not None:
        return JSONResponse(refusal, status_code=409)

    data = await request.json()
    raw_text = data.get("text") if isinstance(data.get("text"), str) else ""
    text = (data.get("text") or "").strip()
    if len(text) > _config.web.chat.max_prompt_chars:
        return JSONResponse({"error": "message too long"}, status_code=400)

    attachments = _validate_chat_attachments(username, data.get("attachments") or [])
    if attachments is None:
        return JSONResponse({"error": "invalid attachment path"}, status_code=400)
    # Display labels for the transcript's attachment chips. The stored filename
    # carries a collision-avoiding random suffix, so the name the user picked is
    # only knowable from the client. Display-only and never a path, so it needs
    # no path validation — just a bound on what a client can persist.
    raw_names = data.get("attachment_names") or []
    attachment_names = (
        [str(n)[:_MAX_ATTACHMENT_NAME_CHARS] for n in raw_names]
        if isinstance(raw_names, list) else []
    )
    # The client's own identity for this message, carried by every attempt at
    # it, so a retry of a send we accepted but never got to report resolves to
    # the first turn. Opaque, so it is bounded rather than validated — but the
    # bound *rejects* rather than truncating: truncating changes the identity,
    # so two distinct keys sharing a prefix would silently resolve to one
    # another's task and the second message would be swallowed. Anything that
    # is not a non-empty string within the bound is treated as absent, which is
    # exactly the pre-feature behaviour.
    raw_client_id = data.get("client_msg_id")
    client_msg_id = (
        raw_client_id
        if isinstance(raw_client_id, str)
        and 0 < len(raw_client_id) <= _MAX_CLIENT_MSG_ID_CHARS
        else None
    )
    # The canonical `messages.id` this send replies to. Only the id is accepted
    # — the parent's text is read server-side from the row we already hold, so a
    # client cannot dictate what the model is told it previously said. Anything
    # that is not a positive integer is treated as absent (`bool` is an `int`
    # subclass, hence the explicit exclusion).
    raw_reply_to = data.get("reply_to_msg_id")
    reply_to_msg_id = (
        raw_reply_to
        if isinstance(raw_reply_to, int)
        and not isinstance(raw_reply_to, bool)
        and raw_reply_to > 0
        else None
    )
    # An email thread this send is about, with no row to reply to ("Discuss in
    # private chat" with no note). A reply-to row decides the link instead, so
    # with one this is ignored. Its three checks run with the write below; a
    # value that is not a token at all is refused here, with the same body.
    about_room: str | None = None
    raw_about = data.get("about_room")
    if reply_to_msg_id is None and raw_about is not None and raw_about != "":
        if not isinstance(raw_about, str) or len(raw_about) > _MAX_ABOUT_ROOM_CHARS:
            return JSONResponse({"error": ABOUT_ROOM_REFUSED}, status_code=400)
        about_room = raw_about

    # An attachment-only send is a real message — a voice memo recorded in the
    # composer is the whole message, with nothing typed alongside it. The
    # attachment *is* the content, so stand a short descriptor in for the empty
    # text rather than rejecting the send (or storing a blank user turn that
    # reads as nothing in history, in LLM context, and on a Talk mirror leg).
    # The executor's audio pre-transcription then folds the spoken words in.
    if not text:
        if not attachments:
            return JSONResponse({"error": "text or attachment required"}, status_code=400)
        from istota.transport.ingest import describe_attachment_only_message
        text = describe_attachment_only_message(attachments)

    # A leading "!" is either a `!model` prefix (strip + carry overrides into the
    # task) or a `!command` (run synchronously, return inline — no task row, no
    # events). Mirrors the Talk inbound order so the command set is identical
    # across surfaces.
    model_override: str | None = None
    effort_override: str | None = None
    provider_override: str | None = None
    # An explicit `!model` prefix (any alias, incl. `default`) suppresses the
    # per-room model default so a per-message choice always wins.
    model_prefix_used = False

    # `!<bot> off|on` (multiplayer D8) before anything else, and in a room
    # switched off nothing else is taken (D12): no turn, no command, no
    # confirmation answer. A member reading on web is a principal, so their
    # `on` counts as one.
    from istota.rooms import veto as room_veto

    veto_verb = None if attachments else room_veto.parse_command(text, _config.bot_name)
    if veto_verb is not None:
        outcome = await asyncio.to_thread(_chat_room_veto, username, room.token, veto_verb)
        if outcome is not None:
            return {"task_id": None, "inline_result": outcome.text,
                    "command_data": {"kind": "room_veto", "state": outcome.state}}
    if await asyncio.to_thread(_chat_room_off, room.token):
        return JSONResponse(_switched_off_body(), status_code=409)

    if text.startswith("!"):
        from istota import commands
        from istota.async_runtime import run_coro
        from istota.brain import make_brain
        from istota.transport import make_registry

        # The alias namespace is the one this *room* runs in, not the
        # deployment default — the same rule the Talk inbound path applies, so
        # a room pinned to another namespace is never handed (or offered) an id
        # it cannot resolve. `chat_send_message` is async and holds no
        # connection, so the read is threaded like its neighbours; `room.token`
        # is already canonical.
        brain = make_brain(await asyncio.to_thread(
            _brain_for_room_token, room.token, "web",
        ))
        prefix = commands.resolve_model_prefix(
            text, brain, has_attachments=bool(attachments),
            config=_config, user_id=username,
            room_provider=await asyncio.to_thread(_room_provider_for_token, room.token),
        )
        if prefix.usage is not None:
            return {"task_id": None, "inline_result": prefix.usage}
        if prefix.matched:
            model_prefix_used = True
            model_override = prefix.model
            effort_override = prefix.effort
            provider_override = prefix.provider
            text = prefix.content

        if text.startswith("!"):
            registry = make_registry(_config)

            def _run_cmd():
                return run_coro(commands.dispatch(
                    _config, username, room.token, text,
                    surface="web", registry=registry,
                ))

            result = await asyncio.to_thread(_run_cmd)
            if result.handled:
                return {
                    "task_id": None,
                    "inline_result": result.text or "",
                    "command_data": result.data,
                }

    # A bare "yes"/"no" answers a parked confirmation, as it does in Talk
    # (`transport/talk/inbound.py`, before its own `ingest_message`). The
    # ordering is not cosmetic: `_chat_create_web_task` cancels this room's
    # pending confirmations on any new message, so an answer that reached it
    # would cancel the question it is answering. Attachment-bearing sends are
    # excluded — the file is the message, whatever the caption says.
    #
    # A reply to a relay question is checked first: a quoted "yes" to one
    # answers the relay and must never approve a parked task. The WhatsApp
    # path holds the same precedence.
    relay_reply = reply_to_msg_id is not None and await asyncio.to_thread(
        _chat_relay_reply, username, room.token, reply_to_msg_id,
    )
    if not attachments and not relay_reply:
        from istota import confirmations

        answer = confirmations.parse_answer(text)
        if answer is not None:
            answered = await asyncio.to_thread(
                _chat_answer_confirmation, username, room.token, text, answer,
                reply_to_msg_id, client_msg_id,
            )
            if answered is not None:
                return {
                    "task_id": None,
                    "inline_result": answered["ack"],
                    "command_data": {
                        "kind": "confirmation_answered",
                        "user_msg_id": answered["user_msg_id"],
                        "system_msg_id": answered["system_msg_id"],
                    },
                }
            # Nothing was parked — "yes" is just a message. Fall through.

    sent_attachments: list[str] = []
    outcome, value = await asyncio.to_thread(
        _chat_create_web_task, username, room.token, text, attachments,
        model_override, effort_override, not model_prefix_used,
        attachment_names, client_msg_id, reply_to_msg_id,
        # The exact answer, whitespace and all; a `!model` prefix already
        # changed the text, so only an unprefixed send keeps its raw form.
        text if model_prefix_used else raw_text,
        about_room,
        provider=provider_override,
        attachments_out=sent_attachments,
    )
    moved_fields = _moved_attachment_fields(username, attachments, sent_attachments)
    if outcome == "about_room_refused":
        return JSONResponse({"error": ABOUT_ROOM_REFUSED}, status_code=400)
    if outcome == "rate_limited":
        return JSONResponse(
            {"error": "rate limit exceeded"},
            status_code=429,
            headers={"Retry-After": str(value)},
        )
    if outcome == "room_off":
        # Switched off between the check above and the write: the same refusal.
        return JSONResponse({"error": "This room is switched off."}, status_code=409)
    if outcome == "reply_target_gone":
        # 404 for both "unknown id" and "a message in another room",
        # indistinguishable — the rule the star and delete endpoints already
        # set, so no endpoint becomes an id oracle for the others.
        return JSONResponse(
            {"error": "the message you replied to is no longer available"},
            status_code=404,
        )
    if outcome == "recorded":
        # Stored in the room, and the bot is not answering it: no task, so no
        # stream to open. The mirror is keyed on the row, and it is the only
        # route into a bound Talk room: with no task there is no scheduler
        # repost to fall back on.
        await _mirror_web_turn_as_user(
            username, room.token, text, None, reply_to_msg_id, message_id=value,
        )
        return {"task_id": None, "message_id": value, "status": "recorded", **moved_fields}
    if outcome == "declinable":
        task_id, message_id = value
        await _mirror_web_turn_as_user(
            username, room.token, text, task_id, reply_to_msg_id,
        )
        return {"task_id": None, "message_id": message_id, "status": "recorded", **moved_fields}
    task_id = value
    # Post-as-user mirror into a bound Talk room, at send time (bounded ~5s,
    # best-effort). When it succeeds the scheduler suppresses its completion-
    # time attributed repost; when it doesn't, the repost covers the mirror.
    await _mirror_web_turn_as_user(
        username, room.token, text, task_id, reply_to_msg_id,
    )
    return {
        "task_id": task_id,
        "status": "pending",
        "stream_url": f"/istota/api/chat/tasks/{task_id}/stream",
        "snapshot_url": f"/istota/api/chat/tasks/{task_id}/events",
        **moved_fields,
    }


def _moved_attachment_fields(username: str, sent: list[str], stored: list[str]) -> dict:
    """``attachment_paths`` for the send's response when the turn moved its
    uploads into a shared folder, else nothing: the path the upload route
    returned names the inbox copy, which is gone, so the sender's own chip
    needs the new one."""
    if not stored or stored == sent:
        return {}
    from istota.transport.ingest import workspace_attachment_paths

    chips = workspace_attachment_paths(_config, username, stored) or [None] * len(stored)
    return {"attachment_paths": chips}


_CONFIRM_FROM_PRIVATE_CHAT = (
    "Approve this from your private chat, where the full preview is shown."
)


_CONFIRM_PREVIEW_CHANGED = (
    "This changed since it was shown. Open the notification again to review it."
)
_CONFIRM_UNAVAILABLE = "This can no longer be approved."
_CONFIRM_NOT_IN_THREAD = (
    "This is an email thread. Answer the question in your private chat."
)


def _chat_confirm_task(
    task_id: int, actor_user_id: str | None = None, room: str | None = None,
    preview_digest: str | None = None,
) -> None:
    from istota import confirmations, db
    from istota.relay.requests import RequestError
    from istota.rooms.private_replies import canonical_token, preview_rooms
    from istota.rooms.scopes import is_email_thread_room
    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        if task is None or task.status != "pending_confirmation":
            # Only a parked confirmation is confirmable. `db.confirm_task` gates
            # on the status itself, but the rest of `confirmations.approve` does
            # not — the `task_logs` row, a `trust_sender` write and the
            # transcript-mirror restore all run unconditionally — so a stray
            # confirm (a duplicate click, a running re-run) has to stop here.
            return
        # Only the task's owner answers it, admin or not: `!confirm` has no
        # admin exemption and `confirmations.resolve` refuses another user's
        # answer, so the route's admin pass must not be a way round both.
        if actor_user_id != task.user_id:
            from fastapi import HTTPException
            raise HTTPException(status_code=403, detail="not your task")
        # An email thread room shows no question to answer (#665): its task's
        # park is the host's private room's, the bell's and `!confirm`'s.
        if room and is_email_thread_room(conn, room):
            from fastapi import HTTPException
            logger.info("task %s: confirm refused from an email thread room", task_id)
            raise HTTPException(status_code=409, detail=_CONFIRM_NOT_IN_THREAD)
        # A relay question, room post or guest proposal is approved only where
        # its preview is shown: a private room showing it, whose card sends the
        # room it rendered in (#624), or, for an owner with no such room, the
        # bell, whose Confirm names the digest of the preview it showed (#633).
        if preview_digest is not None:
            if not task.whatsapp_confirmation_request_id or preview_rooms(conn, task):
                from fastapi import HTTPException
                logger.info("task %s: bell confirm refused, not a bell-only hold", task_id)
                raise HTTPException(status_code=409, detail=_CONFIRM_FROM_PRIVATE_CHAT)
        elif task.whatsapp_confirmation_request_id and (
            not room or canonical_token(conn, room) not in preview_rooms(conn, task)
        ):
            from fastapi import HTTPException
            logger.info("task %s: confirm refused outside its preview room", task_id)
            raise HTTPException(status_code=409, detail=_CONFIRM_FROM_PRIVATE_CHAT)
        # Shared with the Talk poller and `!confirm` so all three restore the
        # transcript mirror the gate withheld (ISSUE-241), and so all three
        # prune the parked attempt's terminal frames the same way (ISSUE-235).
        try:
            confirmations.approve(conn, task, config=_config, by="web",
                                  preview_digest=preview_digest)
        except confirmations.RoomSwitchedOff:
            # The cancel stands: it is committed with the response.
            conn.commit()
            from fastapi import HTTPException
            raise HTTPException(status_code=409, detail=confirmations.SWITCHED_OFF_ACK)
        except RequestError:
            from fastapi import HTTPException
            logger.info("task %s: confirm refused, preview no longer current", task_id)
            raise HTTPException(
                status_code=409,
                detail=(_CONFIRM_PREVIEW_CHANGED if preview_digest is not None
                        else _CONFIRM_UNAVAILABLE),
            )
        if db.get_task(conn, task.id).status == "cancelled":
            conn.commit()
            from fastapi import HTTPException
            raise HTTPException(status_code=409, detail=confirmations.CANCELLED_APPROVAL_ACK)


# Ceiling on an edited draft body. Not a policy about email length — it exists
# so a client cannot use the PATCH route as unbounded storage. Deliberately well
# above `web.chat.max_prompt_chars` (32k), since the body being edited was
# composed by a task rather than typed into the composer and a long reply that
# was already held must stay editable.
_MAX_DRAFT_BODY_CHARS = 200_000

# Budget for the drafts frame on the room stream, in bytes of serialized JSON.
# The message tail has `room_stream_max_bytes` for the same reason; this set had
# none, and it is the worse of the two — a body is capped only by the ceiling
# above, the whole set rides *every* frame rather than each row riding once, and
# every open connection pays. A module constant rather than a `[web.chat]` knob
# because nothing about the number is worth an operator's attention: it is high
# enough that a realistic set of model-composed emails always rides whole, and
# the stub path degrades to one extra fetch rather than to a missing card.
_DRAFT_FRAME_MAX_BYTES = 256_000


def _draft_actions(conn, task_id: int | None) -> list[str]:
    """What else the task that composed this draft did, as rendered strings.

    Presentation of an existing field, not new tracking. Because calendar writes
    are deliberately not gated, a task can create an event and then have its
    email held — so declining leaves an orphan event on the user's calendar. The
    card shows these so the decision is informed.

    A draft routinely outlives its task (retention prunes at seven days, and a
    hold is designed to sit indefinitely), so a missing row is ordinary and
    yields an empty list rather than an error.

    **Reads `actions_taken` and deliberately not `execution_trace`**, unlike
    `_trace_tool_descriptions`' callers in the transcript. The two carry the
    same strings for this purpose — the brains append the identical
    `_describe_tool_use` output to both (`brain/native.py:827-835`) — but
    `execution_trace` also carries every text and thinking entry, which makes it
    the largest column on the row. This runs per draft on every stream tick on
    every open connection, so pulling and JSON-parsing that column would be the
    dominant cost of the whole feature in exchange for nothing.
    """
    if not task_id:
        return []
    try:
        row = conn.execute(
            "SELECT actions_taken FROM tasks WHERE id = ?", (task_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001 — the card renders without it
        return []
    if row is None:
        return []
    return _trace_tool_descriptions(None, _row_get(row, "actions_taken"))


def _draft_dict(draft, actions: list[str]) -> dict:
    """One held draft as the client renders it.

    **Bcc addresses are included here and are not in `!drafts`**, and the
    difference is the audience rather than an oversight: `!drafts` is
    surface-agnostic and its output lands in a Talk room every participant
    reads, where printing the blind-carbon list defeats the one property Bcc
    has. Every producer of this dict is scoped to the draft's own `user_id` and
    reaches only that user's authenticated session, so the owner sees their own
    recipient list in full.

    Attachments are basenames. The stored values are daemon-side host paths,
    which are neither meaningful nor safe to hand a browser; the file itself is
    not offered for download, since what is being approved is the message.
    """
    from pathlib import PurePath  # noqa: PLC0415

    return {
        "id": draft.id,
        "task_id": draft.task_id,
        "room_token": draft.room_token,
        "status": draft.status,
        "to": draft.to_addrs,
        "cc": draft.cc_addrs,
        "bcc": draft.bcc_addrs,
        "subject": draft.subject,
        "body": draft.body,
        "html": draft.html,
        "attachments": [PurePath(p).name for p in draft.attachments],
        "hold_reason": draft.hold_reason,
        # "Label (address)" for a draft held from a connected mail account,
        # None for the bot box.
        "from_line": draft.from_line,
        "created_at": _iso_utc(draft.created_at),
        "actions_taken": actions,
    }


def _draft_stub(draft) -> dict:
    """A draft named but not carried, for a stream frame that has spent its budget.

    Everything needed to know a draft exists and where its card belongs, and
    nothing that is unbounded. `truncated` is the client's cue to fetch the full
    row from `GET /chat/drafts`.
    """
    return {
        "id": draft.id,
        # `task_id` is what actually places the card — under the assistant row
        # of the turn that composed it — so a stub without it would move its own
        # card from that row into the page's fallback list and back again as the
        # full row arrives. That is not merely cosmetic: moving a card between
        # two `{#each}` blocks destroys and recreates the component, which
        # throws away a correction the user was part-way through typing.
        "task_id": draft.task_id,
        "room_token": draft.room_token,
        "status": draft.status,
        "created_at": _iso_utc(draft.created_at),
        "truncated": True,
    }


def _unreadable_draft_dict(draft_id: int) -> dict:
    """A held draft whose stored columns do not parse.

    Named rather than dropped: the user has mail held that they will otherwise
    never hear about. Carries no subject, body or recipients — those are the
    columns the read just failed on, so there is nothing honest to put there.
    The card offers Discard alone, which is the one action that does not depend
    on reading the row. The 24-hour nag skips such a row rather than naming it
    (`stale_unnagged`), so this listing is where it is answerable.
    """
    return {"id": draft_id, "unreadable": True}


def _chat_pending_drafts(username: str) -> list[dict]:
    """Every outbound email held for this user, oldest first.

    Global rather than room-scoped, so a draft from a task with no room — a cron
    job mailing an external address under the `all` policy — is still reachable.
    The client places each card by `task_id`, under the turn that composed it,
    and falls back to a list above the transcript for a draft whose turn is not
    on screen. `room_token` is provenance rather than placement.

    Carries `sending` rows alongside `pending` ones, and unreadable rows as
    stubs — see `outbound_drafts.open_for_user`. Deliberately **not** byte-
    budgeted, unlike the stream frame: this endpoint is what a stubbed frame
    sends the client to, so capping it would leave the body unreachable from
    either path.
    """
    from istota import db  # noqa: PLC0415
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        listing = outbound_drafts.open_for_user(conn, username)
        out = [
            _draft_dict(d, _draft_actions(conn, d.task_id)) for d in listing.drafts
        ]
        out.extend(_unreadable_draft_dict(i) for i in listing.unreadable)
    return sorted(out, key=lambda d: d["id"])


def _chat_draft_owner_status(draft_id: int, username: str) -> str | None:
    """This user's draft's status, or ``None`` if it is not theirs (or absent).

    Ownership is checked on `user_id` before the row is used for anything, and
    "not yours" is reported as 404 rather than 403 — same rule the star, delete
    and reply endpoints already follow, so no endpoint becomes an id oracle for
    another.

    Reads through `outbound_drafts.identity`, which parses nothing beyond these
    two plain columns. Going through `get` meant a row with one malformed JSON
    column raised out of the *ownership check*, before any route's own error
    handling — so a corrupt draft 500'd with an empty body and could not even be
    discarded. Refusing to send such a row is still right, and still happens:
    `release` does its own strict read.
    """
    from istota import db  # noqa: PLC0415
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        found = outbound_drafts.identity(conn, draft_id)
    if found is None or found[0] != username:
        return None
    return found[1]


@api_router.get("/chat/drafts")
async def chat_pending_drafts(user: dict = Depends(_require_api_auth)):
    """Outbound mail the approval gate is holding for the caller."""
    items = await asyncio.to_thread(_chat_pending_drafts, user["username"])
    return {"drafts": items}


@api_router.post("/chat/drafts/{draft_id}/approve")
async def chat_approve_draft(
    draft_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Send a held draft — exactly the stored bytes, nothing re-entering the model.

    `release` opens its own connection and commits a claim before it touches
    SMTP, so a duplicate tap loses deterministically: the second call finds the
    row already `sent` and returns the same Message-ID rather than sending
    twice.
    """
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    username = user["username"]
    owned = await asyncio.to_thread(_chat_draft_owner_status, draft_id, username)
    if owned is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        message_id = await asyncio.to_thread(
            outbound_drafts.release, _config, draft_id, by="web",
        )
    except outbound_drafts.DraftSentButUnrecorded as e:
        # Checked ahead of DraftError, which it subclasses. The mail is gone;
        # this is the one failure that must never be offered a retry, so it
        # carries `sent` and the Message-ID rather than an error the card would
        # render with a retry button.
        logger.error("draft %s sent but unrecorded: %s", draft_id, e)
        return JSONResponse(
            {
                "error": str(e),
                "sent": True,
                "message_id": e.message_id,
                "retryable": False,
            },
            status_code=500,
        )
    except outbound_drafts.DraftNotFound:
        return JSONResponse({"error": "not found"}, status_code=404)
    except outbound_drafts.DraftNotPending as e:
        # `state` so the card can tell the two apart: a row that is `sending`
        # means "your mail is going out right now, do not press again", while
        # `discarded` or `sent` means the decision was already made elsewhere.
        # Both produce this 409 and they call for opposite wording.
        current = await asyncio.to_thread(
            _chat_draft_owner_status, draft_id, username,
        )
        return JSONResponse(
            {"error": str(e), "state": current or "gone"}, status_code=409,
        )
    except outbound_drafts.DraftCorrupt:
        # Same rule the PATCH route already writes down: a malformed stored
        # column is a server-side data fault, logged whole and reported
        # generically. Newly reachable here — the ownership check used to go
        # through `get`, so a corrupt row raised before `release` was ever
        # called, and the parse-free check removed that accidental barrier.
        logger.error("draft %s has a corrupt column", draft_id, exc_info=True)
        return JSONResponse(
            {"error": "this draft could not be read", "sent": False,
             "retryable": False},
            status_code=500,
        )
    except outbound_drafts.DraftError as e:
        # Every remaining DraftError is permanent: email is not configured on
        # this instance, an attachment no longer resolves inside the owner's
        # workspace, or a `sent` row records no
        # Message-ID. None of them get better by pressing the button again, and
        # `.claude/rules/web-chat.md` sets the rule — "Retry is withheld where it
        # cannot succeed". 500 rather than 502: the fault is local, not the
        # relay's. Caught after the three subclasses above and before the bare
        # Exception, so the transport case keeps its own shape.
        logger.warning("approving draft %s refused: %s", draft_id, e)
        return JSONResponse(
            {"error": str(e), "sent": False, "retryable": False},
            status_code=500,
        )
    except Exception as e:  # noqa: BLE001 — SMTP transport; the row stays pending
        logger.warning("approving draft %s failed: %s", draft_id, e)
        return JSONResponse(
            {"error": str(e), "sent": False, "retryable": True}, status_code=502,
        )
    return {"status": "sent", "draft_id": draft_id, "message_id": message_id}


@api_router.patch("/chat/drafts/{draft_id}")
async def chat_edit_draft(
    draft_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Replace a pending draft's body, and optionally its content type.

    The body, and the flag saying how to interpret it. Recipients and threading
    are deliberately not editable — an editable recipient list is a gate the
    user can be talked through, which is the failure this whole feature exists
    to prevent. `html` is not part of that argument and has to move with the
    body: `release` sends `content_type="html" if draft.html else "plain"`, so a
    user retyping an HTML draft in a plain textarea would otherwise have their
    newlines collapsed and a typed `<` parsed as markup — on an irreversible
    send, and against the one promise this feature makes, that approving sends
    exactly what was read.
    """
    from istota import db  # noqa: PLC0415
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    username = user["username"]
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 — a malformed body is the client's error
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(data, dict) or not isinstance(data.get("body"), str):
        return JSONResponse({"error": "body (string) required"}, status_code=400)
    body = data["body"]
    if len(body) > _MAX_DRAFT_BODY_CHARS:
        return JSONResponse(
            {"error": f"body exceeds {_MAX_DRAFT_BODY_CHARS} characters"},
            status_code=400,
        )
    html = data.get("html")
    if html is not None and not isinstance(html, bool):
        return JSONResponse({"error": "html must be a boolean"}, status_code=400)

    owned = await asyncio.to_thread(_chat_draft_owner_status, draft_id, username)
    if owned is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    def _edit() -> dict | None:
        with db.get_db(_config.db_path) as conn:
            outbound_drafts.edit_body(conn, draft_id, body, html=html)
            fresh = outbound_drafts.get(conn, draft_id)
            actions = _draft_actions(conn, fresh.task_id) if fresh else []
        return _draft_dict(fresh, actions) if fresh else None

    try:
        updated = await asyncio.to_thread(_edit)
    except outbound_drafts.DraftNotFound:
        return JSONResponse({"error": "not found"}, status_code=404)
    except outbound_drafts.DraftNotPending as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except outbound_drafts.DraftCorrupt:
        # A malformed stored column is a server-side data fault the client
        # cannot fix by changing its request, so it is neither a 400 nor
        # something to echo back — the message names the column and its
        # contents. Logged whole, reported generically.
        logger.error("draft %s has a corrupt column", draft_id, exc_info=True)
        return JSONResponse(
            {"error": "this draft could not be read"}, status_code=500,
        )
    except outbound_drafts.DraftError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if updated is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"status": "ok", "draft": updated}


@api_router.post("/chat/drafts/{draft_id}/discard")
async def chat_discard_draft(
    draft_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Bin a held draft. Nothing is sent.

    Idempotent on an already-discarded row, so a duplicate tap reports the same
    thing rather than an error.
    """
    from istota import db  # noqa: PLC0415
    from istota.mail import drafts as outbound_drafts  # noqa: PLC0415

    username = user["username"]
    owned = await asyncio.to_thread(_chat_draft_owner_status, draft_id, username)
    if owned is None:
        return JSONResponse({"error": "not found"}, status_code=404)

    def _discard() -> None:
        with db.get_db(_config.db_path) as conn:
            outbound_drafts.discard(conn, draft_id, by="web")

    try:
        await asyncio.to_thread(_discard)
    except outbound_drafts.DraftNotFound:
        return JSONResponse({"error": "not found"}, status_code=404)
    except outbound_drafts.DraftNotPending as e:
        # A release claimed the row between the ownership read and the write.
        # The mail is going out; saying "discarded" would be the opposite of
        # what happened.
        #
        # `state` for the same reason the approve route carries it, and it is
        # load-bearing rather than symmetric-for-neatness: the client treats a
        # conflict whose state is anything but `sending` as "answered elsewhere,
        # the decision stands" and drops the card silently. With the key absent
        # it defaulted to `gone` and took that branch — so pressing Discard on
        # mail that was going out reported the discard as having worked.
        current = await asyncio.to_thread(
            _chat_draft_owner_status, draft_id, username,
        )
        return JSONResponse(
            {"error": str(e), "state": current or "gone"}, status_code=409,
        )
    return {"status": "discarded", "draft_id": draft_id}


def _chat_cancel_task(task_id: int, actor_user_id: str | None = None) -> str | None:
    """Cancel or decline. Returns the surface when the decline is refused
    because the question is answered by text there."""
    from istota import confirmations, db
    with db.get_db(_config.db_path) as conn:
        row = conn.execute(
            "SELECT worker_pid, status, user_id FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        status = row["status"] if row else None
        if status == "pending_confirmation":
            # A parked confirmation isn't running — reject it outright rather
            # than flagging a worker that will never see the flag. Through the
            # shared verb, so this path records the same `task_logs` row the
            # Talk poller and `!confirm` do.
            #
            # The owner's alone, as `!stop` has it: the admin exemption covers
            # a runaway running task, never discarding somebody's held one.
            if row["user_id"] != actor_user_id:
                from fastapi import HTTPException
                raise HTTPException(status_code=403, detail="not your task")
            task = db.get_task(conn, task_id)
            # Declining is answering, and a question answered by text is
            # answered there (`_task_answered_by_text`'s rule, read on this
            # connection). Stopping a running one below is not an answer and
            # stays open.
            if task is not None:
                surface = confirmations.answered_by_text(conn, task)
                if surface:
                    return surface
            if task is not None:
                confirmations.decline(conn, task, by="web")
            return None
        conn.execute(
            "UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (task_id,)
        )
    # Best-effort subprocess kill; the scheduler's cancel_check ends the task
    # and emits cancelled/done so the SSE stream closes cleanly.
    # The group, not the pid alone — see cmd_stop / ISSUE-257. Gated on a status
    # that can still own a subprocess, which `cmd_stop` already selects on and
    # this path did not: `worker_pid` is cleared on every transition out of
    # `running`, but a cancel racing a task that has just finished would read the
    # pre-clear row and signal a pid the OS may since have reused — and a group
    # kill makes that mistake cost a whole group rather than one process.
    # On the Docker stack this process is not the scheduler and the pid is in
    # the daemon's PID namespace, so nothing is signalled (ISSUE-701).
    if row and row["worker_pid"] and status in ("running", "locked"):
        signal_task_worker(row["worker_pid"], signal.SIGTERM)


@api_router.post("/chat/tasks/{task_id}/confirm")
async def chat_confirm_task(
    task_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    await _authorize_task_access(task_id, user)
    # A question answered by text on its own surface is answered there: the
    # read-only room shows the card without buttons, and this is the gate.
    phone = await asyncio.to_thread(_task_answered_by_text, task_id)
    if phone is not None:
        return _read_only_refusal(phone)
    # Optional `{"room": <token>}`: the room the card rendered in. The bell's
    # POST and older clients send no body.
    room = None
    if await request.body():
        try:
            payload = await request.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("room"), str):
            room = payload["room"]
    await asyncio.to_thread(_chat_confirm_task, task_id, user["username"], room)
    return {"status": "ok"}


@api_router.post("/chat/tasks/{task_id}/confirm/{digest}")
async def chat_confirm_task_from_bell(
    task_id: int,
    digest: str,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Approve a relay-held task from the bell, which showed its preview (#633).

    Only for an owner with no private room showing it; ``digest`` is the
    preview the bell rendered, so a preview changed since is refused.
    """
    await _authorize_task_access(task_id, user)
    phone = await asyncio.to_thread(_task_answered_by_text, task_id)
    if phone is not None:
        return _read_only_refusal(phone)
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise HTTPException(status_code=409, detail=_CONFIRM_PREVIEW_CHANGED)
    await asyncio.to_thread(
        _chat_confirm_task, task_id, user["username"], None, digest,
    )
    return {"status": "ok"}


def _deep_link_target(username: str, room_token: str, task_id: str | None) -> str:
    """Where `/chat/r/<room>[/t/<task>]` lands ``username``.

    The chat page itself, with the room and task named, only when the user is
    a member of the room and owns (or, as an admin, may read) the task. Any
    other case lands on the bare chat page, and says nothing about which part
    failed: the link must not tell a stranger that a room or task exists.
    """
    from urllib.parse import urlencode

    from istota import db
    from istota.rooms.scopes import canonical_token

    fallback = "/istota/chat"
    params: dict[str, str] = {}
    with db.get_db(_config.db_path) as conn:
        token = canonical_token(conn, room_token)
        if token is None or not db.is_room_member(conn, token, username):
            return fallback
        params["room"] = token
    if task_id is not None:
        if not (task_id.isascii() and task_id.isdigit() and len(task_id) <= 18):
            return fallback
        owner = _task_owner(int(task_id))
        if owner is None or (owner != username and not _user_is_web_admin(username)):
            return fallback
        params["task"] = task_id
    return f"{fallback}?{urlencode(params)}"


async def _deep_link(request: Request, room_token: str, task_id: str | None):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/chat", status_code=302)
    target = await asyncio.to_thread(_deep_link_target, user["username"], room_token, task_id)
    return RedirectResponse(url=target, status_code=302)


# A deep link into a room, and optionally to a task's turn in it, for the
# notification bell's LINK actions (#624). A server redirect because the
# frontend is prerendered with no SPA fallback, and a path because
# `SAFE_PATH_RE` and the client's `isSafeActionPath` admit no query string
# (`.claude/rules/relay.md`). The LINK button carries `data-sveltekit-reload`
# so the client navigates here rather than routing it itself.
@auth_router.get("/chat/r/{room_token}/t/{task_id}")
async def chat_deep_link_task(request: Request, room_token: str, task_id: str):
    return await _deep_link(request, room_token, task_id)


@auth_router.get("/chat/r/{room_token}")
async def chat_deep_link_room(request: Request, room_token: str):
    return await _deep_link(request, room_token, None)


def _assignment_folder_target(username: str, assignment_id: str) -> str:
    """Where `/files/assignments/<id>` lands ``username``: the assignment's
    folder in their home place, or the bare Files page for an id that is not
    one of their assignments, with nothing said about which."""
    from urllib.parse import urlencode

    from istota import db
    from istota.assignments import store

    fallback = "/istota/files"
    if not (assignment_id.isascii() and assignment_id.isdigit() and len(assignment_id) <= 18):
        return fallback
    if _config.workspace_root(username) is None:
        return fallback
    with db.get_db(_config.db_path) as conn:
        assignment = store.get_assignment(conn, int(assignment_id), user_id=username)
    if assignment is None:
        return fallback
    path = f"{_config.bot_dir_name}/{assignment.dir_relpath}"
    return f"{fallback}?{urlencode({'place': 'home', 'path': path})}"


# The assignment notices' Open folder (#848), a redirect for the reason the
# chat deep links above are one: the Files page takes its folder as a query.
@auth_router.get("/files/assignments/{assignment_id}")
async def files_assignment_folder(request: Request, assignment_id: str):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/files", status_code=302)
    target = await asyncio.to_thread(_assignment_folder_target, user["username"], assignment_id)
    return RedirectResponse(url=target, status_code=302)


def _job_page_target(username: str, job_id: str) -> str:
    """The job's page for its owner, else the bare page, as a missing job reads."""
    from istota.webui.settings_http import parse_id

    bare = "/istota/settings/jobs"
    parsed = parse_id(job_id)
    if parsed is None:
        return bare
    with _db.get_db(_config.db_path) as conn:
        job = _db.get_scheduled_job(conn, parsed)
    if job is None or job.user_id != username:
        return bare
    return f"{bare}?job={job.id}"


# The bell's link for a job, a redirect for the reason the two above are one.
@auth_router.get("/settings/jobs/open/{job_id}")
async def settings_job_open(request: Request, job_id: str):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/settings/jobs", status_code=302)
    target = await asyncio.to_thread(_job_page_target, user["username"], job_id)
    return RedirectResponse(url=target, status_code=302)


def _assignment_page_target(username: str, assignment_id: str) -> str:
    """The assignment's page for its owner, else the bare page, as a missing one reads."""
    from istota.assignments import store
    from istota.webui.settings_http import parse_id

    bare = "/istota/settings/assignments"
    parsed = parse_id(assignment_id)
    if parsed is None:
        return bare
    with _db.get_db(_config.db_path) as conn:
        assignment = store.get_assignment(conn, parsed, user_id=username)
    if assignment is None:
        return bare
    return f"{bare}?assignment={assignment.id}"


# The bell's link for an assignment, a redirect for the same reason as a job's.
@auth_router.get("/settings/assignments/open/{assignment_id}")
async def settings_assignment_open(request: Request, assignment_id: str):
    try:
        user = await asyncio.to_thread(_require_api_auth, request)
    except _UnauthorizedException:
        return RedirectResponse(url="/istota/settings/assignments", status_code=302)
    target = await asyncio.to_thread(_assignment_page_target, user["username"], assignment_id)
    return RedirectResponse(url=target, status_code=302)


@auth_router.get("/files/shares")
async def files_share_index():
    """The bell's link for a waiting folder offer: the Files page's index of shares (#849).

    A notification link is a bare path, so the query the page reads is added here.
    """
    return RedirectResponse(url="/istota/files?view=shares", status_code=302)


def _chat_retry_task(task_id: int, username: str, resume: bool):
    """Queue a re-run of ``task_id`` through `!retry`'s own path.

    Returns ``commands.RetryOutcome`` or the refusal string. No `!retry` row is
    written to the transcript: the click is not a message (ISSUE-631).
    """
    from istota import commands, db

    with db.get_db(_config.db_path) as conn:
        task = db.get_task(conn, task_id)
        if task is None:
            return f"Task #{task_id} not found."
        return commands.retry_task(
            conn, _config, username, task, resume=resume, surface="web",
        )


@api_router.post("/chat/tasks/{task_id}/retry")
async def chat_retry_task(
    task_id: int,
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Re-run a failed or cancelled task: `{"mode": "retry" | "resume"}`.

    An interactive task is re-run as a new linked task; a scheduled job or a
    briefing runs its current definition (ISSUE-632). A refusal is a 409 with
    the same message `!retry` would give. The body is optional, so the bell's
    Run-now action can POST with none.
    """
    await _authorize_task_access(task_id, user)
    mode = "retry"
    try:
        body = await request.json()
    except Exception:
        body = None
    if isinstance(body, dict) and body.get("mode") is not None:
        mode = body.get("mode")
    if mode not in ("retry", "resume"):
        return JSONResponse({"error": "mode must be retry or resume"}, status_code=400)
    outcome = await asyncio.to_thread(
        _chat_retry_task, task_id, user["username"], mode == "resume",
    )
    if isinstance(outcome, str):
        return JSONResponse({"error": outcome}, status_code=409)
    return {
        "status": "queued",
        "task_id": outcome.new_task_id,
        "retried_task_id": task_id,
        "run_now": outcome.run_now,
        "message": outcome.message,
    }


@api_router.post("/chat/tasks/{task_id}/cancel")
async def chat_cancel_task(
    task_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    await _authorize_task_access(task_id, user, caller_in_room=False)
    phone = await asyncio.to_thread(_chat_cancel_task, task_id, user["username"])
    if phone is not None:
        return _read_only_refusal(phone)
    return {"status": "cancelling"}


# --- the notification inbox ----------------------------------------------
#
# Four routes over `notification_store`, all scoped by the *session's* user id
# and never by a value off the request. There is deliberately no generic
# `/act` dispatcher: an action's `endpoint` is an existing producer path
# (`/chat/tasks/{id}/confirm`, `/chat/drafts/{id}/approve`) and the client calls
# it directly, because those handlers already own their authorization and a
# dispatcher would be a second, weaker gate in front of them.
#
# Every path in this block is written apiFetch-relative, which is what the
# client's fetcher and `NotificationAction.endpoint` both take. Writing them as
# `/api/notifications/...` beside producer routes spelled `/chat/...` yields
# `/istota/api/api/notifications/...` through the same fetcher.

# The most ids one `seen` batch may carry. Not an arbitrary ceiling: `list_open`
# clamps its render limit to `notification_store.LIVENESS_SCAN_MAX`, so no honest
# client can ever have rendered more rows than that, and anything above it is a
# list the caller did not render arriving at a write path. Restated rather than
# imported because a top-level import down here trips E402;
# `test_web_notifications.py` pins the two together so the copy cannot drift.
_SEEN_BATCH_MAX = 500

# Ceiling on one `updated_at` in that batch. The value is only ever compared
# against `db.iso_utc_now()`, which is 24 characters, so anything longer cannot
# match any stored row — it is not a timestamp, it is a client putting an
# unbounded string on a write path. Generous against the format rather than
# tight to it, since the column also holds the schema default's spelling.
_SEEN_VERSION_MAX_CHARS = 64


def _notification_counts(username: str) -> dict:
    from istota import db  # noqa: PLC0415
    from istota.notifications import store as notification_store  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        result = notification_store.counts(conn, username)
        profile = user_profiles.get_profile(_config.db_path, username, conn=conn)
        from istota.push.preferences import push_badge_count
        result["chat_unread"] = db.total_unread_messages(conn, username, "web")
        result["push_badge"] = push_badge_count(conn, username, profile=profile or _config.users.get(username))
        return result


def _notification_list(username: str, filter_: str, limit) -> dict:
    from istota import db  # noqa: PLC0415
    from istota.notifications import store as notification_store  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        rendered, total_open = notification_store.list_open(
            _config, conn, username, filter=filter_, limit=limit,
        )
    return {
        "notifications": [item.to_dict() for item in rendered],
        "total_open": total_open,
    }


def _notification_dismiss(username: str, notification_id: int) -> bool:
    from istota import db  # noqa: PLC0415
    from istota.notifications import store as notification_store  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        return notification_store.dismiss(
            conn, notification_id, username, by="web",
        )


def _notification_mark_seen(username: str, seen: list[tuple[int, str]]) -> None:
    from istota import db  # noqa: PLC0415
    from istota.notifications import store as notification_store  # noqa: PLC0415

    with db.get_db(_config.db_path) as conn:
        notification_store.mark_seen(conn, username, seen)


def _push_sender_key() -> bytes | None:
    """The installation's raw public key from the `.pub` file, or None when private push is off.

    Raises `envelope.KeyFileError` when private push is on and the file is missing or malformed.
    The web process reads only the public half; the private key is the daemon's.
    """
    from istota.push import envelope

    push = _config.push
    if push.content != "private":
        return None
    if not push.signing_key_path.strip():
        raise envelope.KeyFileError("no push signing key path")
    return envelope.load_public_key(envelope.public_key_path(push.signing_key_path))


def _push_devices_list(username: str) -> dict:
    from istota import db
    from istota.push import devices, envelope

    try:
        raw = _push_sender_key()
    except envelope.KeyFileError:
        raw = None
    sender_key_id = envelope.key_id(raw) if raw is not None else None
    with db.get_db(_config.db_path) as conn:
        return {"devices": devices.list_devices(
            conn, username, content_mode=_config.push.content, sender_key_id=sender_key_id,
            delivery=_config.push.delivery,
        )}


def _push_device_register(
    username: str, body: dict, auth: dict, session_id: str | None, private: dict,
) -> dict | None:
    from istota import db
    from istota.push import devices

    with db.get_db(_config.db_path) as conn:
        device_id = devices.register_device(
            conn, username, **body, auth_method=auth["method"], auth_epoch=auth["epoch"],
            auth_session_id=session_id, credentials_dir=devices.relay_credentials_dir(_config),
            relay_url=_config.push.relay_url, **private,
        )
        if device_id is None:
            return None
        return {"id": device_id}


def _push_session_delete(username: str, session_id: str) -> None:
    from istota import db
    from istota.push import devices

    with db.get_db(_config.db_path) as conn:
        devices.delete_session_devices(conn, username, session_id,
                                       credentials_dir=devices.relay_credentials_dir(_config))


def _push_device_delete(username: str, device_id: int, created_at: str | None = None) -> bool:
    from istota import db
    from istota.push import devices

    with db.get_db(_config.db_path) as conn:
        return devices.delete_device(conn, device_id, username, created_at=created_at,
                                     credentials_dir=devices.relay_credentials_dir(_config))


@api_router.get("/push/categories")
async def push_categories(user: dict = Depends(_require_api_auth)):
    from istota.push.preferences import notification_categories
    return {"categories": notification_categories()}


@api_router.get("/push/devices")
async def push_devices_list(user: dict = Depends(_require_api_auth)):
    return await asyncio.to_thread(_push_devices_list, user["username"])


@api_router.get("/push/sender-key")
async def push_sender_key(user: dict = Depends(_require_api_auth)):
    """The public key the native shell pins for private push (docs/reference/private-push-v1.md)."""
    from istota.push import envelope

    try:
        raw = await asyncio.to_thread(_push_sender_key)
    except envelope.KeyFileError:
        return JSONResponse({"detail": "private push unavailable"}, status_code=503, headers=_NO_STORE)
    if raw is None:
        return JSONResponse({"detail": "private push not offered"}, status_code=404, headers=_NO_STORE)
    return JSONResponse(
        {"version": 1, "key_id": envelope.key_id(raw), "public_key": envelope.b64url(raw)}, headers=_NO_STORE,
    )


_CONNECTION_BINDING = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# The native generation reaches JavaScript as a number, which is exact only this far.
_MAX_SAFE_INTEGER = 2**53 - 1
_PUSH_GENERATION = re.compile(r"[A-Za-z0-9_-]{22}")
_PRIVATE_ENROLLMENT_KEYS = {
    "encrypted": {"version", "content", "encryption_public_key", "encryption_key_id", "sender_key_id", "generation"},
    "generic": {"version", "content", "generation"},
}
_RELAY_ROUTE_KEYS = {"route_id", "send_capability", "lease_expires_at"}


def _relay_route(relay) -> dict | None:
    """The validated relay route, or None: IDs as canonical base64url of 16 and 32 bytes, the lease as Unix time."""
    from istota.push import envelope

    if not isinstance(relay, dict) or not _RELAY_ROUTE_KEYS <= set(relay) <= _RELAY_ROUTE_KEYS | {"envelope_version"}:
        return None
    # The envelope version the app enrolled the route for, when it says; absent claims nothing.
    route_version = relay.get("envelope_version")
    if "envelope_version" in relay and (type(route_version) is not int or route_version not in envelope.VERSIONS):
        return None
    for key, size in (("route_id", 16), ("send_capability", 32)):
        try:
            if len(envelope.b64url_decode(relay[key])) != size:
                return None
        except ValueError:
            return None
    lease = relay["lease_expires_at"]
    if type(lease) is not int or not 1 <= lease <= _MAX_SAFE_INTEGER:
        return None
    route = {key: relay[key] for key in _RELAY_ROUTE_KEYS}
    route["envelope_version"] = route_version
    return route


def _private_enrollment(private, *, relay_delivery: bool = False) -> dict:
    """The validated `private` field as `register_device` arguments; HTTP 400 on anything else.

    Under relay delivery an encrypted enrollment must carry its relay route, and
    under direct delivery it may not.
    """
    from istota.push import envelope

    refused = HTTPException(400, "invalid private enrollment")
    if not isinstance(private, dict):
        raise refused
    content = private.get("content")
    if not isinstance(content, str) or content not in _PRIVATE_ENROLLMENT_KEYS:
        raise refused
    relay = None
    if content == "encrypted" and relay_delivery:
        if "relay" not in private:
            raise refused
        relay = _relay_route(private["relay"])
        if relay is None:
            raise refused
        private = {key: value for key, value in private.items() if key != "relay"}
    if set(private) != _PRIVATE_ENROLLMENT_KEYS[content]:
        raise refused
    version = private["version"]
    if type(version) is not int or version not in envelope.VERSIONS:
        raise refused
    # A route enrolled for the other version would refuse every alert sealed for this one (#1124).
    if relay is not None:
        route_version = relay.pop("envelope_version")
        if route_version is not None and route_version != version:
            raise refused
    generation = private["generation"]
    if not isinstance(generation, str) or not _PUSH_GENERATION.fullmatch(generation):
        raise refused
    columns = {
        "private_version": version, "private_content": content, "push_generation": generation,
        "encryption_public_key": None, "encryption_key_id": None, "sender_key_id": None,
    }
    if content == "generic":
        return columns
    public_key = private["encryption_public_key"]
    key_id = private["encryption_key_id"]
    sender_key_id = private["sender_key_id"]
    try:
        raw = envelope.b64url_decode(public_key)
    except ValueError:
        raise refused from None
    # The key's size follows the version: X25519 for 1, X-Wing for 2.
    if not envelope.usable_device_key(raw, version) or key_id != envelope.key_id(raw):
        raise refused
    try:
        sender_digest = envelope.b64url_decode(sender_key_id)
    except ValueError:
        raise refused from None
    if len(sender_digest) != 32:
        raise refused
    columns.update(encryption_public_key=public_key, encryption_key_id=key_id, sender_key_id=sender_key_id)
    if relay is not None:
        columns["relay"] = relay
    return columns


def _private_enrollment_refusal(private: dict) -> HTTPException | None:
    """The 409 or 503 a well-formed private enrollment gets against this installation, if any."""
    from istota.push import envelope

    try:
        raw = _push_sender_key()
    except envelope.KeyFileError:
        return HTTPException(503, "private push unavailable")
    if raw is None:
        return HTTPException(409, "private push not offered")
    # The relay forwards only sealed envelopes, so there is no generic content through it.
    if _config.push.delivery == "relay" and private["private_content"] != "encrypted":
        return HTTPException(409, "private push not offered")
    if private["sender_key_id"] is not None and private["sender_key_id"] != envelope.key_id(raw):
        return HTTPException(409, "sender key changed")
    return None


@api_router.post("/push/devices")
async def push_devices_register(request: Request, user: dict = Depends(_require_api_auth)):
    _verify_origin(request)
    try:
        raw = await read_bounded_body(request, 4096)
    except BodyError as exc:
        raise HTTPException(exc.status, "invalid device registration body") from None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(body, dict) or set(body) - {
        "token", "environment", "platform", "app_version", "connection_binding", "connection_generation", "private",
    }:
        raise HTTPException(400, "invalid device registration")
    # The generic iOS shell names its native connection; older binaries send neither field.
    binding = body.get("connection_binding")
    generation = body.get("connection_generation")
    if ("connection_binding" in body) != ("connection_generation" in body):
        raise HTTPException(400, "invalid connection binding")
    if "connection_binding" in body and (
        not isinstance(binding, str) or not _CONNECTION_BINDING.fullmatch(binding)
        or type(generation) is not int or not 1 <= generation <= _MAX_SAFE_INTEGER
    ):
        raise HTTPException(400, "invalid connection binding")
    token = body.get("token")
    environment = body.get("environment")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64,200}", token):
        raise HTTPException(400, "invalid device token")
    if environment not in ("production", "sandbox"):
        raise HTTPException(400, "invalid push environment")
    if body.get("platform", "ios") != "ios":
        raise HTTPException(400, "unsupported push platform")
    version = body.get("app_version", "")
    if not isinstance(version, str) or len(version) > 100 or any(ord(c) < 32 for c in version):
        raise HTTPException(400, "invalid app version")
    # Absent means a plain registration, which clears an earlier private enrollment.
    private = {}
    relay_delivery = _config.push.delivery == "relay"
    if relay_delivery and not _config.push.dispatching:
        # Discovery then offers no relay, so even a 0.16 app registers plainly;
        # without this it would be told to update an app that is current.
        raise HTTPException(409, "push not enabled")
    if "private" in body:
        if "connection_binding" not in body:
            raise HTTPException(400, "invalid private enrollment")
        private = _private_enrollment(body.pop("private"), relay_delivery=relay_delivery)
        refusal = await asyncio.to_thread(_private_enrollment_refusal, private)
        if refusal is not None:
            raise refusal
    elif relay_delivery:
        # A plain row has no route, so nothing could ever reach it; an older
        # shell is told rather than enrolled.
        raise HTTPException(409, "private push not offered")
    auth = await asyncio.to_thread(_session_auth, request)
    session_id = request.session.get("session_id")
    if auth["method"] != "none" and (not isinstance(session_id, str) or not session_id):
        raise HTTPException(409, "Sign out and sign in again before registering this device.")
    registration = await asyncio.to_thread(
        _push_device_register, user["username"], body, auth, session_id, private,
    )
    if registration is None:
        raise HTTPException(503, "could not register device")
    return {"id": registration["id"]}


@api_router.delete("/push/devices/{device_id}")
async def push_devices_delete(
    device_id: int, request: Request, user: dict = Depends(_require_api_auth),
):
    _verify_origin(request)
    if not await asyncio.to_thread(_push_device_delete, user["username"], device_id):
        raise HTTPException(404, "device not found")
    return {"ok": True}


@api_router.get("/notifications/count")
async def notifications_count(user: dict = Depends(_require_api_auth)):
    """Ordinary inbox/chat counts and the separate preference-filtered app badge.

    Plain SQL, no resolvers: the root layout polls this every thirty seconds
    from every route, and a resolver pass on a timer would open per-user module
    DBs repeatedly. It is exact immediately after any panel open, which runs the
    liveness pass, and can briefly over-count between one open and the next if a
    producer missed a close.
    """
    return await asyncio.to_thread(_notification_counts, user["username"])


@api_router.get("/notifications")
async def notifications_list(
    filter: str = Query("all"),  # noqa: A002 — the query param's name is the API
    limit: str = Query("50"),
    user: dict = Depends(_require_api_auth),
):
    """The panel payload: the rendered rows plus the honest open total.

    `total_open` is the post-sweep count of the *whole* open set, not of the
    filtered page — the client derives both tab labels from it and the rows it
    got back, so "Needs action (3)" can never sit above a visibly shorter list.

    **`limit` is taken as a string and handed to the store unparsed.** The clamp
    and the coercion live in `list_open`, in one place, so a route-level `int`
    bound cannot drift from the store's own ceiling; and a junk `?limit=` then
    degrades to the default rather than 422-ing, which on a read surface would
    read to the user as "nothing is waiting on you". Same for an unrecognised
    `filter`, which the store folds onto "all".
    """
    return await asyncio.to_thread(
        _notification_list, user["username"], filter, limit,
    )


@api_router.post("/notifications/{notification_id}/dismiss")
async def notifications_dismiss(
    notification_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Clear a row by hand. "Not now", not "never again" — a later raise reopens it.

    A row belonging to another user is a **404, never a 403**: the row's
    existence is not the other user's business to confirm, and the same reply
    covers an id that never existed. A second dismiss of an already-dismissed
    row is a 200, so a duplicate tap reports what happened rather than an error.

    **The 404 also covers a store failure**, and that conflation is worth
    stating rather than leaving to be discovered. `notification_store.dismiss`
    never raises — it logs at WARNING and returns False — so a swallowed
    `sqlite3.OperationalError` is indistinguishable here from "not yours". The
    user is then told the notification is gone while the row is still open. It
    is left this way because the alternative reply is worse: a 500 on a
    transient lock would put an error banner over a panel that is about to
    correct itself, and the client refreshes after every action, so the row
    reappears on its own. The log line is where that case is diagnosed.
    """
    owned = await asyncio.to_thread(
        _notification_dismiss, user["username"], notification_id,
    )
    if not owned:
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"status": "dismissed", "notification_id": notification_id}


@api_router.post("/notifications/seen")
async def notifications_seen(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Stamp `seen_at` on what the panel rendered, and close the fire-and-forget rows.

    The body is `{"seen": [{"id": 1, "updated_at": "..."}]}` — **pairs, not bare
    ids**. The `updated_at` is the version the client actually rendered, and
    `mark_seen` resolves an `auto_resolve_on_seen` row only where the stored
    value still matches it. Without that, two sequences close an occurrence
    nobody saw: a row bumped between the fetch and this POST (the bump delivers
    nothing, so the new occurrence would vanish silently), and a late or retried
    POST arriving after the row was reopened and re-delivered.

    An id belonging to another user is skipped inside the store rather than
    refused here — a partial batch is not worth failing a panel open over.
    """
    try:
        data = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(data, dict) or not isinstance(data.get("seen"), list):
        return JSONResponse(
            {"error": 'body must be {"seen": [{"id": N, "updated_at": "..."}]}'},
            status_code=422,
        )
    entries = data["seen"]
    if len(entries) > _SEEN_BATCH_MAX:
        return JSONResponse(
            {"error": "too many ids", "max": _SEEN_BATCH_MAX}, status_code=422,
        )
    seen: list[tuple[int, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return JSONResponse({"error": "malformed entry"}, status_code=422)
        notification_id = entry.get("id")
        updated_at = entry.get("updated_at")
        # `bool` is an `int` subclass, and `True` would index a row.
        if isinstance(notification_id, bool) or not isinstance(notification_id, int):
            return JSONResponse({"error": "malformed entry"}, status_code=422)
        if not isinstance(updated_at, str):
            return JSONResponse({"error": "malformed entry"}, status_code=422)
        if len(updated_at) > _SEEN_VERSION_MAX_CHARS:
            return JSONResponse({"error": "malformed entry"}, status_code=422)
        seen.append((notification_id, updated_at))
    await asyncio.to_thread(_notification_mark_seen, user["username"], seen)
    return {"status": "ok", "count": len(seen)}


def _chat_attachment_dir(username: str, day: str) -> Path:
    """Where a web-chat upload lands: the user's inbox under the mount when one
    is configured (so the brain reads it via the sandboxed workspace), else the
    user temp dir (always RW inside the sandbox). The first upload root is the
    write target; the validator (`_validate_chat_attachments`) accepts both."""
    return _chat_upload_roots(username)[0] / day


# A chip label is display-only, so it's bounded rather than sanitized (the
# renderer escapes it); this just keeps a client from persisting an essay.
_MAX_ATTACHMENT_NAME_CHARS = 200
# The idempotency key is opaque to us — a UUID today — so it is bounded rather
# than validated. Long enough for any sane identity scheme, short enough that
# it cannot be used as storage.
_MAX_CLIENT_MSG_ID_CHARS = 64
# Display excerpt on a rendered citation. Without it every reply in a page
# carries a full assistant answer to render as two lines.
_REPLY_EXCERPT_CHARS = 200


def _attachment_stem(filename: str, limit: int = 48) -> str:
    """Filesystem-safe leading part of a stored attachment's name.

    The `istota.lib.filenames` rule in ASCII mode: no directory component, nothing
    that can traverse or confuse a path, so a hostile ``filename`` (it comes
    from the client) can only shorten to ``""``.
    """
    return filename_parts(filename, ascii_only=True, max_stem=limit)[0]


def _save_chat_attachment(username: str, filename: str, data: bytes) -> str:
    import uuid
    from datetime import date
    ext = filename_parts(filename)[1].lower()
    day = date.today().isoformat()
    dest_dir = _chat_attachment_dir(username, day)
    # Lead with the uploaded name so the inbox is browsable (a voice message
    # reads as `voice-20260726-131512-a3f91c02.weba`, not a bare UUID), and
    # keep a random suffix so two same-named uploads in one day can't collide.
    stem = _attachment_stem(filename)
    suffix = uuid.uuid4().hex[:8] if stem else uuid.uuid4().hex
    dest = dest_dir / f"{stem}-{suffix}{ext}" if stem else dest_dir / f"{suffix}{ext}"
    from istota.workspace.writes import open_or_create_dirs, write_new_file

    anchor = _config.workspace_path or _config.temp_dir
    parts = list(dest_dir.relative_to(anchor).parts)
    os.close(open_or_create_dirs(anchor, parts))
    name = write_new_file(anchor, parts, dest.name, [data], max_bytes=len(data))
    return str(dest_dir / name)


@api_router.post("/chat/attachments")
async def chat_upload_attachment(
    file: UploadFile = File(...),
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Upload one file for a chat message. Lands in the user's
    ``inbox/web-chat/YYYY-MM-DD/`` and returns the path the next message
    should reference."""
    chat = _config.web.chat
    name = file.filename or "upload"
    # Checked on the extension the stored file will carry, so the allowlist and
    # the name on disk cannot disagree (`x.html ` is stored and checked as html).
    ext = filename_parts(name)[1].lower().lstrip(".")
    if chat.attachment_extensions and ext not in chat.attachment_extensions:
        return JSONResponse(
            {"error": f"file type .{ext} not allowed"}, status_code=400,
        )
    data = await file.read()
    if len(data) > chat.max_attachment_mb * 1024 * 1024:
        return JSONResponse(
            {"error": f"file exceeds {chat.max_attachment_mb} MB"}, status_code=413,
        )
    from istota.workspace.listing import ListingError

    username = user["username"]
    try:
        path = await asyncio.to_thread(_save_chat_attachment, username, name, data)
    except (OSError, ListingError):
        return JSONResponse({"error": "attachment could not be saved"}, status_code=400)
    # `workspace_path` is what `/chat/files` takes, so the composer can link the
    # chip it renders optimistically instead of waiting for the turn to come
    # back from history. None on a mountless deployment, where nothing is
    # servable and the chip stays inert.
    from istota.transport.ingest import workspace_attachment_paths
    resolved = workspace_attachment_paths(_config, username, [path])
    return {
        "path": path,
        "name": name,
        "size": len(data),
        "workspace_path": resolved[0] if resolved else None,
    }


# ---- Voice task from the shell's quick action ----
#
# One request uploads a recording and sends it into the user's default room,
# so the shell never holds an uploaded path between two calls across a crash.
# The one chat route a device token reaches (scope `voice`): it cannot read,
# choose a room or carry text.

# Stricter than the chat send's opaque bound: the shell always sends one, so
# a missing or odd key is a client bug rather than an old client.
_VOICE_CLIENT_MSG_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
# Room for the multipart boundaries and the key field around the audio.
_VOICE_ENVELOPE_BYTES = 64 * 1024


async def _voice_upload_parts(request: Request, limit: int) -> tuple[str | None, str | None, bytes | None]:
    """``(client_msg_id, filename, audio)`` from a bounded multipart body; None for a missing part."""
    from python_multipart.exceptions import FormParserError
    from starlette.datastructures import UploadFile as UploadedPart
    from starlette.formparsers import MultiPartException, MultiPartParser

    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise BodyError(400, "expected a multipart upload")
    raw = await read_bounded_body(request, limit)

    async def chunks():
        yield raw

    parser = MultiPartParser(request.headers, chunks(), max_files=1, max_fields=1)
    try:
        form = await parser.parse()
    except (MultiPartException, FormParserError) as exc:
        raise BodyError(400, "that upload is not a valid multipart body") from exc
    try:
        key = form.get("client_msg_id")
        part = form.get("file")
        audio = await part.read() if isinstance(part, UploadedPart) else None
        return (
            key if isinstance(key, str) else None,
            part.filename if isinstance(part, UploadedPart) else None,
            audio,
        )
    finally:
        await form.close()


def _voice_default_room(username: str):
    from istota import db

    with db.get_db(_config.db_path) as conn:
        return db.ensure_default_web_chat_room(conn, username)


def _voice_own_send(
    username: str, client_msg_id: str, token: str | None = None,
) -> tuple[str, int, int | None] | None:
    """``(room_token, message_id, task_id)`` of this sender's turn under the key, or None.

    With no ``token`` it looks in every room: the room is the server's choice
    at send time, so a retry after the default moved must still find the
    first attempt rather than store the audio again somewhere else.
    """
    from istota import db

    with db.get_db(_config.db_path) as conn:
        if token is not None and not _is_own_replay(conn, token, client_msg_id, username):
            return None
        prior = db.find_send_by_client_msg_id(conn, token, client_msg_id, sender=username)
    if prior is None or prior[2] != username:
        return None
    message_id, task_id, _sender, room_token = prior
    return room_token, message_id, task_id


def _voice_room_ref(token: str) -> dict:
    """The response's room, named by the registry first (`db.room_display_name`)."""
    from istota import db

    with db.get_db(_config.db_path) as conn:
        name = db.room_display_name(db.get_room(conn, token), db.get_web_chat_room_by_token(conn, token))
    return {"token": token, "name": name or token}


def _voice_discard(path: str) -> None:
    """Remove audio stored for a send the write transaction did not take."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("chat: could not remove an untaken voice recording", exc_info=True)


def _voice_rate_limited(username: str) -> bool:
    """The chat send's limit, asked before the file is stored; `_chat_create_web_task` asks it again."""
    from istota import db

    chat = _config.web.chat
    with db.get_db(_config.db_path) as conn:
        recent = db.count_recent_web_sends(conn, username, chat.rate_limit_window_seconds)
    return recent >= chat.rate_limit_messages


def _voice_attachment_name(username: str, ext: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(_config.resolve_user_timezone(username))
    except (ZoneInfoNotFoundError, ValueError):
        zone = timezone.utc
    return f"voice-{datetime.now(zone):%Y%m%d-%H%M%S}.{ext}"


@api_router.post("/chat/voice")
async def chat_voice_send(
    request: Request,
    user: dict = Depends(require_session_or_device("voice")),
):
    """Send one recording into the user's default room as an attachment-only message.

    The replay check comes before anything is stored and looks in all of
    this user's rooms, so a retry under the same ``client_msg_id`` answers 200
    with the first send's room and ids, even after the default moved, and
    writes no second copy of the audio. Audio stored for a send the write
    transaction then refuses or replays is removed. A new send goes to the
    room the server resolves now; the shell's label for it is display only. Takes ``request`` rather than an
    ``UploadFile`` so the body is bounded before it is parsed.
    """
    if not _config:
        raise HTTPException(503, "config not loaded")
    from istota.lib.audio_sniff import AUDIO_EXTENSIONS
    from istota.transport.ingest import describe_attachment_only_message
    from istota.workspace.listing import ListingError

    chat = _config.web.chat
    max_bytes = chat.max_attachment_mb * 1024 * 1024
    try:
        client_msg_id, filename, audio = await _voice_upload_parts(request, max_bytes + _VOICE_ENVELOPE_BYTES)
    except BodyError as exc:
        return JSONResponse({"error": exc.message, "code": "invalid_body"}, status_code=exc.status)
    if client_msg_id is None or not _VOICE_CLIENT_MSG_ID.fullmatch(client_msg_id):
        return JSONResponse(
            {"error": "client_msg_id must be 8 to 64 letters, digits or dashes", "code": "invalid_body"},
            status_code=400,
        )
    if audio is None:
        return JSONResponse({"error": "the upload needs a file part", "code": "invalid_body"}, status_code=400)

    username = user["username"]
    prior = await asyncio.to_thread(_voice_own_send, username, client_msg_id)
    if prior is not None:
        prior_room, prior_message, prior_task = prior
        return {
            "room": await asyncio.to_thread(_voice_room_ref, prior_room),
            "message_id": prior_message, "task_id": prior_task, "replay": True,
        }
    room = await asyncio.to_thread(_voice_default_room, username)

    refusal = await _room_write_refusal(room.token)
    if refusal is not None:
        return JSONResponse({**refusal, "code": "room_read_only"}, status_code=409)
    # Audio only, whatever else the composer may attach: a stolen token posts
    # a recording and nothing else.
    ext = filename_parts(filename or "")[1].lower().lstrip(".")
    if ext not in AUDIO_EXTENSIONS or (chat.attachment_extensions and ext not in chat.attachment_extensions):
        return JSONResponse(
            {"error": f"file type .{ext} not allowed" if ext else "the file needs an audio extension",
             "code": "file_type"},
            status_code=400,
        )
    if len(audio) > max_bytes:
        return JSONResponse(
            {"error": f"file exceeds {chat.max_attachment_mb} MB", "code": "too_large"}, status_code=413,
        )
    if await asyncio.to_thread(_voice_rate_limited, username):
        return JSONResponse(
            {"error": "rate limit exceeded", "code": "rate_limited"},
            status_code=429, headers={"Retry-After": str(chat.rate_limit_window_seconds)},
        )

    name = await asyncio.to_thread(_voice_attachment_name, username, ext)
    try:
        path = await asyncio.to_thread(_save_chat_attachment, username, name, audio)
    except (OSError, ListingError):
        return JSONResponse({"error": "attachment could not be saved", "code": "not_saved"}, status_code=400)
    text = describe_attachment_only_message([path])
    outcome, value = await asyncio.to_thread(
        _chat_create_web_task, username, room.token, text, [path],
        None, None, True, [name], client_msg_id, report_replay=True,
    )
    room_ref = await asyncio.to_thread(_voice_room_ref, room.token)
    if outcome in ("rate_limited", "room_off", "replayed"):
        await asyncio.to_thread(_voice_discard, path)
    if outcome == "rate_limited":
        return JSONResponse(
            {"error": "rate limit exceeded", "code": "rate_limited"},
            status_code=429, headers={"Retry-After": str(value)},
        )
    if outcome == "room_off":
        return JSONResponse({**_switched_off_body(), "code": "room_read_only"}, status_code=409)
    if outcome == "replayed":
        # An overlapping request under the same key got its turn in first.
        replayed_message, replayed_task = value
        return {"room": room_ref, "message_id": replayed_message, "task_id": replayed_task, "replay": True}
    sent = await asyncio.to_thread(_voice_own_send, username, client_msg_id, room.token)
    message_id, task_id = sent[1:] if sent is not None else (None, None)
    if outcome == "recorded":
        await _mirror_web_turn_as_user(username, room.token, text, None, message_id=value)
    else:
        await _mirror_web_turn_as_user(username, room.token, text, task_id)
    logger.info("chat: voice recording sent for user=%s (%s)", username, outcome)
    return JSONResponse(
        {"room": room_ref, "message_id": message_id, "task_id": task_id, "replay": False},
        status_code=201,
    )


# ---- Chat file download (authenticated handover) ----
#
# Web chat has no outbound attachment channel, so a file a task produces has no
# way to reach the user. The alternative was minting a public Nextcloud link to
# hand someone a file they already own — turning an authenticated-only file into
# a bearer-URL grant. This serves it inside the session instead; link shares go
# back to being for giving a file to *someone else*.


def _open_chat_file_head(
    username: str, path: str, limit: int,
) -> tuple[int, Path, bytes, os.stat_result]:
    """Confine and open the file, and read up to limit bytes through that fd.

    `chat_files.open_chat_file` walks from the authorized root with
    ``O_NOFOLLOW`` at every component and hands back the descriptor, so the
    check and the open are one operation and a refused path never yields a
    readable fd (ISSUE-776). Everything after reads that descriptor and never
    the name: the head, the metadata and, for a download, the body. A link
    swapped in after the open changes nothing served. A head that cannot be
    read is the 404 the caller already handles rather than a 500. The caller
    owns the returned fd.
    """
    fd, target = open_chat_file(_config, username, path)
    try:
        info = os.fstat(fd)
        head = bytearray()
        while len(head) < limit:
            chunk = os.read(fd, limit - len(head))
            if not chunk:
                break
            head.extend(chunk)
    except OSError as e:
        os.close(fd)
        # Logged with its errno so a disk fault or fd exhaustion is not
        # silently a "not found".
        logger.warning(
            "chat file head read failed for %s: %s", target.name, e,
        )
        raise ChatFileError(404, "file could not be read") from e
    except BaseException:
        os.close(fd)
        raise
    return fd, target, bytes(head), info


def _open_chat_file_for_download(
    username: str, path: str,
) -> tuple[int, Path, str | None]:
    """The open fd, its path, and whether its bytes may render inline."""
    fd, target, head, _ = _open_chat_file_head(username, path, SNIFF_BYTES)
    try:
        return fd, target, sniff_raster(head)
    except BaseException:
        os.close(fd)
        raise


def _preview_chat_file(username: str, path: str) -> dict:
    """Read and classify in the same worker hop as the confinement checks."""
    fd, target, head, info = _open_chat_file_head(username, path, PREVIEW_MAX_BYTES)
    os.close(fd)
    modified = _iso_z(datetime.fromtimestamp(info.st_mtime, tz=timezone.utc))
    return classify_preview(
        target.name, info.st_size, modified, head, truncated=info.st_size > PREVIEW_MAX_BYTES,
    )


@api_router.get("/chat/files/preview")
async def chat_preview_file(
    path: str = Query(..., description="Workspace path of the file to preview"),
    user: dict = Depends(_require_api_auth),
):
    """Return bounded JSON; the download route remains the source of file bytes."""
    try:
        preview = await asyncio.to_thread(_preview_chat_file, user["username"], path)
    except ChatFileError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)
    return JSONResponse(preview, headers={"Cache-Control": "private, no-store"})


@api_router.get("/chat/files")
async def chat_download_file(
    request: Request,
    path: str = Query(..., description="Workspace path of the file to download"),
    user: dict = Depends(_require_api_auth),
):
    """Serve one file out of the caller's own workspace, inside their session.

    This is how a task hands over a file it produced. No share is created, so
    nothing becomes reachable outside the authenticated session.

    **Attachment by default, and the default is the security position.** The
    workspace holds user- and model-authored HTML and SVG, and rendering those
    inline would execute them on the app's own origin against the session
    cookie that just authorized the read. The one exception is a raster, so an
    image a task produced can be embedded in the chat transcript rather than
    handed over as a download link: `sniff_raster` decides **that** from the
    file's first bytes and never from its name, and the response then carries
    the sniffed type *explicitly* alongside `nosniff`, which leaves the browser
    no route to reinterpret it as a document. A file that is both a valid PNG
    and valid HTML is served as `image/png` and stays an image.

    **The bytes-not-the-name rule scopes to that decision, not to the whole
    response.** On a miss this is byte-identical to what it has always been,
    which means the `Content-Type` is still Starlette's guess off the caller's
    own filename — an SVG named `.svg` is served under `image/svg+xml`. That is
    safe because `attachment` wins, and it is the *pairing* rather than either
    half that makes it so, which is why a test pins the two together rather
    than the disposition alone.

    The CSP is defence behind the media type rather than instead of it: if the
    type were ever wrong, `sandbox` with `default-src 'none'` leaves the
    document with no origin, no scripts and no subresources.

    **The body is the descriptor the check opened** (ISSUE-776). Handing the
    path to `FileResponse` let a workspace writer swap in a link after the
    check and be served a file from outside the workspace. Range requests are
    served from the same fd, since the viewer's media players seek with them.
    """
    username = user["username"]
    try:
        fd, target, inline_type = await asyncio.to_thread(
            _open_chat_file_for_download, username, path,
        )
    except ChatFileError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)

    headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if inline_type is None:
        return fd_file_response(
            fd,
            filename=target.name,
            # `FileResponse`'s guess from the name, safe beside `attachment`.
            media_type=mimetypes.guess_type(target.name)[0] or "text/plain",
            disposition_type="attachment",
            headers=headers,
            request_headers=request.headers,
        )

    headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return fd_file_response(
        fd,
        filename=target.name,
        # Explicit, never Starlette's guess from the filename — the extension
        # is a caller-supplied string on a file the model wrote.
        media_type=inline_type,
        disposition_type="inline",
        headers=headers,
        request_headers=request.headers,
    )


# ---- Avatars ----
#
# Four routes: the deployment's bot icon, one user's picture, and the caller's
# own upload and removal. The store and the decode path are `avatars.py`; what
# lives here is who may see a face, what a cache may keep, and the two size
# checks that stand in front of the decoder.
#
# **The refused case and the empty case are one answer.** A 403 for "not
# visible" and a 404 for "no avatar" would let any authenticated caller
# enumerate the deployment's user list one id at a time, and an avatar is a
# face. Same rule as message stars: not-found and not-a-member are deliberately
# indistinguishable. `_avatar_not_found` is the single response object every
# such branch returns, so the three cases cannot drift apart by editing one.
#
# **The cache table, and why branch 5 is not `immutable`:**
#
#   1. no stored avatar, or not visible  404  private, max-age=30
#   2. If-None-Match matches             304  whatever 3/4/5 would have sent
#   3. `v` absent or stale               200  private, no-cache
#   4. `v` matches, bot or self          200  private, max-age=31536000, immutable
#   5. `v` matches, a co-member          200  private, max-age=300
#
# Co-membership is a grant that can end — a room torn down, a member dropped —
# while the self and bot cases cannot. A year-long `immutable` entry for a
# co-member's face outlives any of that, which would make the authorization
# predicate unenforceable exactly when it starts mattering. Five minutes is
# long enough to cover a transcript render and short enough that a change of
# membership takes effect. Branch 2 re-sends `Cache-Control` because a 304 that
# omits it leaves the stored entry on whatever freshness it was first cached
# with, and the three 200 branches do not agree.
#
# What the window does *not* claim is that any particular user action ends the
# grant. On a Talk-origin room it usually does not: `room_dismissals` is a
# display tombstone and the poll re-adds a dropped `room_members` row, so
# hiding a shared room does not stop the two people being in that Talk
# conversation together. `db.shares_room_with` says so at length. The cache
# rule is the weaker and true one — whatever the predicate answers, a client
# may hold that answer for five minutes and no longer.
#
# Branch 1 is a short negative cache rather than `no-store`: with `no-store` a
# room holding one avatar-less member costs a 404 on every page load forever.
#
# **The shared-device residual, stated rather than left implicit.** `private`
# excludes shared intermediary caches and says nothing about the browser's own
# disk cache surviving a logout. On a browser profile two people take turns
# using, the second can pull the first's own face out of cache with no session.
# Accepted: it is one person's face on a machine they were just signed into,
# the same class as the back button showing the last rendered page, and it is
# bounded to branch 4 and to branch 5's five minutes. If that ever becomes
# unacceptable the answer is `private, no-store` plus client-side blob URLs,
# not a longer header.
#
# The same header has a second residual, on content rather than access:
# removing a picture changes what `/me` reports, so nothing new asks for the
# old URL, but a page still holding a rendered `?v=<old-hash>` — an open tab, a
# restored session, the bfcache — keeps serving the removed face from disk with
# no revalidation. Accepted for the same reason and with the same remedy.
#
# `Content-Disposition` is deliberately not `attachment`, unlike `/chat/files`:
# that endpoint serves arbitrary user-supplied bytes, this serves bytes the app
# itself encoded as WebP one function ago, and it has to render in an `<img>`.

# Multipart envelope allowance on top of the byte cap: a boundary, one part's
# headers and the trailing CRLFs. Generous, because it only decides when the
# stream is cut off — the cap that decides what is *stored* is checked again on
# the file part itself, inside `avatars.normalize`. `_avatar_upload_part` holds
# the parser to one file and two fields so the envelope cannot outgrow it.
_AVATAR_MULTIPART_ALLOWANCE = 8192

# **A per-request memory budget, enforced as a one-at-a-time decode.**
#
# `avatars.normalize` bounds the decode on the declared pixel count, but that
# is not the whole peak: Pillow decompresses a PNG's text chunks inside
# `Image.open`, before any ceiling this app can see, bounded only by Pillow's
# own `MAX_TEXT_MEMORY` (64 MiB). Measured, a 67 KB PNG of nothing but text
# chunks peaks near 67 MB and is then accepted as an ordinary avatar. So one
# upload can cost far more than its 4 MB cap suggests, and the only knobs that
# would fix it at the source are Pillow module globals shared with the
# executor's attachment pre-shrink running in another thread — which is exactly
# why `avatars.py` writes none of them.
#
# What the route can bound is how many uploads pay that peak at once. One
# worker of its own, following the doctor deep-check executor above: an avatar
# upload is a rare, ~50ms interactive action, so serializing costs nothing
# worth measuring, and on the default executor a burst would both multiply the
# peak and pin workers shared with every other `to_thread` caller in a
# single-process uvicorn.
_avatar_decode_executor = ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="avatar-decode",
)


def _avatar_not_found() -> JSONResponse:
    """The one answer for every "you get no picture here" branch."""
    return JSONResponse(
        {"error": "not found"},
        status_code=404,
        headers={
            "Cache-Control": "private, max-age=30",
            "X-Content-Type-Options": "nosniff",
        },
    )


def _avatar_if_none_match(header: str | None, content_hash: str) -> bool:
    """Whether a conditional request already holds the current bytes.

    Takes a list, `W/` prefixes and `*`, because a browser sends back what it
    was given and an intermediary is free to weaken a strong validator.
    """
    if not header:
        return False
    for candidate in header.split(","):
        token = candidate.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.strip('"') == content_hash:
            return True
    return False


def _avatar_response(
    request: Request,
    *,
    content_hash: str,
    mime: str,
    image: bytes,
    version: str,
    revocable: bool,
) -> Response:
    """Branches 2 to 5 of the table above, in that order."""
    if version and version == content_hash:
        cache = (
            "private, max-age=300" if revocable
            else "private, max-age=31536000, immutable"
        )
    else:
        cache = "private, no-cache"
    headers = {
        "Cache-Control": cache,
        "ETag": f'"{content_hash}"',
        "X-Content-Type-Options": "nosniff",
    }
    if _avatar_if_none_match(request.headers.get("if-none-match"), content_hash):
        return Response(status_code=304, headers=headers)
    # `mime` is read from the column and never sniffed. It can only hold
    # `NORMALIZED_MIME`, because that is the only thing `normalize` emits.
    return Response(content=image, media_type=mime, headers=headers)


def _load_bot_avatar():
    from istota import db
    from istota.webui import avatars

    with db.get_db(_config.db_path) as conn:
        return avatars.get_bot_avatar(conn)


def _load_visible_user_avatar(viewer: str, subject: str):
    """The subject's picture, or None when the caller may not have it.

    Not-visible and not-present collapse to one return value here rather than
    at the route, so no caller can accidentally tell them apart.
    """
    from istota import db
    from istota.webui import avatars

    with db.get_db(_config.db_path) as conn:
        if viewer != subject and not db.shares_room_with(conn, viewer, subject):
            return None
        return avatars.get_user_avatar(conn, subject)


def _avatar_hashes(username: str) -> dict:
    """The two content hashes `/me` carries, or nulls.

    Best-effort. `/me` is the identity every page in the app reads, and these
    two keys are decoration on it: a framework database that predates the
    avatar migration must cost the decoration, not the route.
    """
    if _config is None:
        return {"user": None, "bot": None}
    from istota import db
    from istota.webui import avatars

    try:
        with db.get_db(_config.db_path) as conn:
            return {
                "user": avatars.user_avatar_hash(conn, username),
                "bot": avatars.bot_avatar_hash(conn),
            }
    except sqlite3.Error:
        logger.debug("avatar hashes unavailable for /me", exc_info=True)
        return {"user": None, "bot": None}


async def _avatar_upload_part(request: Request, raw: bytes):
    """The `file` part of an already-bounded multipart body.

    Nothing here bounds the file part's size, and it does not need to:
    `max_part_size` is checked only for parts *without* a filename
    (`starlette/formparsers.py`, inside `if self._current_part.file is None`),
    so a real upload never sees it. The body is already bounded by
    `read_bounded_body` and the part itself by `normalize`. `max_files` and
    `max_fields` are held to what one upload needs, so the envelope stays
    inside the allowance the body read grants it.
    """
    # Starlette's `UploadFile`, not FastAPI's: FastAPI's is a *subclass* it
    # substitutes when it does the parsing itself, and this parser is ours, so
    # an `isinstance` against the subclass refuses every real upload.
    from python_multipart.exceptions import FormParserError
    from starlette.datastructures import UploadFile as _UploadedPart
    from starlette.formparsers import MultiPartException, MultiPartParser

    from .avatars import AvatarError

    async def _one_shot():
        yield raw

    parser = MultiPartParser(
        request.headers,
        _one_shot(),
        max_files=1,
        max_fields=2,
    )
    try:
        form = await parser.parse()
    # `MultiPartException` is Starlette's own and covers the limits above.
    # `FormParserError` is the underlying parser's, is an unrelated class, and
    # is what a body that does not match its declared boundary actually raises
    # — reachable by any authenticated caller, and by a truncated proxy write.
    # Uncaught it was a 500 with a traceback, carrying none of the `{error}`
    # shape the client reads.
    except (MultiPartException, FormParserError) as e:
        raise AvatarError(400, "that upload is not a valid multipart body") from e
    try:
        part = form.get("file")
        if not isinstance(part, _UploadedPart):
            raise AvatarError(400, "the upload needs a `file` part")
        return await part.read(), part.content_type
    finally:
        await form.close()


_SECRET_KEYFILE_CAP = 1024 * 1024
_SECRET_FIELDS_CAP = 64 * 1024


async def _secret_multipart(request: Request, *, limit: int, fields: set[str]):
    """Bound secret uploads before parsing and keep both files in memory."""
    from python_multipart.exceptions import FormParserError
    from starlette.datastructures import UploadFile as UploadedPart
    from starlette.formparsers import MultiPartException, MultiPartParser
    from .avatars import AvatarError

    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise AvatarError(400, "Expected a multipart upload.")
    body_limit = limit + _SECRET_KEYFILE_CAP + _SECRET_FIELDS_CAP
    raw = await read_bounded_body(request, body_limit)

    async def chunks(body):
        yield body

    parser = MultiPartParser(request.headers, chunks(raw), max_files=2,
                             max_fields=len(fields), max_part_size=_SECRET_FIELDS_CAP)
    # The body is already bounded. Starlette's default spills files over 1 MiB.
    parser.spool_max_size = body_limit
    form = None
    try:
        form = await parser.parse()
        values, files = {}, {}
        seen = set()
        for name, value in form.multi_items():
            if name in seen:
                raise AvatarError(400, "Duplicate upload field.")
            seen.add(name)
            if isinstance(value, UploadedPart):
                if name not in ("file", "keyfile"):
                    raise AvatarError(400, "Unknown upload field.")
                cap = limit if name == "file" else _SECRET_KEYFILE_CAP
                if value.size is None or value.size > cap:
                    raise AvatarError(413, "That upload is too large.")
                files[name] = await value.read()
            elif name in fields and isinstance(value, str):
                values[name] = value
            else:
                raise AvatarError(400, "Unknown upload field.")
        if "file" not in files or set(values) != fields:
            raise AvatarError(400, "The upload is missing required fields.")
        return files["file"], files.get("keyfile"), values
    except (MultiPartException, FormParserError):
        raise AvatarError(400, "That upload is not a valid multipart body.") from None
    finally:
        if form is not None:
            await form.close()
        else:
            for part in parser._files_to_close_on_error:
                part.close()
        del raw


async def _read_avatar_upload(request: Request) -> tuple[bytes, str]:
    """A multipart request body → normalized WebP bytes and their sha256.

    Raises `BodyError` (an `AvatarError` for the image); every route renders
    that the same way. One caller today, the user's own upload; separated from it so the admin bot-icon
    upload (Stage 5) takes the two size checks and the decode budget by
    calling this rather than by reproducing them.
    """
    from . import avatars
    from .avatars import AvatarError

    max_bytes = (_config.web.max_avatar_kb * 1024) if _config else 0
    if max_bytes <= 0:
        # `max_avatar_kb = 0` switches uploads off, which is the useful reading
        # of a zero byte cap and is what the four documentation sites say. The
        # serving routes are unaffected: an already-stored picture is still
        # served, and an operator turning uploads off is not asking for every
        # face in the deployment to disappear.
        raise AvatarError(503, "avatar uploads are not configured")
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise AvatarError(400, "expected a multipart upload with a `file` part")

    raw = await read_bounded_body(request, max_bytes + _AVATAR_MULTIPART_ALLOWANCE)
    part, declared = await _avatar_upload_part(request, raw)

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _avatar_decode_executor,
        # Resolved at call time so the module attribute is what runs.
        lambda: avatars.normalize(
            part, declared_format=declared, max_bytes=max_bytes,
        ),
    )


@api_router.get("/avatars/bot")
async def avatar_bot(
    request: Request,
    v: str = "",
    _user: dict = Depends(_require_api_auth),
):
    """The deployment's bot icon. Any authenticated caller.

    Behind auth because every other API route is, not because the bytes are
    secret: the icon is deployment branding, and the login page is meant to
    render it for an unauthenticated browser (Stage 5) the same way it already
    serves the sigil and the favicon off the static mount.
    """
    if _config is None:
        return _avatar_not_found()
    icon = await asyncio.to_thread(_load_bot_avatar)
    if icon is None:
        return _avatar_not_found()
    return _avatar_response(
        request,
        content_hash=icon.content_hash,
        mime=icon.mime,
        image=icon.image,
        version=v,
        revocable=False,
    )


@api_router.get("/avatars/user/{user_id}")
async def avatar_user(
    user_id: str,
    request: Request,
    v: str = "",
    user: dict = Depends(_require_api_auth),
):
    """One user's picture: the caller's own, or a co-member's.

    Every refusal is `_avatar_not_found`. See the section header for why that
    is the same answer as "this user has no picture".
    """
    if _config is None:
        return _avatar_not_found()
    viewer = user["username"]
    avatar = await asyncio.to_thread(_load_visible_user_avatar, viewer, user_id)
    if avatar is None:
        return _avatar_not_found()
    return _avatar_response(
        request,
        content_hash=avatar.content_hash,
        mime=avatar.mime,
        image=avatar.image,
        version=v,
        # The one revocable grant on this endpoint.
        revocable=viewer != user_id,
    )


# The four helpers below take `db_path` rather than reading `_config` for
# themselves, and that is not tidiness: each runs on a worker thread while the
# route's `_config is None` check ran on the event loop, so a SIGHUP
# `_reload_config` rebinding the global in between is an `AttributeError` in
# the worker and a 500 on a request that had already been validated. Resolving
# the path where the check happens closes the window.
def _store_user_avatar(
    db_path: Path, username: str, image: bytes, content_hash: str,
) -> None:
    from istota import db
    from istota.webui import avatars

    with db.get_db(db_path) as conn:
        avatars.put_user_avatar(
            conn, username, source=avatars.SOURCE_UPLOAD,
            image=image, content_hash=content_hash,
        )


@api_router.put("/settings/avatar")
async def settings_upload_avatar(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Replace the caller's own uploaded picture.

    Deliberately takes `request` rather than an `UploadFile` parameter: FastAPI
    reads and parses the whole body before it solves dependencies, so a
    declared-length check written as a dependency would run after the thing it
    is meant to bound had already been spooled.
    """
    from . import avatars

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    db_path = _config.db_path
    try:
        image, digest = await _read_avatar_upload(request)
    except BodyError as e:
        # `ChatFileError`'s shape, not FastAPI's `HTTPException`: the frontend
        # upload helpers read `body.error`.
        return JSONResponse({"error": e.message}, status_code=e.status)

    await asyncio.to_thread(
        _store_user_avatar, db_path, user["username"], image, digest,
    )
    logger.info(
        "avatar uploaded user=%s bytes=%d hash=%s",
        user["username"], len(image), digest[:12],
    )
    return {"hash": digest, "mime": avatars.NORMALIZED_MIME, "bytes": len(image)}


def _drop_user_avatar(db_path: Path, username: str) -> bool:
    from istota import db
    from istota.webui import avatars

    with db.get_db(db_path) as conn:
        return avatars.delete_user_avatar(conn, username, avatars.SOURCE_UPLOAD)


@api_router.delete("/settings/avatar")
async def settings_delete_avatar(
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Remove the caller's uploaded picture, revealing any imported one.

    Only the `upload` row goes. Idempotent: no row is `{"deleted": false}`,
    not a 404.
    """
    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    deleted = await asyncio.to_thread(
        _drop_user_avatar, _config.db_path, user["username"],
    )
    return {"deleted": deleted}


# The deployment's bot icon, set by an admin.
#
# These are the first mutating admin routes in this file, and deliberately not
# a new shape: `briefings/routes.py` already ships three under the same
# `require_admin` + `verify_origin` pair, and these copy them. The upload takes
# `_read_avatar_upload` whole rather than reproducing the two size checks and
# the one-at-a-time decode budget — a second copy of a bound is a second thing
# to get wrong, and this endpoint's body is as untrusted as the user's own.
#
# The icon is deployment-wide and there is one row, so two admins setting it at
# once resolve as last writer wins. Nothing to merge, so nothing to merge
# wrongly.
#
# Distinct from the bot's Nextcloud Talk avatar, and unable to change it: that
# one is the bot account's profile picture, and `POST /index.php/avatar` is a
# session-and-CSRF-guarded web route rather than OCS, while the daemon holds an
# app password used as HTTP Basic. The admin page says so in a sentence rather
# than implying the two are linked.


def _store_bot_avatar(db_path: Path, image: bytes, content_hash: str) -> None:
    from istota import db
    from istota.webui import avatars

    with db.get_db(db_path) as conn:
        avatars.put_bot_avatar(conn, image=image, content_hash=content_hash)


@api_router.put("/admin/avatar")
async def admin_upload_bot_avatar(
    request: Request,
    _admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
):
    """Replace the deployment's bot icon.

    Takes `request` rather than an `UploadFile` parameter for the reason the
    user's own upload does: FastAPI reads and parses the whole body before it
    solves dependencies, so a declared-length check written as a dependency
    would run after the thing it is meant to bound had already been spooled.
    """
    from . import avatars

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    db_path = _config.db_path
    try:
        image, digest = await _read_avatar_upload(request)
    except BodyError as e:
        return JSONResponse({"error": e.message}, status_code=e.status)

    await asyncio.to_thread(_store_bot_avatar, db_path, image, digest)
    logger.info(
        "bot icon set by %s bytes=%d hash=%s",
        _admin["username"], len(image), digest[:12],
    )
    return {"hash": digest, "mime": avatars.NORMALIZED_MIME, "bytes": len(image)}


def _drop_bot_avatar(db_path: Path) -> bool:
    from istota import db
    from istota.webui import avatars

    with db.get_db(db_path) as conn:
        return avatars.delete_bot_avatar(conn)


@api_router.delete("/admin/avatar")
async def admin_delete_bot_avatar(
    _admin: dict = Depends(_require_admin),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Clear the deployment's bot icon, reverting to the amber initial chip.

    Idempotent: no row is `{"deleted": false}`, not a 404.
    """
    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    deleted = await asyncio.to_thread(_drop_bot_avatar, _config.db_path)
    if deleted:
        logger.info("bot icon cleared by %s", _admin["username"])
    return {"deleted": deleted}


# ---- Google Workspace API routes ----


def _google_status_payload(username: str) -> dict:
    """Everything the settings card renders, in one read.

    Four distinct states the card has to keep apart, and which the old
    ``{enabled, connected}`` pair could not express:

    - the instance does not offer a service (not in the operator's ceiling);
    - the user chose not to grant it;
    - they granted it, at read-only or at full;
    - they granted it *before* the request changed, so the grant is narrower
      (``missing_scopes``) or wider (``extra_scopes``) than what a reconnect
      would now ask for. Nothing revalidates a grant at startup, so this is
      the state behind "the bot can't see my calendar" and it was invisible.
    """
    from istota.credentials import google_scopes

    if not _config or not _config.google_workspace.enabled:
        return {
            "enabled": False,
            "connected": False,
            "refused": False,
            "offered": [],
            "granted": [],
            "unrecognized_scopes": [],
            "unoffered_scopes": [],
            "selection": {},
            "selection_set": False,
            "requested_scopes": [],
            "missing_scopes": [],
            "extra_scopes": [],
            "withheld_scopes": [],
            "nothing_allowed": False,
        }

    ceiling = _config.google_workspace.scopes
    stored = _google_scope_selection(username)
    granted, refused = _google_granted_scopes(username)
    requested = google_scopes.resolve_selection(stored, ceiling)
    summary = google_scopes.summarize_granted(granted or [])

    # Report the selection clamped to the current ceiling rather than as
    # stored. An operator who narrows the ceiling after a user picked "full"
    # leaves a stored value nothing will ever honour, and rendering it puts a
    # level in the picker that its own option list no longer contains. The
    # stored value is left alone — it is only overwritten if the user saves.
    effective = google_scopes.normalize_selection(
        stored or google_scopes.default_selection(ceiling),
    )
    offered = google_scopes.offered_services(ceiling)
    max_levels = {o["service"]: o["max_level"] for o in offered}
    for key, level in list(effective.items()):
        ceiling_level = max_levels.get(key, google_scopes.LEVEL_OFF)
        if google_scopes.LEVELS.index(level) > google_scopes.LEVELS.index(ceiling_level):
            effective[key] = ceiling_level

    return {
        "enabled": True,
        "connected": granted is not None,
        # Google answered `invalid_grant` to a refresh (ISSUE-1125): the row and
        # its grant are still here, and nothing works until the user reconnects.
        "refused": refused,
        "offered": offered,
        "granted": summary["services"],
        "unrecognized_scopes": summary["unrecognized"],
        # Ceiling scopes with no service row. They are requested regardless —
        # no picker can turn one off — so the card names them rather than
        # asking for something it never mentioned.
        "unoffered_scopes": google_scopes.unoffered_scopes(ceiling),
        "selection": effective,
        "selection_set": bool(stored),
        "requested_scopes": requested,
        # Only meaningful once connected: comparing a request against an
        # absent grant would report the whole request as missing.
        "missing_scopes": (
            google_scopes.missing_scopes(requested, granted) if granted is not None else []
        ),
        # The boilerplate Google appends to any OIDC-discovered grant is never
        # in `requested`, so without excluding it here every such user carries
        # a permanent "your grant is wider" banner that reconnecting can't clear.
        "extra_scopes": (
            [
                s for s in google_scopes.missing_scopes(granted, requested)
                if s not in google_scopes.BOILERPLATE_SCOPES
            ]
            if granted is not None else []
        ),
        # ISSUE-1207: granted scopes the ceiling no longer covers. Tasks get a
        # token narrowed to the rest, so these work nowhere until it widens again.
        "withheld_scopes": (
            google_scopes.outside_ceiling(granted, ceiling) if granted else []
        ),
        # Nothing in the grant is left inside the ceiling, so no task gets a token.
        "nothing_allowed": bool(granted) and all(
            s in google_scopes.BOILERPLATE_SCOPES
            for s in google_scopes.within_ceiling(granted, ceiling)
        ),
    }


@api_router.get("/google/status")
async def google_status(user: dict = Depends(_require_api_auth)):
    """Connection state, granted scopes, and the per-user scope selection."""
    return _google_status_payload(user["username"])


@api_router.put("/google/scopes")
async def google_set_scopes(
    payload: dict,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Store the user's per-service scope selection.

    Writing this does **not** change what Google has already granted — the
    selection only takes effect on the next connect, which re-consents. The
    response carries the resolved request so the card can say what that
    reconnect would ask for.
    """
    from fastapi import HTTPException

    from istota import user_profiles
    from istota.credentials import google_scopes

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if not _config.google_workspace.enabled:
        # Nothing would ever read the value: connect is unreachable and the
        # card renders the "not configured" state. Refuse rather than store a
        # selection against a service this instance does not have.
        raise HTTPException(
            status_code=409, detail="Google Workspace is not enabled on this instance",
        )
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    raw = payload.get("selection")
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="selection must be an object")

    # Unknown services and levels are dropped rather than rejected: this map
    # outlives any one client build, and a stale UI must not lock a user out
    # of changing the services it does know about.
    selection = google_scopes.normalize_selection(raw)

    username = user["username"]
    user_profiles.ensure_profile(
        _config.db_path, username,
        display_name=user.get("display_name") or username,
    )
    user_profiles.update_profile(_config.db_path, username, google_scopes=selection)
    logger.info(
        "google_workspace scope selection updated user=%s selection=%s",
        username, selection,
    )

    requested = google_scopes.resolve_selection(
        selection, _config.google_workspace.scopes,
    )
    # Advisory only, and the write has already committed — so a read failure
    # here must not turn a successful save into a 500. (The status endpoint
    # makes the opposite call: there the grant *is* the answer.)
    try:
        granted, _refused = _google_granted_scopes(username)
    except Exception:  # noqa: BLE001
        logger.warning(
            "google_workspace: could not read the grant for %s after saving the "
            "selection; reporting no reconnect requirement", username, exc_info=True,
        )
        granted = None
    return {
        "ok": True,
        "selection": selection,
        "requested_scopes": requested,
        # True when the stored grant no longer covers the new request, i.e.
        # the user has to reconnect for the change to mean anything.
        "reconnect_required": bool(
            granted is not None and google_scopes.missing_scopes(requested, granted)
        ),
    }


def _nextcloud_sharing_payload(kinds: dict, collections: list) -> dict:
    return {
        "bot": _config.nextcloud.username,
        "kinds": {
            kind: {"ceiling": state.ceiling, "available": state.available}
            for kind, state in kinds.items()
        },
        "collections": [
            {"id": c.id, "kind": c.kind, "name": c.name, "level": c.level}
            for c in collections
        ],
    }


@api_router.get("/settings/nextcloud-sharing")
async def nextcloud_sharing_get(user: dict = Depends(_require_api_auth)):
    """The user's calendars and address books, each at the bot's current level."""
    from istota.webui import nextcloud_sharing
    from istota.workspace.listing import ListingError

    try:
        kinds, collections = await asyncio.to_thread(
            nextcloud_sharing.list_collections, _config, user["username"],
        )
    except ListingError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    return _nextcloud_sharing_payload(kinds, collections)


@api_router.put("/settings/nextcloud-sharing")
async def nextcloud_sharing_put(
    payload: dict,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Share or unshare collections with the bot; success is the re-read."""
    from istota.webui import nextcloud_sharing
    from istota.workspace.listing import ListingError

    changes = payload.get("changes")
    if not isinstance(changes, dict) or not changes:
        return JSONResponse({"error": "changes must be a non-empty object"}, status_code=400)
    username = user["username"]
    try:
        result = await asyncio.to_thread(
            nextcloud_sharing.set_levels, _config, username, changes,
        )
    except ListingError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    failed_ids = {f.id for f in result.failed}
    logger.info(
        "Nextcloud sharing changed for user %s: %s (failed: %s)",
        username, sorted(set(changes) - failed_ids), sorted(failed_ids),
    )
    body = _nextcloud_sharing_payload(result.kinds, result.collections)
    body["failed"] = [{"id": f.id, "name": f.name, "reason": f.reason} for f in result.failed]
    status = 502 if failed_ids >= set(changes) else 200
    return JSONResponse(body, status_code=status)


@api_router.delete("/settings/nextcloud-token")
async def nextcloud_token_disconnect(
    unshare: bool = False,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Delete the user's stored Nextcloud OAuth pair (settings "Disconnect").
    The web session is untouched — only the retained token goes away; the next
    login re-mints a pair if the feature is still enabled.

    With `unshare`, the bot's shares are removed first, since removing one
    needs the token. Anything left shared, or a listing that fails, keeps the
    token so the user can try again."""
    from istota.webui import tokens as _wt
    if unshare and _wt.token_status(_config.db_path, user["username"]) is not None:
        from istota.webui import nextcloud_sharing
        from istota.workspace.listing import ListingError
        try:
            result = await asyncio.to_thread(
                nextcloud_sharing.unshare_all, _config, user["username"],
            )
        except ListingError as exc:
            return JSONResponse({"error": exc.message}, status_code=409)
        left = [c for c in result.collections if c.level != "off"]
        still_shared = [c.name for c in left]
        logger.info(
            "Nextcloud shares removed for user %s on disconnect; still shared: %s",
            user["username"], sorted(c.id for c in left),
        )
        if still_shared:
            return JSONResponse(
                {"error": "Could not stop sharing.", "still_shared": still_shared},
                status_code=409,
            )
    deleted = await asyncio.to_thread(
        _wt.delete_tokens, _config.db_path, user["username"],
    )
    if deleted:
        logger.info("Nextcloud token disconnected for user %s", user["username"])
    # Close any open "needs reconnecting" notice. Here rather than in
    # `delete_tokens`, which is also the self-heal deletion path that *raises*
    # that notice — closing from in there would cancel the warning it had just
    # written. Same split `garmin.clear_tokens` takes. Unconditional: a user
    # disconnecting a credential the self-heal already removed still means
    # "I know, and I am not reconnecting", and `was_connected` is False there.
    await asyncio.to_thread(
        lambda: _wt.close_credential_notice(
            _config.db_path, user["username"], by="disconnect",
        ),
    )
    return {"ok": True, "was_connected": deleted}


@api_router.delete("/google/disconnect")
async def google_disconnect(
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    """Remove Google OAuth tokens for the current user."""
    from istota import db
    from istota.notifications.resolvers import connected_service
    with db.get_db(_config.db_path) as conn:
        connected_service.resolve_for_service(
            conn, user["username"], "google", by="disconnect",
        )
        deleted = db.delete_google_token(conn, user["username"])
    if deleted:
        logger.info("Google account disconnected for user %s", user["username"])
    return {"ok": True, "was_connected": deleted}


# ---- Settings: per-service credential management (Phase 5) ----
#
# Service cards are computed from the user's resource declarations + the
# set of secrets currently stored in the encrypted DB table. Plaintext
# values are never returned — the UI only sees a "configured" badge per
# (service, key) pair.

from istota.credentials.schema import (
    CONNECTED_SERVICE_SCHEMA as _CONNECTED_SERVICE_SCHEMA,
    MODULE_SERVICE_SCHEMA as _MODULE_SERVICE_SCHEMA,
    all_known_services as _all_known_services,
    plugin_service_schemas as _plugin_service_schemas,
)


def _service_status(schema: dict, configured_keys: set[str]) -> str:
    """Compute card status: configured / partial / missing.

    A field is "required" unless ``optional: True`` is set on the field
    spec, or — for back-compat — the label contains the word "optional".
    Status:
    * ``configured`` — every required key is set.
    * ``partial``    — some but not all required keys set.
    * ``missing``    — no required keys set.
    """
    required = {
        f["key"] for f in schema["fields"]
        if not f.get("optional")
        and "optional" not in f.get("label", "").lower()
    }
    if not required:
        # All-optional services: any key set → configured, else missing.
        return "configured" if configured_keys else "missing"
    if required.issubset(configured_keys):
        return "configured"
    if configured_keys & required:
        return "partial"
    return "missing"


def _build_service_card(
    service: str,
    schema: dict,
    stored: dict[str, list[dict]],
    *,
    username: str,
    extra: dict | None = None,
) -> dict:
    from istota.credentials import store as secrets_store

    configured = {entry["key"] for entry in stored.get(service, [])}
    # Only fields the schema marks ``plain`` are read back; every other stored
    # value never leaves the server.
    values: dict[str, str] = {}
    for f in schema["fields"]:
        if not f.get("plain") or f["key"] not in configured:
            continue
        value = secrets_store.get_secret(
            _config.db_path, username, service, f["key"], touch=False,
        )
        if isinstance(value, str):
            values[f["key"]] = value
    last_updated = _iso_utc(max(
        (entry["updated_at"] or "" for entry in stored.get(service, [])),
        default="",
    ) or None)
    card = {
        "service": service,
        "label": schema["label"],
        "status": _service_status(schema, configured),
        "fields": schema["fields"],
        "configured_keys": sorted(configured),
        "values": values,
        "last_updated": last_updated,
        "used_by": list(schema.get("used_by", ())),
        # Optional prose for a service whose behaviour needs a sentence the
        # field labels cannot carry — where to get the credential, or what
        # setting it changes. Empty for every service that does not declare one.
        "hint": schema.get("hint", ""),
        "oauth": bool(schema.get("oauth", False)),
        "custom_ui": bool(schema.get("custom_ui", False)),
    }
    if extra:
        card.update(extra)
    return card


@api_router.get("/settings/services")
async def settings_services(user: dict = Depends(_require_api_auth)) -> dict:
    """Connected services for the current user.

    Returns only services in ``_CONNECTED_SERVICE_SCHEMA``. Module-specific
    services live on their per-module settings pages and are reachable via
    ``/settings/module-services/{module}``; a skill plugin's are on
    ``/settings/plugins``.
    """
    from istota.credentials import store as secrets_store

    if not _config:
        return {"services": []}

    username = user["username"]
    stored = secrets_store.list_user_services(_config.db_path, username)

    cards: list[dict] = []
    for service, schema in _CONNECTED_SERVICE_SCHEMA.items():
        if schema.get("cli_only"):
            # Operator-provisioned via `istota secret`; no web surface.
            continue
        extra: dict = {}
        if service == "google_workspace":
            extra["connected"] = _has_google_token(username)
            extra["enabled"] = bool(
                _config.google_workspace and _config.google_workspace.enabled
            )
        cards.append(
            _build_service_card(service, schema, stored, username=username, extra=extra)
        )
    return {"services": cards}


@api_router.get("/settings/plugins")
async def settings_plugins(user: dict = Depends(_require_api_auth)) -> dict:
    """The skill plugins the current user can use, and their secret services.

    ``plugins`` is one row per plugin skill; ``services`` one card per
    ``plugin_*`` secret service those plugins declare, in the shape
    ``/settings/services`` returns, written through the same secret routes.
    """
    from istota.credentials import store as secrets_store
    from istota.skills._types import is_plugin, plugin_label

    if not _config:
        return {"plugins": [], "services": []}

    username = user["username"]
    index = await asyncio.to_thread(_user_skill_index, _config, username)
    uc = _config.get_user(username)
    own_disabled = set(uc.disabled_skills) if uc else set()
    plugins = [
        {
            "skill": name,
            "description": meta.description,
            "plugin": plugin_label(meta),
            "disabled": name in own_disabled,
        }
        for name, meta in index.items()
        if is_plugin(meta)
    ]
    stored = secrets_store.list_user_services(_config.db_path, username)
    static = _all_known_services()
    cards = [
        _build_service_card(service, schema, stored, username=username)
        for service, schema in _plugin_service_schemas(index).items()
        if service not in static
    ]
    return {"plugins": plugins, "services": cards}


_GRANT_FIELDS = frozenset({"scope_mode", "allow_scheduled", "rooms", "allow_http"})


def _validate_grant_payload(conn, username: str, payload) -> dict:
    """Check a grant body's keys and rooms; the type checks are ``put_grant``'s.

    Shared by the grant editor's save and the add form, so a room the user is
    not in is refused the same way on both. Raises ``LocalCredentialError``
    on field ``access``; the grant save maps it to a plain 400.
    """
    from istota import db
    from istota.credentials.local import LocalCredentialError

    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise LocalCredentialError("access", "access must be an object")
    if payload.keys() - _GRANT_FIELDS:
        raise LocalCredentialError("access", "unknown credential grant field")
    member_rooms = {room.token for room in db.list_member_rooms(conn, username)}
    requested_rooms = payload.get("rooms", [])
    if (not isinstance(requested_rooms, list)
            or any(not isinstance(r, str) or r not in member_rooms for r in requested_rooms)):
        raise LocalCredentialError("access", "room is not available to this user")
    return payload


def _credential_settings(username: str, action="list", name="", payload=None):
    """Read metadata or edit the signed-in user's grants in one transaction."""
    from istota import db
    from istota.credentials import generated
    from istota.credentials import local as local_credentials
    from istota.credentials import names as secrets_vault
    from istota.credentials.broker import bindings, grants

    if _config is None or not _config.db_path:
        raise HTTPException(status_code=503, detail="config not loaded")
    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        # Match the developer skill's identity gate. Config tokens are not
        # per-user vault entries, and must not appear for non-admin users.
        available = None if _config.is_admin(username) and _config.developer.enabled else set()
        bindings.sync_forge_bindings(conn, username, _config.developer, available_names=available)
        if action == "existing":
            return {"ok": True, "count": grants.grant_what_exists(conn, username)}
        if action == "delete":
            grants.revoke_grant(conn, username, name)
            return {"ok": True}
        rooms = [{"token": room.token, "name": room.name or room.token}
                 for room in db.list_member_rooms(conn, username)]
        if action == "save":
            try:
                payload = _validate_grant_payload(conn, username, payload)
            except local_credentials.LocalCredentialError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            try:
                grant = grants.put_grant(conn, username, name, **payload)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {"ok": True, "grant": grant}
        groups = bindings.credential_groups(conn, username)
        names = set(groups)
        names.update(row[0] for row in conn.execute(
            "SELECT name FROM credential_bindings WHERE user_id=? AND source='config'", (username,)))
        credentials = []
        for credential_name in sorted(names):
            binding = bindings.get_entry_binding(conn, username, credential_name) or {
                "hosts": [], "headers": [], "revealable": False, "source": "local"}
            row = {"name": credential_name, **binding,
                   "grant": grants.get_grant(conn, username, credential_name),
                   "otp": any((bindings.get_binding(conn, username, member) or {}).get("kind") == "totp"
                              for member in groups.get(credential_name, []))}
            if binding.get("source") == local_credentials.SOURCE:
                # The edit form's inputs. Never the value or the username.
                row.update(local_credentials.stored_fields(conn, username, credential_name))
            if binding.get("source") == generated.SOURCE:
                # Whether there are codes to show; the codes are fetched on demand.
                row["recovery"] = generated.has_recovery(conn, username, credential_name)
                state = generated.recovery_state(conn, username, credential_name)
                row["recovery_remaining"] = state["remaining"] if state else None
            credentials.append(row)
        existing_available = db.kv_get(conn, username, grants.NAMESPACE, "granted_existing") is None
    refusal = _web_vault_refusal(username) or ""
    return {"credentials": credentials, "rooms": rooms,
            "grant_existing_available": existing_available, "sandboxed": secrets_vault.tasks_sandboxed(_config),
            "can_add": not refusal, "add_blocked_reason": refusal,
            "broker_enabled": bool(_config.security.credential_broker.enabled)}


# The body carries a secret, so the write routes parse it themselves: a
# declared body parameter would answer a bad one with FastAPI's 422, which
# echoes the offending input.
_CREDENTIAL_BODY_LIMIT = 64 * 1024
_CREDENTIAL_STORE_FAILED = "the credential could not be stored; see the daemon log"
# Field -> (kind, nullable). Nullable on update means "keep what is stored".
_CREDENTIAL_CREATE_FIELDS = {
    "name": ("text", False), "value": ("text", False), "username": ("text", False),
    "url": ("text", False), "extra_hosts": ("text", False), "headers": ("text", False),
    "revealable": ("bool", False), "access": ("object", True), "otp": ("text", False),
}
_CREDENTIAL_UPDATE_FIELDS = {
    "value": ("text", True), "username": ("text", True), "otp": ("text", True),
    "url": ("text", False), "extra_hosts": ("text", False), "headers": ("text", False),
    "revealable": ("bool", False),
}
_CREDENTIAL_KNOWN_KEYS = frozenset(_CREDENTIAL_CREATE_FIELDS) | frozenset(_CREDENTIAL_UPDATE_FIELDS)
_CREDENTIAL_CREATE_REQUIRED = ("name", "value")
_CREDENTIAL_UPDATE_REQUIRED = ("url", "extra_hosts", "headers", "revealable")


async def _read_credential_body(request: Request) -> object:
    """The request body as JSON, bounded at 64 KiB. Error details carry no input.

    The bound is `read_bounded_body`'s, so a body with no declared length is
    refused too.
    """
    from istota.credentials.local import LocalCredentialError

    try:
        raw = await read_bounded_body(request, _CREDENTIAL_BODY_LIMIT)
    except BodyError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise LocalCredentialError("", "the request body is not JSON") from None


def _check_credential_body(body: object, fields: dict, required: tuple) -> dict:
    """Keys and types only; the content rules are ``local_credentials``'."""
    from istota.credentials.local import LocalCredentialError

    if not isinstance(body, dict):
        raise LocalCredentialError("", "the request body must be an object")
    for key in body:
        if key not in fields:
            # Only a known field name is echoed (one route's field sent to the
            # other), so a value sent as a key cannot come back.
            if key in _CREDENTIAL_KNOWN_KEYS:
                raise LocalCredentialError(key, f"unknown field: {key}")
            raise LocalCredentialError("", "unknown field")
    for key in required:
        if key not in body:
            raise LocalCredentialError(key, f"{key} is required")
    for key, (kind, nullable) in fields.items():
        if key not in body or (nullable and body[key] is None):
            continue
        value = body[key]
        if kind == "text" and not isinstance(value, str):
            raise LocalCredentialError(key, f"{key} must be text")
        if kind == "bool" and type(value) is not bool:
            raise LocalCredentialError(key, f"{key} must be true or false")
        if kind == "object" and not isinstance(value, dict):
            raise LocalCredentialError(key, f"{key} must be an object")
    return body


def _create_local_credential(user_id: str, fields: dict) -> dict:
    from istota import db
    from istota.credentials import local as local_credentials

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        access = fields.get("access")
        if access is not None:
            access = _validate_grant_payload(conn, user_id, access)
        cred = local_credentials.LocalCredential(
            name=fields["name"], value=fields["value"],
            username=fields.get("username", ""), url=fields.get("url", ""),
            extra_hosts=fields.get("extra_hosts", ""), headers=fields.get("headers", ""),
            revealable=fields.get("revealable", False), otp=fields.get("otp", ""),
        )
        return local_credentials.create(conn, user_id, cred, access=access, actor=f"web:{user_id}")


def _update_local_credential(user_id: str, name: str, fields: dict) -> dict:
    from istota import db
    from istota.credentials import local as local_credentials

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return local_credentials.update(
            conn, user_id, name, value=fields.get("value"), username=fields.get("username"),
            url=fields["url"], extra_hosts=fields["extra_hosts"], headers=fields["headers"],
            revealable=fields["revealable"], otp=fields.get("otp"), actor=f"web:{user_id}",
        )


async def _write_local_credential(request: Request, user_id: str, name: str | None):
    """Create (``name is None``) or update a credential added in Istota."""
    from istota.credentials import local as local_credentials
    from istota.credentials import names as secrets_vault

    if _config is None or not _config.db_path:
        raise HTTPException(status_code=503, detail="config not loaded")
    refusal = await asyncio.to_thread(_web_vault_refusal, user_id)
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    try:
        body = await _read_credential_body(request)
        if name is None:
            fields = _check_credential_body(
                body, _CREDENTIAL_CREATE_FIELDS, _CREDENTIAL_CREATE_REQUIRED)
            result = await asyncio.to_thread(_create_local_credential, user_id, fields)
            verb = "created"
        else:
            fields = _check_credential_body(
                body, _CREDENTIAL_UPDATE_FIELDS, _CREDENTIAL_UPDATE_REQUIRED)
            result = await asyncio.to_thread(_update_local_credential, user_id, name, fields)
            verb = "updated"
    except local_credentials.LocalCredentialError as exc:
        return JSONResponse({"detail": str(exc), "field": exc.field or None,
                             **({"code": exc.code} if exc.code else {})}, status_code=400)
    except HTTPException:
        raise
    except Exception as exc:
        # The type only: an exception's text could carry what was being stored.
        logger.error("credential write via settings failed: %s", type(exc).__name__)
        return JSONResponse({"detail": _CREDENTIAL_STORE_FAILED}, status_code=500)
    logger.info("credential %s via settings: %s", verb, secrets_vault._label(result["name"]))
    return {"ok": True, **result}


async def _import_credentials(request: Request, user_id: str, *, preview_only: bool):
    from dataclasses import asdict
    from istota.credentials import kdbx_import, store, names as vault
    from .avatars import AvatarError

    if _config is None:
        raise HTTPException(status_code=503, detail="Credential settings are unavailable.")
    refusal = _web_vault_refusal(user_id)
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    data, keyfile, fields = None, None, {}
    headers = {"Cache-Control": "no-store"}
    try:
        required = {"passphrase"} if preview_only else {"passphrase", "selected", "digest"}
        data, keyfile, fields = await _secret_multipart(
            request, limit=credential_read.VAULT_READ_CAP_BYTES, fields=required)
        if preview_only:
            result = await asyncio.to_thread(kdbx_import.preview, _config.db_path, user_id,
                                             data, fields["passphrase"], keyfile=keyfile)
        else:
            try:
                selected = json.loads(fields["selected"])
            except (ValueError, RecursionError):
                raise AvatarError(400, "Selected credentials must be a list of names.") from None
            if (not isinstance(selected, list) or len(selected) > credential_read.VAULT_MAX_NAMES
                    or any(not isinstance(name, str) or not vault.VAULT_NAME_RE.fullmatch(name)
                           for name in selected)):
                raise AvatarError(400, "Selected credentials must be a list of names.")
            result = await asyncio.to_thread(
                kdbx_import.apply, _config.db_path, user_id, data, fields["passphrase"],
                keyfile=keyfile, selected=selected, expected_digest=fields["digest"], actor="import")
        return JSONResponse(asdict(result), headers=headers)
    except credential_read.VaultLocked:
        return JSONResponse({"detail": "Wrong passphrase or key file.", "field": "passphrase"},
                             status_code=400, headers=headers)
    except credential_read.InstallationBackupRefused:
        return JSONResponse({"detail": credential_read.INSTALLATION_BACKUP_REFUSAL},
                            status_code=400, headers=headers)
    except credential_read.VaultCorrupt:
        return JSONResponse({"detail": "Not a KeePass file Istota can read."}, status_code=400, headers=headers)
    except credential_read.VaultLibraryMissing:
        return JSONResponse({"detail": "Install the vault extra to import KeePass files."},
                             status_code=503, headers=headers)
    except store.SecretKeyMissingError:
        return JSONResponse({"detail": "The credential store is not configured."}, status_code=503, headers=headers)
    except BodyError as exc:
        return JSONResponse({"detail": exc.message}, status_code=exc.status, headers=headers)
    except ValueError as exc:
        reason = str(exc)
        if reason not in {"import_file_changed", "import_nothing_selected"}:
            reason = "import_refused"
        return JSONResponse({"detail": reason}, status_code=400, headers=headers)
    except Exception as exc:
        logger.error("credential import failed: %s", type(exc).__name__)
        return JSONResponse({"detail": "Credential import failed."}, status_code=500, headers=headers)
    finally:
        fields.clear()
        del data, keyfile


def _export_limit(conn, user_id):
    limit = max(1, _config.security.credential_exports_per_day)
    rows = conn.execute(
        "SELECT datetime(at, '+1 day') FROM credential_audit "
        "WHERE user_id=? AND action='export' AND at > datetime('now', '-1 day') ORDER BY at DESC",
        (user_id,),
    ).fetchall()
    if len(rows) >= limit:
        raise HTTPException(status_code=429, detail={"detail": "export_rate_limited",
                                                     "next_allowed_at": _iso_utc(rows[limit - 1][0])})


def _build_credential_export(user_id, keyfile, ip, user_agent):
    from dataclasses import asdict
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    from istota import db
    from istota.credentials import audit, kdbx_export
    from istota.notifications.resolvers import task_alert

    if not kdbx_export.EXPORT_SLOT.acquire(timeout=30):
        raise HTTPException(status_code=503, detail="Another export is running")
    try:
        with db.get_db(_config.db_path) as conn:
            _export_limit(conn, user_id)
        password = kdbx_export.generate_export_password()
        data, summary = kdbx_export.build_kdbx(_config.db_path, user_id, password=password,
                                              keyfile=keyfile, options=kdbx_export.INTERACTIVE)
        user_config = _config.users.get(user_id)
        try:
            zone = ZoneInfo(user_config.timezone if user_config else "UTC")
        except (ValueError, ZoneInfoNotFoundError):
            zone = ZoneInfo("UTC")
        when = datetime.now(zone)
        notice = (f"Your credentials were exported at {when.isoformat()} from {ip or 'an unknown address'}. "
                  f"Browser: {user_agent or 'unknown'}. "
                  "If this was not you, sign out everywhere in Settings → Account and change the passwords in the export.")
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Another web process can finish while this process builds its file.
            _export_limit(conn, user_id)
            audit.record(conn, user_id, action="export", actor=f"web:{user_id}",
                         detail={**asdict(summary), "keyfile": keyfile is not None, "ip": ip})
            audit_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            task_alert.write(conn, user_id, dedup_key=f"credentials-exported:{audit_id}",
                             title="Your credentials were exported", body=notice, severity="warning")
        return {"filename": f"istota-export-{when.date().isoformat()}.kdbx", "password": password,
                "file": base64.b64encode(data).decode("ascii"), "summary": asdict(summary)}, when.isoformat()
    finally:
        kdbx_export.EXPORT_SLOT.release()


@api_router.get("/settings/credentials/backup")
async def settings_credentials_backup(user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import backup_export
    await _credential_isolation(user["username"])
    def read():
        with db.get_db(_config.db_path) as conn:
            recipient = backup_export.recipient_for(conn, user["username"])
            return {"recipient_suffix": recipient[-8:] if recipient else None,
                    "last_run": backup_export.last_run(conn, user["username"]),
                    "interval": _config.scheduler.credential_backup_interval,
                    "available": backup_export.available()}
    return JSONResponse(await asyncio.to_thread(read), headers={"Cache-Control": "no-store"})


@api_router.put("/settings/credentials/backup")
async def settings_credentials_backup_update(request: Request, user: dict = Depends(_require_api_auth),
                                              _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import backup_export
    await _credential_isolation(user["username"])
    body = await _credential_json(request)
    headers = {"Cache-Control": "no-store"}
    if "recipient" not in body or set(body) - {"recipient", "step_up"}:
        return JSONResponse({"detail": "Expected recipient and step_up."}, status_code=400, headers=headers)
    refusal = await _require_step_up(request, body, "backup_recipient")
    if refusal:
        return refusal
    def update():
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            backup_export.set_recipient(conn, user["username"], body["recipient"], actor=f"web:{user['username']}")
            recipient = backup_export.recipient_for(conn, user["username"])
            return {"recipient_suffix": recipient[-8:] if recipient else None}
    try:
        return JSONResponse(await asyncio.to_thread(update), headers=headers)
    except backup_export.BackupRecipientError:
        return JSONResponse({"detail": "backup_recipient_unsupported", "field": "recipient"}, status_code=400, headers=headers)
    except credential_read.VaultLibraryMissing:
        return JSONResponse({"detail": "Install the vault extra to enable backups."}, status_code=503, headers=headers)


@api_router.post("/settings/credentials/export")
async def settings_credentials_export(request: Request, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    from istota.credentials import kdbx_export, store
    await _credential_isolation(user["username"])
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    body = await _credential_json(request)
    if set(body) - {"keyfile", "step_up"}:
        return JSONResponse({"detail": "Unexpected export field."}, status_code=400, headers=headers)
    keyfile = body.get("keyfile")
    if keyfile is not None:
        if not isinstance(keyfile, str) or len(keyfile) > 4096:
            return JSONResponse({"detail": "keyfile_invalid", "field": "keyfile"}, status_code=400, headers=headers)
        try:
            keyfile = keyfile.encode("utf-8")
            invalid_keyfile = kdbx_export.keyfile_refusal(keyfile)
        except UnicodeEncodeError:
            invalid_keyfile = True
        except credential_read.VaultLibraryMissing:
            return JSONResponse({"detail": "Install the vault extra to export KeePass files."}, status_code=503, headers=headers)
        if invalid_keyfile:
            return JSONResponse({"detail": "keyfile_invalid", "field": "keyfile"}, status_code=400, headers=headers)
    refusal = await _require_step_up(request, body, "export")
    if refusal:
        return refusal
    ip = _client_ip(request)
    user_agent = " ".join(request.headers.get("user-agent", "")[:200].split())
    try:
        payload, when = await asyncio.to_thread(_build_credential_export, user["username"], keyfile, ip, user_agent)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"detail": exc.detail}
        return JSONResponse(detail, status_code=exc.status_code, headers=headers)
    except credential_read.VaultLibraryMissing:
        return JSONResponse({"detail": "Install the vault extra to export KeePass files."}, status_code=503, headers=headers)
    except store.SecretKeyMissingError:
        return JSONResponse({"detail": "The credential store is not configured."}, status_code=503, headers=headers)
    except ValueError as exc:
        reason = str(exc) if str(exc) in {"export_empty", "export_value_unavailable", "keyfile_invalid"} else "export_refused"
        return JSONResponse({"detail": reason}, status_code=400, headers=headers)
    except Exception as exc:
        logger.error("credential export failed: %s", type(exc).__name__)
        return JSONResponse({"detail": "Credential export failed."}, status_code=500, headers=headers)
    identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, user["username"])
    message = web_auth_mail.build_export_notice_email(_config.bot_name, user.get("display_name", ""), when, ip, user_agent)
    response = JSONResponse(payload, headers=headers)
    response.background = BackgroundTask(web_auth_mail.send_auth_email, _config, identity.email, *message)
    return response


@api_router.post("/settings/credentials/import/preview")
async def settings_credentials_import_preview(
    request: Request, user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    return await _import_credentials(request, user["username"], preview_only=True)


@api_router.post("/settings/credentials/import")
async def settings_credentials_import(
    request: Request, user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    return await _import_credentials(request, user["username"], preview_only=False)


@api_router.post("/settings/credentials")
async def settings_credential_create(
    request: Request, user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    return await _write_local_credential(request, user["username"], None)


@api_router.patch("/settings/credentials/{name}/local")
async def settings_credential_update(
    name: str, request: Request, user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    return await _write_local_credential(request, user["username"], name)


_WALLET_CARD_FIELDS = {"label": str, "number": str, "cvc": str, "exp_month": int,
                       "exp_year": int, "name": str, "billing": dict, "state": str}
_WALLET_POLICY_FIELDS = {"currency": str, "auto_limit_cents": int, "auto_budget_cents": int,
                         "ceiling_cents": int, "allow_scheduled": bool}


async def _read_wallet_body(request: Request, operation: str) -> dict:
    from istota.wallet.cards import Billing, CardError

    try:
        raw = await read_bounded_body(request, 64 * 1024)
    except BodyError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise CardError("", "The request body is not JSON") from None
    fields = dict(_WALLET_POLICY_FIELDS if operation == "policy" else _WALLET_CARD_FIELDS)
    required = ()
    if operation == "create":
        fields.pop("state")
        required = ("label", "number", "cvc", "exp_month", "exp_year")
    elif operation == "update":
        fields.pop("number")
        fields.pop("cvc")
    else:
        required = tuple(fields)
    if not isinstance(body, dict):
        raise CardError("", "The request body must be an object")
    if body.keys() - fields.keys():
        raise CardError("", "Unknown field")
    for key in required:
        if key not in body:
            raise CardError(key, "This field is required")
    for key, value in body.items():
        if key == "ceiling_cents" and value is None:
            continue
        if type(value) is not fields[key]:
            raise CardError(key, "Invalid field type")
    if "billing" in body:
        billing = body["billing"]
        if billing.keys() - Billing.__dataclass_fields__.keys():
            raise CardError("billing", "Unknown billing field")
        body["billing"] = Billing(**billing)
    return body


_WALLET_PURCHASE_TIMES = ("created_at", "updated_at", "authorized_at", "expires_at", "last_filled_at")


def _wallet_settings(user_id: str) -> dict:
    from dataclasses import asdict
    from istota import db
    from istota.wallet import cards, policy, purchases
    from istota.rooms.scopes import canonical_token
    from istota.wallet.money import CURRENCY_EXPONENTS

    with db.get_db(_config.db_path) as conn:
        recent = purchases.list_purchases(conn, user_id, limit=50)
        for purchase in recent:
            task = db.get_task(conn, purchase["task_id"])
            purchase["room_token"] = canonical_token(conn, task.conversation_token) if task and task.user_id == user_id else None
            purchase["extra_hosts"] = json.loads(purchase["extra_hosts"])
            for column in _WALLET_PURCHASE_TIMES:
                purchase[column] = _iso_utc(purchase[column])
        return {"currency_precision": {"default": 2, "exceptions": CURRENCY_EXPONENTS},
                "refusal": _web_vault_refusal(user_id),
                "cards": [asdict(card) for card in cards.list_cards(conn, user_id)],
                "policy": asdict(policy.get_policy(conn, user_id)), "purchases": recent}


def _mutate_wallet(user_id: str, operation: str, ident: int | None, fields: dict) -> dict:
    from istota import db
    from istota.wallet import cards, policy, purchases

    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if operation == "create":
            return {"id": cards.add_card(conn, user_id, cards.CardInput(**fields))}
        if operation in ("update", "delete"):
            if cards.get_card(conn, user_id, ident) is None:
                raise HTTPException(status_code=404, detail="Card not found")
            if operation == "delete":
                return {"ok": True, "cancelled": cards.remove_card(conn, user_id, ident)}
            cards.update_card(conn, user_id, ident, **fields)
        elif operation == "policy":
            try:
                policy.put_policy(conn, user_id, policy.Policy(**fields))
            except ValueError:
                raise cards.CardError("", "Invalid spending policy") from None
        elif operation == "cancel":
            purchases.cancel(conn, user_id=user_id, purchase_id=ident)
        return {"ok": True}


async def _write_wallet(request: Request, user_id: str, operation: str, ident: str | None = None):
    from istota.wallet.cards import CardError
    from istota.wallet.purchases import WalletRefusal

    if _config is None or not _config.db_path:
        raise HTTPException(status_code=503, detail="Config not loaded")
    refusal = await asyncio.to_thread(_web_vault_refusal, user_id)
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    # Parse ids here too: framework validation errors can echo arbitrary input.
    if ident is not None and (not ident.isascii() or not ident.isdigit() or len(ident) > 18):
        raise HTTPException(status_code=404, detail="Not found")
    try:
        fields = await _read_wallet_body(request, operation) if operation in ("create", "update", "policy") else {}
        return await asyncio.to_thread(_mutate_wallet, user_id, operation, int(ident) if ident else None, fields)
    except CardError as exc:
        status = 409 if str(exc) == "A card with that label already exists" else 400
        return JSONResponse({"detail": str(exc), "field": exc.field or None}, status_code=status)
    except WalletRefusal as exc:
        status = 404 if exc.reason == "purchase_not_found" else 400
        return JSONResponse({"detail": "Purchase not found" if status == 404 else "Purchase is not open",
                             "field": None}, status_code=status)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("wallet settings write failed: %s", type(exc).__name__)
        return JSONResponse({"detail": "The wallet could not be updated"}, status_code=500)


@api_router.get("/settings/wallet")
async def settings_wallet(user: dict = Depends(_require_api_auth)):
    try:
        return await asyncio.to_thread(_wallet_settings, user["username"])
    except Exception as exc:
        logger.error("wallet settings read failed: %s", type(exc).__name__)
        return JSONResponse({"detail": "The wallet could not be loaded"}, status_code=500)


@api_router.post("/settings/wallet/cards")
async def settings_wallet_card_create(request: Request, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    return await _write_wallet(request, user["username"], "create")


@api_router.patch("/settings/wallet/cards/{ident}")
async def settings_wallet_card_update(ident: str, request: Request, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    return await _write_wallet(request, user["username"], "update", ident)


@api_router.delete("/settings/wallet/cards/{ident}")
async def settings_wallet_card_delete(ident: str, request: Request, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    return await _write_wallet(request, user["username"], "delete", ident)


@api_router.put("/settings/wallet/policy")
async def settings_wallet_policy(request: Request, user: dict = Depends(_require_api_auth),
                                  _csrf: None = Depends(_verify_origin)):
    return await _write_wallet(request, user["username"], "policy")


@api_router.post("/settings/wallet/purchases/{ident}/cancel")
async def settings_wallet_purchase_cancel(ident: str, request: Request, user: dict = Depends(_require_api_auth),
                                          _csrf: None = Depends(_verify_origin)):
    return await _write_wallet(request, user["username"], "cancel", ident)


# --- Connected mail accounts ---------------------------------------------------
# Bodies are parsed by hand: a declared body parameter's 422 echoes the input,
# which holds a password. Refusals are `{detail, field, reason}` and never
# carry a submitted value.

_MAIL_ACCOUNT_BODY_LIMIT = 16 * 1024
_MAIL_ACCOUNT_FIELDS = {
    "slug": str, "label": str, "permission": str, "imap_host": str, "imap_port": int,
    "imap_security": str, "imap_username": str, "default_folder": str,
    "from_address": str, "from_name": str, "sent_folder": str, "enabled": bool,
}
# The body's nested `smtp` object, mapped onto the store's flat fields.
_MAIL_ACCOUNT_SMTP_FIELDS = {
    "host": ("smtp_host", str), "port": ("smtp_port", int),
    "security": ("smtp_security", str), "same_login": ("smtp_same_login", bool),
    "username": ("smtp_username", str),
}
_MAIL_ACCOUNT_FIELD_NAMES = {store: f"smtp.{key}" for key, (store, _) in _MAIL_ACCOUNT_SMTP_FIELDS.items()}
_NO_STORE = {"Cache-Control": "no-store"}


class _MailAccountRefusal(Exception):
    def __init__(self, status: int, detail: str, field: str | None = None,
                 reason: str | None = None, extra: dict | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.field = field
        self.reason = reason
        self.extra = extra or {}

    def response(self) -> JSONResponse:
        body = {"detail": self.detail, "field": self.field, **self.extra}
        if self.reason:
            body["reason"] = self.reason
        headers = dict(_NO_STORE)
        if "retry_after" in self.extra:
            headers["Retry-After"] = str(self.extra["retry_after"])
        return JSONResponse(body, status_code=self.status, headers=headers)


def _mail_account_dict(account) -> dict:
    smtp = None
    if account.smtp_host is not None:
        smtp = {"host": account.smtp_host, "port": account.smtp_port,
                "security": account.smtp_security, "same_login": account.smtp_same_login,
                "username": account.smtp_username}
    return {
        "id": account.id, "slug": account.slug, "label": account.label,
        "permission": account.permission, "imap_host": account.imap_host,
        "imap_port": account.imap_port, "imap_security": account.imap_security,
        "imap_username": account.imap_username, "default_folder": account.default_folder,
        "smtp": smtp, "from_address": account.from_address, "from_name": account.from_name,
        "sent_folder": account.sent_folder, "enabled": account.enabled,
        "imap_password_set": account.has_imap_password,
        "smtp_password_set": account.has_smtp_password,
        "pending_drafts": account.pending_drafts, "updated_at": _iso_utc(account.updated_at),
    }


def _typed(value, expected: type, field: str):
    if type(value) is not expected:
        raise _MailAccountRefusal(400, "Invalid field type", field)
    return value


def _parse_mail_account_body(raw: bytes, *, create: bool) -> tuple[dict, dict]:
    """Store fields and the passwords to write, from a create or update body.

    A password that is absent or null keeps the stored one; a string replaces
    it. ``smtp: null`` removes sending.
    """
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _MailAccountRefusal(400, "The request body is not JSON") from None
    if not isinstance(body, dict):
        raise _MailAccountRefusal(400, "The request body must be an object")
    known = set(_MAIL_ACCOUNT_FIELDS) | {"smtp", "imap_password", "smtp_password"}
    if body.keys() - known:
        raise _MailAccountRefusal(400, "Unknown field")
    fields: dict = {}
    for key, expected in _MAIL_ACCOUNT_FIELDS.items():
        if key in body:
            fields[key] = _typed(body[key], expected, key)
    if "smtp" in body:
        smtp = body["smtp"]
        if smtp is None:
            fields["smtp_host"] = None
        elif isinstance(smtp, dict):
            if smtp.keys() - _MAIL_ACCOUNT_SMTP_FIELDS.keys():
                raise _MailAccountRefusal(400, "Unknown field", "smtp")
            for key, (store_name, expected) in _MAIL_ACCOUNT_SMTP_FIELDS.items():
                if key in smtp:
                    fields[store_name] = _typed(smtp[key], expected, f"smtp.{key}")
        else:
            raise _MailAccountRefusal(400, "Invalid field type", "smtp")
    passwords: dict = {}
    for which in ("imap", "smtp"):
        key = f"{which}_password"
        value = body.get(key)
        if value is None:
            continue
        passwords[which] = _typed(value, str, key)
    if create and not passwords.get("imap"):
        raise _MailAccountRefusal(400, "This field is required", "imap_password")
    return fields, passwords


def _mail_account_change(user_id: str, operation: str, account_id: int | None,
                         fields: dict, passwords: dict) -> dict:
    """One create, update or delete, row and secrets in one transaction."""
    from istota import db
    from istota.mail import accounts

    settings = _config.mail_accounts
    with db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if operation == "create":
            slug = accounts.validate_slug(fields.pop("slug", None))
            if accounts.get_account(conn, user_id, slug) is not None:
                raise accounts.MailAccountError(
                    "slug_taken", "You already have an account with that slug", field="slug",
                )
            account, _ = accounts.ensure_account(
                conn, user_id, slug=slug, max_accounts=settings.max_per_user, **fields,
            )
        else:
            account = accounts.get_account_by_id(conn, user_id, account_id)
            if account is None:
                raise _MailAccountRefusal(404, "Mail account not found")
            if operation == "delete":
                # The count is read before the delete, in the same transaction.
                accounts.delete_account(conn, user_id, account.id, by="web")
                logger.info("mail_account_web action=delete user=%s account_id=%s drafts=%s",
                            user_id, account.id, account.pending_drafts)
                return {"deleted": True, "drafts_discarded": account.pending_drafts}
            if fields:
                account = accounts.update_account(conn, user_id, account.id, **fields)
        for which in ("imap", "smtp"):
            if which in passwords:
                accounts.set_password(conn, user_id, account.id, which, passwords[which])
        account = accounts.get_account_by_id(conn, user_id, account.id)
    logger.info("mail_account_web action=%s user=%s account_id=%s", operation, user_id, account.id)
    return {"account": _mail_account_dict(account)}


def _mail_account_id(ident: str) -> int:
    # Parsed by hand: a framework validation error can echo the path segment.
    if not ident.isascii() or not ident.isdigit() or len(ident) > 18:
        raise _MailAccountRefusal(404, "Mail account not found")
    return int(ident)


async def _mail_accounts_gate(user_id: str, *, write: bool) -> None:
    if _config is None or not _config.db_path:
        raise _MailAccountRefusal(503, "Config not loaded")
    if not _config.mail_accounts.enabled:
        raise _MailAccountRefusal(404, "Not found")
    if write:
        refusal = await asyncio.to_thread(_web_vault_refusal, user_id)
        if refusal:
            raise _MailAccountRefusal(403, refusal)


async def _write_mail_account(request: Request, user_id: str, operation: str,
                              ident: str | None = None):
    from istota.credentials.store import SecretKeyMissingError, SecretKeyTooWeakError
    from istota.mail.accounts import MailAccountError

    try:
        await _mail_accounts_gate(user_id, write=True)
        account_id = _mail_account_id(ident) if ident is not None else None
        fields, passwords = {}, {}
        if operation in ("create", "update"):
            try:
                raw = await read_bounded_body(request, _MAIL_ACCOUNT_BODY_LIMIT)
            except BodyError as exc:
                raise _MailAccountRefusal(exc.status, exc.message) from None
            fields, passwords = _parse_mail_account_body(raw, create=operation == "create")
        result = await asyncio.to_thread(
            _mail_account_change, user_id, operation, account_id, fields, passwords,
        )
        return JSONResponse(result, headers=_NO_STORE)
    except _MailAccountRefusal as exc:
        return exc.response()
    except MailAccountError as exc:
        status = {"slug_taken": 409, "not_found": 404}.get(exc.reason, 400)
        field = _MAIL_ACCOUNT_FIELD_NAMES.get(exc.field, exc.field) if exc.field else None
        return _MailAccountRefusal(status, str(exc), field, exc.reason).response()
    except (SecretKeyMissingError, SecretKeyTooWeakError):
        return _MailAccountRefusal(503, "The credential store is not configured.").response()
    except Exception as exc:
        logger.error("mail account write failed: %s", type(exc).__name__)
        return _MailAccountRefusal(500, "The mail account could not be updated").response()


def _mail_accounts_listing(user_id: str) -> dict:
    from istota import db
    from istota.mail import accounts

    settings = _config.mail_accounts
    with db.get_db(_config.db_path) as conn:
        rows = accounts.list_accounts(conn, user_id)
    return {
        "enabled": True, "allow_send": settings.allow_send,
        "max_per_user": settings.max_per_user, "refusal": _web_vault_refusal(user_id),
        "accounts": [_mail_account_dict(account) for account in rows],
    }


@api_router.get("/settings/mail-accounts")
async def settings_mail_accounts(user: dict = Depends(_require_api_auth)):
    try:
        await _mail_accounts_gate(user["username"], write=False)
        return JSONResponse(await asyncio.to_thread(_mail_accounts_listing, user["username"]),
                            headers=_NO_STORE)
    except _MailAccountRefusal as exc:
        return exc.response()
    except Exception as exc:
        logger.error("mail account read failed: %s", type(exc).__name__)
        return _MailAccountRefusal(500, "The mail accounts could not be loaded").response()


@api_router.post("/settings/mail-accounts")
async def settings_mail_account_create(request: Request, user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    return await _write_mail_account(request, user["username"], "create")


@api_router.patch("/settings/mail-accounts/{ident}")
async def settings_mail_account_update(ident: str, request: Request,
                                       user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    return await _write_mail_account(request, user["username"], "update", ident)


@api_router.delete("/settings/mail-accounts/{ident}")
async def settings_mail_account_delete(ident: str, request: Request,
                                       user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    return await _write_mail_account(request, user["username"], "delete", ident)


def _request_mail_account_test(user_id: str, account_id: int) -> str:
    from istota import db
    from istota.mail import account_tests, accounts

    with db.get_db(_config.db_path) as conn:
        if accounts.get_account_by_id(conn, user_id, account_id) is None:
            raise _MailAccountRefusal(404, "Mail account not found")
    return account_tests.request_test(_config, user_id, account_id)


@api_router.post("/settings/mail-accounts/{ident}/test")
async def settings_mail_account_test(ident: str, user: dict = Depends(_require_api_auth),
                                     _csrf: None = Depends(_verify_origin)):
    """Leave a connection test for the daemon, which signs in; 202 with its id."""
    from istota.mail import account_tests

    try:
        await _mail_accounts_gate(user["username"], write=True)
        account_id = _mail_account_id(ident)
        request_id = await asyncio.to_thread(
            _request_mail_account_test, user["username"], account_id,
        )
        return JSONResponse({"request_id": request_id}, status_code=202, headers=_NO_STORE)
    except _MailAccountRefusal as exc:
        return exc.response()
    except account_tests.TooManyRequests:
        return _MailAccountRefusal(429, "A test is already waiting for an answer").response()
    except account_tests.RateLimited as exc:
        return _MailAccountRefusal(
            429, "Too many tests in the past hour", extra={"retry_after": exc.retry_after},
        ).response()
    except Exception as exc:
        logger.error("mail account test request failed: %s", type(exc).__name__)
        return _MailAccountRefusal(500, "The test could not be requested").response()


@api_router.get("/settings/mail-accounts/test-requests/{request_id}")
async def settings_mail_account_test_state(request_id: str,
                                           user: dict = Depends(_require_api_auth)):
    """A test's state; another user's id, or one already read, is `unknown`."""
    from istota.mail import account_tests

    try:
        await _mail_accounts_gate(user["username"], write=False)
        state = await asyncio.to_thread(
            account_tests.read_answer, _config, user["username"], request_id,
        )
        return JSONResponse(state, headers=_NO_STORE)
    except _MailAccountRefusal as exc:
        return exc.response()
    except Exception as exc:
        logger.error("mail account test read failed: %s", type(exc).__name__)
        return _MailAccountRefusal(500, "The test could not be read").response()


# --- Shared with Istota: ICS feeds (open-protocol sharing) -------------------
#
# A feed's address is a bearer secret: the body is parsed by hand (a declared
# model's 422 would echo it), no answer carries it, and a refusal is a fixed
# message per reason code. The one validating fetch runs in a worker thread
# through `sharing.ics`, which goes through the guarded HTTP client.

_FEED_REFUSALS = {
    "invalid_url": "That is not a calendar address Istota can use.",
    "host_refused": "Istota cannot reach that host.",
    "not_a_calendar": "That address did not return a calendar.",
    "too_large": "That calendar is too large.",
    "redirect_refused": "That address redirects too many times.",
    "connection_failed": "Istota could not connect to that host.",
    "timeout": "That host did not answer in time.",
    "too_many_feeds": "You have reached the limit of calendar feeds on this server.",
}


def _feed_refusal_message(code: str) -> str:
    if code in _FEED_REFUSALS:
        return _FEED_REFUSALS[code]
    if code.startswith("http_"):
        return "That address answered with an error."
    return "The calendar could not be added."


def _shared_feed_dict(source) -> dict:
    return {
        "id": source.id, "host": source.remote_host, "name": source.extras.get("name"),
        "state": source.state, "last_reason": source.last_reason,
        "last_ok_at": _iso_utc(source.last_ok_at), "created_at": _iso_utc(source.created_at),
    }


def _ocm_people(source) -> dict:
    """Who offered a share: owner and sharer by federated id and display name, the sender's words.

    ``shared_by`` is null when the owner shared it themselves. Display names
    are stored from offers since #849; an older row has none.
    """
    extras = source.extras

    def text(key):
        value = extras.get(key)
        return value if isinstance(value, str) and value else None

    owner, shared_by = text("owner"), text("shared_by")
    return {
        "owner": owner, "owner_display_name": text("owner_display_name"),
        "shared_by": shared_by if shared_by and shared_by != owner else None,
        "shared_by_display_name": (text("shared_by_display_name")
                                   if shared_by and shared_by != owner else None),
    }


def _ocm_offer_dict(source) -> dict:
    """An offer as the card shows it: the sender's words and host, never the WebDAV base.

    ``signed`` is null on an offer stored before receiving recorded it.
    """
    signed = source.extras.get("sender_signed")
    return {
        "id": source.id, "name": source.extras.get("name"), **_ocm_people(source),
        "host": source.remote_host, "reoffer": source.state != "pending",
        "signed": signed if isinstance(signed, bool) else None,
        "created_at": _iso_utc(source.created_at),
    }


def _ocm_share_dict(source) -> dict:
    """An accepted share: its name, people and host, the access the provider reports.

    ``kind`` is ``file`` or ``folder`` once the root has been read (at accept
    since #849, or the first time it is opened), else null.
    """
    kind = source.extras.get("root_kind")
    accepted = source.extras.get("accepted_at")
    return {
        "id": source.id, "name": source.extras.get("name"), **_ocm_people(source),
        "host": source.remote_host, "access": source.access, "state": source.state,
        "kind": kind if kind in ("file", "folder") else None,
        "last_reason": source.last_reason, "created_at": _iso_utc(source.created_at),
        "accepted_at": _iso_utc(accepted) if isinstance(accepted, str) else None,
    }


# How each refusal of an accept, decline or remove answers over HTTP; the
# text is `sharing.ocm`'s fixed message.
_OCM_ACTION_STATUS = {
    "isolation": 403,
    "not_found": 404,
    "not_waiting": 409,
    "not_active": 409,
    "offer_changed": 409,
    "share_unopened": 409,
    "credential_refused": 409,
    "share_unreachable": 502,
    "unavailable": 503,
}


def _ocm_action(action: str, user_id: str, source_id: int, allow_scheduled: bool) -> dict:
    from istota import db
    from istota.credentials import names
    from istota.sharing import ocm, sources

    with db.get_db(_config.db_path) as conn:
        if action == "accept":
            result = ocm.accept(conn, _config, source_id, user_id, allow_scheduled=allow_scheduled,
                                sandboxed=names.tasks_sandboxed(_config))
        elif action == "decline":
            result = ocm.decline(conn, _config, source_id, user_id)
        else:
            result = ocm.remove(conn, _config, source_id, user_id)
        source = sources.get_source(conn, source_id, user_id)
    return {"share": _ocm_share_dict(source), "notified": result.notified}


async def _run_ocm_action(action: str, ident: str, user: dict, allow_scheduled: bool = False):
    from istota.sharing import ocm

    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    if not ident.isascii() or not ident.isdigit() or len(ident) > 18:
        return _sharing_refusal(404, "not_found", "That folder share was not found.")
    try:
        body = await asyncio.to_thread(_ocm_action, action, user["username"], int(ident),
                                       allow_scheduled)
    except ocm.ShareActionRefused as refused:
        return _sharing_refusal(_OCM_ACTION_STATUS.get(refused.code, 409), refused.code,
                                str(refused))
    except Exception as exc:
        logger.error("folder share %s failed: %s", action, type(exc).__name__)
        return _sharing_refusal(500, "error", "The folder share could not be changed.")
    return JSONResponse(body, headers=_NO_STORE)


def _sharing_listing(user_id: str) -> dict:
    from istota import db
    from istota.credentials import store as secrets_store
    from istota.sharing import sources

    from istota.sharing import events

    from istota.notifications.resolvers import shared_source

    ocm = None
    with db.get_db(_config.db_path) as conn:
        feeds = sources.sources_for_user(conn, user_id, kinds=("ics_feed",))
        feed_link = events.token_info(conn, user_id)
        if feed_link is not None:
            feed_link = {key: _iso_utc(value) for key, value in feed_link.items()}
        receiving = bool(_config.sharing.ocm.enabled and _config.site.hostname)
        shares = sources.sources_for_user(conn, user_id, kinds=("ocm_share",))
        # With OCM off the section stays while shares do, so they can still
        # be removed; no new offer can arrive then, so none are listed.
        if receiving or shares:
            ocm = {
                "enabled": receiving,
                "federated_id": f"{user_id}@{_config.site.hostname}" if receiving else None,
                "pending": ([_ocm_offer_dict(offer) for offer in shared_source.waiting(conn, user_id)]
                            if receiving else []),
                "shares": [_ocm_share_dict(share) for share in shares],
                "accept_refusal": _web_vault_refusal(user_id),
            }
    profile = user_profiles.get_profile(_config.db_path, user_id)
    delivery = profile.calendar_delivery if profile is not None else "invite"
    return {
        "feeds": [_shared_feed_dict(feed) for feed in feeds],
        "max_feeds": _config.sharing.ics_max_feeds_per_user,
        "can_add": secrets_store.secret_key_available(),
        # Istota's own calendar. The feed link's token is shown once, when made.
        "calendar": {
            "delivery": delivery,
            "effective_delivery": events.effective_delivery(_config, delivery),
            "email_enabled": bool(_config.email.enabled),
            "feed": feed_link,
            "can_link": bool(_config.site.hostname),
            "reachable_elsewhere": events.feed_reachable_elsewhere(_config),
        },
        # Folders shared over OCM. Absent while OCM is off, so the card hides
        # the federated id.
        "ocm": ocm,
    }


def _add_shared_feed(user_id: str, url: str) -> dict:
    from istota import db
    from istota.sharing import ics, sources

    with db.get_db(_config.db_path) as conn:
        source_id = ics.add_feed(conn, _config, user_id, url)
        conn.commit()
        return _shared_feed_dict(sources.get_source(conn, source_id, user_id))


def _remove_shared_feed(user_id: str, source_id: int) -> bool:
    from istota import db
    from istota.sharing import ics

    with db.get_db(_config.db_path) as conn:
        removed = ics.remove_feed(conn, user_id, source_id)
        conn.commit()
    return removed


def _sharing_refusal(status: int, reason: str, detail: str, **extra) -> JSONResponse:
    return JSONResponse({"detail": detail, "reason": reason, **extra},
                        status_code=status, headers=_NO_STORE)


@api_router.get("/settings/sharing")
async def settings_sharing(user: dict = Depends(_require_api_auth)):
    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    try:
        listing = await asyncio.to_thread(_sharing_listing, user["username"])
    except Exception as exc:
        logger.error("shared sources read failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The shared calendars could not be loaded")
    return JSONResponse(listing, headers=_NO_STORE)


@api_router.post("/settings/sharing/feeds")
async def settings_sharing_feed_add(request: Request, user: dict = Depends(_require_api_auth),
                                    _csrf: None = Depends(_verify_origin)):
    from istota.credentials import store as secrets_store
    from istota.sharing import ics, sources

    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    try:
        raw = await read_bounded_body(request, 8 * 1024)
        body = json.loads(raw)
    except BodyError as exc:
        return _sharing_refusal(exc.status, "invalid_body", exc.message)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _sharing_refusal(400, "invalid_body", "The request body is not JSON")
    if not isinstance(body, dict) or set(body) != {"url"} or not isinstance(body["url"], str):
        return _sharing_refusal(400, "invalid_body", "The request needs a url and nothing else")
    if not secrets_store.secret_key_available():
        return _sharing_refusal(503, "unavailable", "The credential store is not configured")
    try:
        feed = await asyncio.to_thread(_add_shared_feed, user["username"], body["url"])
    except sources.SourceExists as exc:
        return _sharing_refusal(409, "already_subscribed",
                                "You are already subscribed to that calendar.", id=exc.source_id)
    except ics.FeedError as exc:
        return _sharing_refusal(400, exc.code, _feed_refusal_message(exc.code))
    except Exception as exc:
        logger.error("shared feed add failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The calendar could not be added.")
    return JSONResponse({"feed": feed}, status_code=201, headers=_NO_STORE)


@api_router.delete("/settings/sharing/feeds/{ident}")
async def settings_sharing_feed_remove(ident: str, user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    # Parsed by hand, as `_mail_account_id` is: a validation error echoes the segment.
    if not ident.isascii() or not ident.isdigit() or len(ident) > 18:
        return _sharing_refusal(404, "not_found", "Calendar not found")
    try:
        removed = await asyncio.to_thread(_remove_shared_feed, user["username"], int(ident))
    except Exception as exc:
        logger.error("shared feed remove failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The calendar could not be removed.")
    if not removed:
        return _sharing_refusal(404, "not_found", "Calendar not found")
    return JSONResponse({"removed": True}, headers=_NO_STORE)


def _issue_calendar_feed(user_id: str) -> str:
    from istota import db
    from istota.sharing import events

    with db.get_db(_config.db_path) as conn:
        token = events.issue_token(conn, user_id)
        conn.commit()
    return events.feed_url(_config, token)


def _revoke_calendar_feed(user_id: str) -> bool:
    from istota import db
    from istota.sharing import events

    with db.get_db(_config.db_path) as conn:
        removed = events.revoke_token(conn, user_id)
        conn.commit()
    return removed


@api_router.post("/settings/sharing/calendar-feed")
async def settings_sharing_calendar_feed(user: dict = Depends(_require_api_auth),
                                         _csrf: None = Depends(_verify_origin)):
    """Make the user's Istota calendar feed link, or replace it; the URL is shown this once."""
    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    if not _config.site.hostname:
        return _sharing_refusal(503, "no_hostname", "This server has no public name to link to.")
    try:
        url = await asyncio.to_thread(_issue_calendar_feed, user["username"])
    except Exception as exc:
        logger.error("calendar feed link failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The feed link could not be made.")
    return JSONResponse({"url": url}, status_code=201, headers=_NO_STORE)


@api_router.delete("/settings/sharing/calendar-feed")
async def settings_sharing_calendar_feed_remove(user: dict = Depends(_require_api_auth),
                                                _csrf: None = Depends(_verify_origin)):
    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    try:
        removed = await asyncio.to_thread(_revoke_calendar_feed, user["username"])
    except Exception as exc:
        logger.error("calendar feed link removal failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The feed link could not be removed.")
    if not removed:
        return _sharing_refusal(404, "not_found", "There is no feed link.")
    return JSONResponse({"removed": True}, headers=_NO_STORE)


def _set_calendar_delivery(user_id: str, delivery: str) -> None:
    user_profiles.ensure_profile(_config.db_path, user_id)
    user_profiles.update_profile(_config.db_path, user_id, calendar_delivery=delivery)


@api_router.put("/settings/sharing/delivery")
async def settings_sharing_delivery(request: Request, user: dict = Depends(_require_api_auth),
                                    _csrf: None = Depends(_verify_origin)):
    """How events on Istota's calendar reach the user: ``invite`` or ``feed``."""
    if _config is None or not _config.db_path:
        return _sharing_refusal(503, "unavailable", "Config not loaded")
    try:
        body = json.loads(await read_bounded_body(request, 1024))
    except BodyError as exc:
        return _sharing_refusal(exc.status, "invalid_body", exc.message)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _sharing_refusal(400, "invalid_body", "The request body is not JSON")
    if (not isinstance(body, dict) or set(body) != {"delivery"}
            or body["delivery"] not in user_profiles.CALENDAR_DELIVERY_VALUES):
        return _sharing_refusal(400, "invalid_body", "The request needs a delivery of invite or feed")
    try:
        await asyncio.to_thread(_set_calendar_delivery, user["username"], body["delivery"])
    except Exception as exc:
        logger.error("calendar delivery update failed: %s", type(exc).__name__)
        return _sharing_refusal(500, "error", "The choice could not be saved.")
    return JSONResponse({"delivery": body["delivery"]}, headers=_NO_STORE)


@api_router.post("/settings/sharing/folders/{ident}/accept")
async def settings_sharing_folder_accept(ident: str, request: Request,
                                         user: dict = Depends(_require_api_auth),
                                         _csrf: None = Depends(_verify_origin)):
    """Accept a folder offer, or a re-offer of an active share.

    The body is ``{"allow_scheduled": bool}``, the accept dialog's checkbox,
    parsed by hand. The PROPFIND and the sender's notification are outbound
    HTTP from this process, not a message send, so they run here.
    """
    try:
        body = json.loads(await read_bounded_body(request, 1024))
    except BodyError as exc:
        return _sharing_refusal(exc.status, "invalid_body", exc.message)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _sharing_refusal(400, "invalid_body", "The request body is not JSON")
    if (not isinstance(body, dict) or set(body) != {"allow_scheduled"}
            or type(body["allow_scheduled"]) is not bool):
        return _sharing_refusal(400, "invalid_body", "The request needs allow_scheduled and nothing else")
    return await _run_ocm_action("accept", ident, user, body["allow_scheduled"])


@api_router.post("/settings/sharing/folders/{ident}/decline")
async def settings_sharing_folder_decline(ident: str, user: dict = Depends(_require_api_auth),
                                          _csrf: None = Depends(_verify_origin)):
    return await _run_ocm_action("decline", ident, user)


@api_router.delete("/settings/sharing/folders/{ident}")
async def settings_sharing_folder_remove(ident: str, user: dict = Depends(_require_api_auth),
                                         _csrf: None = Depends(_verify_origin)):
    return await _run_ocm_action("remove", ident, user)


@api_router.get("/settings/credentials")
async def settings_credentials(user: dict = Depends(_require_api_auth)) -> dict:
    return await asyncio.to_thread(_credential_settings, user["username"])


@api_router.post("/settings/credentials/grant-existing")
async def settings_credentials_grant_existing(
    user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin),
) -> dict:
    return await asyncio.to_thread(_credential_settings, user["username"], "existing")


_STEP_UP_LABELS = {
    "export": "export your credentials",
    "recovery_reveal": "show recovery codes",
    "backup_recipient": "change your credential backup recipient",
    "history_restore": "restore credential history",
    "history_purge": "permanently delete credential history",
    "admin_config_change": "change this instance's configuration",
    "admin_briefing_delete": "delete a briefing",
    "admin_cron_delete": "delete a scheduled job",
    "admin_browser_console": "open a user's browser console",
    "admin_config_backup": "download a backup of this instance's configuration and credentials",
}
# Codes that guard no vault: an admin may ask for one without the vault gate.
_ADMIN_STEP_UP_ACTIONS = frozenset({"admin_config_change", "admin_briefing_delete", "admin_cron_delete",
                                    "admin_browser_console", "admin_config_backup"})
# Actions the account password may confirm where the install can mail a code.
# Opt-in, so a new action takes the code: for the vault the mailbox is the
# second factor, since a phished password must not export or reveal it
# (credentials-single-store's decision). Without mail every action takes the
# password, the only proof left.
# The installation backup takes the password too, unlike a vault export: it is
# the recovery file, and an install whose mail is configured but not
# delivering would otherwise have no way to make one.
_PASSWORD_STEP_UP_ACTIONS = _ADMIN_STEP_UP_ACTIONS


def _step_up_session(request: Request) -> str:
    # Older signed sessions have no identifier; seed it once on first use.
    if not request.session.get("session_id"):
        request.session["session_id"] = secrets.token_hex(16)
    return request.session["session_id"]


def _web_vault_refusal(user_id: str) -> str | None:
    """The credential gate as this process must ask it: with the daemon's
    sandbox verdict, since tasks run there and not in this container."""
    from istota.credentials import names

    return names.vault_isolation_refusal(_config, user_id, sandboxed=names.tasks_sandboxed(_config))


async def _credential_isolation(user_id: str):
    if _config is None or not _config.db_path:
        raise HTTPException(status_code=503, detail="config not loaded")
    refusal = await asyncio.to_thread(_web_vault_refusal, user_id)
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)


async def _credential_json(request: Request) -> dict:
    from istota.credentials.local import LocalCredentialError
    try:
        body = await _read_credential_body(request)
    except LocalCredentialError:
        raise HTTPException(status_code=400, detail="invalid request body") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected an object")
    return body


def _send_step_up(config, user_id, action, code, name, ip):
    try:
        identity = web_auth.get_identity(config.db_path, user_id)
        profile = user_profiles.get_profile(config.db_path, user_id)
        if identity is None or profile is None:
            return
        label = _STEP_UP_LABELS[action]
        if name:
            label += f" for {name}"
        message = web_auth_mail.build_step_up_email(config.bot_name, profile.display_name, code, label,
                                                   config.web.auth_step_up_ttl_minutes, ip)
        web_auth_mail.send_auth_email(config, identity.email, *message)
    except Exception:
        logger.warning("Requested confirmation code could not be sent")


def _no_step_up_method(user_id: str) -> str:
    """What a user with no password on an install with no mail can do about it.

    A password link opens only where email sign-in is on (`/auth/reset` 404s
    otherwise), so the advice follows `[web] auth`.
    """
    lead = ("Mail isn't set up on this install, so this is confirmed with your account password, "
            "and your account has none.")
    if _config.web.has_method("email"):
        return f"{lead} Ask the operator for a password link (istota auth reset {user_id} --print-link) or to set up mail."
    return (f"{lead} A password needs email sign-in enabled on this install; ask the operator to enable it, "
            "or to set up mail for confirmation codes.")


def _step_up_methods(identity, action: str) -> list[str]:
    """How this identity may confirm ``action``, the default first.

    Where the install can mail, a code, plus the password ahead of it for an
    action in `_PASSWORD_STEP_UP_ACTIONS`; without mail, the password alone.
    The one rule issuing and redeeming both read.
    """
    can_mail = web_auth_mail.can_send(_config)
    methods = []
    if identity.password_hash and (action in _PASSWORD_STEP_UP_ACTIONS or not can_mail):
        methods.append("password")
    if can_mail:
        methods.append("email")
    return methods


def _email_hint(email: str) -> str:
    return email[0] + "•••@" + email.rsplit("@", 1)[-1]


def _step_up_mail_refusal(retry_after_seconds: int) -> JSONResponse:
    minutes = max(1, -(-retry_after_seconds // 60))
    unit = "minute" if minutes == 1 else "minutes"
    return JSONResponse(
        {"detail": f"Too many confirmation codes requested. Try again in {minutes} {unit}.",
         "reason": "mail_budget", "retry_after": retry_after_seconds},
        status_code=429, headers={"Cache-Control": "no-store", "Retry-After": str(retry_after_seconds)})


@api_router.post("/settings/step-up")
async def settings_step_up(request: Request, user: dict = Depends(_require_api_auth),
                           _csrf: None = Depends(_verify_origin)):
    body = await _credential_json(request)
    action, name, requested = body.get("action"), body.get("name"), body.get("method")
    if action in _ADMIN_STEP_UP_ACTIONS:
        # These codes guard no vault, so the vault's isolation gate does not
        # apply; being an admin does.
        if not _user_is_web_admin(user["username"]):
            raise _ForbiddenException("admin only")
    else:
        await _credential_isolation(user["username"])
    if (not isinstance(action, str) or action not in web_auth.STEP_UP_ACTIONS
            or (name is not None and (not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_.-]{1,128}", name)))):
        raise HTTPException(status_code=400, detail="invalid confirmation action")
    identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, user["username"])
    if identity is None or identity.disabled:
        raise HTTPException(status_code=403, detail="step_up_unavailable")
    methods = _step_up_methods(identity, action)
    if not methods:
        raise HTTPException(status_code=403, detail=_no_step_up_method(user["username"]))
    if requested is None:
        method = methods[0]
    elif requested in methods:
        method = requested
    else:
        raise HTTPException(status_code=400, detail="That confirmation method is not available.")
    policy = web_auth.policy_from_config(_config)
    session_key = _step_up_session(request)
    payload = {"method": method, "methods": methods}
    if "email" in methods:
        payload["email_hint"] = _email_hint(identity.email)
    if method == "password":
        issued = await asyncio.to_thread(web_auth.start_password_step_up, _config.db_path, policy,
                                         user["username"], action, session_key)
        if issued is None:
            raise HTTPException(status_code=403, detail=_no_step_up_method(user["username"]))
        payload["request_id"], payload["expires_at"] = issued
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    try:
        issued = await asyncio.to_thread(web_auth.start_step_up, _config.db_path, policy,
                                         user["username"], action, session_key)
    except web_auth.StepUpMailBudgetSpent as spent:
        return _step_up_mail_refusal(spent.retry_after_seconds)
    if issued is None:
        raise HTTPException(status_code=403, detail="step_up_unavailable")
    request_id, code = issued
    payload["request_id"] = request_id
    payload["expires_at"] = web_auth._timestamp(_config.web.auth_step_up_ttl_minutes * 60)
    response = JSONResponse(payload, headers={"Cache-Control": "no-store"})
    response.background = BackgroundTask(_send_step_up, _config, user["username"], action, code, name,
                                         _client_ip(request))
    return response


async def _redeem_password_step_up(request: Request, identity, action: str, proof: dict) -> str:
    """The login form's admission and KDF slots, then the redeem; never logs the password."""
    password = proof.get("password")
    if not isinstance(password, str) or not password:
        return "dead"
    policy = web_auth.policy_from_config(_config)
    ip = _client_ip(request)
    started = time.monotonic()
    reason = "throttled"
    admitted = _admit_password_request(identity.email, ip, policy)
    if admitted is not None:
        reason = await _run_password_work(
            web_auth.redeem_password_step_up, _config.db_path, policy, proof.get("request_id"),
            identity.user_id, action, _step_up_session(request), password, ip=ip)
        if reason == "ok":
            # A right password is not a sign-in attempt: hand the slot back.
            _release_password_request(identity.email, ip, admitted)
    if reason != "ok":
        await asyncio.sleep(max(0, _LOGIN_FAILURE_SECONDS - (time.monotonic() - started)))
    return reason


_STEP_UP_REFUSALS = {
    ("email", "bad"): "That code was not accepted. Try again.",
    ("email", "dead"): "That code has expired. Request a new code.",
    ("password", "bad"): "That password was not accepted. Try again.",
    ("password", "dead"): "This confirmation has expired. Start again.",
    ("password", "throttled"): "Too many attempts. Wait a few minutes and try again.",
}


async def _require_step_up(request: Request, body: dict, action: str) -> JSONResponse | None:
    user_id = _require_api_auth(request)["username"]
    identity = await asyncio.to_thread(web_auth.get_identity, _config.db_path, user_id)
    reason, method = "unavailable", None
    detail = ("This needs a code sent to your sign-in email address, and your account has none. "
              "Ask the operator to add one.")
    if identity is not None and not identity.disabled:
        proof = body.get("step_up")
        if not isinstance(proof, dict):
            proof = {}
        methods = _step_up_methods(identity, action)
        # The proof names its method; a request row answers only its own.
        if "code" in proof and "email" in methods:
            method = "email"
        elif "password" in proof and "password" in methods:
            method = "password"
        else:
            method = methods[0] if methods else None
        if method == "password":
            reason = await _redeem_password_step_up(request, identity, action, proof)
        elif method == "email":
            reason = await asyncio.to_thread(web_auth.redeem_step_up, _config.db_path,
                                             proof.get("request_id"), user_id, action,
                                             _step_up_session(request), proof.get("code"))
        else:
            detail = _no_step_up_method(user_id)
    if reason == "ok":
        return None
    detail = _STEP_UP_REFUSALS.get((method, reason), detail)
    return JSONResponse({"detail": detail, "field": "password" if method == "password" else "code",
                         "reason": reason}, status_code=403, headers={"Cache-Control": "no-store"})


def _credential_rows(rows: list[dict]) -> JSONResponse:
    """Each row's `at` is a naive UTC column default; the page needs it as an instant."""
    rows = [{**row, "at": _iso_utc(row["at"])} for row in rows]
    return JSONResponse(rows, headers={"Cache-Control": "no-store"})


@api_router.get("/settings/credentials/activity")
async def settings_credential_activity(user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import audit
    await _credential_isolation(user["username"])
    def read():
        with db.get_db(_config.db_path) as conn:
            return audit.recent(conn, user["username"])
    return _credential_rows(await asyncio.to_thread(read))


@api_router.get("/settings/credentials/deleted")
async def settings_credential_deleted(user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    from istota.credentials import store
    await _credential_isolation(user["username"])
    return _credential_rows(await asyncio.to_thread(store.list_deleted, _config.db_path, user["username"]))


@api_router.get("/settings/credentials/{name}/history")
async def settings_credential_history(name: str, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    from istota.credentials import store
    await _credential_isolation(user["username"])
    return _credential_rows(await asyncio.to_thread(store.list_history, _config.db_path, user["username"], name))


@api_router.post("/settings/credentials/history/{history_id}/restore")
async def settings_credential_restore(history_id: int, request: Request, user: dict = Depends(_require_api_auth),
                                      _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import audit, store
    await _credential_isolation(user["username"])
    body = await _credential_json(request)
    refusal = await _require_step_up(request, body, "history_restore")
    if refusal is not None:
        return refusal
    def restore():
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            restored = store.restore_history(_config.db_path, user["username"], history_id,
                                             actor=f"restore:{user['username']}", connection=conn)
            audit.record(conn, user["username"], action="restore", actor=f"web:{user['username']}",
                         name=restored[0], detail={"fields": len(restored)})
            return restored
    try:
        restored = await asyncio.to_thread(restore)
    except ValueError as exc:
        if str(exc) in {"history_name_taken", "history_not_found"}:
            raise HTTPException(status_code=409 if str(exc) == "history_name_taken" else 404, detail=str(exc)) from None
        raise
    return {"restored": restored}


@api_router.delete("/settings/credentials/{name}/history")
async def settings_credential_history_purge(name: str, request: Request, user: dict = Depends(_require_api_auth),
                                           _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import audit, store
    await _credential_isolation(user["username"])
    body = await _credential_json(request)
    refusal = await _require_step_up(request, body, "history_purge")
    if refusal is not None:
        return refusal
    def purge():
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            count = store.purge_history(_config.db_path, user["username"], name, connection=conn)
            audit.record(conn, user["username"], action="history_purge", actor=f"web:{user['username']}",
                         name=name, detail={"versions": count})
            return count
    return {"purged": await asyncio.to_thread(purge)}


@api_router.post("/settings/credentials/{name}/recovery")
async def settings_generated_recovery(name: str, request: Request, user: dict = Depends(_require_api_auth),
                                       _csrf: None = Depends(_verify_origin)):
    from istota import db
    from istota.credentials import audit, generated
    from istota.credentials import names as secrets_vault
    username = user["username"]
    await _credential_isolation(username)
    body = await _credential_json(request)
    refusal = await _require_step_up(request, body, "recovery_reveal")
    if refusal is not None:
        return refusal
    def read():
        with db.get_db(_config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            codes = generated.read_recovery(conn, username, name)
            if codes is not None:
                audit.record(conn, username, action="reveal", actor=f"web:{username}", name=name)
            return codes, generated.recovery_state(conn, username, name)
    codes, state = await asyncio.to_thread(read)
    if codes is None:
        raise HTTPException(status_code=404, detail="no recovery codes are stored for that credential")
    logger.info("recovery codes viewed via settings: %s by %s", secrets_vault._label(name), secrets_vault._label(username))
    return JSONResponse({"codes": codes.splitlines(), "spent": state["spent"], "format": state["format"]},
                        headers={"Cache-Control": "no-store"})


@api_router.put("/settings/credentials/{name}")
async def settings_credential_grant(
    name: str, payload: dict, user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    return await asyncio.to_thread(_credential_settings, user["username"], "save", name, payload)


@api_router.delete("/settings/credentials/{name}")
async def settings_credential_revoke(
    name: str, user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin),
) -> dict:
    return await asyncio.to_thread(_credential_settings, user["username"], "delete", name)


@api_router.delete("/settings/credentials/{name}/value")
async def settings_credential_delete(
    name: str, user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin),
) -> dict:
    """Remove the user's stored value, binding and grant together.

    For a KeePassXC credential this removes the stored copy, which the next sync
    brings back if the entry is still in the file. For one added in Istota it is
    a real deletion: no source writes it again. A generated one is retired: its
    KeePass copy goes too, and the sync does not import it back (ISSUE-686).
    """
    from istota import db
    from istota.credentials import generated
    from istota.credentials import store as secrets_store
    from istota.credentials import names as secrets_vault

    if _config is None or not _config.db_path:
        raise HTTPException(status_code=503, detail="config not loaded")
    if name.startswith("forge."):
        raise HTTPException(status_code=400, detail="Deployment credentials are managed in configuration")
    refusal = await asyncio.to_thread(_web_vault_refusal, user["username"])
    if refusal:
        raise HTTPException(status_code=403, detail=refusal)
    def _is_generated() -> bool:
        from istota.credentials.broker.bindings import credential_name
        # A field name too: deleting `generated_x_url` must retire the whole
        # credential, or the sync imports the copy back.
        with db.get_db(_config.db_path) as conn:
            return generated.is_generated(conn, user["username"],
                                          credential_name(conn, user["username"], name))

    if await asyncio.to_thread(_is_generated):
        deleted = await asyncio.to_thread(generated.retire, _config, user["username"], name, actor=f"web:{user['username']}")
    else:
        def delete():
            from istota.credentials import audit
            with db.get_db(_config.db_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                removed = secrets_store.delete_secret(_config.db_path, user["username"], "vault_entries", name,
                                                      all_fields=True, connection=conn, actor=f"web:{user['username']}")
                if removed:
                    audit.record(conn, user["username"], action="delete", actor=f"web:{user['username']}", name=name)
                return removed
        deleted = await asyncio.to_thread(delete)
    if deleted:
        logger.info("credential deleted via settings: %s", secrets_vault._label(name))
    return {"ok": True, "deleted": deleted}


#: How many shared-credential names the settings card carries. A cap rather
#: than the whole list, because the namespace is the user's own to fill and a
#: card rendering four hundred names is a page nobody can read past. The count
#: beside it is uncapped, so a cut list still adds up.
VAULT_ENTRY_NAMES_SHOWN = 50


def _visible_modules(cfg) -> list[str]:
    """Module names a settings form may offer: experimental ones only behind their flag."""
    from istota.modules import EXPERIMENTAL_MODULES, MODULE_NAMES

    out = []
    for name in sorted(MODULE_NAMES):
        flag = EXPERIMENTAL_MODULES.get(name)
        if flag and (cfg is None or not cfg.experimental.is_enabled(flag)):
            continue
        out.append(name)
    return out


@api_router.get("/settings/modules")
async def settings_modules(user: dict = Depends(_require_api_auth)) -> dict:
    """Module registry + per-user enabled state.

    Modules are on by default. The web UI uses this to render the
    "Disabled modules" multiselect in /settings → Preferences and to gate
    each module's settings page with a banner.

    Experimental modules (entries in ``EXPERIMENTAL_MODULES``) are hidden
    unless the operator has enabled the matching ``module_<name>`` flag
    via ``[experimental] features`` — they shouldn't appear in the
    settings UI on standard installs.

    ``skills`` is what the "Disabled skills" picker offers: the skills this
    user's tasks can load, with the user's own disabled ones kept in so they
    can be turned back on (ISSUE-793).
    """
    if not _config:
        modules = _visible_modules(None)
        return {
            "modules": modules,
            "disabled": [],
            "enabled_for_user": {m: True for m in modules},
            "skills": [],
        }

    username = user["username"]
    modules = _visible_modules(_config)
    uc = _config.get_user(username)
    disabled = list(uc.disabled_modules) if uc else []
    return {
        "modules": modules,
        "disabled": [m for m in disabled if m in modules],
        "enabled_for_user": {
            m: _config.is_module_enabled(username, m) for m in modules
        },
        "skills": await asyncio.to_thread(_settings_skill_options, _config, username),
    }


def _user_skill_index(config, user_id: str) -> dict:
    """The skills this user's tasks can load, by name, sorted.

    The user's own disabled skills stay in. Empty when the index cannot be
    read, so a page that needs it shows nothing rather than failing.
    """
    from istota.skills._loader import load_skill_index, user_skill_names

    try:
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        names = user_skill_names(config, user_id, index, count_user_disabled=False)
        return {name: index[name] for name in names}
    except Exception:
        logger.warning("settings: skill index unavailable", exc_info=True)
        return {}


def _settings_skill_options(config, user_id: str) -> list[str]:
    return list(_user_skill_index(config, user_id))


def _weak_turn_options(config, user_id: str) -> dict:
    """What the SMS access control offers: ``defaults``, the scopes every text
    keeps, and ``choices``, the scopes this user has that a setting may add.
    Neither lists a refused scope."""
    from istota.rooms.scopes import WEAK_TURN_DEFAULT_SCOPES, scope_names

    names = scope_names(_user_skill_index(config, user_id))
    refused = set(user_profiles.WEAK_TURN_REFUSED_SCOPES)
    return {
        "defaults": [name for name in names if name in WEAK_TURN_DEFAULT_SCOPES],
        "choices": [
            name for name in names
            if name not in WEAK_TURN_DEFAULT_SCOPES and name not in refused
        ],
    }


async def _secret_route_index(service: str, user_id: str) -> dict | None:
    """The skill index a secret write for ``service`` is judged against.

    None for anything but a ``plugin_*`` name, which the static registry
    decides alone. For one, the skills this user can use: a plugin's service
    is writable by the users that plugin is loaded for, and a 404 for the rest.
    """
    from istota.lib.skill_module import PLUGIN_SERVICE_RE

    if not _config or PLUGIN_SERVICE_RE.fullmatch(service) is None:
        return None
    return await asyncio.to_thread(_user_skill_index, _config, user_id)


@api_router.get("/settings/module-services/{module}")
async def settings_module_services(
    module: str,
    user: dict = Depends(_require_api_auth),
) -> dict:
    """Service cards belonging to a single module's settings page.

    Returns ``{"module": ..., "module_enabled": bool, "services": [...]}``.
    Unknown module names return 404. The status pills here use the same
    rules as /settings/services; ``module_enabled=false`` is the signal for
    the module page to render its "module disabled" banner instead of the
    config UI.
    """
    from fastapi import HTTPException
    from istota.credentials import store as secrets_store
    from istota.modules import MODULE_NAMES

    if module not in MODULE_NAMES:
        raise HTTPException(status_code=404, detail=f"Unknown module: {module}")

    schemas = _MODULE_SERVICE_SCHEMA.get(module, {})
    if not _config:
        return {
            "module": module,
            "module_enabled": True,
            "services": [],
        }

    username = user["username"]
    enabled = _config.is_module_enabled(username, module)
    stored = secrets_store.list_user_services(_config.db_path, username)
    cards = [
        _build_service_card(service, schema, stored, username=username)
        for service, schema in schemas.items()
    ]
    return {
        "module": module,
        "module_enabled": enabled,
        "services": cards,
    }


@api_router.put("/settings/secrets/{service}/{key}")
async def settings_set_secret(
    service: str,
    key: str,
    payload: dict,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Set or clear a single (service, key) secret for the current user.

    Body: ``{"value": "<plaintext>"}``. Empty value deletes the row.
    Service + key must match the schema (rejects typos and unknown services).
    """
    from istota.credentials import store as secrets_store
    from fastapi import HTTPException

    skill_index = await _secret_route_index(service, user["username"])
    schema = _all_known_services(skill_index).get(service)
    if not schema:
        raise HTTPException(status_code=404, detail=f"Unknown service: {service}")
    from istota.credentials.schema import service_accepts_key

    if not service_accepts_key(service, key, skill_index):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown key '{key}' for service '{service}'",
        )

    value = (payload.get("value") or "").strip() if isinstance(payload, dict) else ""


    try:
        secrets_store.set_secret(_config.db_path, user["username"], service, key, value)
    except secrets_store.SecretKeyMissingError:
        raise HTTPException(
            status_code=503,
            detail="ISTOTA_SECRET_KEY is not set; cannot store secrets.",
        )

    _signal_ingest_reload_if_needed(service, key)

    logger.info(
        "settings: %s %s/%s for user=%s",
        "cleared" if not value else "stored",
        service, key, user["username"],
    )
    return {"ok": True, "service": service, "key": key, "configured": bool(value)}


def _signal_ingest_reload_if_needed(service: str, key: str) -> None:
    """Tell the webhook receiver its token map is stale, if this was a token.

    The receiver is a different process (its own systemd unit on the
    server, its own container under Docker), so a token written here is
    invisible to it until it reloads. Without this the first ping from a
    just-provisioned device 403s, which reads as a bad token rather than as
    a stale cache.
    """
    if service != "overland" or key != "ingest_token" or not _config:
        return
    from istota.location import ingest_signal

    ingest_signal.signal_reload(_config.db_path)


def _location_webhook_url(token: str = "<token>") -> str:
    """The ingest URL a device posts to.

    Shared by the device mint (which fills in the real token so the QR
    carries a working URL) and ``/location/settings-info`` (which leaves the
    placeholder, since it must never echo a stored token).
    """
    hostname = _config.site.hostname if _config else ""
    if not hostname:
        return f"/webhooks/location?token={token}"
    return f"https://{hostname}/webhooks/location?token={token}"


@api_router.post("/money/monarch/login")
async def money_monarch_login(
    payload: dict,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Derive Monarch session cookies from email+password and store them.

    Body: ``{"email", "password", "mfa_totp", "email_otp"}``. Only ``email``
    and ``password`` are required. ``mfa_totp`` is the *current* 6-digit code
    from an authenticator (we never store the TOTP secret); ``email_otp`` is
    the code Monarch emails when it doesn't recognise the device.

    On success: persists ``session_id`` + ``csrftoken`` to the encrypted
    secrets table and returns ``{"ok": True}``. The plaintext credentials
    are never written to disk — they exist only for the duration of the
    /auth/login/ call.

    Failure modes map to status codes so the UI can render specific
    messages:
    - 400: invalid input (missing email/password, etc.)
    - 401: Monarch rejected the credentials
    - 412: a *challenge*, not a failure — the credentials were accepted and a
      code is needed. ``detail.code`` is ``email_otp_required`` (emailed code)
      or ``mfa_required`` (authenticator code, or one spent on a retry)
    - 503: three distinct conditions the user can't act on — Cloudflare blocked
      the server IP, Monarch's CAPTCHA gate is up, or the client-version
      contract moved. Only the message text tells them apart.
    """
    from fastapi import HTTPException

    from istota.credentials import store as secrets_store
    from istota.money._vendor.monarch_client import (
        MonarchAuthError, MonarchCaptchaRequired, MonarchClient,
        MonarchClientOutdated, MonarchCloudflareBlocked,
        MonarchEmailOTPRequired, MonarchMFARequired,
    )

    email = (payload.get("email") or "").strip() if isinstance(payload, dict) else ""
    password = payload.get("password") or "" if isinstance(payload, dict) else ""
    mfa_totp = (payload.get("mfa_totp") or "").strip() if isinstance(payload, dict) else ""
    email_otp = (payload.get("email_otp") or "").strip() if isinstance(payload, dict) else ""
    if not (email and password):
        raise HTTPException(status_code=400, detail="email and password required")

    try:
        auth = await MonarchClient.login_with_credentials(
            email=email, password=password, mfa_totp=mfa_totp or None,
            email_otp=email_otp or None,
        )
    except MonarchEmailOTPRequired as exc:
        # A challenge, not a failure: the credentials were accepted and Monarch
        # has emailed a code. The detail is structured so the client can tell
        # this from a wrong password without matching on prose — the previous
        # string-matching never worked, because the generic fetch wrapper
        # surfaces only the status code.
        raise HTTPException(
            status_code=412,
            detail={
                "code": "email_otp_required",
                "message": str(exc),
            },
        )
    except MonarchMFARequired as exc:
        raise HTTPException(
            status_code=412,
            detail={
                "code": "mfa_required",
                "message": str(exc),
            },
        )
    except MonarchClientOutdated as exc:
        # 503 because the user can't fix this. The client already re-read the
        # live version and retried once, so reaching here means Monarch's login
        # contract moved — an operator, not the user, has to act. The message
        # deliberately doesn't name the version as the cause: Monarch's own
        # wording says "outdated" for any client identity it won't accept, and
        # taking that at face value has cost two misdiagnoses.
        logger.error("monarch_login_client_rejected msg=%s", exc)
        raise HTTPException(
            status_code=503,
            detail=f"Monarch refused this app's login request. Your email and "
                   f"password were not the problem. This needs an "
                   f"operator-side fix. {exc}",
        )
    except MonarchCaptchaRequired as exc:
        # Monarch's bot-protection gate is sticky once tripped. There is no
        # programmatic way through it; the user must use cookie-paste.
        # 503 + a UI-friendly message so the SvelteKit form can route them
        # to the cookie-paste method.
        logger.warning("monarch_login_captcha user=%s", user["username"])
        raise HTTPException(status_code=503, detail=str(exc))
    except MonarchCloudflareBlocked as exc:
        # 503 because the failure is environmental (server IP), not a
        # client error the caller can fix by re-trying.
        raise HTTPException(status_code=503, detail=str(exc))
    except MonarchAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("monarch_login_unexpected_error")
        raise HTTPException(status_code=500, detail=f"Unexpected: {exc}")

    try:
        secrets_store.set_secret(
            _config.db_path, user["username"], "monarch", "session_id",
            auth.session_id,
        )
        secrets_store.set_secret(
            _config.db_path, user["username"], "monarch", "csrftoken",
            auth.csrftoken,
        )
    except secrets_store.SecretKeyMissingError:
        raise HTTPException(
            status_code=503,
            detail="ISTOTA_SECRET_KEY is not set; cannot store secrets.",
        )

    logger.info(
        "monarch_login_ok user=%s sid_len=%d csrf_len=%d",
        user["username"], len(auth.session_id), len(auth.csrftoken),
    )
    return {"ok": True}


@api_router.delete("/settings/secrets/{service}/{key}")
async def settings_delete_secret(
    service: str,
    key: str,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Delete a single (service, key) secret for the current user."""
    from istota.credentials import store as secrets_store
    from fastapi import HTTPException

    skill_index = await _secret_route_index(service, user["username"])
    schema = _all_known_services(skill_index).get(service)
    if not schema:
        raise HTTPException(status_code=404, detail=f"Unknown service: {service}")
    valid_keys = {f["key"] for f in schema["fields"]}
    if key not in valid_keys:
        # Symmetric with the PUT handler — never let a caller delete arbitrary
        # rows by sending a key string that isn't part of the schema.
        raise HTTPException(
            status_code=400,
            detail=f"Unknown key '{key}' for service '{service}'",
        )

    deleted = secrets_store.delete_secret(_config.db_path, user["username"], service, key)
    if deleted:
        _signal_ingest_reload_if_needed(service, key)
    return {"ok": True, "deleted": deleted}


# ============================================================================
# Phase 6 — User profile (user_profiles table)
# ============================================================================

# How each profile column a web writer may set is validated, keyed by the JSON
# key (sent by the frontend), which is also the user_profiles column. A coercion
# hook so PUT bodies can be validated without a separate Pydantic model. Which
# writer may set which field is not decided here: that is
# `user_profiles.SELF_EDITABLE_FIELDS` / `ADMIN_EDITABLE_FIELDS`.
_PROFILE_FIELD_SPECS: dict[str, dict] = {
    "display_name":           {"type": "str"},
    "timezone":               {"type": "str"},
    # `talk_channel`, not `str`: both are delivery targets the runtime config
    # reads straight out of the row, so an unchecked write here is a standing
    # post into any conversation whose token the caller has seen (ISSUE-475).
    "log_channel":            {"type": "talk_channel"},
    "alerts_channel":         {"type": "talk_channel"},
    # Each entry must look like an address; one already on the stored list is
    # not re-judged, so a legacy entry cannot refuse an unrelated save.
    "email_addresses":        {"type": "email_list"},
    "trusted_email_senders":  {"type": "list[str]"},
    "quiet_email_senders":    {"type": "list[str]"},
    "disabled_skills":        {"type": "list[str]"},
    "disabled_modules":       {"type": "list[str]"},
    "weak_turn_scopes":       {"type": "weak_turn_scopes"},
    "max_foreground_workers": {"type": "int"},
    "max_background_workers": {"type": "int"},
    # Admin-only, below: the authority table says who may send them.
    "sms_phone_number":       {"type": "sms_phone"},
    "outbound_approval":      {"type": "outbound_approval"},
    "correspondent_scopes":   {"type": "correspondent_scopes"},
    "default_destination":    {"type": "descriptor"},
    # A canonical room token, not a descriptor: it names where a destination
    # that named no room lands, on whichever surface asks (ISSUE-477).
    "default_room":           {"type": "room"},
    "routing":                {"type": "routing"},
    "briefing_email_html":    {"type": "bool"},
    "timezone_follow_location": {"type": "bool"},
    "show_nav_unread_badges": {"type": "bool", "strict": True},
    "chat_read_on_view": {"type": "bool", "strict": True},
    "push_chat_alerts": {"type": "enum", "values": user_profiles.PUSH_CHAT_ALERTS_VALUES},
    "push_preview": {"type": "bool", "strict": True},
    "push_inbox_categories": {"type": "push_categories"},
    "external_turn_display":  {
        "type": "enum", "values": user_profiles.EXTERNAL_TURN_DISPLAY_VALUES,
    },
    "relay_delivery":         {
        "type": "enum", "values": user_profiles.RELAY_DELIVERY_VALUES,
    },
    "calendar_delivery":      {
        "type": "enum", "values": user_profiles.CALENDAR_DELIVERY_VALUES,
    },
    # A folder below My files, walked with no link followed; '' clears it.
    "quick_notes_folder":     {"type": "workspace_folder"},
}


class ProfileFieldRefused(ValueError):
    """A profile field refusal that carries its own status and code.

    The self PUT answers the other refusals with a bare 400; this one is
    `{error, code}` with the status the field's validator chose.
    """

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code

# The fields the self PUT accepts. Worker caps are in the specs above and not
# here: a user raising their own cap was accepted until the authority table
# existed, and now gets 400 `unknown field`.
_PROFILE_EDITABLE_FIELDS: dict[str, dict] = {
    field: _PROFILE_FIELD_SPECS[field]
    for field in user_profiles.SELF_EDITABLE_FIELDS
}


def _registered_delivery_surfaces() -> list[str]:
    """Surfaces the UI can offer as a user-chosen destination (briefing output,
    default destination, alert route).

    Only ``user_routable`` registered transports — ``talk`` / ``email`` /
    ``ntfy`` / ``web``. Self-routing surfaces (``istota_file`` delivers back to
    its own TASKS.md line; ``repl`` is the inline terminal) and the events-only
    ``stream`` surface are held back from the UI; all still validate on the wire
    via ``_validate_descriptor_surfaces`` so programmatic / CLI descriptors keep
    working."""
    if _config is None:
        return []
    from istota.transport import make_registry
    return sorted(make_registry(_config).routable_names())


def _user_talk_channels(user_id: str) -> list[tuple[str, str]]:
    """`route_checks.user_talk_channels` over this process's config."""
    from istota.transport import route_checks

    return route_checks.user_talk_channels(_config, user_id)


def _talk_member_refs(conn, user_id: str) -> dict[str, str]:
    """`route_checks.talk_member_refs`; raises rather than swallowing."""
    from istota.transport import route_checks

    return route_checks.talk_member_refs(conn, user_id)


def _talk_route_tokens(user_id: str) -> set[str]:
    """`route_checks.talk_route_tokens` over this process's config."""
    from istota.transport import route_checks

    return route_checks.talk_route_tokens(_config, user_id)


def _user_talk_rooms(user_id: str) -> list[dict]:
    """The Talk conversations a ``talk:<token>`` route can name.

    ``talk:<token>`` has been a valid descriptor everywhere and was offered
    nowhere: the `talk (alerts channel)` / `talk (logs channel)` labels in the
    routing rows are not picks, they are the bare `talk` value labelled with
    where it resolves for that purpose. Wanting alerts in a different
    conversation was CLI-or-config.toml only, which is the gap ISSUE-473 closed
    for web and left open on the surface that has more rooms in it (ISSUE-475).

    Two sources, in this order:

    1. The user's provisioned ``alerts_channel`` / ``log_channel``. They are the
       most useful picks and need not have registry rows at all, since
       `provision_user_rooms` creates them on Nextcloud rather than here.
    2. Every Talk-bound room the user is a member of, keyed by the room's
       ``talk`` binding — a Nextcloud conversation id, which is what a
       ``talk:`` leaf carries, rather than the canonical room token.

    ``channel`` marks the first group, mirroring the flag `_user_web_rooms`
    puts on the machine-owned web rooms, and ``shared`` marks a conversation
    another human reads, which the save refuses and the client disables.

    **The picker's view of `_talk_route_tokens`,** which is the authorization
    set — one rule rendered and enforced, so the dropdown cannot offer a
    conversation the save then refuses (the split ISSUE-473 had to fix once
    already for web). The two differ only in what they do when the lookup
    fails: this one degrades so the routing rows still render, the other raises
    so a database problem is a 500 rather than a 400 blaming the user.

    The bot's 1:1 DM is deliberately absent. It is the last rung of the bare
    `talk` ladder, so leaving a route bare still reaches it, and the only handle
    on it is `transport.talk.inbound`'s in-memory poller cache — which is empty
    until the poller has run. Listing it would make an authorization check
    depend on process state, so a save that worked before a restart could fail
    after one.
    """
    from istota import db

    out: list[dict] = []
    seen: set[str] = set()
    channels = _user_talk_channels(user_id)
    if _config is None or not _config.db_path:
        return [{"token": t, "name": label, "channel": True, "shared": False}
                for label, t in channels]
    try:
        with db.get_db(_config.db_path) as conn:
            refs = _talk_member_refs(conn, user_id)
            # Marked as the web picker marks it, so the client disables what
            # the save would refuse (`_refuse_shared_destination`).
            shared = {
                t for t in {*refs, *(t for _, t in channels)}
                if (room := _talk_ref_room(conn, t)) and db.room_is_shared(conn, room)
            }
    except Exception as e:
        logger.warning("talk room lookup failed for user %s: %s", user_id, e)
        return [{"token": t, "name": label, "channel": True, "shared": False}
                for label, t in channels]

    for label, token in channels:
        out.append({"token": token, "name": label, "channel": True,
                    "shared": token in shared})
        seen.add(token)
    # `talk_refs_for_member` has no ORDER BY and the picker needs a stable one;
    # by name, since that is what the reader scans.
    for token, name in sorted(refs.items(), key=lambda kv: (kv[1], kv[0])):
        if token in seen:
            continue
        seen.add(token)
        out.append({"token": token, "name": name, "channel": False,
                    "shared": token in shared})
    return out


def _user_web_rooms(user_id: str) -> list[dict]:
    """The web chat rooms a ``web:<token>`` route can name, oldest first.

    Each carries three flags: ``default`` (a bare ``web`` route lands here),
    ``shared`` (`db.room_is_shared`: another human reads it, a Talk guest
    included) and ``channel`` (it is the user's machine-owned log or alerts
    room). A shared room is listed so the picker can say why it cannot be
    chosen: delivery refuses it for personal content and the save refuses it
    too (`_refuse_shared_destination`), so the client offers it disabled. A
    channel room is offered and marked, since pinning one is a deliberate
    choice.

    Membership, not the handle, decides what is listed: a handle outlives
    membership (a Talk-backed hide archives it rather than deleting it). Apart
    from the shared rooms the client disables, it has to stay a *subset* of
    what `_validate_descriptor_rooms` accepts, or the dropdown offers a room the
    save then refuses — a subset, not an equality, since the visibility filter
    below narrows this list and deliberately not that check. Best-effort —
    delivery routing must still render when the DB is unreachable.

    **And membership is not sufficient on its own** (ISSUE-478). A room the
    registry has archived and one the user has dismissed both keep their handle
    and their `room_members` row, so a membership test passes them while the
    sidebar hides both — and `_validate_descriptor_rooms` accepts a pin onto
    one, `deliver` writes into it, and the alert lands in a transcript no
    surface renders. The filter that was missing is visibility, which is
    `db.visible_room`; it is emphatically **not** origin, since a Talk-origin
    room bound to `web` is the room most users would actually pin (ISSUE-473).

    **This narrows the list toward the sidebar's without making the two equal,
    and the residue matters to one caller.** The sidebar is registry-driven and
    mints what it needs as it goes; this is handle-driven for the ordering
    reason below, so a member room with no handle yet, or one whose handle
    carries a stale `archived` flag that `_chat_list_rooms` would clear on its
    next listing, is visible there and absent here. Both deliver perfectly well.
    So absence from this list is not evidence of anything, which is why the
    `(unavailable)` mark in the settings page is driven by
    `_unavailable_web_room_pins` rather than by a token failing to appear here.

    The loop runs over handles rather than `db.list_member_rooms` because the
    order has to be the one `db.default_web_room` picks in — oldest handle first,
    not the registry's activity order — so the room flagged `default` here is the
    room a bare `web` route actually lands in. The name still comes from the
    registry, through `db.room_display_name`: reading the handle's own name here
    is ISSUE-474.
    """
    from istota import db

    if _config is None or not _config.db_path:
        return []
    try:
        with db.get_db(_config.db_path) as conn:
            default = db.default_web_room(conn, user_id)
            default_token = default.token if default else None
            channels = db.channel_room_tokens(conn, user_id)
            out: list[dict] = []
            for r in db.list_web_chat_rooms(conn, user_id):
                if not db.is_room_member(conn, r.token, user_id):
                    continue
                room = db.visible_room(conn, user_id, r.token)
                if room is None or room.incognito:
                    continue
                out.append({
                    "token": r.token,
                    # `or r.token`: the helper answers "" when neither row has a
                    # name, and an option with an empty label is unpickable.
                    "name": db.room_display_name(room, r) or r.token,
                    "default": r.token == default_token,
                    # The predicate delivery refuses on, so a Talk guest counts.
                    "shared": db.room_is_shared(conn, r.token),
                    "channel": r.token in channels,
                })
            return out
    except Exception as e:
        logger.warning("web room lookup failed for user %s: %s", user_id, e)
        return []


def _unavailable_web_room_pins(user_id: str, descriptors: list[str]) -> list[str]:
    """Of the web rooms ``descriptors`` pin, the ones that will silently swallow
    a delivery: ``user_id`` is a member, and `db.visible_room` refuses it.

    **The picker cannot answer this by omission, which is what makes this a
    server-side question** (ISSUE-478). `_user_web_rooms` is driven by the
    per-user *handle* table while the sidebar is driven by the registry, so a
    room can be perfectly visible and perfectly deliverable and still be absent
    from the offered list: a Talk room whose owner has never opened `/chat` has
    no handle yet — `ensure_web_chat_handle`'s only callers are the sidebar
    listing and `ensure_default_web_chat_room` — and a room whose handle carries
    a stale `archived` flag is dropped by `list_web_chat_rooms` while
    `_chat_list_rooms` clears that flag and lists it. The list also degrades to
    `[]` on any database error, since delivery routing has to render regardless.
    So "not in the list" covers three states the client cannot tell apart, and
    only one of them is a fault; a mark keyed on absence calls two working
    routes broken, which is exactly the failure the Talk picker was spared.

    **Membership is the gate, and it is doing security work rather than
    filtering.** A token the user is not a member of gets no answer at all —
    it stays merely unknown, and the dropdown falls back to the bare token. A
    room token is not a secret but its *existence* is not ours to confirm, and
    replying "unavailable" for a stranger's archived room while saying nothing
    for one that does not exist turns this into the room-directory oracle
    `_validate_descriptor_rooms` refuses to be (ISSUE-473). Membership is
    already that check's own predicate, so nothing is disclosed here that the
    save does not disclose anyway.

    Best-effort, like the picker beside it: an unreachable database returns no
    pins rather than every pin, since the mark is an assertion and a failed
    lookup has established nothing.
    """
    from istota import db
    from istota.transport import parse_output_target

    if _config is None or not _config.db_path:
        return []
    tokens: list[str] = []
    for descriptor in descriptors:
        if not descriptor:
            continue
        for dest in parse_output_target(descriptor):
            if dest.surface == "web" and dest.channel and dest.channel not in tokens:
                tokens.append(dest.channel)
    if not tokens:
        return []
    try:
        with db.get_db(_config.db_path) as conn:
            return [
                token for token in tokens
                if db.is_room_member(conn, token, user_id)
                and db.visible_room(conn, user_id, token) is None
            ]
    except Exception as e:
        logger.warning("web room pin check failed for user %s: %s", user_id, e)
        return []


def _ignored_default_room_pin(user_id: str, token: str) -> str:
    """``token`` when ``user_id``'s configured `default_room` is not being
    honoured, else ``""`` (ISSUE-479).

    **A third place a web room token is pinned, and the one `default_room`
    needs its own predicate for.** `_unavailable_web_room_pins` above answers
    for `default_destination` and `routing`, and ISSUE-478 left this field
    unmarked deliberately rather than by oversight: deciding what to mark needed
    the arm split ISSUE-479 made. The two failure modes land on opposite sides of
    the dismissal arm, so one predicate over both would be wrong whichever way it
    was written.

    - `db.configured_default_room`'s arms — the registry row exists, is not
      archived, the user is still a member, nobody else reads it — are
      **terminal**. When one fails
      every reader discards the value, the resolver falls back to the heuristic,
      and the room the user chose is quietly never used again. That is what this
      marks, and it is exactly `configured_default_room` answering `None` for a
      token that is set.
    - `db.configured_delivery_room`'s web arms — the room is dismissed, or the
      handle is archived — are **recoverable by design**.
      `db.ensure_default_web_chat_room` un-hides the room on the next delivery,
      so a pin that trips one of those is working rather than broken. Marking it
      would be a false alarm; not marking an archived one would hide a setting
      that has stopped doing anything.
    - **A pinned room with no view on the surface being delivered to is a third
      case, and it is neither.** A web-only room refuses a bare `talk` and falls
      to `alerts_channel`, which is ISSUE-477's surface asymmetry working as
      specified rather than a fault — the pin is still honoured on web, so
      marking it would call a live setting broken. Nothing repairs it either,
      since only the promote button writes a `talk` binding, so it is not the
      recoverable case above. Left unmarked deliberately, not by omission.

    **No membership gate, unlike the neighbour above, and the reason the
    neighbour has one does not apply.** There it guards against becoming a
    room-directory oracle: it is asked about arbitrary tokens, so answering
    "unavailable" for a stranger's archived room while staying silent about a
    token naming nothing would confirm the room exists. Here the token comes from
    this user's own profile row — they wrote it, and it is returned to them in
    the same payload — so nothing is disclosed that the caller did not supply.
    That is also what lets the mark cover "no longer a member", which is one of
    the four terminal arms and the one a membership gate would have hidden.

    Best-effort like the neighbour: an unreachable database marks nothing, since
    the mark is an assertion and a failed lookup has established none.
    """
    from istota import db

    # Returned exactly as the payload's own `default_room` carries it, because
    # that is the string the picker compares against. Emptiness is tested on a
    # stripped copy — `configured_default_room` strips before reading, since a
    # value written past this endpoint can carry padding — but handing back the
    # *stripped* form would never match the raw `current` the client holds, so
    # a padded pin could never be marked.
    raw = token or ""
    if not raw.strip() or _config is None or not _config.db_path:
        return ""
    try:
        with db.get_db(_config.db_path) as conn:
            return "" if db.configured_default_room(conn, user_id) else raw
    except Exception as e:
        logger.warning("default room pin check failed for user %s: %s", user_id, e)
        return ""


def _default_room_name(user_id: str) -> str | None:
    """The name of the room a recording from the iOS voice sheet would land in.

    A label the web hands the shell as `voiceRoom`. None when the database
    cannot answer, so the sheet shows no room rather than a wrong one.
    """
    from istota import db

    if _config is None or not _config.db_path:
        return None
    try:
        with db.get_db(_config.db_path) as conn:
            return db.default_web_chat_room_name(conn, user_id)
    except Exception as e:
        logger.warning("default room name lookup failed for user %s: %s", user_id, e)
        return None


def _validate_descriptor_rooms(descriptor: str, user_id: str) -> None:
    """`route_checks.validate_descriptor_rooms` over this process's config."""
    from istota.transport import route_checks

    route_checks.validate_descriptor_rooms(_config, descriptor, user_id)


def _refuse_shared_destination(conn, room_token: str | None, what: str) -> None:
    """`route_checks.refuse_shared_destination`."""
    from istota.transport import route_checks

    route_checks.refuse_shared_destination(conn, room_token, what)


def _talk_ref_room(conn, talk_ref: str) -> str | None:
    """`route_checks.talk_ref_room`."""
    from istota.transport import route_checks

    return route_checks.talk_ref_room(conn, talk_ref)


def _validate_default_room(token: str, user_id: str) -> None:
    """Raise ValueError if ``token`` is not a room ``user_id`` is a member of.

    `default_room` is one canonical room token answering for both surfaces
    (ISSUE-477), so the question it asks is the registry's — "is this one of
    your rooms" — rather than either surface's. That is the same question the
    ``web:`` leaf of a route asks, and the same predicate `_user_web_rooms`
    builds the picker on, so the dropdown cannot offer a room the save refuses.

    Not `_validate_talk_route_token`'s question, even though the setting answers
    for Talk too: a `talk:` leaf carries a Nextcloud conversation id, and this
    carries the room token that id is *bound to*. Checking the room the user is
    in covers the binding by construction.
    """
    from istota import db

    if not token or _config is None or not _config.db_path:
        return
    with db.get_db(_config.db_path) as conn:
        if not db.is_room_member(conn, token, user_id):
            raise ValueError(f"room {token!r} is not one of your rooms")
        _refuse_shared_destination(conn, token, f"room {token!r}")


def _validate_talk_route_token(token: str, user_id: str) -> None:
    """`route_checks.validate_talk_route_token` over this process's config."""
    from istota.transport import route_checks

    route_checks.validate_talk_route_token(_config, token, user_id)


def _validate_talk_channel(token: str, user_id: str) -> None:
    """Raise ValueError if ``token`` is not a Talk conversation ``user_id`` is in.

    ``alerts_channel`` and ``log_channel`` are editable through this endpoint and
    were plain strings, which made them the shortest path to the very thing
    ISSUE-473 closed for web: `notifications.resolve_destinations` returns
    ``Destination("talk", uc.alerts_channel)`` for the alert purpose, and
    `user_profiles.merge_into_user_config` copies the row's value onto that
    runtime config — so ``PUT {"alerts_channel": "<somebody else's token>"}``
    redirected every alert into a transcript the caller has no part in, with no
    descriptor involved at all. It also undercut the descriptor check, since
    `_talk_route_tokens` counts these two as authorized.

    Checked against `_talk_member_refs` alone, never `_talk_route_tokens`: the
    stored channels are in the latter, so consulting it would let a bad value
    re-authorize itself on every subsequent save.

    Provisioning is unaffected — `provision_user_rooms` and ``istota user ensure``
    write the row directly rather than through this endpoint, the same operator
    exemption `_validate_descriptor_rooms` documents.
    """
    from istota import db

    if not token or _config is None or not _config.db_path:
        return
    with db.get_db(_config.db_path) as conn:
        if token not in _talk_member_refs(conn, user_id):
            raise ValueError(
                f"Talk conversation {token!r} is not one of your conversations"
            )
        _refuse_shared_destination(
            conn, _talk_ref_room(conn, token), f"Talk conversation {token!r}",
        )


def _validate_descriptor_surfaces(descriptor: str) -> None:
    """`route_checks.validate_descriptor_surfaces` over this process's config."""
    from istota.transport import route_checks

    route_checks.validate_descriptor_surfaces(_config, descriptor)


def coerce_profile_field(
    field: str, value: object, user_id: str, stored: object = None,
) -> object:
    """Validate + coerce a profile field. Raises ValueError on bad input.

    ``stored`` is the value already on the profile row, and it decides one thing
    only: whether a room-bearing value is *re-judged*. A descriptor identical to
    the stored one is left alone, because the only writers that can reach a
    conversation this API would refuse are the trusted ones — the CLI, config.toml,
    provisioning — and a save that did not change the value is not the place to
    overturn them. A *changed* value is always checked, so the hole stays shut in
    the direction that matters.

    Without it the check fires on values nobody edited. ``routing`` is a single
    field carrying every purpose, and `changedProfileFields` diffs top-level keys,
    so editing the alert route re-submits the log route unchanged — and an
    operator-set log route would then 400 the user's own edit, on a row the
    settings page offers no way to correct.
    """
    spec = _PROFILE_FIELD_SPECS.get(field)
    if spec is None:
        raise ValueError(f"unknown profile field: {field}")
    t = spec["type"]
    if t == "workspace_folder":
        from istota.workspace.quick_notes import QuickNoteError, normalize_folder
        if _config is None:
            raise ValueError("config not loaded")
        try:
            return normalize_folder(_config, user_id, value)
        except QuickNoteError as exc:
            raise ProfileFieldRefused(exc.status, exc.code, exc.message) from None
    if t == "correspondent_scopes":
        return user_profiles.validate_correspondent_scopes(value)
    if t == "weak_turn_scopes":
        return user_profiles.validate_weak_turn_scopes(value)
    if t == "push_categories":
        from istota.push.preferences import validate_inbox_categories
        return validate_inbox_categories(value)
    if t == "str":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        return value.strip()
    if t == "list[str]":
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(f"{field} must be a list")
        out = []
        for v in value:
            if not isinstance(v, str):
                raise ValueError(f"{field} entries must be strings")
            v = v.strip()
            if v:
                out.append(v)
        if field == "disabled_modules":
            from istota.modules import EXPERIMENTAL_MODULES, MODULE_NAMES
            for v in out:
                if v not in MODULE_NAMES:
                    raise ValueError(f"unknown module: {v}")
                # Experimental modules aren't user-visible until the
                # operator enables their flag. Accepting writes for
                # hidden modules would leak the module's existence and
                # persist state that's invisible everywhere else in the
                # UI (the modules endpoint filters them out).
                flag = EXPERIMENTAL_MODULES.get(v)
                if flag and not (_config and _config.experimental.is_enabled(flag)):
                    raise ValueError(f"unknown module: {v}")
        return out
    if t == "email_list":
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError(f"{field} must be a list")
        own = {
            web_auth.normalize_email(v)
            for v in (stored or []) if isinstance(v, str)
        }
        out = []
        for v in value:
            if not isinstance(v, str):
                raise ValueError(f"{field} entries must be strings")
            v = v.strip()
            if not v:
                continue
            key = web_auth.normalize_email(v)
            # The create route's rule. Validated on the folded form and stored
            # as typed: matching is case-insensitive already, and storing the
            # folded form would make a resubmitted managed list read as an edit.
            if key not in own and not re.fullmatch(r"[^\s@]+@[^\s@]+", key):
                raise ValueError(f"{v!r} is not a valid email address")
            out.append(v)
        return out
    if t == "sms_phone":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        return user_profiles.normalize_sms_phone_number(value.strip(), allow_empty=True)
    if t == "outbound_approval":
        from istota.mail.outbound_policy import VALID_POLICIES, below_floor
        if value is None:
            return ""
        if not isinstance(value, str) or value not in ("", *VALID_POLICIES):
            raise ValueError(
                f"{field} must be one of: {', '.join(VALID_POLICIES)}, "
                "or empty to follow the deployment floor",
            )
        floor = _config.email.outbound_approval_floor if _config else "untrusted"
        # Below the floor is refused rather than stored: `effective_policy`
        # would raise it to the floor anyway, so the form would show a choice
        # that does nothing. A stored value from the CLI resubmitted passes.
        if value != (stored or "") and below_floor(value, floor):
            raise ValueError(
                f"{field} cannot be below the deployment floor ({floor})",
            )
        return value
    if t == "int":
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be an integer")
        if n < 0:
            raise ValueError(f"{field} must be >= 0")
        return n
    if t == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and not spec.get("strict", False):
            return value.lower() in ("1", "true", "yes", "on")
        raise ValueError(f"{field} must be boolean")
    if t == "enum":
        # Rejected rather than folded onto the default: a value the code does
        # not recognize is stored as-is and read back as the default, so the
        # pane would render a selection nobody made and the user would have no
        # way to see what is actually in the row.
        allowed = spec["values"]
        if not isinstance(value, str) or value not in allowed:
            raise ValueError(
                f"{field} must be one of: {', '.join(allowed)}",
            )
        return value
    if t == "talk_channel":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        value = value.strip()
        if value and value != ((stored or "") if isinstance(stored, str) else ""):
            _validate_talk_channel(value, user_id)
        return value
    if t == "room":
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        value = value.strip()
        # Same membership check the `web:` leaf of a route gets, and the same
        # skip when the value did not change: an operator-set room the registry
        # cannot vouch for must not refuse the user's own unrelated edit, on a
        # row the page offers no way to correct. See `_validate_descriptor_rooms`.
        if value and value != ((stored or "") if isinstance(stored, str) else ""):
            _validate_default_room(value, user_id)
        return value
    if t == "descriptor":
        from istota.transport import parse_output_target
        if value is None or value == "":
            return "talk"
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        value = value.strip()
        if not value:
            return "talk"
        if not parse_output_target(value):
            raise ValueError(f"{field} is not a valid delivery descriptor")
        _validate_descriptor_surfaces(value)
        if value != stored:
            _validate_descriptor_rooms(value, user_id)
        return value
    if t == "routing":
        from istota.notifications.delivery import PURPOSES
        from istota.transport import parse_output_target
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError(f"{field} must be an object")
        prior = stored if isinstance(stored, dict) else {}
        out: dict[str, str] = {}
        for purpose, descriptor in value.items():
            if purpose not in PURPOSES:
                raise ValueError(f"unknown routing purpose: {purpose}")
            if descriptor is None or descriptor == "":
                continue  # empty clears the route for that purpose
            if not isinstance(descriptor, str):
                raise ValueError(f"route {purpose} must be a string")
            descriptor = descriptor.strip()
            if not descriptor:
                continue
            if descriptor.lower() == "none":
                # Explicit "deliver nowhere" sentinel — the only way to disable a
                # purpose that would otherwise inherit a legacy field (e.g. turn
                # the execution log off despite a provisioned log_channel).
                out[purpose] = "none"
                continue
            if not parse_output_target(descriptor):
                raise ValueError(f"route {purpose} is not a valid descriptor")
            _validate_descriptor_surfaces(descriptor)
            if descriptor != prior.get(purpose):
                _validate_descriptor_rooms(descriptor, user_id)
            out[purpose] = descriptor
        return out
    raise ValueError(f"unsupported field type: {t}")  # pragma: no cover


def _relay_delivery_options(user_id: str) -> list[dict]:
    """Which relay-question destinations reach this user, from the resolver's own checks.

    A failure to answer greys out every destination but the default, rather
    than failing the whole settings page over one control.
    """
    from istota.relay.destinations import relay_delivery_options

    try:
        with _db.get_db(_config.db_path) as conn:
            return relay_delivery_options(conn, _config, user_id=user_id)
    except Exception:
        logger.warning("relay delivery options unavailable user=%s", user_id, exc_info=True)
        return [{"value": value, "available": value == ""}
                for value in user_profiles.RELAY_DELIVERY_VALUES]


@api_router.get("/settings/profile")
async def settings_profile(user: dict = Depends(_require_api_auth)) -> dict:
    """Return the current user's profile fields (no plaintext secrets)."""
    from istota import user_profiles

    if not _config:
        return {"profile": None}
    profile = user_profiles.get_profile(_config.db_path, user["username"])
    if profile is None:
        # Auto-seed; the OAuth callback usually does this, but a logged-in
        # session predating Phase 6 may hit this endpoint with no row.
        profile = user_profiles.ensure_profile(
            _config.db_path, user["username"],
            display_name=user.get("display_name") or user["username"],
            seed_from=_config.users.get(user["username"]),
        )
    with _db.get_db(_config.db_path) as conn:
        managed = sorted(user_profiles.managed_fields(conn, user["username"]))
    return {"profile": {
        # Fields the deployment re-writes on every converge; the PUT refuses an
        # edit to them, so the page renders them disabled.
        "managed": managed,
        "user_id": profile.user_id,
        "display_name": profile.display_name,
        "timezone": profile.timezone,
        "email_addresses": profile.email_addresses,
        "trusted_email_senders": profile.trusted_email_senders,
        "quiet_email_senders": profile.quiet_email_senders,
        "log_channel": profile.log_channel,
        "alerts_channel": profile.alerts_channel,
        "disabled_skills": profile.disabled_skills,
        "disabled_modules": profile.disabled_modules,
        "max_foreground_workers": profile.max_foreground_workers,
        "max_background_workers": profile.max_background_workers,
        "default_destination": profile.default_destination,
        "default_room": profile.default_room,
        "routing": profile.routing,
        "briefing_email_html": profile.briefing_email_html,
        "timezone_follow_location": profile.timezone_follow_location,
        "show_nav_unread_badges": profile.show_nav_unread_badges,
        "chat_read_on_view": profile.chat_read_on_view,
        "push_chat_alerts": profile.push_chat_alerts,
        "push_preview": profile.push_preview,
        "push_inbox_categories": profile.push_inbox_categories,
        "external_turn_display": profile.external_turn_display or "collapsed",
        "relay_delivery": profile.relay_delivery,
        "relay_delivery_options": _relay_delivery_options(user["username"]),
        "quick_notes_folder": profile.quick_notes_folder,
        "weak_turn_scopes": profile.weak_turn_scopes,
        # The SMS control is shown only with a number bound; the number itself
        # is an operator-bound identity this page does not show.
        "sms_number_bound": bool(profile.sms_phone_number),
        "weak_turn_options": await asyncio.to_thread(
            _weak_turn_options, _config, user["username"],
        ),
        "delivery_surfaces": _registered_delivery_surfaces(),
        "web_rooms": _user_web_rooms(user["username"]),
        # Which of this profile's own web pins are dead, asked of the server
        # rather than inferred from the list above — see
        # `_unavailable_web_room_pins` for why absence from it proves nothing.
        "unavailable_web_rooms": _unavailable_web_room_pins(
            user["username"],
            [profile.default_destination or "", *profile.routing.values()],
        ),
        # `default_room` is the third pinned web token and takes its own answer,
        # not a place in the list above — see `_ignored_default_room_pin` for why
        # one predicate cannot serve both.
        "ignored_default_room": _ignored_default_room_pin(
            user["username"], profile.default_room,
        ),
        "default_room_name": _default_room_name(user["username"]),
        "talk_rooms": _user_talk_rooms(user["username"]),
    }}


@api_router.put("/settings/profile")
async def settings_update_profile(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Partial update — only fields present in the body are written.

    Body shape: ``{<field>: <value>, ...}``. Unknown fields → 400. Empty
    payload is a no-op (returns the current profile).
    """
    from istota import user_profiles
    from fastapi import HTTPException

    try:
        payload = json.loads(await read_bounded_body(request, 65536))
    except BodyError as exc:
        raise HTTPException(exc.status, "invalid profile body") from None
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")

    # Read once, before coercion: a room-bearing value identical to the stored
    # one is not re-judged, so an operator-set descriptor survives a save that
    # merely resubmitted it (see `coerce_profile_field`).
    current = None
    if _config is not None and _config.db_path:
        current = user_profiles.get_profile(_config.db_path, user["username"])

    coerced: dict[str, object] = {}
    for field, value in payload.items():
        if field not in _PROFILE_EDITABLE_FIELDS:
            raise HTTPException(status_code=400, detail=f"unknown field: {field}")
        try:
            # Off the loop: `quick_notes_folder` walks the workspace to check the folder.
            coerced[field] = await asyncio.to_thread(
                coerce_profile_field, field, value, user["username"], getattr(current, field, None),
            )
        except ProfileFieldRefused as e:
            return JSONResponse(
                {"error": str(e), "code": e.code, "field": field}, status_code=e.status,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")

    refusal = await asyncio.to_thread(
        _write_self_profile,
        user["username"],
        user.get("display_name") or user["username"],
        coerced,
    )
    if refusal is not None:
        return refusal

    logger.info("profile updated user=%s fields=%s", user["username"], sorted(coerced))
    return {"ok": True, "fields": sorted(coerced)}


MANAGED_FIELDS_DETAIL = (
    "These fields are set by the deployment and would be overwritten on the next deploy."
)


def _managed_refusal(fields: list[str]) -> JSONResponse:
    """The 409 both profile writers answer a managed-field edit with.

    `detail` is a string at the top level, as an `HTTPException` would put it,
    so a client reading `detail` shows the sentence; `fields` names what to mark.
    """
    return JSONResponse(
        {
            "error": "managed_by_provisioning",
            "fields": fields,
            "detail": MANAGED_FIELDS_DETAIL,
        },
        status_code=409,
    )


def _write_self_profile(
    user_id: str, display_name: str, coerced: dict[str, object],
) -> JSONResponse | None:
    """The self PUT's checks and write, in one `BEGIN IMMEDIATE` transaction.

    Returns the refusal response, or None once written. One transaction rather
    than a check on one connection and a write on another, so a concurrent
    claim of the same address, or a deploy locking a field in between, cannot
    slip past the check.
    """
    from istota import user_profiles
    from fastapi import HTTPException

    with _db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        refused = user_profiles.refused_managed_fields(conn, user_id, coerced)
        if refused:
            logger.info(
                "profile_managed_refused user=%s fields=%s", user_id, refused,
            )
            return _managed_refusal(refused)

        # `find_user_by_email` routes an address to the first user holding it,
        # so claiming another user's address would route their mail to this
        # user's tasks. The refusal names nobody: a settings form must not tell
        # a user who else is on the deployment.
        if coerced.get("email_addresses"):
            conflicts = user_profiles.find_identity_conflicts(
                conn, user_id, email_addresses=coerced["email_addresses"],
            )
            if conflicts:
                logger.info(
                    "profile_conflict user=%s kind=email count=%d",
                    user_id, len(conflicts),
                )
                raise HTTPException(
                    status_code=409, detail="That address belongs to another user",
                )

        # Make sure the row exists; web UI auto-seed on login covers the
        # happy path, but a hand-rolled API client could land here cold.
        user_profiles.ensure_profile(
            _config.db_path, user_id, display_name=display_name, conn=conn,
        )
        if coerced:
            user_profiles.update_profile(
                _config.db_path, user_id, conn=conn, **coerced,
            )
    return None


# ============================================================================
# Phase 7b — User-managed briefings (briefing_configs table)
# ============================================================================

def _briefing_to_dict(b) -> dict:
    """Serialize a UserBriefing row for the API.

    ``managed`` is the constant ``"db"``, kept for one release so a cached
    client that still checks it keeps working; nothing current reads it.
    ``held`` is ``{at, by_label}`` while an administrator holds the briefing.
    """
    from istota.user_briefings import hold_view

    return {
        "managed": "db",
        "id": int(b.id),
        "name": b.name or "",
        "cron": b.cron or "",
        "title": b.title or "",
        "conversation_token": b.conversation_token or "",
        "output": b.output or "talk",
        "enabled": bool(b.enabled),
        "held": hold_view(_config, getattr(b, "admin_hold_at", None), getattr(b, "admin_hold_by", None)),
    }


@api_router.get("/settings/briefings")
async def settings_briefings(user: dict = Depends(_require_api_auth)) -> dict:
    """List the current user's briefings from ``briefing_configs``.

    Response: ``{"briefings": [{...}], "rooms": [{token, name, channel}]}``.
    ``rooms`` is the Talk conversations a briefing can be delivered to — the
    same `_user_talk_rooms` list the routing rows offer, rather than a second
    answer to the same question (ISSUE-475). The briefings form still asks for
    the token as free text; pointing it at this list is the obvious follow-on
    and is not part of that change.
    """
    if _config is None:
        return {"briefings": [], "rooms": []}

    from istota import user_briefings as _ub

    rows = _ub.list_briefings(_config.db_path, user["username"])
    return {
        "briefings": [_briefing_to_dict(r) for r in rows],
        "rooms": _user_talk_rooms(user["username"]),
        "outputs": _registered_delivery_surfaces(),
    }


def _validate_briefing_payload(
    payload: dict, *, name_required: bool, user_id: str, stored=None,
) -> dict:
    """`route_checks.validate_briefing_schedule` for the briefing POST: the
    cleaned dict, or 400 with the check's message."""
    from fastapi import HTTPException
    from istota.transport import route_checks

    try:
        return route_checks.validate_briefing_schedule(
            _config, payload, user_id=user_id, stored=stored,
            name_required=name_required,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@api_router.post("/settings/briefings")
async def settings_add_briefing(
    payload: dict,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Upsert a briefing for the current user.

    Body: ``{"name", "cron", "conversation_token"?, "output"?, "enabled"?}``.
    Idempotent — a second POST with the same ``name`` updates in place.
    """
    from fastapi import HTTPException
    from istota import user_briefings as _ub

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")

    stored = None
    if isinstance(payload, dict) and isinstance(payload.get("name"), str):
        stored = await asyncio.to_thread(
            _ub.get_briefing, _config.db_path, user["username"], payload["name"].strip(),
        )
    cleaned = _validate_briefing_payload(
        payload, name_required=True, user_id=user["username"], stored=stored,
    )
    try:
        briefing, state = _ub.ensure_briefing(
            _config.db_path,
            user_id=user["username"],
            **cleaned,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    logger.info(
        "briefing %s user=%s name=%s",
        state, user["username"], briefing.name,
    )
    return {"ok": True, "id": briefing.id, "state": state}


@api_router.delete("/settings/briefings/{briefing_id}")
async def settings_delete_briefing(
    briefing_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
) -> dict:
    """Delete a DB-managed briefing. TOML briefings cannot be removed here."""
    from fastapi import HTTPException
    from istota import user_briefings as _ub

    if _config is None:
        raise HTTPException(status_code=503, detail="config not loaded")
    if briefing_id <= 0:
        raise HTTPException(status_code=400, detail="briefing_id must be positive")

    deleted = _ub.delete_briefing_by_id(_config.db_path, user["username"], briefing_id)
    if not deleted:
        # Either no row at this id, or the row belongs to another user.
        # Match the resources-endpoint behavior: silent on user_id scoping.
        raise HTTPException(status_code=404, detail="briefing not found")
    return {"ok": True, "deleted": True}


# Tags allowed in feed card excerpts
_ALLOWED_TAGS = {"a", "b", "strong", "i", "em", "br", "p", "ul", "ol", "li", "blockquote", "code", "pre", "img"}


_ALLOWED_HREF_SCHEMES = {"http://", "https://", "mailto:"}


def _sanitize_html(content: str, max_len: int = 600) -> str:
    """Sanitize HTML to allowed tags only, stripping all attributes except img.src and a.href."""
    if not content:
        return ""
    import html as html_mod
    content = html_mod.unescape(content)
    result = []
    text_len = 0
    i = 0
    while i < len(content):
        if max_len and text_len >= max_len:
            break
        if content[i] == "<":
            end = content.find(">", i)
            if end == -1:
                break
            tag_str = content[i:end + 1]
            tag_match = re.match(r"</?(\w+)", tag_str)
            if tag_match and tag_match.group(1).lower() in _ALLOWED_TAGS:
                tag_name = tag_match.group(1).lower()
                is_closing = tag_str.startswith("</")
                if is_closing:
                    tag_str = f"</{tag_name}>"
                elif tag_name == "img":
                    src_match = re.search(r'src="([^"]*)"', tag_str)
                    if src_match:
                        tag_str = f'<img src="{escape(html_mod.unescape(src_match.group(1)))}" loading="lazy">'
                    else:
                        tag_str = ""
                elif tag_name == "a":
                    href_match = re.search(r'href="([^"]*)"', tag_str)
                    if href_match:
                        href_val = html_mod.unescape(href_match.group(1)).strip()
                        if any(href_val.lower().startswith(s) for s in _ALLOWED_HREF_SCHEMES):
                            tag_str = f'<a href="{escape(href_val)}">'
                        else:
                            tag_str = "<a>"
                    else:
                        tag_str = "<a>"
                else:
                    # All other allowed tags: strip all attributes
                    tag_str = f"<{tag_name}>"
                result.append(tag_str)
            i = end + 1
        else:
            result.append(escape(content[i]))
            text_len += 1
            i += 1
    return "".join(result).strip()


# ============================================================================
# Location API
# ============================================================================


def _location_query_current(db_path: str) -> dict:
    return location_current(db_path)


def _location_query_pings(
    db_path: str, tz_name: str,
    date: str | None, start: str | None, end: str | None, limit: int,
) -> dict:
    zone, _ = resolve_timezone(tz_name)

    if date:
        since, until = utc_day_bounds(date, zone)
    elif start and end:
        since, _ = utc_day_bounds(start, zone)
        _, until = utc_day_bounds(end, zone)
    else:
        since = until = None

    # Oldest first: the map draws a polyline from this and a LIMIT has to
    # take the start of the window rather than its end.
    return location_history(
        db_path, since=since, until=until, limit=limit, order="asc",
    )


def _location_query_day_summary(db_path: str, tz_name: str, date: str | None) -> dict:
    from istota.geo import reverse_geocode
    from istota.location import db as location_db

    # Per-user pings/places live in location.db; the reverse-geocode cache
    # remains in framework istota.db. Two connections. An ExitStack because the
    # framework one is conditional: `with_geocode_conn` is the module's own
    # helper for exactly this connection and there is no `None` to enter.
    #
    # timeout=5.0 is sqlite3's own default and is what this connection had
    # before it went through the shared helper. It is the *framework* database,
    # not location.db, and the geocode callback can take a write lock on it
    # (`reverse_geocode` caches what it looked up) from a web request thread.
    # `db.get_db` argues the same way for a short budget here: 30s of waiting on
    # istota.db holds the thread and, on the dispatch loop, trips the stall
    # watchdog. The three location.db connections in this module do take 30s.
    framework_db = str(_config.db_path) if _config else ""
    with contextlib.ExitStack() as stack:
        framework_conn = (
            stack.enter_context(
                location_db.with_geocode_conn(framework_db, timeout=5.0)
            )
            if framework_db
            else None
        )
        return location_day_summary(
            db_path,
            day=date,
            tz=tz_name,
            # No framework connection means no geocode cache to read or write.
            # `reverse_geocode` calls `get_reverse_geocode(conn, …)` outside its
            # own try, so handing it None raises rather than degrading; passing
            # None here is what the pipeline reads as "no reverse geocoding",
            # which labels the stop `unknown`. Unreachable through the route —
            # `_get_location_config` returns None without a config — but the
            # helper is importable and this is the contract it was given.
            geocode=(
                (lambda lat, lon: reverse_geocode(lat, lon, framework_conn))
                if framework_conn is not None
                else None
            ),
        )


def _location_query_places(db_path: str, near=None, within_m=None, q=None) -> dict:
    return location_places(db_path, near=near, within_m=within_m, q=q)


def _location_create_place(db_path: str, data: dict) -> dict:
    from istota.location import db as location_db
    from istota.location.logic import assign_pings_to_place

    with location_db.connect(db_path) as conn:
        notes = (data.get("notes") or "").strip() or None
        place_id = location_db.add_place(
            conn,
            name=data["name"],
            lat=data["lat"],
            lon=data["lon"],
            radius_meters=data.get("radius_meters", 100),
            category=data.get("category"),
            notes=notes,
        )
        # `place_id` is resolved at ingest, so a place saved after the fact
        # leaves the pings it contains at NULL. Only the adopt half of the
        # helper can do anything here, and that is a property of *this*
        # route rather than of the helper: `add_place` always inserts, so
        # nothing is attached to the id yet. The skill's `learn` upserts,
        # where the release half does fire and is reported.
        radius_m = data.get("radius_meters", 100)
        lat, lon = data["lat"], data["lon"]
        counts = assign_pings_to_place(conn, place_id, lat, lon, radius_m)
        conn.commit()
        return {
            "id": place_id, "name": data["name"], "lat": lat, "lon": lon,
            "radius_meters": radius_m, "category": data.get("category"),
            "notes": notes,
            "backfilled_pings": counts["assigned"],
        }


def _location_update_place(db_path: str, place_id: int, data: dict) -> dict | None:
    from istota.location import db as location_db
    from istota.location.logic import assign_pings_to_place

    with location_db.connect(db_path) as conn:
        place = location_db.get_place_by_id(conn, place_id)
        if not place:
            return None

        geo_changed = any(k in data for k in ("lat", "lon", "radius_meters"))

        normalized = {k: v for k, v in data.items() if k in ("name", "lat", "lon", "radius_meters", "category", "notes")}
        # Notes: empty string clears the field. update_place skips None values, so
        # write NULL directly when the client sends an empty notes string.
        if "notes" in normalized:
            n = normalized.pop("notes")
            n = n.strip() if isinstance(n, str) else n
            if n:
                normalized["notes"] = n
            else:
                conn.execute("UPDATE places SET notes = NULL WHERE id = ?", (place_id,))
        location_db.update_place(conn, place_id, **normalized)

        updated = location_db.get_place_by_id(conn, place_id)
        if not updated:
            return None

        # Reassign pings when location or radius changed: one released,
        # the other adopted. See `assign_pings_to_place`.
        if geo_changed:
            assign_pings_to_place(
                conn, place_id, updated.lat, updated.lon,
                updated.radius_meters,
            )

        conn.commit()
        return {
            "id": updated.id, "name": updated.name, "lat": updated.lat,
            "lon": updated.lon, "radius_meters": updated.radius_meters,
            "category": updated.category, "notes": updated.notes,
        }


def _location_delete_place(db_path: str, place_id: int) -> bool:
    from istota.location import db as location_db

    with location_db.connect(db_path) as conn:
        deleted = location_db.delete_place_by_id(conn, place_id)
        conn.commit()
        return deleted


@api_router.get("/map/basemap")
async def api_map_basemap(user: dict = Depends(_require_api_auth)):
    """Where this user's maps should fetch their background tiles.

    Not under ``/location`` because the basemap is a property of the web UI
    rather than of the location module — the geospatial surfaces that come
    later read the same seam — and because the resolution lives in
    ``map_basemap``, which the ``web.basemap`` doctor check reads too.

    The CARTO key is returned, but only already embedded in the tile URL the
    browser is about to fetch, never as a field of its own. That is what keeps
    the secrets store's write-only-to-the-browser property intact: this is not
    a generic read path for stored credentials, and adding one would be a much
    larger decision than restoring a map (ISSUE-334).

    Never fails. A basemap that 500s is a blank rectangle where the map was,
    which is the same silent failure the watermark was; on any error the
    deployment default is returned instead.
    """
    from . import map_basemap

    return map_basemap.basemap_for_user(_config, user["username"]).as_dict()


@api_router.get("/location/settings-info")
async def api_location_settings_info(user: dict = Depends(_require_api_auth)):
    """Non-secret bits the /location/settings page needs to render.

    Returns the webhook URL the user should paste into Overland — the
    backend never echoes the ingest_token back, so the URL contains a
    ``<token>`` placeholder. Also exposes the instance-wide place-detection
    knobs as read-only context.
    """
    if not _config:
        return {"webhook_url": "", "place_detection": {}}
    loc = _config.location
    return {
        "webhook_url": _location_webhook_url(),
        "module_enabled": _user_has_location(user["username"]),
        "place_detection": {
            "accuracy_threshold_m": loc.accuracy_threshold_m,
            "visit_exit_minutes": loc.visit_exit_minutes,
        },
    }


# What `GLManager` sends: `[[NSUUID UUID] UUIDString]`, any case.
_LOCATION_DEVICE_ID = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_LOCATION_DEVICE_LABEL_MAX = 64
_LOCATION_DEVICE_DEFAULT_LABELS = {"app": "iPhone", "code": "QR code"}


def _parse_location_device_mint(raw: bytes) -> tuple[str, str | None, str]:
    """Validate a mint body into `(kind, device_id, label)`, or raise a 400 naming the field."""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(400, "invalid JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "the body must be a JSON object")
    unknown = sorted(set(body) - {"kind", "device_id", "label"})
    if unknown:
        raise HTTPException(400, f"unknown field: {unknown[0]}")

    kind = body.get("kind")
    if not isinstance(kind, str) or kind not in _LOCATION_DEVICE_DEFAULT_LABELS:
        raise HTTPException(400, 'kind must be "app" or "code"')

    device_id = None
    if kind == "app":
        device_id = body.get("device_id")
        if not isinstance(device_id, str) or not _LOCATION_DEVICE_ID.fullmatch(device_id):
            raise HTTPException(400, "device_id must be a UUID")
    elif "device_id" in body:
        raise HTTPException(400, 'device_id is not accepted for kind "code"')

    try:
        label = _device_label(body.get("label"), _LOCATION_DEVICE_DEFAULT_LABELS[kind])
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return kind, device_id, label


def _device_label(value: object, default: str) -> str:
    """A device's display label: control characters stripped, trimmed, refused over the cap.

    Shared by location ingest tokens and native-action device tokens, which
    label the same phone. `ValueError` names the problem.
    """
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError("label must be a string")
    label = "".join(c for c in value if unicodedata.category(c) != "Cc").strip()
    if len(label) > _LOCATION_DEVICE_LABEL_MAX:
        raise ValueError(f"label must be at most {_LOCATION_DEVICE_LABEL_MAX} characters")
    return label or default


def _location_devices_list(username: str) -> dict:
    from istota import db
    from istota.location import ingest_tokens

    with db.get_db(_config.db_path) as conn:
        devices = ingest_tokens.list_tokens(conn, username)
        legacy = _legacy_location_token_exists(conn, username)
    return {"devices": devices, "legacy_token": legacy}


def _legacy_location_token_exists(conn, username: str) -> bool:
    """Whether the shared `overland` / `ingest_token` secret from before per-device tokens is stored."""
    from istota.credentials import store as secrets_store

    # `list_user_services` reads key names only: no decrypt, no `last_accessed_at` bump.
    services = secrets_store.list_user_services(_config.db_path, username, connection=conn)
    return any(entry["key"] == "ingest_token" for entry in services.get("overland", []))


def _location_device_mint(username: str, kind: str, device_id: str | None, label: str) -> tuple[int, str]:
    from istota import db
    from istota.location import ingest_signal, ingest_tokens

    with db.get_db(_config.db_path) as conn:
        result = ingest_tokens.mint(conn, username, kind, device_id, label)
    # After the commit, so the receiver's reload sees the new row.
    ingest_signal.signal_reload(_config.db_path)
    return result


def _location_device_delete(username: str, row_id: int) -> bool:
    from istota import db
    from istota.location import ingest_signal, ingest_tokens

    with db.get_db(_config.db_path) as conn:
        deleted = ingest_tokens.delete_token(conn, username, row_id)
    if deleted:
        ingest_signal.signal_reload(_config.db_path)
    return deleted


def _location_legacy_token_delete(username: str) -> bool:
    from istota.credentials import store as secrets_store

    deleted = secrets_store.delete_secret(_config.db_path, username, "overland", "ingest_token")
    if deleted:
        _signal_ingest_reload_if_needed("overland", "ingest_token")
    return deleted


@api_router.get("/location/devices")
async def api_location_devices_list(user: dict = Depends(_require_api_auth)):
    """Every token that can post to `/webhooks/location` for this user.

    Never the token or its hash: `token_tail` is what tells rows apart.
    `legacy_token` says whether the shared `overland` / `ingest_token` secret
    from before per-device tokens still exists.
    """
    if not _config:
        raise HTTPException(503, "config not loaded")
    return await asyncio.to_thread(_location_devices_list, user["username"])


@api_router.post("/location/devices", status_code=201)
async def api_location_devices_mint(request: Request, user: dict = Depends(_require_api_auth)):
    """Mint an ingest token for one device and return it **once**.

    The one place a location token appears in a response body: it has to
    reach a tracker or a QR code. Minting never touches another device's
    token. Every refusal comes before anything is written.
    """
    from istota.location import ingest_tokens

    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    if not _user_has_location(user["username"]):
        # The receiver builds its token map only for users with the module
        # on, so a token minted here would be refused on first use.
        raise HTTPException(
            409,
            "The location module is off for this user, so an ingest "
            "token would not be accepted. Enable it in Settings first.",
        )
    if not _config.site.hostname:
        # With no hostname the webhook URL is relative: the QR decoder rejects
        # it for not being https, and a tracker cannot post to it. Reachable
        # only on a no-auth install, where `_verify_origin` does not check.
        raise HTTPException(
            409,
            "This deployment has no public hostname configured, so the "
            "webhook URL a device posts to cannot be built. Set "
            "[site] hostname and try again.",
        )
    try:
        raw = await read_bounded_body(request, 4096)
    except BodyError as exc:
        raise HTTPException(exc.status, "invalid device body") from None
    kind, device_id, label = _parse_location_device_mint(raw)
    try:
        row_id, token = await asyncio.to_thread(
            _location_device_mint, user["username"], kind, device_id, label,
        )
    except ingest_tokens.TooManyDevices:
        raise HTTPException(
            409,
            f"This account already has {ingest_tokens.MAX_TOKENS_PER_USER} devices. Remove one first.",
        ) from None
    webhook_url = _location_webhook_url(token)
    logger.info("location: minted a %s ingest token for user=%s", kind, user["username"])
    return {
        "id": row_id,
        "token": token,
        "endpoint": webhook_url.split("?", 1)[0],
        "webhook_url": webhook_url,
    }


# Declared before `/location/devices/{row_id}`; the `int` type keeps them apart too.
@api_router.delete("/location/devices/legacy")
async def api_location_devices_delete_legacy(request: Request, user: dict = Depends(_require_api_auth)):
    """Remove the shared ingest token from before per-device tokens."""
    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    if not await asyncio.to_thread(_location_legacy_token_delete, user["username"]):
        raise HTTPException(404, "no shared token")
    logger.info("location: removed the shared ingest token for user=%s", user["username"])
    return {"ok": True}


@api_router.delete("/location/devices/{row_id}")
async def api_location_devices_delete(row_id: int, request: Request, user: dict = Depends(_require_api_auth)):
    """Remove one device's token. 404 for a row that is not the caller's."""
    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    if not await asyncio.to_thread(_location_device_delete, user["username"], row_id):
        raise HTTPException(404, "device not found")
    logger.info("location: removed ingest token %d for user=%s", row_id, user["username"])
    return {"ok": True}


# --- device tokens for the shell's native actions ---------------------------
#
# A per-phone bearer scoped by capability (`istota.webui.device_tokens`). Minting
# and listing are session routes; the token itself reaches only the three
# routes that depend on `router_stubs.require_session_or_device`.


def _device_error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": message, "code": code}, status_code=status)


def _parse_device_mint(raw: bytes) -> tuple[str, str, list] | JSONResponse:
    """Validate a mint body into `(device_id, label, scopes)`, or the 400 to answer instead."""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return _device_error(400, "invalid_body", "invalid JSON")
    if not isinstance(body, dict):
        return _device_error(400, "invalid_body", "the body must be a JSON object")
    unknown = sorted(set(body) - {"device_id", "label", "scopes"})
    if unknown:
        return _device_error(400, "invalid_body", f"unknown field: {unknown[0]}")
    device_id = body.get("device_id")
    if not isinstance(device_id, str) or not _LOCATION_DEVICE_ID.fullmatch(device_id):
        return _device_error(400, "invalid_body", "device_id must be a UUID")
    try:
        label = _device_label(body.get("label"), "iPhone")
    except ValueError as exc:
        return _device_error(400, "invalid_body", str(exc))
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
        return _device_error(400, "invalid_scopes", "scopes must be a non-empty list of names")
    return device_id, label, scopes


def _require_session_or_device(request: Request) -> dict:
    """`router_stubs.session_or_device` for this app.

    A Bearer header is checked as a device token and nothing else: a bad one
    is a 401 even beside a valid session cookie, so a broken shell cannot
    ride a web session. That path skips the origin check, since a browser
    never attaches a bearer on its own. Without one, this is the session and
    origin check every other mutating route makes.
    """
    from istota.lib.tokens import bearer_token

    presented = bearer_token(request.headers.get("authorization", ""))
    if presented is None:
        user = _require_api_auth(request)
        _verify_origin(request)
        return {**user, "device_token": None}
    token = _authenticate_device(presented)
    if token is None:
        raise _UnauthorizedException()
    return {"username": token.user_id, "display_name": token.user_id, "device_token": token}


def _authenticate_device(presented: str):
    """The live device token for a presented bearer, or None. Logs only the tail."""
    from istota.webui import device_tokens

    if not _config:
        return None
    with _db.get_db(_config.db_path) as conn:
        token = device_tokens.authenticate(conn, presented)
    if token is None:
        logger.info("device token ...%s refused: unknown", presented[-4:])
        return None
    identity = web_auth.get_identity(_config.db_path, token.user_id)
    if identity is not None and identity.disabled:
        logger.info("device token ...%s refused: account disabled", token.token_tail)
        return None
    if not web_auth.credential_still_valid(_config, token.user_id, token.auth_method, token.auth_epoch):
        logger.info("device token ...%s refused: credential revoked", token.token_tail)
        return None
    return token


def _device_list(username: str) -> dict:
    from istota.webui import device_tokens

    with _db.get_db(_config.db_path) as conn:
        phones, trackers = device_tokens.phones(conn, username)
        legacy = _legacy_location_token_exists(conn, username)
    return {"devices": phones, "location_trackers": trackers, "legacy_location_token": legacy}


def _device_revoke_phone(username: str, device_id: str) -> tuple[bool, bool]:
    from istota.location import ingest_signal
    from istota.webui import device_tokens

    with _db.get_db(_config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token, location = device_tokens.revoke_phone(conn, username, device_id)
    if location:
        # After the commit, so the receiver's rebuild cannot read the row back.
        ingest_signal.signal_reload(_config.db_path)
    return token, location


def _device_mint(
    username: str, device_id: str, label: str, scopes: list, auth: dict,
) -> tuple[int, str] | JSONResponse:
    from istota.webui import device_tokens
    from istota.workspace import quick_notes

    try:
        wanted = device_tokens.validate_scopes(scopes)
    except device_tokens.UnknownScope as exc:
        return _device_error(400, "unknown_scope", f"unknown scope: {exc}")
    except ValueError as exc:
        return _device_error(400, "invalid_scopes", str(exc))
    with _db.get_db(_config.db_path) as conn:
        # Here rather than in `mint`, which knows nothing of profiles: a
        # `notes` token with nowhere to put a note would fail on every send.
        if "notes" in wanted and quick_notes.configured_folder(conn, username) is None:
            return _device_error(409, "notes_folder_unset", "Choose a quick notes folder first.")
        try:
            return device_tokens.mint(
                conn, username, device_id, label, wanted,
                auth_method=auth["method"], auth_epoch=auth["epoch"],
            )
        except device_tokens.TooManyDevices:
            return _device_error(
                409, "too_many_devices",
                f"This account already has {device_tokens.MAX_TOKENS_PER_USER} devices. Remove one first.",
            )


def _device_delete(username: str, row_id: int) -> bool:
    from istota.webui import device_tokens

    with _db.get_db(_config.db_path) as conn:
        return device_tokens.delete_token(conn, username, row_id)


def _device_delete_by_hash(token_hash: str) -> bool:
    from istota.webui import device_tokens

    with _db.get_db(_config.db_path) as conn:
        return device_tokens.delete_by_hash(conn, token_hash)


@api_router.get("/devices")
async def api_devices_list(user: dict = Depends(_require_api_auth)):
    """Every phone that holds a credential for this user, once each, plus location trackers.

    A phone's device token and its location `'app'` token are joined on the
    device id (`device_tokens.phones`). Location `'code'` tokens and the
    legacy shared secret name no device and are listed beside them. Never a
    token or its hash; `token_tail` tells rows apart.
    """
    if not _config:
        raise HTTPException(503, "config not loaded")
    return await asyncio.to_thread(_device_list, user["username"])


@api_router.delete("/devices/phones/{device_id}")
async def api_devices_revoke_phone(device_id: str, request: Request, user: dict = Depends(_require_api_auth)):
    """Revoke every token one phone holds, in one transaction. 404 when the caller has none for it."""
    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    if not _LOCATION_DEVICE_ID.fullmatch(device_id):
        raise HTTPException(400, "device_id must be a UUID")
    token, location = await asyncio.to_thread(_device_revoke_phone, user["username"], device_id)
    if not token and not location:
        raise HTTPException(404, "device not found")
    logger.info(
        "devices: revoked a phone for user=%s (device token: %s, location token: %s)",
        user["username"], token, location,
    )
    return {"ok": True, "token": token, "location": location}


@api_router.post("/devices", status_code=201)
async def api_devices_mint(request: Request, user: dict = Depends(_require_api_auth)):
    """Mint or replace this device's token and return it **once**.

    Replacing keeps the row and kills the old token. Every refusal comes
    before anything is written.
    """
    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    try:
        raw = await read_bounded_body(request, 4096)
    except BodyError as exc:
        return _device_error(exc.status, "invalid_body", "invalid device body")
    parsed = _parse_device_mint(raw)
    if isinstance(parsed, JSONResponse):
        return parsed
    device_id, label, scopes = parsed
    auth = await asyncio.to_thread(_session_auth, request)
    result = await asyncio.to_thread(_device_mint, user["username"], device_id, label, scopes, auth)
    if isinstance(result, JSONResponse):
        return result
    row_id, token = result
    granted = sorted(set(scopes))
    logger.info("devices: minted a device token (%s) for user=%s", " ".join(granted), user["username"])
    return {"id": row_id, "token": token, "scopes": granted}


# Declared before `/devices/{row_id}`; the `int` type keeps them apart too.
@api_router.delete("/devices/self")
async def api_devices_delete_self(user: dict = Depends(require_session_or_device(None))):
    """The shell revokes its own token, by the bearer alone.

    Works with an expired web session, which is when a reset or sign-out
    most needs it. The session path reaches this too but has no token to
    name, so it is refused.
    """
    token = user["device_token"]
    if token is None:
        return _device_error(401, "device_token_required", "Only a device token can revoke itself.")
    if not await asyncio.to_thread(_device_delete_by_hash, token.token_hash):
        raise _UnauthorizedException()
    logger.info("devices: device token %d revoked itself for user=%s", token.id, user["username"])
    return {"ok": True}


@api_router.delete("/devices/{row_id}")
async def api_devices_delete(row_id: int, request: Request, user: dict = Depends(_require_api_auth)):
    """Revoke one device's token from Settings. 404 for a row that is not the caller's."""
    _verify_origin(request)
    if not _config:
        raise HTTPException(503, "config not loaded")
    if not await asyncio.to_thread(_device_delete, user["username"], row_id):
        raise HTTPException(404, "device not found")
    logger.info("devices: revoked device token %d for user=%s", row_id, user["username"])
    return {"ok": True}


@api_router.get("/location/current")
async def api_location_current(user: dict = Depends(_require_api_auth)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    return await asyncio.to_thread(_location_query_current, db_path)


@api_router.get("/location/pings")
async def api_location_pings(
    user: dict = Depends(_require_api_auth),
    date: str = Query(default=""),
    start: str = Query(default=""),
    end: str = Query(default=""),
    limit: int = Query(default=5000, le=50000),
    tz: str = Query(default=""),
):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, tz_name = loc
    effective_tz = _resolve_tz(tz, tz_name)
    return await asyncio.to_thread(
        _location_query_pings, db_path, effective_tz,
        date or None, start or None, end or None, limit,
    )


@api_router.get("/location/day-summary")
async def api_location_day_summary(
    user: dict = Depends(_require_api_auth),
    date: str = Query(default=""),
    tz: str = Query(default=""),
):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, tz_name = loc
    effective_tz = _resolve_tz(tz, tz_name)
    return await asyncio.to_thread(
        _location_query_day_summary, db_path, effective_tz, date or None,
    )


@api_router.get("/location/places")
async def api_location_places(
    user: dict = Depends(_require_api_auth),
    near: str = Query(default=""),
    lat: float | None = Query(default=None),
    lon: float | None = Query(default=None),
    within_km: float | None = Query(default=None, gt=0, le=20000),
    q: str = Query(default="", max_length=200),
):
    if near not in ("", "last"):
        return JSONResponse({"error": "near must be 'last'"}, status_code=400)
    if (lat is None) != (lon is None):
        return JSONResponse({"error": "lat and lon must be given together"}, status_code=400)
    anchor = "last" if near == "last" else None
    if lat is not None:
        # The negated range test also refuses NaN, which compares false.
        if not -90 <= lat <= 90:
            return JSONResponse({"error": "lat must be between -90 and 90"}, status_code=400)
        if not -180 <= lon <= 180:
            return JSONResponse({"error": "lon must be between -180 and 180"}, status_code=400)
        anchor = (lat, lon)
    if within_km is not None and anchor is None:
        return JSONResponse({"error": "within_km needs near or lat/lon"}, status_code=400)
    within_m = within_km * 1000 if within_km is not None else None

    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    return await asyncio.to_thread(
        _location_query_places, db_path, anchor, within_m, q or None,
    )


@api_router.post("/location/places")
async def api_location_create_place(request: Request, user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    data = await request.json()
    if not data.get("name") or "lat" not in data or "lon" not in data:
        return JSONResponse({"error": "name, lat, lon required"}, status_code=400)
    try:
        result = await asyncio.to_thread(_location_create_place, db_path, data)
        return result
    except Exception as e:
        logger.error("Failed to create place: %s", e)
        return JSONResponse({"error": "failed to create place"}, status_code=400)


@api_router.put("/location/places/{place_id}")
async def api_location_update_place(place_id: int, request: Request, user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    data = await request.json()
    result = await asyncio.to_thread(_location_update_place, db_path, place_id, data)
    if not result:
        return JSONResponse({"error": "place not found or not editable"}, status_code=404)
    return result


@api_router.delete("/location/places/{place_id}")
async def api_location_delete_place(place_id: int, request: Request, user: dict = Depends(_require_api_auth), _csrf: None = Depends(_verify_origin)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    deleted = await asyncio.to_thread(_location_delete_place, db_path, place_id)
    if not deleted:
        return JSONResponse({"error": "place not found or not deletable"}, status_code=404)
    return {"status": "ok"}


@api_router.get("/location/places/{place_id}/stats")
async def api_location_place_stats(place_id: int, user: dict = Depends(_require_api_auth)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    result = await asyncio.to_thread(_location_place_stats, db_path, place_id)
    if result is None:
        return JSONResponse({"error": "place not found"}, status_code=404)
    return result


@api_router.get("/location/discover-places")
async def api_location_discover_places(
    user: dict = Depends(_require_api_auth),
    min_pings: int = Query(default=10, ge=3, le=1000),
):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    return await asyncio.to_thread(_location_discover_places, db_path, min_pings)


@api_router.get("/location/dismissed-clusters")
async def api_location_list_dismissed(user: dict = Depends(_require_api_auth)):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    return await asyncio.to_thread(_location_list_dismissed, db_path)


@api_router.post("/location/dismissed-clusters")
async def api_location_dismiss_cluster(
    request: Request,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    data = await request.json()
    if "lat" not in data or "lon" not in data or "radius_meters" not in data:
        return JSONResponse({"error": "lat, lon, radius_meters required"}, status_code=400)
    try:
        result = await asyncio.to_thread(
            _location_dismiss_cluster, db_path, data,
        )
        return result
    except Exception as e:
        logger.error("Failed to dismiss cluster: %s", e)
        return JSONResponse({"error": "failed to dismiss cluster"}, status_code=400)


@api_router.delete("/location/dismissed-clusters/{cluster_id}")
async def api_location_restore_dismissed(
    cluster_id: int,
    user: dict = Depends(_require_api_auth),
    _csrf: None = Depends(_verify_origin),
):
    loc = _get_location_config(user["username"])
    if not loc:
        return JSONResponse({"error": "location not available"}, status_code=404)
    db_path, _user_id, _ = loc
    deleted = await asyncio.to_thread(_location_restore_dismissed, db_path, cluster_id)
    if not deleted:
        return JSONResponse({"error": "dismissed cluster not found"}, status_code=404)
    return {"status": "ok"}


# ============================================================================
# App assembly — order matters: API > auth > static
# ============================================================================

app.include_router(api_router)
app.include_router(auth_router)
app.include_router(public_router)

from istota.webui.mobile_routes import router as _mobile_router

app.include_router(_mobile_router, prefix="/istota/api/mobile", tags=["mobile"])

# Feeds web API — native, in-process module backed by per-user SQLite.
from istota.feeds.routes import require_auth as _feeds_require_auth
from istota.feeds.routes import router as _feeds_router
from istota.feeds.routes import verify_origin as _feeds_verify_origin

app.include_router(_feeds_router, prefix="/istota/api/feeds", tags=["feeds"])
app.dependency_overrides[_feeds_require_auth] = _require_api_auth
app.dependency_overrides[_feeds_verify_origin] = _verify_origin

# Briefings web API — native, in-process module backed by per-user SQLite.
from istota.briefings.routes import require_auth as _briefings_require_auth
from istota.briefings.routes import router as _briefings_router
from istota.briefings.group_routes import router as _group_briefings_router

app.include_router(_group_briefings_router, prefix="/istota/api", tags=["briefings"])
from istota.briefings.routes import verify_origin as _briefings_verify_origin

app.include_router(_briefings_router, prefix="/istota/api/briefings", tags=["briefings"])
app.dependency_overrides[_briefings_require_auth] = _require_api_auth
app.dependency_overrides[_briefings_verify_origin] = _verify_origin

# Money web API — mounted when the optional ``money`` extra is installed.
try:
    from istota.money.routes import require_auth as _money_require_auth
    from istota.money.routes import router as _money_router
    from istota.money.routes import verify_origin as _money_verify_origin

    app.include_router(_money_router, prefix="/istota/api/money", tags=["money"])
    app.dependency_overrides[_money_require_auth] = _require_api_auth
    app.dependency_overrides[_money_verify_origin] = _verify_origin
except ImportError:
    pass

# Health web API. Routes mount unconditionally; per-request auth
# resolves via ``is_module_enabled``, which honors the per-user opt-out.
from istota.health.routes import require_auth as _health_require_auth
from istota.health.routes import router as _health_router
from istota.health.routes import verify_origin as _health_verify_origin

app.include_router(_health_router, prefix="/istota/api/health", tags=["health"])
app.dependency_overrides[_health_require_auth] = _require_api_auth
app.dependency_overrides[_health_verify_origin] = _verify_origin

# Garmin auth API — module-agnostic (Garmin is a cross-module connected
# service). Not gated on the health module: a health-opted-out user can
# still connect Garmin for the location track importer.
from istota.webui.garmin_routes import require_auth as _garmin_require_auth
from istota.webui.garmin_routes import router as _garmin_router
from istota.webui.garmin_routes import verify_origin as _garmin_verify_origin

app.include_router(_garmin_router, prefix="/istota/api/garmin", tags=["garmin"])
app.dependency_overrides[_garmin_require_auth] = _require_api_auth
app.dependency_overrides[_garmin_verify_origin] = _verify_origin

# A subject's network access, for the job and assignment pages. The stubs are the shared objects, overridden above.
from istota.webui.egress_routes import router as _egress_router

app.include_router(_egress_router, prefix="/istota/api", tags=["egress"])

# Settings > Scheduled jobs, on the same shared stubs.
from istota.webui.job_routes import router as _job_router

app.include_router(_job_router, prefix="/istota/api", tags=["jobs"])

# Settings > Assignments, on the same shared stubs.
from istota.webui.assignment_routes import router as _assignment_router

app.include_router(_assignment_router, prefix="/istota/api", tags=["assignments"])

# Workspace is a core page, independent of per-user module switches.
from istota.webui.workspace_routes import require_auth as _workspace_require_auth
from istota.webui.workspace_routes import router as _workspace_router

app.include_router(_workspace_router, prefix="/istota/api/workspace", tags=["workspace"])
app.dependency_overrides[_workspace_require_auth] = _require_api_auth
app.dependency_overrides[_session_or_device] = _require_session_or_device

# Groups is core; administration never grants member content access.
from istota.groups.routes import require_admin as _groups_require_admin
from istota.groups.routes import require_auth as _groups_require_auth
from istota.groups.routes import router as _groups_router
from istota.groups.routes import verify_origin as _groups_verify_origin

app.include_router(_groups_router, prefix="/istota/api", tags=["groups"])
app.dependency_overrides[_groups_require_admin] = _require_admin
app.dependency_overrides[_groups_require_auth] = _require_api_auth
app.dependency_overrides[_groups_verify_origin] = _verify_origin

# Admin › Briefings spans the personal and group stores, so it is its own router.
from istota.briefings.admin_routes import router as _admin_briefings_router
from istota.briefings.admin_routes import step_up_gate as _admin_briefings_step_up

app.include_router(_admin_briefings_router, prefix="/istota/api", tags=["briefings"])
app.dependency_overrides[_admin_briefings_step_up] = lambda: _require_step_up

# The Istota calendar feed: a public route, its token the whole credential
# (`sharing/feed_routes.py`). Before the static mount, which would take the path.
from istota.sharing import feed_routes as _feed_routes

app.include_router(_feed_routes.router)
app.dependency_overrides[_feed_routes.current_config] = lambda: _config
app.dependency_overrides[_feed_routes.client_address] = _client_ip

# Open Cloud Mesh: discovery and offers at the root, unauthenticated
# (`sharing/ocm_routes.py`). Always included; each route answers 404 while
# `[sharing.ocm] enabled` is off, read per request so a reload closes them.
from istota.sharing import ocm_routes as _ocm_routes

app.include_router(_ocm_routes.router)
app.dependency_overrides[_ocm_routes.current_config] = lambda: _config
app.dependency_overrides[_ocm_routes.client_address] = _client_ip

# Serve SvelteKit build as static files (catch-all for SPA routing)
if _STATIC_DIR.is_dir():
    app.mount(
        "/istota",
        cache_header_statics(_STATIC_DIR),
        name="web-static",
    )
