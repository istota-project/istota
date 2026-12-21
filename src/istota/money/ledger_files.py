"""Creating a ledger file in the user's ledgers folder.

A ledger is a ``*.beancount`` file at the top of ``{data_dir}/ledgers/``,
found by ``workspace._discover_ledgers``; there is no registry. This module
writes a new one, from the web, the CLI and the first-run seed, in a folder a
task can write. So the folder is opened by descriptor and the file is created
``O_EXCL | O_NOFOLLOW`` in it: an existing file, a directory or a link at the
name is refused, never followed or overwritten (ISSUE-723). With a
``user_root`` on the context (``_loader.resolve_for_user`` sets it) the folder
is reached by a no-follow walk from that root, as ``invoice_files`` does;
without one (a context built by hand) only the folder itself is opened
no-follow.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from istota.money.cli import UserContext
from istota.money.core import categories as category_model
from istota.money.core.fx import PRICE_FILE_NAME
from istota.sandbox.confined import open_or_create_dirs, parts_below

LEDGER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
# beancount's commodity syntax.
CURRENCY_RE = re.compile(r"[A-Z][A-Z0-9'._-]{0,22}[A-Z0-9]")
DEFAULT_CURRENCY = "USD"
MAX_TITLE_CHARS = 100
_FILE_MODE = 0o644

_OPTION_RE = {
    key: re.compile(rf'^option[ \t]+"{key}"[ \t]+"(?P<value>[^"\n]*)"[^\n]*$', re.MULTILINE)
    for key in ("title", "operating_currency")
}


class LedgerExistsError(FileExistsError):
    """Something is already at the ledger's file name. The route answers 409."""


class LedgerFolderError(OSError):
    """The ledgers folder is a link, outside the user's tree, or cannot be opened."""


class LedgerCheckError(ValueError):
    """The new file failed ``bean-check`` and was removed; ``errors`` says why."""

    def __init__(self, errors: list[str]):
        self.errors = list(errors)
        self.field = "starter"
        super().__init__("the new ledger does not pass bean-check: " + "; ".join(self.errors[:3]))


def validate_ledger_name(name: Any, existing) -> str:
    """``name`` lowercased, or ``ValueError`` on ``name``.

    Refused when it matches an existing ledger case-insensitively, because
    ledger lookups compare names that way.
    """
    if not isinstance(name, str):
        raise category_model.with_field(ValueError("a ledger name is text"), "name")
    key = name.lower()
    if not LEDGER_NAME_RE.fullmatch(key):
        raise category_model.with_field(
            ValueError(
                "a ledger name is 1 to 40 letters, digits, - or _, "
                "starting with a letter or digit",
            ),
            "name",
        )
    if f"{key}.beancount" == PRICE_FILE_NAME:
        raise category_model.with_field(
            ValueError("this name is the exchange-rate file's; pick another"), "name",
        )
    if key in {str(other).lower() for other in existing}:
        raise category_model.with_field(
            ValueError("a ledger with this name already exists"), "name",
        )
    return key


def _validate_title(title: Any, default: str) -> str | None:
    if title is None:
        return None
    if not isinstance(title, str):
        raise category_model.with_field(ValueError("the title is text"), "title")
    title = title.strip()
    if not title:
        return default
    if "\n" in title or "\r" in title:
        raise category_model.with_field(ValueError("the title is one line"), "title")
    if len(title) > MAX_TITLE_CHARS:
        raise category_model.with_field(
            ValueError(f"the title is at most {MAX_TITLE_CHARS} characters"), "title",
        )
    return title


def _validate_currency(currency: Any) -> str | None:
    if currency is None:
        return None
    if not isinstance(currency, str):
        raise category_model.with_field(ValueError("the currency is text"), "currency")
    currency = currency.strip().upper() or DEFAULT_CURRENCY
    if not CURRENCY_RE.fullmatch(currency):
        raise category_model.with_field(
            ValueError("the currency is a commodity name like USD or EUR"), "currency",
        )
    return currency


def _existing_names(ctx: UserContext) -> list[str]:
    from istota.money.workspace import _discover_ledgers  # noqa: PLC0415

    names = [e["name"] for e in _discover_ledgers(Path(ctx.data_dir) / "ledgers")]
    for entry in ctx.ledgers or []:
        if Path(entry["path"]).exists():
            names.append(entry["name"])
    return names


def _quote(value: str) -> str:
    from istota.money.core.transactions import quote_string  # noqa: PLC0415

    return quote_string(value)


