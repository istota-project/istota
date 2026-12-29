"""A person's or a group's own Git accounts, one per forge, and their commit identity.

One ``forge_accounts`` row per (owner, forge), sealed whole: an address and its
token are one write, so no reader sees a new address with an old token. The row
named :data:`IDENTITY` holds the name and email for the owner's commits.

:func:`save_account` is the one place that checks what a person typed, and
:func:`load_accounts` the one reader. :func:`with_forge_accounts` puts an
owner's accounts where the ``[developer]`` account was, so that every reader of
``config.developer`` gets theirs or none, and never the operator's.
:func:`import_operator_accounts` is what is left of that account: one copy of it,
once, to each person who could use it.

Functions taking a connection write inside the caller's transaction, opening
one with ``BEGIN IMMEDIATE`` when none is open; the caller commits. No message,
log line or ``repr`` here holds a submitted value, except the host in the
grant an operator has to add.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from istota.credentials import store
from istota.credentials.broker.bindings import https_host, sync_forge_binding
from istota.credentials.broker.grants import grant_if_undecided
from istota.lib.addresses import addresses_in_text
from istota.sandbox.developer_scope import Owner
from istota.sandbox.forge_cli import FORGE_GITLAB, FORGES

if TYPE_CHECKING:
    from istota.config import Config, DeveloperConfig

logger = logging.getLogger(__name__)

#: The forges an account can be made for. Each needs its `developer.<forge>_*`
#: fields, which the overlay fills in or blanks.
CONNECTABLE = tuple(forge.name for forge in FORGES)
IDENTITY = "commit_identity"

#: `shared_kv` namespace of the import's markers, one per forge. The `_` keeps tasks out of it.
IMPORT_NAMESPACE = "_forge_accounts"

#: What a person calls each kind of row.
LABELS = {forge.name: forge.label for forge in FORGES} | {IDENTITY: "commit identity"}
#: The `[developer]` fields whose name does not follow from the forge's.
_OWNER_FIELD = {forge: f"{forge}_default_owner" for forge in CONNECTABLE} | {
    FORGE_GITLAB: "gitlab_default_namespace"}

_NAME_FIELDS = ("username", "default_owner", "reviewer")
_FIELDS = ("url", "token", *_NAME_FIELDS)
_TOKEN = re.compile(r"[!-~]{1,1024}")
_NAME = re.compile(r"[A-Za-z0-9._/-]{0,255}")
_MAX_IDENTITY_NAME = 100


class ForgeAccountError(ValueError):
    """A refused change. ``reason`` is from a fixed set; ``field`` names the input."""

    def __init__(self, reason: str, message: str, *, field: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.field = field


@dataclass(frozen=True)
class ForgeAccount:
    """One account. Not ``readable``: the row is there and nothing in it can be used."""

    forge: str
    url: str
    token: str = field(repr=False)
    username: str = ""
    default_owner: str = ""
    reviewer: str = ""
    readable: bool = True


@dataclass(frozen=True)
class CommitIdentity:
    name: str
    email: str


# --- reading ----------------------------------------------------------------


def _unsealed(owner: Owner, name: str, sealed: str, level: int = logging.WARNING) -> dict | None:
    """What a row holds, or None and a log line. An error can quote its input, so only its type is logged."""
    try:
        value = json.loads(store.unseal(sealed))
        problem = None if isinstance(value, dict) else "NotAnObject"
    except Exception as exc:  # noqa: BLE001 - any failure is an unreadable row
        problem = type(exc).__name__
    if problem is None:
        return value
    logger.log(level, "forge account cannot be read owner=%s:%s name=%s error=%s",
               owner.kind, owner.id, name, problem)
    return None


def _account(owner: Owner, forge: str, sealed: str, level: int = logging.WARNING) -> ForgeAccount:
    value = _unsealed(owner, forge, sealed, level)
    if value is not None:
        values = {name: value.get(name, "") for name in _FIELDS}
        if all(isinstance(text, str) for text in values.values()) and values["url"] and values["token"]:
            return ForgeAccount(forge=forge, **values)
        logger.log(level, "forge account is incomplete owner=%s:%s name=%s", owner.kind, owner.id, forge)
    return ForgeAccount(forge=forge, url="", token="", readable=False)


def _read_accounts(
    conn: sqlite3.Connection, owner: Owner, level: int = logging.WARNING,
) -> dict[str, ForgeAccount]:
    rows = conn.execute(
        "SELECT name, sealed FROM forge_accounts WHERE owner_kind = ? AND owner_id = ? ORDER BY name",
        (owner.kind, owner.id),
    ).fetchall()
    return {row[0]: _account(owner, row[0], row[1], level) for row in rows if row[0] in CONNECTABLE}


def load_accounts(
    config: Config, owner: Owner, *, connection: sqlite3.Connection | None = None,
) -> dict[str, ForgeAccount]:
    """The owner's accounts by forge. A database error is no accounts, logged as an ERROR."""
    from istota import db

    try:
        with db.get_db_if_present(config.db_path, connection) as conn:
            return {} if conn is None else _read_accounts(conn, owner)
    except (sqlite3.Error, OSError) as exc:
        logger.error("forge accounts could not be read, none used owner=%s:%s error=%s",
                     owner.kind, owner.id, type(exc).__name__)
        return {}


