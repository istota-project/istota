"""Short-lived browser approvals, independent of HTTP and session construction.

Approval callers must supply a live browser identity after CSRF verification.
Redemption returns only that validated authority and when the browser's sign-in
began, which is when the new session's maximum age counts from. The consumer creates a fresh session and a request-specific receipt.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import hmac
import logging
from pathlib import Path
import re
import json
import secrets
import sqlite3
from urllib.parse import urlsplit

from istota.db import get_db
from istota.webui import auth
from istota.webui.origin import WEB_UI_BASE_PATH, external_origin

logger = logging.getLogger("istota.webui.mobile_auth")

REQUEST_TTL_SECONDS = 600
CODE_TTL_SECONDS = 60
MAX_CREATIONS = 10
MAX_PENDING = 5
MAX_REQUESTS = 10_000
PRUNE_LIMIT = 100
PAIRING_TTL_SECONDS = 300
MAX_LIVE_PAIRINGS = 3
MAX_PAIR_ATTEMPTS = 10


class HandoffError(ValueError):
    """A fixed reason: invalid, expired, replay, or throttled; never proof data."""


@dataclass(frozen=True)
class HandoffRequest:
    request_id: str
    state: str
    expires_at: str


@dataclass(frozen=True)
class Approval:
    request_id: str
    code: str
    state: str


@dataclass(frozen=True)
class Credential:
    user_id: str
    method: str
    epoch: int
    started_at: int | None = None
    # Begun by a pairing code, so no browser signed in on this phone.
    paired: bool = False


@dataclass(frozen=True)
class Pairing:
    id: int
    code: str
    expires_at: str


def _valid_proof(value: object) -> bool:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{43}", value) is None:
        return False
    decoded = base64.urlsafe_b64decode(value + "=")
    return base64.urlsafe_b64encode(decoded).decode().rstrip("=") == value


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def _prune(conn: sqlite3.Connection, now: str, limit: int) -> int:
    count = conn.execute(
        "DELETE FROM web_mobile_auth_requests WHERE request_id IN "
        "(SELECT request_id FROM web_mobile_auth_requests WHERE expires_at <= ? ORDER BY expires_at LIMIT ?)",
        (now, limit),
    ).rowcount
    window_start = auth._timestamp(-REQUEST_TTL_SECONDS)
    conn.execute(
        "DELETE FROM web_auth_attempts WHERE id IN "
        "(SELECT id FROM web_auth_attempts WHERE kind IN ('mobile_create','mobile_pair') AND at <= ? "
        "ORDER BY at LIMIT ?)",
        (window_start, limit),
    )
    # Kept a request's lifetime past expiry, so the laptop's poll can still read `connected`.
    conn.execute(
        "DELETE FROM web_mobile_pairings WHERE id IN "
        "(SELECT id FROM web_mobile_pairings WHERE expires_at <= ? ORDER BY expires_at LIMIT ?)",
        (window_start, limit),
    )
    return count


def prune_requests(db_path: Path, *, limit: int = MAX_REQUESTS) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_REQUESTS:
        raise ValueError("Invalid prune limit")
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _prune(conn, auth._timestamp(), limit)


def _source_digest(source: object) -> str:
    if not isinstance(source, str) or not source or len(source) > 256:
        raise HandoffError("invalid")
    return hashlib.sha256(source.encode()).hexdigest()


def _over_limit(conn: sqlite3.Connection, kind: str, source_digest: str, now: str, max_attempts: int) -> bool:
    """Whether a source, or the live requests of the whole installation, are at a cap. Reads only."""
    pending = conn.execute(
        "SELECT count(*) FROM web_mobile_auth_requests WHERE source=? AND expires_at>? AND consumed_at IS NULL",
        (source_digest, now),
    ).fetchone()[0]
    live = conn.execute("SELECT count(*) FROM web_mobile_auth_requests WHERE expires_at>?", (now,)).fetchone()[0]
    return (pending >= MAX_PENDING or live >= MAX_REQUESTS
            or auth._attempts(conn, kind, source_digest, REQUEST_TTL_SECONDS) >= max_attempts)


def _refuse_over_limit(db_path: Path, kind: str, source_digest: str, max_attempts: int) -> None:
    """Refuse a throttled caller before the write lock is asked for; `_admit` decides under it."""
    with get_db(db_path) as conn:
        if _over_limit(conn, kind, source_digest, auth._timestamp(), max_attempts):
            raise HandoffError("throttled")


def _admit(conn: sqlite3.Connection, kind: str, source_digest: str, now: str, max_attempts: int) -> bool:
    """Admit one handoff attempt from a source and record it, in the caller's transaction."""
    total = conn.execute("SELECT count(*) FROM web_mobile_auth_requests").fetchone()[0]
    if total >= MAX_REQUESTS or _over_limit(conn, kind, source_digest, now, max_attempts):
        return False
    conn.execute("INSERT INTO web_auth_attempts(kind,key,at) VALUES(?,?,?)", (kind, source_digest, now))
    return True


