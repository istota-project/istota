"""End-to-end probe for the Monarch sign-in, against the live service.

Run it from a terminal, and it asks for everything it needs without showing
what is typed::

    uv run python scripts/probe_monarch_login.py

It signs in as the settings page does, then:

1. checks that the cookies came back;
2. makes one GraphQL read with them;
3. stores them encrypted in a throwaway database, reads them back, and fetches
   the last week of transactions with a second client, as the daily sync does.

Nothing is kept, and no installation's config or database is read. The output
holds no email address, password, code, cookie, token, amount or account name.
The last line is ``PASS`` or ``FAIL``, and the exit code says which step:

    0  everything worked
    1  no usable answer from Monarch (network, timeout, unexpected reply)
    2  no terminal to ask on, or nothing entered
    3  Cloudflare refused a request before it reached Monarch
    4  an authenticator code is needed, or the one given was spent
    5  Monarch refused the email, password or code, or answered with an error
       whose status is printed
    6  signed in, but a later step failed: the cookies do not work, or there
       was no usable answer
    7  Monarch refused the client's identity (its "update the app" answer)
    8  Monarch wants a CAPTCHA
    9  Monarch emailed a code and it was not entered
   10  everything worked, but a request before the sign-in was refused, for the
       client version or the CSRF token, and the sign-in went on without it

``MM_EMAIL``, ``MM_PASSWORD``, ``MM_MFA_TOTP`` and ``MM_EMAIL_OTP`` answer the
questions for a run with no terminal.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import logging
import os
import secrets
import sys
import tempfile
from pathlib import Path

from istota import db
from istota.credentials import store
from istota.money._vendor import monarch_client
from istota.money._vendor.monarch_client import (
    MonarchAuthError,
    MonarchCaptchaRequired,
    MonarchClient,
    MonarchClientOutdated,
    MonarchCloudflareBlocked,
    MonarchCookieAuth,
    MonarchEmailOTPRequired,
    MonarchMFARequired,
    fetch_live_client_version,
)
from istota.money.core.importers.monarch_api import fetch_monarch_transactions
from istota.money.core.models import (
    MonarchConfig,
    MonarchCredentials,
    MonarchSyncSettings,
    MonarchTagFilters,
)

FAILURES = {
    MonarchCloudflareBlocked: (3, "cloudflare_blocked"),
    MonarchMFARequired: (4, "mfa_required"),
    MonarchAuthError: (5, "auth_error"),
    MonarchClientOutdated: (7, "client_outdated"),
    MonarchCaptchaRequired: (8, "captcha_required"),
    MonarchEmailOTPRequired: (9, "email_otp_required"),
}


def _emit(label: str, payload: dict) -> None:
    print(f"--- {label} ---")
    print(json.dumps(payload, indent=2))


def _ask(question: str) -> str:
    """What is typed at the terminal, which is not shown; "" without one."""
    return getpass.getpass(f"{question} (not shown): ") if sys.stdin.isatty() else ""


def _error(exc: Exception) -> str:
    """What failed, without anything Monarch wrote. The client quotes a reply
    after the first colon, and the two code requests are Monarch's own text."""
    if isinstance(exc, (MonarchEmailOTPRequired, MonarchMFARequired)):
        return type(exc).__name__
    cause = f" ({type(exc.__cause__).__name__})" if exc.__cause__ else ""
    return f"{type(exc).__name__}: {str(exc).partition(': ')[0]}{cause}"


class _ClientWarnings(logging.Handler):
    """Keeps the name of each warning the client logs and prints none, since
    their arguments are the replies. The client goes on without a version or a
    CSRF token, and says so only here."""

    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == monarch_client.__name__ and record.levelno >= logging.WARNING:
            self.names.append(str(record.msg).partition(" ")[0])

    def before_the_sign_in(self) -> list[str]:
        return sorted({
            name for name in self.names
            if name.startswith(("monarch_version_fetch", "monarch_csrf_bootstrap"))
        })


