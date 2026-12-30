"""Native web credentials, independent of HTTP, mail and configuration.

Reads distinguish a missing row from a failed database read: callers must deny
access on errors, particularly where absence permits Nextcloud-only sessions.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
from pathlib import Path
import re
import secrets
import sqlite3
import traceback

from istota.db import get_db
from istota.webui.common_passwords import COMMON_PASSWORDS

logger = logging.getLogger(__name__)
_N, _R, _P = 32768, 8, 1
_MAX_PASSWORD_BYTES = 1024
_PURPOSES = {"enrol", "reset", "local_login"}
# A login code the Mac app mints through the VM and spends at once.
LOCAL_LOGIN_TTL_SECONDS = 60
# A six-digit code is bound to one client's secret and dies after this many
# wrong guesses (ISSUE-574). Anyone can open a request for any address, so the
# per-address daily cap is what bounds a guesser: 20 a day, about 2e-5.
SIGN_IN_CODE_ATTEMPTS = 5
SIGN_IN_CODE_DAILY_FAILURES = 20
# How long a session cookie stays good with no request made; `RenewSession` renews one in use.
SESSION_IDLE_SECONDS = 7 * 86400


@dataclass(frozen=True)
class Identity:
    user_id: str
    email: str
    password_hash: str
    credential_epoch: int
    disabled: bool
    created_at: str
    last_login_at: str | None


@dataclass(frozen=True)
class TokenRecord:
    user_id: str
    email: str
    purpose: str
    expires_at: str


@dataclass(frozen=True)
class Own:
    """A budget one user's attempts are counted under, apart from the shared ones.

    The shared budgets count by email address, whoever spends them. ``proof`` is
    what the request showed before it was let into this one (a browser the user
    signed in from), and the limits are the same as the shared budget's. Keyed
    by user and never by browser, so holding several proofs adds nothing.
    """

    proof: str
    user_id: str


def _budget(kind: str, shared_key: str, own: Own | None) -> tuple[str, str]:
    """The ``(kind, key)`` an attempt is counted under."""
    return (kind, shared_key) if own is None else (f"{kind}:{own.proof}", own.user_id)


@dataclass(frozen=True)
class Policy:
    min_password_length: int
    throttle_window_seconds: int
    throttle_max_email: int
    throttle_max_ip: int
    enrol_ttl_seconds: int
    reset_ttl_seconds: int
    sign_in_code_ttl_seconds: int
    mail_link_max_email: int
    step_up_ttl_seconds: int = 600
    step_up_mail_max: int = 20


def policy_from_config(config) -> Policy:
    web = config.web
    return Policy(
        min_password_length=web.auth_min_password_length,
        throttle_window_seconds=web.auth_throttle_window_seconds,
        throttle_max_email=web.auth_throttle_max_email,
        throttle_max_ip=web.auth_throttle_max_ip,
        enrol_ttl_seconds=web.auth_enrol_ttl_hours * 3600,
        reset_ttl_seconds=web.auth_reset_ttl_hours * 3600,
        sign_in_code_ttl_seconds=web.auth_sign_in_code_ttl_minutes * 60,
        mail_link_max_email=web.auth_mail_link_max_email,
        step_up_ttl_seconds=web.auth_step_up_ttl_minutes * 60,
        step_up_mail_max=web.auth_step_up_mail_max,
    )


def _timestamp(offset_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%d %H:%M:%S.%f")


def hash_password(password: str) -> str:
    raw = password.encode("utf-8")
    if len(raw) > _MAX_PASSWORD_BYTES:
        raise ValueError("Password must be at most 1024 bytes")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(raw, salt=salt, n=_N, r=_R, p=_P, dklen=32, maxmem=128 * 1024 * 1024)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, encoded: str) -> tuple[bool, bool]:
    try:
        algorithm, n_raw, r_raw, p_raw, salt_raw, digest_raw = encoded.split("$")
        n, r, p = int(n_raw), int(r_raw), int(p_raw)
        # The stored parameters are untrusted too. Bound both memory and work.
        if algorithm != "scrypt" or n < 2 or n > 2**18 or n & (n - 1):
            return False, False
        if not 1 <= r <= 8 or not 1 <= p <= 4 or n * r * p > _N * _R * 4:
            return False, False
        salt = base64.b64decode(salt_raw, validate=True)
        expected = base64.b64decode(digest_raw, validate=True)
        raw = password.encode("utf-8")
        if len(salt) != 16 or len(expected) != 32 or len(raw) > _MAX_PASSWORD_BYTES:
            return False, False
        actual = hashlib.scrypt(raw, salt=salt, n=n, r=r, p=p, dklen=32, maxmem=128 * 1024 * 1024)
        ok = hmac.compare_digest(actual, expected)
        return ok, ok and (n, r, p) != (_N, _R, _P)
    except (ValueError, TypeError, UnicodeError, OverflowError):
        return False, False


DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def normalize_email(raw: str) -> str:
    return raw.strip().casefold()


def valid_new_user_id(raw: str) -> bool:
    return re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,31}", raw) is not None


def password_policy_error(password: str, policy: Policy, *, email: str, user_id: str) -> str | None:
    if policy.min_password_length > 128:
        raise ValueError("Minimum password length must not exceed 128")
    if len(password.encode("utf-8")) > _MAX_PASSWORD_BYTES:
        return "Password must be at most 1024 bytes"
    if len(password) < max(8, policy.min_password_length):
        return f"Password must be at least {max(8, policy.min_password_length)} characters"
    if password.casefold() in (normalize_email(email), user_id.casefold()):
        return "Password must differ from your email address and user ID"
    if password.strip().casefold() in COMMON_PASSWORDS:
        return "That password is one of the most common ones. Choose another"
    return None


def _identity(row: sqlite3.Row | None) -> Identity | None:
    if row is None:
        return None
    return Identity(row["user_id"], row["email"], row["password_hash"], row["credential_epoch"],
                    bool(row["disabled"]), row["created_at"], row["last_login_at"])


def _get_identity(conn: sqlite3.Connection, user_id: str) -> Identity | None:
    return _identity(conn.execute("SELECT * FROM web_auth_identities WHERE user_id = ?", (user_id,)).fetchone())


def _require_identity(conn: sqlite3.Connection, user_id: str) -> Identity:
    identity = _get_identity(conn, user_id)
    if identity is None:
        raise ValueError("No email identity for this user")
    return identity


def _has_profile(conn: sqlite3.Connection, user_id: str) -> bool:
    return conn.execute("SELECT 1 FROM user_profiles WHERE user_id = ?", (user_id,)).fetchone() is not None


def reject_existing_user(conn: sqlite3.Connection, user_id: str) -> None:
    """ValueError for a user who has a profile or a login."""
    if _has_profile(conn, user_id):
        raise ValueError(f"{user_id} already exists. Change their login email in their settings.")
    if _get_identity(conn, user_id) is not None:
        raise ValueError(f"{user_id} already exists as a login with no profile. "
                         "Remove their email login first.")


def reject_address_conflicts(
    conn: sqlite3.Connection, user_id: str, email: str, *, logins: bool = True, holders: bool = True,
) -> None:
    """ValueError when another user has ``email`` as a login or in their ``email_addresses``."""
    if logins:
        conflict = conn.execute("SELECT user_id FROM web_auth_identities WHERE email = ? AND user_id != ?",
                                (email, user_id)).fetchone()
        if conflict:
            raise ValueError(f"That address is already a login for {conflict['user_id']}")
    current = _get_identity(conn, user_id)
    # Only a *new* login email is judged: resubmitting the one already held
    # passes even beside a duplicate stored before the rule, the way
    # `find_identity_conflicts` passes an address already on the user's list.
    if holders and (current is None or current.email != email):
        from istota.user_profiles import find_identity_conflicts
        holder = find_identity_conflicts(conn, user_id, email_addresses=[email]).get(email)
        if holder:
            raise ValueError(f"That address is already an email address of {holder}")


def get_identity(db_path: Path, user_id: str) -> Identity | None:
    with get_db(db_path) as conn:
        return _get_identity(conn, user_id)


def _retired_epoch(conn: sqlite3.Connection, user_id: str) -> int:
    row = conn.execute("SELECT credential_epoch FROM web_auth_retired_epochs WHERE user_id = ?", (user_id,)).fetchone()
    return row["credential_epoch"] if row else 0


def current_epoch(conn: sqlite3.Connection, user_id: str) -> int | None:
    """The epoch a credential made for `user_id` now carries, or None while their login is disabled.

    "Sign out everywhere", a new password and removing the login all change it,
    for a user with an email identity and one without.
    """
    identity = _get_identity(conn, user_id)
    if identity is None:
        return _retired_epoch(conn, user_id)
    return None if identity.disabled else identity.credential_epoch


def get_retired_epoch(db_path: Path, user_id: str) -> int:
    """Return the generation retained after identity removal, or zero if never removed."""
    with get_db(db_path) as conn:
        return _retired_epoch(conn, user_id)


def validate_session_credential(db_path: Path, user_id: str, method: str, epoch: int, web_config,
                                *, conn: sqlite3.Connection | None = None,
                                session_id: str | None = None) -> Identity | None:
    """Validate authority, optionally inside the caller's consumption transaction.

    With ``session_id``, for a web session's own cookie, one that signed out is refused too.
    """
    if conn is None:
        with get_db(db_path) as opened:
            return validate_session_credential(db_path, user_id, method, epoch, web_config,
                                               conn=opened, session_id=session_id)
    if session_id is not None and session_ended(conn, session_id):
        raise ValueError("Session was signed out")
    if method not in ("nextcloud", "email", "local_code") or not web_config.has_method(method):
        raise ValueError("Authentication method is unavailable")
    identity = _get_identity(conn, user_id)
    current_epoch = identity.credential_epoch if identity else _retired_epoch(conn, user_id)
    if method in ("email", "local_code") and (identity is None or not _has_profile(conn, user_id)):
        raise ValueError("Account is unavailable")
    if identity and identity.disabled:
        raise ValueError("Account is disabled")
    if epoch != current_epoch:
        raise ValueError("Credential was revoked")
    return identity


def credential_still_valid(config, user_id: str, method: str | None, epoch: int | None) -> bool:
    """Whether a credential recorded at enrolment is still live; a missing one fails closed.

    For a row that outlives the web session it was made in (a push
    registration, a device token): the session may have expired, but the
    credential behind it must not have been revoked.
    """
    if method is None or epoch is None:
        return False
    if method == "none":
        return config.web.has_method("none") and user_id == config.local_user_id
    try:
        validate_session_credential(config.db_path, user_id, method, epoch, config.web)
        return True
    except Exception:
        return False


def get_identity_by_email(db_path: Path, email: str) -> Identity | None:
    with get_db(db_path) as conn:
        return _identity(conn.execute("SELECT * FROM web_auth_identities WHERE email = ?", (normalize_email(email),)).fetchone())


def local_login_user(db_path: Path) -> str:
    """The user ``istota web login-code`` signs in when none is named: the one
    user with a profile, who needs a web identity for the code to be spent."""
    from istota import user_profiles  # noqa: PLC0415

    profiles = sorted(user_profiles.list_profiles(db_path))
    if len(profiles) != 1:
        named = ", ".join(profiles) if profiles else "none"
        raise ValueError(f"name the user with --user (users with a profile: {named})")
    identity = get_identity(db_path, profiles[0])
    if identity is None or identity.disabled:
        raise ValueError(f"{profiles[0]} has no web identity to sign in as; add one with `istota auth add`")
    return profiles[0]


def list_identities(db_path: Path) -> list[Identity]:
    with get_db(db_path) as conn:
        return [_identity(row) for row in conn.execute("SELECT * FROM web_auth_identities ORDER BY user_id")]


def _invalidate_tokens(conn: sqlite3.Connection, user_id: str, purpose: str | None = None) -> None:
    sql = "UPDATE web_auth_tokens SET used_at = ? WHERE user_id = ? AND used_at IS NULL"
    args = [_timestamp(), user_id]
    if purpose is not None:
        sql += " AND purpose = ?"
        args.append(purpose)
    conn.execute(sql, args)


def upsert_identity(
    db_path: Path, user_id: str, email: str, *, create_profile: bool = False,
    display_name: str = "", reject_case_collision: bool = False,
    reject_address_holders: bool = False, reject_existing: bool = False,
    conn: sqlite3.Connection | None = None,
) -> Identity:
    """Attach or change ``user_id``'s login email.

    ``reject_address_holders`` also refuses an address another user holds in
    their ``email_addresses``: mail to it would route to that user while the
    login belongs to this one. ``reject_existing`` refuses a user who has a
    profile or a login already, for a caller that only creates. Pass ``conn`` to run inside the caller's
    transaction, uncommitted; otherwise this opens its own `BEGIN IMMEDIATE`.
    """
    email = normalize_email(email)
    if not email:
        raise ValueError("Email must not be empty")
    kwargs = dict(create_profile=create_profile, display_name=display_name,
                  reject_case_collision=reject_case_collision,
                  reject_address_holders=reject_address_holders, reject_existing=reject_existing)
    if conn is not None:
        return _upsert_identity(conn, user_id, email, **kwargs)
    with get_db(db_path) as own:
        own.execute("BEGIN IMMEDIATE")
        return _upsert_identity(own, user_id, email, **kwargs)


def _upsert_identity(
    conn: sqlite3.Connection, user_id: str, email: str, *, create_profile: bool,
    display_name: str, reject_case_collision: bool, reject_address_holders: bool,
    reject_existing: bool,
) -> Identity:
    from istota.user_profiles import reject_user_id_case_collision
    reject_user_id_case_collision(conn, user_id)
    if reject_existing:
        reject_existing_user(conn, user_id)
    reject_address_conflicts(conn, user_id, email, logins=reject_case_collision, holders=reject_address_holders)
    if not _has_profile(conn, user_id):
        if not create_profile:
            raise ValueError("No user profile for this identity")
        if not valid_new_user_id(user_id):
            raise ValueError("New user IDs must be 1–32 lowercase letters, digits, dots, underscores or hyphens, starting with a letter or digit; they become directory names.")
        from istota.user_profiles import UserProfile, insert_profile
        insert_profile(conn, UserProfile(user_id=user_id, display_name=display_name or user_id))
    identity = _get_identity(conn, user_id)
    if identity is None:
        # A fixed epoch would revive old cookies after remove/re-add.
        # Leave half the integer range available for monotonic increments.
        epoch = max(secrets.randbelow(2**62 - 1) + 1, _retired_epoch(conn, user_id) + 1)
        conn.execute("INSERT INTO web_auth_identities (user_id, email, credential_epoch) VALUES (?, ?, ?)",
                     (user_id, email, epoch))
    elif identity.email != email:
        conn.execute("UPDATE web_auth_identities SET email = ?, credential_epoch = credential_epoch + 1, updated_at = ? WHERE user_id = ?",
                     (email, _timestamp(), user_id))
        _invalidate_tokens(conn, user_id)
    return _require_identity(conn, user_id)


def _change_credential(db_path: Path, user_id: str, *, password_hash: str | None = None, disabled: bool | None = None, protected_admins: set[str] | None = None) -> int:
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _require_identity(conn, user_id)
        if disabled:
            _protect_last_admin(conn, identity, protected_admins)
        epoch = identity.credential_epoch + 1
        conn.execute("UPDATE web_auth_identities SET password_hash = ?, disabled = ?, credential_epoch = ?, updated_at = ? WHERE user_id = ?",
                     (identity.password_hash if password_hash is None else password_hash,
                      identity.disabled if disabled is None else disabled, epoch, _timestamp(), user_id))
        if password_hash is not None:
            _invalidate_tokens(conn, user_id)
        if disabled is not None:
            from istota.groups.system import sync_account_membership
            sync_account_membership(conn, user_id, enabled=not disabled and _has_profile(conn, user_id))
        if disabled and not identity.disabled:
            from istota.groups.service import alert_if_disable_left_ownerless
            alert_if_disable_left_ownerless(conn, user_id)
            from istota.notifications.keepers import alert_without_keepers
            alert_without_keepers(conn, None, person=user_id)
        return epoch


def set_password(db_path: Path, user_id: str, password: str) -> int:
    return _change_credential(db_path, user_id, password_hash=hash_password(password))


def confirm_password(
    db_path: Path, policy: Policy, identity: Identity, password: str, *, ip: str | None, own: Own | None = None,
) -> bool:
    """Whether a signed-in user re-entered their own password, under the login throttle."""
    if not check_and_record(db_path, policy, email=identity.email, ip=ip, own=own):
        return False
    ok, _ = verify_password(password, identity.password_hash or DUMMY_HASH)
    return ok and bool(identity.password_hash) and not identity.disabled


def change_password(
    db_path: Path, policy: Policy, identity: Identity,
    current_password: str, new_password: str, *, ip: str | None, own: Own | None = None,
) -> bool:
    """Replace a verified credential only while its session snapshot is live."""
    error = password_policy_error(new_password, policy, email=identity.email, user_id=identity.user_id)
    if error:
        raise ValueError(error)
    if not confirm_password(db_path, policy, identity, current_password, ip=ip, own=own):
        return False
    encoded = hash_password(new_password)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _get_identity(conn, identity.user_id)
        if (current is None or current.disabled or current.email != identity.email
                or current.credential_epoch != identity.credential_epoch
                or current.password_hash != identity.password_hash
                or not _has_profile(conn, identity.user_id)):
            return False
        conn.execute("UPDATE web_auth_identities SET password_hash = ?, credential_epoch = credential_epoch + 1, updated_at = ? WHERE user_id = ?",
                     (encoded, _timestamp(), identity.user_id))
        _invalidate_tokens(conn, identity.user_id)
        return True


def clear_password(db_path: Path, user_id: str) -> int:
    return _change_credential(db_path, user_id, password_hash="")


def set_disabled(db_path: Path, user_id: str, disabled: bool, *, protected_admins: set[str] | None = None) -> int:
    from istota.location import ingest_signal  # noqa: PLC0415

    epoch = _change_credential(db_path, user_id, disabled=disabled, protected_admins=protected_admins)
    # The location receiver skips disabled accounts when it builds its token
    # map; the stamp makes that apply on the next ingest request.
    ingest_signal.signal_reload(db_path)
    return epoch


def bump_epoch(db_path: Path, user_id: str) -> int:
    """End every session of a user who has a login email or a profile."""
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _get_identity(conn, user_id) is None and not _has_profile(conn, user_id):
            raise ValueError("No such user")
        return _bump_epoch(conn, user_id)


def sign_out_everywhere(db_path: Path, user_id: str) -> int:
    """`bump_epoch` for the user's own live session, which proves who they are with no row to check."""
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _bump_epoch(conn, user_id)