def user_developer(conn: sqlite3.Connection, config: Config, user_id: str) -> DeveloperConfig:
    """``[developer]`` with the user's accounts as they are now, for the binding sync.

    For the user and not for one task: bindings are shared by all of theirs. A database
    error is raised, since a sync that read no accounts would delete the rows.
    """
    accounts = _read_accounts(conn, Owner("user", user_id), logging.DEBUG)
    return with_forge_accounts(config, accounts).developer


def count_accounts(
    conn: sqlite3.Connection, forges: Sequence[str] = CONNECTABLE, owner: Owner | None = None,
) -> int:
    """How many accounts are saved, of one owner or of all. Opens none, so it needs no master key."""
    marks = ", ".join("?" * len(forges))
    query, values = f"SELECT COUNT(*) FROM forge_accounts WHERE name IN ({marks})", list(forges)
    if owner is not None:
        query += " AND owner_kind = ? AND owner_id = ?"
        values += [owner.kind, owner.id]
    return conn.execute(query, values).fetchone()[0]


@dataclass(frozen=True)
class Survey:
    """Every owner's readable accounts, and the owner and name of each row that is not."""

    accounts: list[tuple[Owner, ForgeAccount]]
    unreadable: list[tuple[Owner, str]]


def survey(conn: sqlite3.Connection) -> Survey:
    """All rows opened, for doctor. Needs the master key, or every row is unreadable."""
    found = Survey([], [])
    for kind, owner_id, name, sealed in conn.execute(
        "SELECT owner_kind, owner_id, name, sealed FROM forge_accounts ORDER BY owner_kind, owner_id, name",
    ).fetchall():
        owner = Owner(kind, owner_id)
        if name == IDENTITY:
            value = _unsealed(owner, name, sealed, logging.DEBUG) or {}
            if not (value.get("name") and value.get("email")):
                found.unreadable.append((owner, name))
        elif name in CONNECTABLE:
            account = _account(owner, name, sealed, logging.DEBUG)
            if account.readable:
                found.accounts.append((owner, account))
            else:
                found.unreadable.append((owner, name))
    return found


def _live_row(conn: sqlite3.Connection, owner: Owner, name: str) -> str | None:
    row = conn.execute(
        "SELECT sealed FROM forge_accounts WHERE owner_kind = ? AND owner_id = ? AND name = ?",
        (owner.kind, owner.id, name),
    ).fetchone()
    return None if row is None else row[0]


def _live_account(conn: sqlite3.Connection, owner: Owner, forge: str) -> ForgeAccount | None:
    """One account, for a caller that asks per request: an unreadable row is no WARNING here."""
    sealed = _live_row(conn, owner, forge)
    return None if sealed is None else _account(owner, forge, sealed, logging.DEBUG)


def live_token(conn: sqlite3.Connection, owner: Owner, started: ForgeAccount | None) -> str | None:
    """The token stored now for an account a task started with.

    None when the task had none, or when it is gone, unreadable or at another address since.
    """
    if started is None or not started.readable:
        return None
    account = _live_account(conn, owner, started.forge)
    if account is None or not account.readable or _spelling(account.url) != _spelling(started.url):
        return None
    return account.token


def commit_identity(
    config: Config, owner: Owner, *, connection: sqlite3.Connection | None = None,
) -> CommitIdentity | None:
    """The name and email for the owner's commits, or None when not set or not readable."""
    from istota import db

    try:
        with db.get_db_if_present(config.db_path, connection) as conn:
            sealed = None if conn is None else _live_row(conn, owner, IDENTITY)
    except (sqlite3.Error, OSError) as exc:
        logger.error("commit identity could not be read, none used owner=%s:%s error=%s",
                     owner.kind, owner.id, type(exc).__name__)
        return None
    value = _unsealed(owner, IDENTITY, sealed) if sealed is not None else None
    if value is None or not (value.get("name") and value.get("email")):
        return None
    return CommitIdentity(str(value["name"]), str(value["email"]))