def create_request(db_path: Path, *, challenge: str, state: str, source: str) -> HandoffRequest:
    if not _valid_proof(challenge) or not _valid_proof(state):
        raise HandoffError("invalid")
    source_digest = _source_digest(source)
    _refuse_over_limit(db_path, "mobile_create", source_digest, MAX_CREATIONS)
    request_id = secrets.token_urlsafe(32)
    now, expires = auth._timestamp(), auth._timestamp(REQUEST_TTL_SECONDS)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _prune(conn, now, PRUNE_LIMIT)
        admitted = _admit(conn, "mobile_create", source_digest, now, MAX_CREATIONS)
        if admitted:
            conn.execute(
                "INSERT INTO web_mobile_auth_requests(request_id,challenge,state,source,created_at,expires_at) "
                "VALUES(?,?,?,?,?,?)", (request_id, challenge, state, source_digest, now, expires),
            )
    # Commit bounded maintenance even when admission was refused.
    if not admitted:
        raise HandoffError("throttled")
    return HandoffRequest(request_id, state, expires)


def _request(conn: sqlite3.Connection, request_id: str, now: str) -> sqlite3.Row:
    if not _valid_proof(request_id):
        raise HandoffError("invalid")
    row = conn.execute("SELECT * FROM web_mobile_auth_requests WHERE request_id=?", (request_id,)).fetchone()
    if row is None:
        raise HandoffError("invalid")
    if row["expires_at"] <= now:
        raise HandoffError("expired")
    return row


def get_request(db_path: Path, request_id: str) -> HandoffRequest:
    with get_db(db_path) as conn:
        row = _request(conn, request_id, auth._timestamp())
        if row["consumed_at"] is not None:
            raise HandoffError("replay")
        return HandoffRequest(row["request_id"], row["state"], row["expires_at"])


def _validate_credential(conn: sqlite3.Connection, config, user_id: str, method: str, epoch: int) -> None:
    if not isinstance(user_id, str) or not user_id or type(epoch) is not int:
        raise HandoffError("invalid")
    if config.users and user_id not in config.users:
        raise HandoffError("invalid")
    if method == "none":
        if not config.web.has_method("none") or user_id != config.local_user_id or epoch != 0:
            raise HandoffError("invalid")
        identity = auth._get_identity(conn, user_id)
        if identity and identity.disabled:
            raise HandoffError("invalid")
        return
    try:
        auth.validate_session_credential(config.db_path, user_id, method, epoch, config.web, conn=conn)
    except ValueError:
        raise HandoffError("invalid") from None


def approve_request(config, request_id: str, *, user_id: str, method: str, epoch: int,
                    started_at: int | None = None) -> Approval:
    code = secrets.token_urlsafe(32)
    with get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _request(conn, request_id, auth._timestamp())
        if row["code_digest"] is not None or row["consumed_at"] is not None:
            raise HandoffError("replay")
        _validate_credential(conn, config, user_id, method, epoch)
        conn.execute(
            "UPDATE web_mobile_auth_requests SET user_id=?,auth_method=?,auth_epoch=?,session_started_at=?,"
            "code_digest=?,code_expires_at=? WHERE request_id=?",
            (user_id, method, epoch, started_at, _digest(code),
             min(row["expires_at"], auth._timestamp(CODE_TTL_SECONDS)), request_id),
        )
        return Approval(request_id, code, row["state"])