def _bump_epoch(conn: sqlite3.Connection, user_id: str) -> int:
    identity = _get_identity(conn, user_id)
    if identity is None:
        # A Nextcloud-only session carries the retired epoch.
        _retire_epoch(conn, user_id, 0)
        return _retired_epoch(conn, user_id)
    conn.execute("UPDATE web_auth_identities SET credential_epoch = credential_epoch + 1, updated_at = ? "
                 "WHERE user_id = ?", (_timestamp(), user_id))
    return identity.credential_epoch + 1


def end_session(db_path: Path, user_id: str, session_id: str) -> None:
    """Record that one browser signed out, so no copy of its cookie is taken again."""
    with get_db(db_path) as conn:
        conn.execute("INSERT OR IGNORE INTO web_auth_ended_sessions (session_id, user_id, ended_at) VALUES (?, ?, ?)",
                     (session_id, user_id, _timestamp()))


def session_ended(conn: sqlite3.Connection, session_id: str) -> bool:
    return conn.execute("SELECT 1 FROM web_auth_ended_sessions WHERE session_id = ?",
                        (session_id,)).fetchone() is not None


def prune_ended_sessions(db_path: Path, max_age_seconds: int) -> int:
    """Forget a sign-out once no cookie of that session can still be good.

    `RenewSession` renews the cookie until the session's maximum age, and the last
    one stays good for the idle time after that.
    """
    if max_age_seconds <= 0:
        raise ValueError("Retention must be positive")
    with get_db(db_path) as conn:
        return conn.execute("DELETE FROM web_auth_ended_sessions WHERE ended_at <= ?",
                            (_timestamp(-(max_age_seconds + SESSION_IDLE_SECONDS)),)).rowcount