def with_forge_accounts(config: Config, accounts: Mapping[str, ForgeAccount]) -> Config:
    """A copy of ``config`` whose ``[developer]`` account is the owner's.

    With no readable account for a forge its token, username, default owner and
    reviewer are blank. Its address stays the operator's: the network allowlist
    and `istota-dev` read it, and a public repository needs no account.
    """
    # Nothing reads the recorded id, but it is the operator's reviewer.
    values: dict[str, Any] = {"gitlab_reviewer_id": ""}
    for forge in CONNECTABLE:
        account = accounts.get(forge)
        if account is None or not account.readable:
            account = ForgeAccount(forge, getattr(config.developer, f"{forge}_url"), "")
        values |= {
            f"{forge}_url": account.url,
            f"{forge}_token": account.token,
            f"{forge}_username": account.username,
            _OWNER_FIELD[forge]: account.default_owner,
            f"{forge}_reviewer": account.reviewer,
        }
    return replace(config, developer=replace(config.developer, **values))


# --- validation -------------------------------------------------------------


def _checked_url(config: Config, forge: str, raw: object) -> str:
    """The address in the one spelling that is stored, or a `ForgeAccountError`.

    Resolves the host, so it runs before the write transaction opens.
    """
    from istota.sandbox import net_guard, service_http
    from istota.webui import origin

    def bad(message: str, reason: str = "invalid") -> ForgeAccountError:
        return ForgeAccountError(reason, message, field="url")

    if not isinstance(raw, str) or not raw.strip().lower().startswith("https://"):
        raise bad("The server address must start with https://")
    try:
        url = service_http.base_url(raw)
    except service_http.ServiceError as exc:
        raise bad(str(exc)) from None
    try:
        https_host(url)
    except ValueError:
        raise bad("The server address does not name a valid host") from None
    host = service_http.host_of(url)
    if net_guard.is_own_host(host, origin.own_hosts(config)):
        raise bad("This is Istota's own address. Use the address of the Git server", "own_host")
    allowed = [*config.developer.private_hosts]
    # The operator's address opens its own port alone: the task's shell reaches
    # whatever `host:port` is saved here.
    operators = _authority(getattr(config.developer, f"{forge}_url"))
    if operators is not None and operators == _authority(url):
        allowed.append(host)
    problem = service_http.address_problem(url, consumer="developer", private_hosts=allowed)
    if problem:
        raise bad(problem, "private_address")
    return url


def _checked_name(forge: str, name: str, value: object) -> str:
    text = "" if value is None else value
    if not isinstance(text, str) or not _NAME.fullmatch(text):
        raise ForgeAccountError(
            "invalid", "Use at most 255 letters, digits and the characters . _ / -", field=name)
    # `glab` finds a reviewer by username, and no GitLab username is all digits.
    if forge == FORGE_GITLAB and name == "reviewer" and text.isdigit():
        raise ForgeAccountError("invalid", "Use the reviewer's username, not their numeric id", field=name)
    return text


def _known_forge(forge: str) -> str:
    if forge not in CONNECTABLE:
        raise ForgeAccountError("unknown_forge", "No account can be made for this forge", field="forge")
    return forge


# --- writing ----------------------------------------------------------------


def _begin(conn: sqlite3.Connection) -> None:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _write(conn: sqlite3.Connection, owner: Owner, name: str, value: dict[str, str], actor: str) -> None:
    if not owner.id:
        raise ValueError("a forge account needs an owner")
    conn.execute(
        "INSERT INTO forge_accounts (owner_kind, owner_id, name, sealed, updated_by) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (owner_kind, owner_id, name) DO UPDATE SET sealed = excluded.sealed, "
        "updated_by = excluded.updated_by, updated_at = datetime('now')",
        (owner.kind, owner.id, name, store.seal(json.dumps(value)), actor),
    )


def _delete(conn: sqlite3.Connection, owner: Owner, name: str) -> bool:
    return conn.execute(
        "DELETE FROM forge_accounts WHERE owner_kind = ? AND owner_id = ? AND name = ?",
        (owner.kind, owner.id, name),
    ).rowcount > 0