def _starter_text(ctx: UserContext) -> str:
    from istota.money._migrate import _resolve_default_ledger  # noqa: PLC0415 - import cycle

    resolved = _resolve_default_ledger(ctx)
    if resolved is None:
        raise category_model.with_field(
            ValueError("no starter chart of accounts is available"), "starter",
        )
    return resolved[0]


def _with_option(text: str, key: str, value: str) -> str:
    line = f'option "{key}" {_quote(value)}'
    pattern = _OPTION_RE[key]
    if pattern.search(text):
        return pattern.sub(lambda _m: line, text, count=1)
    return f"{line}\n{text}"


def _starter_with(text: str, title: str | None, currency: str | None) -> str:
    """The starter chart with its title and currency replaced where given.

    Its ``open`` lines that name only the starter's own operating currency
    follow the new one, so a ledger in another currency does not refuse its
    own entries.
    """
    if currency is not None:
        found = _OPTION_RE["operating_currency"].search(text)
        old = found.group("value") if found else None
        text = _with_option(text, "operating_currency", currency)
        if old and old != currency:
            text = re.sub(
                rf"^(\d{{4}}-\d{{2}}-\d{{2}}[ \t]+open[ \t]+\S+[ \t]+){re.escape(old)}([ \t]*(;[^\n]*)?)$",
                lambda m: f"{m.group(1)}{currency}{m.group(2)}",
                text,
                flags=re.MULTILINE,
            )
    if title is not None:
        text = _with_option(text, "title", title)
    return text


def _open_ledgers_dir(ctx: UserContext, ledgers_dir: Path) -> int:
    try:
        if ctx.user_root is not None:
            parts = parts_below(ledgers_dir, Path(ctx.user_root))
            if parts is None:
                raise LedgerFolderError("the ledgers folder is outside the user's tree")
            return open_or_create_dirs(Path(ctx.user_root), parts)
        ledgers_dir.mkdir(parents=True, exist_ok=True)
        return os.open(ledgers_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except LedgerFolderError:
        raise
    except (OSError, ValueError) as exc:
        raise LedgerFolderError(f"the ledgers folder cannot be opened: {exc}") from None


def _remove_if_same(dir_fd: int, name: str, identity: tuple[int, int]) -> None:
    """Unlink ``name`` only while it is still the file this call created."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return
    if (info.st_dev, info.st_ino) == identity:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass


def create_ledger(
    ctx: UserContext,
    name: Any,
    *,
    title: Any = None,
    currency: Any = None,
    starter: bool = False,
) -> Path:
    """Write ``{data_dir}/ledgers/{name}.beancount`` and return its path.

    Without ``starter`` the file holds the title (default: the name) and the
    operating currency (default USD). With it, the starter chart from
    ``_migrate._resolve_default_ledger`` follows, its own two options replaced
    by whichever are given and kept where neither is. The file must pass
    ``bean-check``; one that fails is removed and ``LedgerCheckError`` raised.
    """
    key = validate_ledger_name(name, _existing_names(ctx))
    clean_title = _validate_title(title, key)
    clean_currency = _validate_currency(currency)
    if not isinstance(starter, bool):
        raise category_model.with_field(ValueError("starter is true or false"), "starter")
    if starter:
        text = _starter_with(_starter_text(ctx), clean_title, clean_currency)
    else:
        text = (
            f'option "title" {_quote(clean_title or key)}\n'
            f'option "operating_currency" {_quote(clean_currency or DEFAULT_CURRENCY)}\n'
        )

    ledgers_dir = Path(ctx.data_dir) / "ledgers"
    filename = f"{key}.beancount"
    dir_fd = _open_ledgers_dir(ctx, ledgers_dir)
    try:
        try:
            fd = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                _FILE_MODE,
                dir_fd=dir_fd,
            )
        except FileExistsError:
            raise LedgerExistsError(f"{filename} already exists") from None
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
        except BaseException:
            _remove_if_same(dir_fd, filename, identity)
            raise

        from istota.money.core.ledger import run_bean_check  # noqa: PLC0415

        path = ledgers_dir / filename
        try:
            ok, errors = run_bean_check(path)
        except ValueError as exc:
            ok, errors = False, [str(exc)]
        if not ok:
            _remove_if_same(dir_fd, filename, identity)
            raise LedgerCheckError(errors or ["bean-check failed"])
        return path
    finally:
        os.close(dir_fd)