class LastAdminError(ValueError):
    """The change would leave no admin who can sign in by email."""


def _protect_last_admin(conn: sqlite3.Connection, identity: Identity, admins: set[str] | None) -> None:
    folded_admins = {admin.casefold() for admin in admins or ()}
    if identity.disabled or identity.user_id.casefold() not in folded_admins:
        return
    enabled = conn.execute("""SELECT i.user_id FROM web_auth_identities i
        JOIN user_profiles p ON p.user_id = i.user_id WHERE i.disabled = 0""")
    if not any(row["user_id"].casefold() in folded_admins and row["user_id"] != identity.user_id for row in enabled):
        raise LastAdminError(
            f"Cannot remove or disable the login of {identity.user_id}, the last enabled admin identity"
        )


def delete_identity(db_path: Path, user_id: str, *, protected_admins: set[str] | None = None) -> bool:
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if protected_admins is not None:
            _protect_last_admin(conn, _require_identity(conn, user_id), protected_admins)
        return delete_identity_in(conn, user_id)


def delete_identity_in(conn: sqlite3.Connection, user_id: str) -> bool:
    """`delete_identity` on the caller's connection, inside its transaction.

    The epoch is retired one past the identity's, so a session cookie minted
    for this login fails validation even if an identity is created again under
    the same id.
    """
    _invalidate_tokens(conn, user_id)
    identity = _get_identity(conn, user_id)
    if identity is None:
        return False
    _retire_epoch(conn, user_id, identity.credential_epoch)
    return conn.execute("DELETE FROM web_auth_identities WHERE user_id = ?", (user_id,)).rowcount > 0