def _bind_and_grant(conn: sqlite3.Connection, config: Config, owner: Owner, forge: str) -> None:
    """What follows a written or deleted account, in the same transaction.

    Grants are to a user's rooms, so a group's account has none. A deleted
    account keeps its grant, for when the user connects again.
    """
    if owner.kind != "user":
        return
    account = _live_account(conn, owner, forge)
    overlaid = with_forge_accounts(config, {forge: account} if account else {})
    sync_forge_binding(conn, owner.id, overlaid.developer, f"forge.{forge}")
    grant_if_undecided(conn, owner.id, f"forge.{forge}")


def _account_changed(
    conn: sqlite3.Connection, config: Config, owner: Owner, forge: str, *, change: str, actor: str,
) -> None:
    _bind_and_grant(conn, config, owner, forge)
    logger.info("forge_account_%s owner=%s:%s forge=%s by=%s", change, owner.kind, owner.id, forge, actor)


def save_account(
    conn: sqlite3.Connection, config: Config, owner: Owner, forge: str, fields: Mapping[str, object],
    *, actor: str,
) -> None:
    """Write the account whole, or raise `ForgeAccountError` and write nothing.

    ``config`` is the operator's and never one :func:`with_forge_accounts` made:
    the operator's own address may be private, and there it would be the user's.
    ``fields`` is the whole account, so a name left out is blank. A ``token``
    left out or None keeps the stored one, at the stored address only.
    Raises ``store.SecretKeyMissingError`` without a usable master key.
    """
    _known_forge(forge)
    if set(fields) - set(_FIELDS):
        raise ForgeAccountError("unknown_field", f"Use only these fields: {', '.join(_FIELDS)}")
    token = fields.get("token")
    if token is not None and not (isinstance(token, str) and _TOKEN.fullmatch(token)):
        raise ForgeAccountError(
            "invalid", "Use an access token of at most 1024 characters, with no spaces", field="token")
    names = {name: _checked_name(forge, name, fields.get(name)) for name in _NAME_FIELDS}
    url = _checked_url(config, forge, fields.get("url"))
    if not store.secret_key_available():
        raise store.SecretKeyMissingError("The credential store is not configured")

    _begin(conn)
    accounts = _read_accounts(conn, owner)
    for other in accounts.values():
        if other.forge != forge and other.readable and _authority(other.url) == _authority(url):
            raise ForgeAccountError(
                "host_taken", f"This server is already used by the {LABELS[other.forge]} account", field="url")
    if token is None:
        stored = accounts.get(forge)
        # A new address never gets the old token: it would be sent to the new host.
        if stored is None or not stored.readable or _spelling(stored.url) != url:
            raise ForgeAccountError(
                "token_required", "Enter the access token for this server address", field="token")
        token = stored.token
    _write(conn, owner, forge, {"url": url, "token": token, **names}, actor)
    _account_changed(conn, config, owner, forge, change="saved", actor=actor)


def _spelling(url: str) -> str:
    """An address the operator wrote, imported or not, as `_checked_url` spells one. "" for no address."""
    from istota.sandbox import service_http

    try:
        return service_http.base_url(url)
    except service_http.ServiceError:
        return ""


def _authority(url: str) -> str | None:
    try:
        return https_host(_spelling(url))
    except ValueError:
        return None


def delete_account(
    conn: sqlite3.Connection, config: Config, owner: Owner, forge: str, *, actor: str,
) -> bool:
    """Remove the account, readable or not. False when there was none."""
    _known_forge(forge)
    _begin(conn)
    if not _delete(conn, owner, forge):
        return False
    _account_changed(conn, config, owner, forge, change="deleted", actor=actor)
    return True


def save_identity(
    conn: sqlite3.Connection, owner: Owner, name: object, email: object, *, actor: str,
) -> None:
    """Set the name and email for the owner's commits; both are required."""
    name = name.strip() if isinstance(name, str) else ""
    email = email.strip() if isinstance(email, str) else ""
    # Git drops `<` and `>`, and refuses a name of punctuation alone.
    if (not 1 <= len(name) <= _MAX_IDENTITY_NAME or "<" in name or ">" in name
            or any(unicodedata.category(char) in ("Cc", "Cs", "Zl", "Zp") for char in name)
            or not any(char.isalnum() for char in name)):
        raise ForgeAccountError(
            "invalid", f"Use a name of 1 to {_MAX_IDENTITY_NAME} characters on one line, without < or >",
            field="name")
    if addresses_in_text(email) != [email.lower()]:
        raise ForgeAccountError("invalid", "Use one email address", field="email")
    _begin(conn)
    _write(conn, owner, IDENTITY, {"name": name, "email": email}, actor)