async def _sign_in(email: str, password: str) -> MonarchCookieAuth:
    """Sign in, asking once for a code when Monarch wants one."""
    codes = {
        "mfa_totp": os.environ.get("MM_MFA_TOTP", "").strip() or None,
        "email_otp": os.environ.get("MM_EMAIL_OTP", "").strip() or None,
    }
    try:
        return await MonarchClient.login_with_credentials(
            email=email, password=password, **codes)
    except MonarchEmailOTPRequired:
        code = _ask("Code Monarch just emailed").strip()
        if not code:
            raise
        codes["email_otp"] = code
    except MonarchMFARequired:
        code = _ask("Current code from the authenticator app").strip()
        if not code:
            raise
        codes["mfa_totp"] = code
    return await MonarchClient.login_with_credentials(
        email=email, password=password, **codes)


def _stored_and_read_back(auth: MonarchCookieAuth) -> MonarchCookieAuth:
    """The cookies through the credential store the settings page and the sync
    use, in a database that lasts for this call, under a key made for it."""
    os.environ["ISTOTA_SECRET_KEY"] = secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "probe.db"
        db.init_db(path)
        for name in ("session_id", "csrftoken"):
            store.set_secret(path, "probe", "monarch", name, getattr(auth, name))
        return MonarchCookieAuth(
            session_id=store.get_secret(path, "probe", "monarch", "session_id") or "",
            csrftoken=store.get_secret(path, "probe", "monarch", "csrftoken") or "",
        )


async def _sync_read(auth: MonarchCookieAuth) -> None:
    await fetch_monarch_transactions(
        MonarchConfig(
            credentials=MonarchCredentials(
                session_id=auth.session_id, csrftoken=auth.csrftoken),
            sync=MonarchSyncSettings(), accounts={}, categories={},
            tags=MonarchTagFilters(),
        ),
        lookback_days=7,
    )


async def _probe(warnings: _ClientWarnings) -> int:
    email = (os.environ.get("MM_EMAIL") or _ask("Monarch email")).strip()
    password = os.environ.get("MM_PASSWORD") or _ask("Monarch password")
    if not (email and password):
        print("Run this in a terminal and enter the email and password.", file=sys.stderr)
        return 2

    # A stale version is refused only after the password was accepted, so it is
    # worth seeing even when the sign-in below succeeds.
    _emit("client", {
        "library": f"httpx {monarch_client.httpx.__version__}",
        "live_version": await fetch_live_client_version(),
        "fallback_version": monarch_client.CLIENT_VERSION,
    })

    try:
        auth = await _sign_in(email, password)
    except Exception as exc:  # noqa: BLE001 — each kind has its exit code
        code, kind = FAILURES.get(type(exc), (1, "no_usable_answer"))
        _emit("sign_in", {
            "ok": False, "kind": kind, "error": _error(exc),
            "went_on_without": warnings.before_the_sign_in(),
        })
        return code
    _emit("sign_in", {
        "ok": True,
        "session_id_length": len(auth.session_id),
        "csrftoken_length": len(auth.csrftoken),
        "went_on_without": warnings.before_the_sign_in(),
    })

    step = "read_with_the_new_cookies"
    try:
        me = await MonarchClient(auth).whoami()
        _emit(step, {"ok": bool(me.get("id"))})
        if not me.get("id"):
            return 6
        step = "sync_read_with_the_stored_cookies"
        stored = _stored_and_read_back(auth)
        await _sync_read(stored)
        _emit(step, {"ok": stored == auth})
        if stored != auth:
            return 6
        return 10 if warnings.before_the_sign_in() else 0
    except Exception as exc:  # noqa: BLE001
        blocked = "cloudflare" in str(exc).lower()
        _emit(step, {"ok": False, "error": _error(exc), "cloudflare": blocked})
        return 3 if blocked else 6


def main() -> int:
    warnings = _ClientWarnings()
    logging.getLogger().addHandler(warnings)
    try:
        code = asyncio.run(_probe(warnings))
    finally:
        logging.getLogger().removeHandler(warnings)
    print("PASS" if code == 0 else f"FAIL (exit {code})")
    return code


if __name__ == "__main__":
    sys.exit(main())