def redeem_request(config, request_id: str, *, code: str, verifier: str) -> Credential:
    if not _valid_proof(code) or not _valid_proof(verifier):
        raise HandoffError("invalid")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode().rstrip("=")
    with get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = auth._timestamp()
        row = _request(conn, request_id, now)
        if (row["code_digest"] is None or not hmac.compare_digest(row["code_digest"], _digest(code))
                or not hmac.compare_digest(row["challenge"], challenge)):
            raise HandoffError("invalid")
        if row["consumed_at"] is not None:
            raise HandoffError("replay")
        if row["code_expires_at"] <= now:
            raise HandoffError("expired")
        _validate_credential(conn, config, row["user_id"], row["auth_method"], row["auth_epoch"])
        conn.execute("UPDATE web_mobile_auth_requests SET consumed_at=? WHERE request_id=?", (now, request_id))
        paired = conn.execute("SELECT 1 FROM web_mobile_pairings WHERE request_id=?", (request_id,)).fetchone()
        return Credential(row["user_id"], row["auth_method"], row["auth_epoch"], row["session_started_at"],
                          paired is not None)


def pairing_server(config) -> str:
    """The canonical https base URL a pairing payload names, from config alone.

    ASCII host (an internationalized name in its xn-- form), the port only when
    it is not 443, and the web UI's path with its trailing slash. Raises
    ValueError when the configured origin is not https or not a bare host.
    """
    host, scheme = external_origin(config)
    if scheme != "https":
        raise ValueError("pairing needs an https origin")
    parts = urlsplit(f"//{host}")
    if (parts.username is not None or parts.password is not None or parts.path or parts.query
            or parts.fragment or not parts.hostname):
        raise ValueError("the site's hostname is not a bare host")
    port = parts.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("the site's hostname has an invalid port")
    name = parts.hostname.lower()
    if ":" in name:
        raise ValueError("the site's hostname is an IPv6 literal")
    try:
        authority = name.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("the site's hostname is not a valid domain name") from exc
    # The stdlib codec is IDNA 2003, which remaps some names (ß, joiners, width
    # forms) to a different domain than browsers and iOS resolve. An ASCII name,
    # an xn-- one included, was not converted.
    if not name.isascii() and authority.encode("ascii").decode("idna") != name:
        raise ValueError("the site's hostname has no unambiguous ASCII form")
    if port is not None and port != 443:
        authority += f":{port}"
    return f"https://{authority}{WEB_UI_BASE_PATH}/"


def pairing_payload(server: str, code: str) -> str:
    """The version 1 QR string: compact JSON in the vectors' key order."""
    if not isinstance(server, str) or not server.startswith("https://") or not server.endswith("/"):
        raise ValueError("pairing server must be a canonical https base")
    if not _valid_proof(code):
        raise ValueError("pairing code must be 32 bytes of unpadded base64url")
    return json.dumps({"istota": "pair", "v": 1, "server": server, "code": code}, separators=(",", ":"))


def create_pairing(config, *, user_id: str, method: str, epoch: int, started_at: int | None = None) -> Pairing:
    """Mint a code for a live session's credential; the raw code leaves only here."""
    code = secrets.token_urlsafe(32)
    now, expires = auth._timestamp(), auth._timestamp(PAIRING_TTL_SECONDS)
    with get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _prune(conn, now, PRUNE_LIMIT)
        _validate_credential(conn, config, user_id, method, epoch)
        live = conn.execute(
            "SELECT count(*) FROM web_mobile_pairings WHERE user_id=? AND expires_at>? "
            "AND redeemed_at IS NULL AND cancelled_at IS NULL",
            (user_id, now),
        ).fetchone()[0]
        admitted = live < MAX_LIVE_PAIRINGS
        if admitted:
            pairing_id = conn.execute(
                "INSERT INTO web_mobile_pairings(code_digest,user_id,auth_method,auth_epoch,created_at,expires_at,"
                "session_started_at) VALUES(?,?,?,?,?,?,?)",
                (_digest(code), user_id, method, epoch, now, expires, started_at),
            ).lastrowid
    # Commit bounded maintenance even when the cap refused the code.
    if not admitted:
        raise HandoffError("throttled")
    logger.info("mobile_pairing_created user=%r id=%d", user_id, pairing_id)
    return Pairing(pairing_id, code, expires)