def delete_identity(conn: sqlite3.Connection, owner: Owner) -> bool:
    _begin(conn)
    return _delete(conn, owner, IDENTITY)


def forget_owner(conn: sqlite3.Connection, owner: Owner) -> dict[str, int]:
    """Delete everything a removed owner had. Returns name to count, for the removal manifest."""
    names = [row[0] for row in conn.execute(
        "DELETE FROM forge_accounts WHERE owner_kind = ? AND owner_id = ? RETURNING name",
        (owner.kind, owner.id),
    ).fetchall()]
    return dict.fromkeys(names, 1)


# --- the operator's account, once ---------------------------------------------


def _import_recipients(config: Config) -> list[str]:
    """Who could use the token in ``[developer]``: admins in tasks, forge users in their devbox."""
    return [user for user in config.users
            if config.is_admin(user) or user in config.devbox.forge_users]


def _operator_account(config: Config, forge: str) -> dict[str, str]:
    """The account in ``[developer]`` as a row holds one. TOML can give a number for a name."""
    developer = config.developer
    return {
        "url": _spelling(getattr(developer, f"{forge}_url")),
        "token": str(getattr(developer, f"{forge}_token") or ""),
        "username": str(getattr(developer, f"{forge}_username") or ""),
        "default_owner": str(getattr(developer, _OWNER_FIELD[forge]) or ""),
        "reviewer": str(getattr(developer, f"{forge}_reviewer") or ""),
    }


def operator_tokens(conn: sqlite3.Connection | None, config: Config) -> dict[str, bool]:
    """Each forge with a token in ``[developer]``, and whether it was copied already."""
    from istota import db

    return {
        forge: conn is not None and db.shared_kv_get(conn, IMPORT_NAMESPACE, f"imported:{forge}") is not None
        for forge in CONNECTABLE if getattr(config.developer, f"{forge}_token")
    }


def operator_address_usable(config: Config, forge: str) -> bool:
    """Whether the broker could bind a token to ``developer.<forge>_url``: https, with a valid host."""
    return _authority(getattr(config.developer, f"{forge}_url")) is not None


def default_address(config: Config, forge: str) -> str:
    """The address a new account starts with: the operator's where one can be saved, else the
    forge's public host, and blank for a forge that has none."""
    from istota.config import DeveloperConfig

    if operator_address_usable(config, forge):
        return _spelling(getattr(config.developer, f"{forge}_url"))
    return getattr(DeveloperConfig(), f"{forge}_url")


def import_operator_accounts(conn: sqlite3.Connection, config: Config) -> list[str]:
    """Copy each ``[developer]`` account once to the people who could use it. Returns the forges done.

    ``config`` is the operator's, with every user known. One transaction and one
    marker per forge. The marker is permanent, so an account somebody disconnects
    does not come back. Without one the next start tries again: no master key, no
    recipient, development off and no forge user, an address the broker cannot bind, or a failure,
    which is logged here and leaves nothing of that forge behind.
    """
    from istota import db

    # A devbox gets its user's token without the developer skill.
    if not (config.developer.enabled or config.devbox.forge_users) or not store.secret_key_available():
        return []
    recipients = _import_recipients(config)
    if not recipients:
        return []
    done = []
    for forge, imported in operator_tokens(conn, config).items():
        if imported:
            continue
        if not operator_address_usable(config, forge):
            logger.warning("forge_account_not_imported forge=%s: developer.%s_url is not an https address "
                           "with a valid host, so its token is used by nobody", forge, forge)
            continue
        account = _operator_account(config, forge)
        written = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            for user in recipients:
                owner = Owner("user", user)
                if _live_row(conn, owner, forge) is not None:
                    continue
                _write(conn, owner, forge, account, "import")
                _bind_and_grant(conn, config, owner, forge)
                written.append(user)
            db.shared_kv_set(conn, IMPORT_NAMESPACE, f"imported:{forge}", ",".join(written), "daemon")
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - the daemon starts without it
            conn.rollback()
            logger.error("forge_account_import_failed forge=%s error=%s", forge, type(exc).__name__)
            continue
        logger.info("forge_accounts_imported forge=%s users=%s", forge, ",".join(written) or "-")
        done.append(forge)
    return done