def retire_sessions_in(conn: sqlite3.Connection, user_id: str) -> None:
    """End every web session `user_id` holds, on the caller's transaction.

    For removing a user: deletes their identity when they have one, and
    otherwise retires an epoch anyway, since a Nextcloud-only user's session
    carries an epoch with no identity row behind it (#1057).
    """
    if not delete_identity_in(conn, user_id):
        _retire_epoch(conn, user_id, 0)


def _retire_epoch(conn: sqlite3.Connection, user_id: str, current: int) -> None:
    epoch = max(current, _retired_epoch(conn, user_id)) + 1
    conn.execute("""INSERT INTO web_auth_retired_epochs (user_id, credential_epoch) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET credential_epoch = excluded.credential_epoch""", (user_id, epoch))


def watch_browsers(db_path: Path, user_id: str) -> bool:
    """Whether this user's new browsers were announced before; from now on they are.

    The first call for a user is no news to them: a first sign-in ever, or the
    first since the install began to keep known browsers.
    """
    with get_db(db_path) as conn:
        return conn.execute("INSERT OR IGNORE INTO web_auth_browser_watch (user_id) VALUES (?)",
                            (user_id,)).rowcount == 0


def touch_login(db_path: Path, user_id: str) -> None:
    with get_db(db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET last_login_at = ? WHERE user_id = ?", (_timestamp(), user_id))


def _issue_token(conn: sqlite3.Connection, identity: Identity, purpose: str, ttl_seconds: int) -> str:
    if purpose not in _PURPOSES or ttl_seconds <= 0:
        raise ValueError("Invalid token purpose or lifetime")
    if identity.disabled or not _has_profile(conn, identity.user_id):
        raise ValueError("Identity is disabled or has no profile")
    token = secrets.token_urlsafe(32)
    # High-entropy tokens need a lookup digest, not an expensive password KDF.
    digest = hashlib.sha256(token.encode()).hexdigest()
    _invalidate_tokens(conn, identity.user_id, purpose)
    conn.execute("INSERT INTO web_auth_tokens (token_hash, user_id, email, purpose, expires_at) VALUES (?, ?, ?, ?, ?)",
                 (digest, identity.user_id, identity.email, purpose, _timestamp(ttl_seconds)))
    return token


def issue_token(db_path: Path, user_id: str, purpose: str, ttl_seconds: int, *, expected_identity: Identity | None = None) -> str:
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _require_identity(conn, user_id)
        if expected_identity is not None and (identity.email != expected_identity.email
                or identity.credential_epoch != expected_identity.credential_epoch):
            raise ValueError("Identity changed before the link was sent. Try again.")
        return _issue_token(conn, identity, purpose, ttl_seconds)


def _live_token(conn: sqlite3.Connection, token: str, purpose: str | None) -> sqlite3.Row | None:
    if not isinstance(token, str) or not token or len(token) > 256 or not token.isascii():
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    return conn.execute("""
        SELECT t.*, i.password_hash, i.credential_epoch
        FROM web_auth_tokens t JOIN web_auth_identities i ON i.user_id = t.user_id
        JOIN user_profiles p ON p.user_id = i.user_id
        WHERE t.token_hash = ? AND t.used_at IS NULL AND t.expires_at > ?
          AND i.disabled = 0 AND i.email = t.email
          AND (? IS NULL OR t.purpose = ?)
    """, (digest, _timestamp(), purpose, purpose)).fetchone()


def peek_token(db_path: Path, token: str, purpose: str | None = None) -> TokenRecord | None:
    with get_db(db_path) as conn:
        row = _live_token(conn, token, purpose)
        if row is None:
            return None
        return TokenRecord(row["user_id"], row["email"], row["purpose"], row["expires_at"])


def consume_and_set_password(db_path: Path, token: str, purpose: str, password: str, policy: Policy) -> tuple[str, str, int] | None:
    if purpose not in {"enrol", "reset"}:
        return None
    with get_db(db_path) as conn:
        before = _live_token(conn, token, purpose)
    if before is None:
        return None
    error = password_policy_error(password, policy, email=before["email"], user_id=before["user_id"])
    if error:
        raise ValueError(error)
    encoded = hash_password(password)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_token(conn, token, purpose)
        if row is None or row["credential_epoch"] != before["credential_epoch"]:
            return None
        epoch = row["credential_epoch"] + 1
        used = conn.execute("UPDATE web_auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL", (_timestamp(), row["id"]))
        if used.rowcount != 1:
            return None
        conn.execute("UPDATE web_auth_identities SET password_hash = ?, credential_epoch = ?, updated_at = ? WHERE user_id = ?",
                     (encoded, epoch, _timestamp(), row["user_id"]))
        _invalidate_tokens(conn, row["user_id"])
        return row["user_id"], row["email"], epoch


def consume_local_login(db_path: Path, token: object) -> tuple[str, str, int] | None:
    """``(user_id, email, epoch)`` for a live ``local_login`` token, spent in the same
    transaction that found it; ``None`` for anything else."""
    if not isinstance(token, str):
        return None
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_token(conn, token, "local_login")
        if row is None:
            return None
        now = _timestamp()
        used = conn.execute("UPDATE web_auth_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL", (now, row["id"]))
        if used.rowcount != 1:
            return None
        conn.execute("UPDATE web_auth_identities SET last_login_at = ? WHERE user_id = ?", (now, row["user_id"]))
        return row["user_id"], row["email"], row["credential_epoch"]


def _attempts(conn: sqlite3.Connection, kind: str, key: str, window_seconds: int) -> int:
    return conn.execute("SELECT count(*) FROM web_auth_attempts WHERE kind = ? AND key = ? AND at > ?",
                        (kind, key, _timestamp(-window_seconds))).fetchone()[0]


def attempts_in_window(db_path: Path, kind: str, key: str, window_seconds: int) -> int:
    if kind in {"email", "mail_link"}:
        key = normalize_email(key)
    with get_db(db_path) as conn:
        return _attempts(conn, kind, key, window_seconds)


def prune_attempts(db_path: Path, older_than_seconds: int) -> int:
    if older_than_seconds <= 0:
        raise ValueError("Retention must be positive")
    with get_db(db_path) as conn:
        return conn.execute("DELETE FROM web_auth_attempts WHERE at <= ?", (_timestamp(-older_than_seconds),)).rowcount


def _login_budget_spent(conn: sqlite3.Connection, policy: Policy, email: str, ip: str | None,
                        own: Own | None) -> bool:
    if _attempts(conn, *_budget("email", email, own), policy.throttle_window_seconds) >= policy.throttle_max_email:
        return True
    # The address is shared with strangers too, so a budget of one's own is apart from it.
    return (own is None and ip is not None
            and _attempts(conn, "ip", ip, policy.throttle_window_seconds) >= policy.throttle_max_ip)


def _record_login_attempt(conn: sqlite3.Connection, policy: Policy, email: str, ip: str | None,
                          own: Own | None) -> None:
    conn.execute("DELETE FROM web_auth_attempts WHERE (kind IN ('email', 'ip') OR kind LIKE 'email:%') AND at <= ?",
                 (_timestamp(-policy.throttle_window_seconds),))
    now = _timestamp()
    conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, ?, ?)", (*_budget("email", email, own), now))
    if own is None and ip is not None:
        conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('ip', ?, ?)", (ip, now))