def pairing_status(db_path: Path, user_id: str, pairing_id: int) -> str:
    """pending, signing_in, connected, expired or cancelled; an unknown or foreign id is `invalid`."""
    if type(pairing_id) is not int or not isinstance(user_id, str):
        raise HandoffError("invalid")
    now = auth._timestamp()
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT p.expires_at, p.redeemed_at, p.cancelled_at, "
            "r.request_id AS linked, r.expires_at AS request_expires_at, r.code_expires_at, r.consumed_at "
            "FROM web_mobile_pairings p LEFT JOIN web_mobile_auth_requests r ON r.request_id = p.request_id "
            "WHERE p.id=? AND p.user_id=?",
            (pairing_id, user_id),
        ).fetchone()
    if row is None:
        raise HandoffError("invalid")
    if row["redeemed_at"] is not None:
        if row["linked"] is None:
            return "expired"
        if row["consumed_at"] is not None:
            return "connected"
        # The app spends the handoff code at once; past its lifetime the exchange cannot finish.
        live = row["code_expires_at"] > now and row["request_expires_at"] > now
        return "signing_in" if live else "expired"
    if row["cancelled_at"] is not None:
        return "cancelled"
    return "pending" if row["expires_at"] > now else "expired"


def cancel_pairing(db_path: Path, user_id: str, pairing_id: int) -> bool:
    """Cancel a live, unredeemed code the user owns; False when there was none."""
    if type(pairing_id) is not int or not isinstance(user_id, str):
        return False
    now = auth._timestamp()
    with get_db(db_path) as conn:
        return conn.execute(
            "UPDATE web_mobile_pairings SET cancelled_at=? WHERE id=? AND user_id=? AND expires_at>? "
            "AND redeemed_at IS NULL AND cancelled_at IS NULL",
            (now, pairing_id, user_id, now),
        ).rowcount == 1


def redeem_pairing(config, *, pairing: str, challenge: str, state: str, source: str) -> Approval:
    """Spend a code for the app's challenge, leaving the request row approve_request would.

    Logs one line either way, naming the user and pairing id or the refusal and
    a short tag of the source digest; never the code, challenge or state.
    """
    try:
        approval, user_id, pairing_id = _redeem_pairing(config, pairing, challenge, state, source)
    except HandoffError as exc:
        try:
            tag = _source_digest(source)[:8]
        except HandoffError:
            tag = "-"
        logger.info("mobile_pairing_refused reason=%s source=%s", exc, tag)
        raise
    logger.info("mobile_pairing_redeemed user=%r id=%d", user_id, pairing_id)
    return approval


def _redeem_pairing(config, pairing: str, challenge: str, state: str, source: str) -> tuple[Approval, str, int]:
    if not _valid_proof(pairing) or not _valid_proof(challenge) or not _valid_proof(state):
        raise HandoffError("invalid")
    source_digest = _source_digest(source)
    _refuse_over_limit(config.db_path, "mobile_pair", source_digest, MAX_PAIR_ATTEMPTS)
    request_id, code = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    refusal = None
    with get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        now = auth._timestamp()
        _prune(conn, now, PRUNE_LIMIT)
        # Admission records the attempt before the code is looked up, so guesses spend the budget.
        if not _admit(conn, "mobile_pair", source_digest, now, MAX_PAIR_ATTEMPTS):
            refusal = "throttled"
        else:
            row = conn.execute("SELECT * FROM web_mobile_pairings WHERE code_digest=?", (_digest(pairing),)).fetchone()
            if row is None:
                refusal = "invalid"
            elif row["cancelled_at"] is not None or row["expires_at"] <= now:
                refusal = "expired"
            elif row["redeemed_at"] is not None:
                refusal = "replay"
            else:
                try:
                    _validate_credential(conn, config, row["user_id"], row["auth_method"], row["auth_epoch"])
                except HandoffError as exc:
                    refusal = str(exc)
        if refusal is None:
            conn.execute(
                "INSERT INTO web_mobile_auth_requests(request_id,challenge,state,source,created_at,expires_at,"
                "user_id,auth_method,auth_epoch,code_digest,code_expires_at,session_started_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (request_id, challenge, state, source_digest, now, auth._timestamp(REQUEST_TTL_SECONDS),
                 row["user_id"], row["auth_method"], row["auth_epoch"], _digest(code),
                 auth._timestamp(CODE_TTL_SECONDS), row["session_started_at"]),
            )
            conn.execute("UPDATE web_mobile_pairings SET redeemed_at=?, request_id=? WHERE id=?",
                         (now, request_id, row["id"]))
    # Commit the attempt record even when the code was refused.
    if refusal is not None:
        raise HandoffError(refusal)
    return Approval(request_id, code, state), row["user_id"], row["id"]