def check_and_record(db_path: Path, policy: Policy, *, email: str, ip: str | None, own: Own | None = None) -> bool:
    email = normalize_email(email)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _login_budget_spent(conn, policy, email, ip, own):
            return False
        _record_login_attempt(conn, policy, email, ip, own)
        return True


def _mailable_identity(conn: sqlite3.Connection, policy: Policy, email: str,
                       own: Own | None) -> Identity | None:
    """The identity a self-service mail may go to, spending one unit of its hourly budget.

    One budget across reset links and sign-in codes, so neither can flood an
    inbox the other is limited for.
    """
    identity = _identity(conn.execute("SELECT * FROM web_auth_identities WHERE email = ?", (email,)).fetchone())
    if identity is None or identity.disabled or not _has_profile(conn, identity.user_id):
        return None
    kind, key = _budget("mail_link", email, own if own and own.user_id == identity.user_id else None)
    if _attempts(conn, kind, key, 3600) >= policy.mail_link_max_email:
        return None
    conn.execute("DELETE FROM web_auth_attempts WHERE (kind = 'mail_link' OR kind LIKE 'mail_link:%') AND at <= ?",
                 (_timestamp(-3600),))
    conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, ?, ?)", (kind, key, _timestamp()))
    return identity


def issue_mail_link_if_allowed(db_path: Path, policy: Policy, email: str, purpose: str,
                               *, own: Own | None = None) -> tuple[str, Identity] | None:
    if purpose != "reset":
        raise ValueError("Mail link purpose must be reset")
    email = normalize_email(email)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _mailable_identity(conn, policy, email, own)
        if identity is None:
            return None
        return _issue_token(conn, identity, purpose, policy.reset_ttl_seconds), identity


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _code_digest(request_id: str, code: str) -> str:
    # Salted by the request so equal codes on two requests differ. Six digits
    # are trivially reversible offline; the database is the boundary.
    return _digest(f"{request_id}:{code}")


def start_sign_in(db_path: Path, policy: Policy, email: str, secret: str) -> str:
    """Open a pending email sign-in for whichever client holds ``secret``.

    Created for every address, known or not, so the row says nothing about who
    can sign in. A client asking again reuses its secret; its older requests
    stay live until a newer one is actually sent a code.
    """
    if not isinstance(secret, str) or len(secret) < 16 or not secret.isascii():
        raise ValueError("Sign-in secret is too short")
    if policy.sign_in_code_ttl_seconds <= 0:
        raise ValueError("Sign-in code lifetime must be positive")
    request_id = secrets.token_urlsafe(18)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM web_auth_sign_ins WHERE expires_at <= ?", (_timestamp(),))
        conn.execute("""INSERT INTO web_auth_sign_ins (request_id, secret_hash, email, expires_at)
            VALUES (?, ?, ?, ?)""", (request_id, _digest(secret), normalize_email(email),
                                     _timestamp(policy.sign_in_code_ttl_seconds)))
    return request_id


_LIVE_SIGN_IN = "used_at IS NULL AND expires_at > ? AND attempts < ?"


def _live_sign_in(conn: sqlite3.Connection, request_id: object) -> sqlite3.Row | None:
    if not isinstance(request_id, str) or not request_id or len(request_id) > 64 or not request_id.isascii():
        return None
    return conn.execute(f"SELECT * FROM web_auth_sign_ins WHERE request_id = ? AND {_LIVE_SIGN_IN}",
                        (request_id, _timestamp(), SIGN_IN_CODE_ATTEMPTS)).fetchone()


def _set_code(conn: sqlite3.Connection, row: sqlite3.Row, identity: Identity) -> str:
    code = f"{secrets.randbelow(10**6):06d}"
    conn.execute("""UPDATE web_auth_sign_ins SET code_hash = ?, user_id = ?, credential_epoch = ?, attempts = 0
        WHERE id = ?""", (_code_digest(row["request_id"], code), identity.user_id, identity.credential_epoch, row["id"]))
    return code


def issue_sign_in_code_if_allowed(db_path: Path, policy: Policy, request_id: str,
                                  *, own: Own | None = None) -> tuple[str, Identity] | None:
    """Mint the code to email for a pending request, once, within the mail budget.

    ``None`` for an unknown, disabled or over-budget address: that request then
    has no code. Only a mint retires the same client's older requests, so asking
    again past the budget leaves the code already sent working.
    """
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_sign_in(conn, request_id)
        if row is None or row["code_hash"] is not None:
            return None
        identity = _mailable_identity(conn, policy, row["email"], own)
        if identity is None:
            return None
        conn.execute("UPDATE web_auth_sign_ins SET used_at = ? WHERE secret_hash = ? AND id != ? AND used_at IS NULL",
                     (_timestamp(), row["secret_hash"], row["id"]))
        return _set_code(conn, row, identity), identity


@dataclass(frozen=True)
class MintedCode:
    code: str
    requested_at: str
    expires_at: str
    pending: int


def mint_sign_in_code(db_path: Path, user_id: str) -> MintedCode:
    """Operator recovery: a fresh code for the newest pending sign-in for the user's address.

    Replaces any emailed code on that request and clears the address's failure
    budget. Anyone can open a request for an address, so the operator checks
    ``requested_at`` and ``pending`` with the user before reading the code out.
    """
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _require_identity(conn, user_id)
        if identity.disabled or not _has_profile(conn, user_id):
            raise ValueError("Identity is disabled or has no profile")
        rows = conn.execute(f"SELECT * FROM web_auth_sign_ins WHERE email = ? AND {_LIVE_SIGN_IN} ORDER BY id DESC",
                            (identity.email, _timestamp(), SIGN_IN_CODE_ATTEMPTS)).fetchall()
        if not rows:
            raise ValueError("No pending sign-in for this user; ask them to request a code on the sign-in page first")
        conn.execute("DELETE FROM web_auth_attempts WHERE (kind = 'sign_in_code' AND key = ?) "
                     "OR (kind LIKE 'sign_in_code:%' AND key = ?)", (identity.email, identity.user_id))
        return MintedCode(_set_code(conn, rows[0], identity), rows[0]["created_at"], rows[0]["expires_at"], len(rows))


def sign_in_account(db_path: Path, secret: str) -> str | None:
    """Whose code this client was last sent, for the log. None for an address nobody has."""
    with get_db(db_path) as conn:
        row = conn.execute("SELECT user_id FROM web_auth_sign_ins WHERE secret_hash = ? AND user_id IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (_digest(secret),)).fetchone()
        return row["user_id"] if row else None


def redeem_sign_in_code(db_path: Path, secret: str, code: str,
                        *, own: Own | None = None) -> tuple[str, tuple[str, str, int] | None]:
    """``("ok", (user_id, email, epoch))``, ``("bad", None)`` or ``("dead", None)``.

    Checks the newest of this client's live requests that has a code. A wrong
    secret is ``dead`` and costs no attempt, so a stranger cannot burn somebody
    else's request. Wrong codes are also counted per address over a day: a
    stranger can open requests for any address from their own browser, and
    without that count the mail budget alone would bound their guesses. With
    ``own``, for a code minted for that user, the count is theirs.
    """
    if (not isinstance(secret, str) or not secret.isascii() or len(secret) > 256
            or not isinstance(code, str) or len(code) > 64):
        return "dead", None
    typed = re.sub(r"[\s-]", "", code)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(f"SELECT * FROM web_auth_sign_ins WHERE secret_hash = ? AND {_LIVE_SIGN_IN} ORDER BY id DESC",
                            (_digest(secret), _timestamp(), SIGN_IN_CODE_ATTEMPTS)).fetchall()
        if not rows:
            return "dead", None
        row = next((r for r in rows if r["code_hash"] is not None), rows[0])
        now = _timestamp()
        kind, key = _budget("sign_in_code", row["email"], own if own and own.user_id == row["user_id"] else None)
        if _attempts(conn, kind, key, 86400) >= SIGN_IN_CODE_DAILY_FAILURES:
            conn.execute("UPDATE web_auth_sign_ins SET used_at = ? WHERE id = ?", (now, row["id"]))
            return "dead", None
        matched = (row["code_hash"] is not None and typed.isascii() and typed.isdigit()
                   and hmac.compare_digest(row["code_hash"], _code_digest(row["request_id"], typed)))
        if not matched:
            attempts = row["attempts"] + 1
            spent = attempts >= SIGN_IN_CODE_ATTEMPTS
            conn.execute("UPDATE web_auth_sign_ins SET attempts = ?, used_at = ? WHERE id = ?",
                         (attempts, now if spent else None, row["id"]))
            conn.execute("DELETE FROM web_auth_attempts WHERE (kind = 'sign_in_code' OR kind LIKE 'sign_in_code:%') "
                         "AND at <= ?", (_timestamp(-86400),))
            conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, ?, ?)", (kind, key, now))
            return ("dead" if spent else "bad"), None
        conn.execute("UPDATE web_auth_sign_ins SET used_at = ? WHERE id = ?", (now, row["id"]))
        identity = _get_identity(conn, row["user_id"])
        if (identity is None or identity.disabled or identity.email != row["email"]
                or identity.credential_epoch != row["credential_epoch"]
                or not _has_profile(conn, identity.user_id)):
            return "dead", None
        conn.execute("UPDATE web_auth_sign_ins SET used_at = ? WHERE (user_id = ? OR secret_hash = ?) AND used_at IS NULL",
                     (now, identity.user_id, row["secret_hash"]))
        conn.execute("UPDATE web_auth_identities SET last_login_at = ? WHERE user_id = ?", (now, identity.user_id))
        return "ok", (identity.user_id, identity.email, identity.credential_epoch)


def authenticate(db_path: Path, policy: Policy, email: str, password: str, *, ip: str | None,
                 own: Own | None = None, signs_in: bool = True) -> tuple[str, Identity | None]:
    """``signs_in=False`` when a code is still to come, which records the sign-in itself."""
    try:
        email = normalize_email(email)
        if not check_and_record(db_path, policy, email=email, ip=ip, own=own):
            return "throttled", None
        identity = get_identity_by_email(db_path, email)
        encoded = identity.password_hash if identity and identity.password_hash else DUMMY_HASH
        ok, rehash = verify_password(password, encoded)
        if not ok or identity is None or not identity.password_hash or identity.disabled:
            return "bad", None
        upgraded = hash_password(password) if rehash else identity.password_hash
        # KDF work runs outside the write lock. Do not mint a session from a
        # password or epoch that changed while it ran, or overwrite a reset.
        with get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = _get_identity(conn, identity.user_id)
            if (current is None or current.disabled or current.email != identity.email
                    or current.credential_epoch != identity.credential_epoch
                    or current.password_hash != identity.password_hash
                    or not _has_profile(conn, identity.user_id)):
                return "bad", None
            conn.execute("UPDATE web_auth_identities SET password_hash = ?, last_login_at = ? WHERE user_id = ?",
                         (upgraded, _timestamp() if signs_in else current.last_login_at, identity.user_id))
            return "ok", _require_identity(conn, identity.user_id)
    except Exception as exc:
        # Keep frames for diagnosis, but never exception text: backend errors
        # can include SQL parameters or credentials supplied by the caller.
        logger.error("Web authentication failed (%s)\n%s", type(exc).__name__, "".join(traceback.format_tb(exc.__traceback__)))
        return "bad", None


STEP_UP_ACTIONS = (
    "export", "recovery_reveal", "backup_recipient", "history_restore", "history_purge",
    "admin_config_change", "admin_briefing_delete", "admin_cron_delete", "admin_browser_console",
    "admin_config_backup", "admin_identity_change",
)

# A code mailed to say a WhatsApp number is still its user's (#1384). Not a
# web action: whoever holds the number can ask for one and guess at it, so it
# spends budgets of its own and never the user's web ones.
NUMBER_ACTION = "whatsapp_number"
NUMBER_MAIL_MAX = 5
_NUMBER_FAILURE_KIND = "whatsapp_number_code"


def _open_step_up(conn: sqlite3.Connection, policy: Policy, identity: Identity, action: str, session_key: str,
                  request_id: str, method: str, code_hash: str) -> None:
    # One live request per user and action, whichever method issued it.
    conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE user_id=? AND action=? AND used_at IS NULL",
                 (_timestamp(), identity.user_id, action))
    conn.execute("INSERT INTO web_auth_step_ups (request_id, user_id, action, session_hash, code_hash, method, "
                 "credential_epoch, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                 (request_id, identity.user_id, action, _digest(session_key), code_hash, method,
                  identity.credential_epoch, _timestamp(policy.step_up_ttl_seconds)))


def _check_step_up_request(policy: Policy, action: str, session_key: str) -> None:
    if action not in STEP_UP_ACTIONS or not session_key or policy.step_up_ttl_seconds <= 0:
        raise ValueError("invalid step-up request")


class StepUpMailBudgetSpent(Exception):
    """The user has been mailed ``step_up_mail_max`` codes in the last hour."""

    def __init__(self, retry_after_seconds: int):
        super().__init__("step-up mail budget spent")
        self.retry_after_seconds = retry_after_seconds


_STEP_UP_MAIL_WINDOW = 3600


def _spend_step_up_mail(conn: sqlite3.Connection, limit: int, key: str) -> None:
    """Spend one unit of the hourly confirmation-code budget under ``key``, or raise.

    Apart from the public forms' `mail_link` budget, and keyed by user id
    (`open_number_code` has a key of its own): only
    a signed-in user can ask, and the code goes to their own address, so there
    is no stranger's inbox to protect and no account to hide by refusing quietly.
    """
    since = _timestamp(-_STEP_UP_MAIL_WINDOW)
    conn.execute("DELETE FROM web_auth_attempts WHERE kind = 'step_up_mail' AND at <= ?", (since,))
    rows = conn.execute("SELECT at FROM web_auth_attempts WHERE kind = 'step_up_mail' AND key = ? AND at > ? "
                        "ORDER BY at", (key, since)).fetchall()
    if not rows and limit < 1:
        raise StepUpMailBudgetSpent(_STEP_UP_MAIL_WINDOW)
    if len(rows) >= limit:
        oldest = datetime.strptime(rows[0]["at"], "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=timezone.utc)
        frees = oldest + timedelta(seconds=_STEP_UP_MAIL_WINDOW) - datetime.now(timezone.utc)
        raise StepUpMailBudgetSpent(max(1, int(frees.total_seconds()) + 1))
    conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('step_up_mail', ?, ?)",
                 (key, _timestamp()))


def start_step_up(db_path, policy, user_id: str, action: str, session_key: str,
                  *, request_id: str | None = None) -> tuple[str, str] | None:
    """``(request_id, code)`` for a mailed code, ``None`` for an identity that
    cannot have one; raises `StepUpMailBudgetSpent` with no request opened."""
    _check_step_up_request(policy, action, session_key)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _get_identity(conn, user_id)
        if identity is None or identity.disabled or not _has_profile(conn, user_id):
            return None
        _spend_step_up_mail(conn, policy.step_up_mail_max, user_id)
        request_id = request_id or secrets.token_urlsafe(18)
        code = f"{secrets.randbelow(10**6):06d}"
        _open_step_up(conn, policy, identity, action, session_key, request_id, "email",
                      _code_digest(request_id, code))
        return request_id, code


def mint_step_up_code(db_path: Path, user_id: str) -> tuple[str, MintedCode]:
    """Operator recovery: ``(action, code)`` for the admin action the user has waiting for a mailed code.

    As `mint_sign_in_code` does, it replaces the mailed code and clears the
    failure count. Admin actions only: for the vault the mailbox is the proof.
    """
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _require_identity(conn, user_id)
        actions = [action for action in STEP_UP_ACTIONS if action.startswith("admin_")]
        rows = conn.execute(
            f"SELECT * FROM web_auth_step_ups WHERE user_id=? AND method='email' AND used_at IS NULL AND expires_at>? "
            f"AND attempts<? AND credential_epoch=? AND action IN ({','.join('?' * len(actions))}) ORDER BY id DESC",
            (user_id, _timestamp(), SIGN_IN_CODE_ATTEMPTS, identity.credential_epoch, *actions)).fetchall()
        if identity.disabled or not rows:
            raise ValueError("No admin action of this user waits for a code; ask them to start it in the web app first")
        row = rows[0]
        code = f"{secrets.randbelow(10**6):06d}"
        conn.execute("UPDATE web_auth_step_ups SET code_hash=?, attempts=0 WHERE id=?",
                     (_code_digest(row["request_id"], code), row["id"]))
        conn.execute("DELETE FROM web_auth_attempts WHERE kind='step_up_code' AND key=?", (identity.email,))
        return row["action"], MintedCode(code, row["created_at"], row["expires_at"], len(rows))


def start_password_step_up(db_path, policy, user_id: str, action: str, session_key: str) -> tuple[str, str] | None:
    """``(request_id, expires_at)`` for a step-up redeemed with the account password.

    For an install that cannot mail a code. ``None`` when the identity cannot
    use one: missing, disabled, without a profile, or with no password set.
    Spends no mail budget, so a live request for the same session and action
    is handed back rather than a row written per call.
    """
    _check_step_up_request(policy, action, session_key)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        identity = _get_identity(conn, user_id)
        if (identity is None or identity.disabled or not identity.password_hash
                or not _has_profile(conn, user_id)):
            return None
        live = conn.execute(
            "SELECT request_id, expires_at FROM web_auth_step_ups WHERE user_id=? AND action=? "
            "AND session_hash=? AND method='password' AND credential_epoch=? AND used_at IS NULL "
            "AND expires_at>? AND attempts<? ORDER BY id DESC LIMIT 1",
            (user_id, action, _digest(session_key), identity.credential_epoch, _timestamp(),
             SIGN_IN_CODE_ATTEMPTS)).fetchone()
        if live is not None:
            return live["request_id"], live["expires_at"]
        request_id = secrets.token_urlsafe(18)
        # No code exists, so the column holds nothing a code could match.
        _open_step_up(conn, policy, identity, action, session_key, request_id, "password", "")
        row = conn.execute("SELECT expires_at FROM web_auth_step_ups WHERE request_id=?", (request_id,)).fetchone()
        return request_id, row["expires_at"]


_LIVE_STEP_UP = ("request_id=? AND user_id=? AND action=? AND session_hash=? AND method=? "
                 "AND used_at IS NULL AND expires_at>? AND attempts<?")


def _live_step_up(conn: sqlite3.Connection, request_id: str, user_id: str, action: str,
                  session_key: str, method: str) -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM web_auth_step_ups WHERE {_LIVE_STEP_UP}",
                        (request_id, user_id, action, _digest(session_key), method, _timestamp(),
                         SIGN_IN_CODE_ATTEMPTS)).fetchone()


def _step_up_failure(conn: sqlite3.Connection, row: sqlite3.Row, identity: Identity, failures: int) -> str:
    """Spend one wrong code or password: on the request and on the daily per-address count."""
    now = _timestamp()
    spent = row["attempts"] + 1 >= SIGN_IN_CODE_ATTEMPTS
    conn.execute("UPDATE web_auth_step_ups SET attempts=attempts+1, used_at=? WHERE id=?",
                 (now if spent else None, row["id"]))
    conn.execute("DELETE FROM web_auth_attempts WHERE kind='step_up_code' AND at<=?", (_timestamp(-86400),))
    conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('step_up_code', ?, ?)", (identity.email, now))
    if failures + 1 == SIGN_IN_CODE_DAILY_FAILURES:
        from istota.credentials import audit
        from istota.notifications.resolvers import task_alert
        what = "passwords" if row["method"] == "password" else "confirmation codes"
        audit.record(conn, identity.user_id, action="step_up_locked", actor=f"web:{identity.user_id}")
        task_alert.write(conn, identity.user_id, dedup_key="step-up-locked", title=f"Too many incorrect {what}",
                         body=f"Someone may be guessing your {what}. Sign out everywhere in Settings → Account.")
        spent = True
    return "dead" if spent else "bad"


def _step_up_identity(conn: sqlite3.Connection, row: sqlite3.Row | None, user_id: str) -> Identity | None:
    identity = _get_identity(conn, user_id)
    if (row is None or identity is None or identity.disabled or not _has_profile(conn, user_id)
            or row["credential_epoch"] != identity.credential_epoch):
        return None
    return identity


def _code_matches(row: sqlite3.Row, code: str) -> bool:
    typed = re.sub(r"[\s-]", "", code)
    return typed.isascii() and typed.isdigit() and hmac.compare_digest(
        row["code_hash"], _code_digest(row["request_id"], typed))


def _number_identity(conn: sqlite3.Connection, user_id: str, address: str) -> Identity | None:
    """Who a number code is mailed to: the sign-in address, else ``address``.

    A user with no web login has no identity row, so theirs is made up here
    with epoch 0. A disabled login gets no code: an admin has to decide.
    """
    identity = _get_identity(conn, user_id)
    if identity is not None:
        return None if identity.disabled else identity
    if "@" not in address:
        return None
    return Identity(user_id, normalize_email(address), "", 0, False, "", None)


def number_code_live(conn: sqlite3.Connection, user_id: str, hold_id: str) -> bool:
    return _live_number_code(conn, user_id, hold_id) is not None


def _live_number_code(conn: sqlite3.Connection, user_id: str, hold_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM web_auth_step_ups WHERE user_id=? AND action=? AND session_hash=? "
        "AND method='email' AND used_at IS NULL AND expires_at>? AND attempts<? "
        "ORDER BY id DESC LIMIT 1",
        (user_id, NUMBER_ACTION, _digest(hold_id), _timestamp(), SIGN_IN_CODE_ATTEMPTS)).fetchone()


def open_number_code(conn: sqlite3.Connection, policy: Policy, user_id: str, hold_id: str,
                     address: str) -> tuple[str, str, str] | None:
    """``(request_id, code, address)`` on the caller's transaction, or ``None``
    when no code can be offered: nobody to mail, or a budget is spent.

    ``hold_id`` names the contested account, so a code opened for one is dead
    once the number is contested by another.
    """
    if not hold_id or policy.step_up_ttl_seconds <= 0:
        return None
    identity = _number_identity(conn, user_id, address)
    if identity is None or _attempts(conn, _NUMBER_FAILURE_KIND, user_id, 86400) >= SIGN_IN_CODE_DAILY_FAILURES:
        return None
    try:
        _spend_step_up_mail(conn, NUMBER_MAIL_MAX, f"{NUMBER_ACTION}:{user_id}")
    except StepUpMailBudgetSpent:
        return None
    request_id = secrets.token_urlsafe(18)
    code = f"{secrets.randbelow(10**6):06d}"
    _open_step_up(conn, policy, identity, NUMBER_ACTION, hold_id, request_id, "email",
                  _code_digest(request_id, code))
    return request_id, code, identity.email


def retire_number_codes(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE user_id=? AND action=? AND used_at IS NULL",
                 (_timestamp(), user_id, NUMBER_ACTION))


def redeem_number_code(conn: sqlite3.Connection, user_id: str, hold_id: str, code: str) -> str:
    """``ok``, ``bad`` or ``dead`` (no code is live, or that was the last try)."""
    row = _live_number_code(conn, user_id, hold_id)
    if row is None:
        return "dead"
    identity = _get_identity(conn, user_id)
    if identity is None:
        if row["credential_epoch"] != 0:
            return "dead"
    elif identity.disabled or identity.credential_epoch != row["credential_epoch"]:
        return "dead"
    failures = _attempts(conn, _NUMBER_FAILURE_KIND, user_id, 86400)
    if failures >= SIGN_IN_CODE_DAILY_FAILURES:
        return "dead"
    now = _timestamp()
    if _code_matches(row, code):
        conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE id=?", (now, row["id"]))
        return "ok"
    spent = row["attempts"] + 1 >= SIGN_IN_CODE_ATTEMPTS or failures + 1 >= SIGN_IN_CODE_DAILY_FAILURES
    conn.execute("UPDATE web_auth_step_ups SET attempts=attempts+1, used_at=? WHERE id=?",
                 (now if spent else None, row["id"]))
    conn.execute("DELETE FROM web_auth_attempts WHERE kind=? AND at<=?",
                 (_NUMBER_FAILURE_KIND, _timestamp(-86400)))
    conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, ?, ?)",
                 (_NUMBER_FAILURE_KIND, user_id, now))
    return "dead" if spent else "bad"


def redeem_step_up(db_path, request_id: str, user_id: str, action: str, session_key: str, code: str) -> str:
    if (not isinstance(request_id, str) or len(request_id) > 64
            or not isinstance(code, str) or len(code) > 64 or not session_key):
        return "dead"
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_step_up(conn, request_id, user_id, action, session_key, "email")
        identity = _step_up_identity(conn, row, user_id)
        if identity is None:
            return "dead"
        failures = _attempts(conn, "step_up_code", identity.email, 86400)
        if failures >= SIGN_IN_CODE_DAILY_FAILURES:
            return "dead"
        if _code_matches(row, code):
            conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE id=?", (_timestamp(), row["id"]))
            return "ok"
        return _step_up_failure(conn, row, identity, failures)


def redeem_password_step_up(db_path, policy: Policy, request_id: str, user_id: str, action: str,
                            session_key: str, password: str, *, ip: str | None, own: Own | None = None) -> str:
    """``ok``, ``bad``, ``dead`` or ``throttled`` for a password-method request.

    Refused while the login form's own budget is spent, and a wrong password
    is recorded against that budget, so this cannot guess faster than signing
    in can. A right one costs nothing there: confirming is not signing in, and
    a run of edits must not lock the user out. A wrong one is also spent on the
    request and the daily count, as a wrong code is. The KDF runs outside the
    write lock (the caller's in-process admission bounds concurrent ones), and
    the request, identity and every cap are read again under it.
    """
    if (not isinstance(request_id, str) or len(request_id) > 64
            or not isinstance(password, str) or not password or not session_key):
        return "dead"
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_step_up(conn, request_id, user_id, action, session_key, "password")
        identity = _step_up_identity(conn, row, user_id)
        if identity is None or not identity.password_hash:
            return "dead"
        if _attempts(conn, "step_up_code", identity.email, 86400) >= SIGN_IN_CODE_DAILY_FAILURES:
            # Retire it, or starting again would hand back this same row.
            conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE id=?", (_timestamp(), row["id"]))
            return "dead"
        if _login_budget_spent(conn, policy, identity.email, ip, own):
            return "throttled"
    ok, _ = verify_password(password, identity.password_hash)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = _live_step_up(conn, request_id, user_id, action, session_key, "password")
        current = _step_up_identity(conn, row, user_id)
        if current is None or current.password_hash != identity.password_hash:
            return "dead"
        failures = _attempts(conn, "step_up_code", current.email, 86400)
        if failures >= SIGN_IN_CODE_DAILY_FAILURES:
            return "dead"
        if ok:
            conn.execute("UPDATE web_auth_step_ups SET used_at=? WHERE id=?", (_timestamp(), row["id"]))
            return "ok"
        _record_login_attempt(conn, policy, current.email, ip, own)
        return _step_up_failure(conn, row, current, failures)


def prune_step_ups(db_path) -> int:
    with get_db(db_path) as conn:
        return conn.execute("DELETE FROM web_auth_step_ups WHERE expires_at<=? OR used_at IS NOT NULL", (_timestamp(),)).rowcount
