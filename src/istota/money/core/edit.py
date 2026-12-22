"""Stable transaction IDs and in-place ledger editing.

Beancount ledgers are plain text with no native stable identifier for a
transaction. This module gives every transaction an ``id:`` metadata line
(see :func:`new_txn_id`) so the web UI and CLI can locate and edit a
directive robustly — surviving edits to the date / payee / narration /
account / amount that the old ``(date, payee, narration, account, position)``
tuple could not.

Three pieces live here:

* :func:`new_txn_id` — UUID generator for the ``id:`` metadata.
* :func:`_ledger_lock` — exclusive flock serializing ledger writes, over the
  shared :func:`istota.lib.file_lock.exclusive_lock` that
  :func:`istota.money.work._work_lock` also uses. The web editor and the
  scheduler's Monarch sync both mutate the ledger tree; without this they race.
* :func:`check_or_restore` — the one validate-or-roll-back step every
  ledger writer that runs ``bean-check`` ends on: the edit, the id backfill,
  and the checked append behind ``add-transaction`` and ``invoice paid``.
* :func:`backfill_ledger_ids` / :func:`edit_transaction` (later stages).
* :func:`apply_entry_changes`, with :func:`replace_entry` and
  :func:`remove_entry` over it: the transaction store's writer, which
  rewrites, removes and appends whole entries it owns by ``id:`` and
  ``import-ref:``, and leaves alone any entry the user stamped ``edited:``.
"""

from __future__ import annotations

import os
import re as _re
import stat
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from istota.lib.atomic_write import write_bytes_atomic, write_text_atomic
from istota.lib.file_lock import exclusive_lock

from .ids import new_txn_id
from .ledger import run_bean_check
from .dedup import QUOTED_STRING
from .transactions import _read_ledger_bytes, backup_ledger, quote_string

__all__ = [
    "LedgerLocked",
    "apply_entry_changes",
    "check_or_restore",
    "new_txn_id",
    "backfill_ledger_ids",
    "edit_transaction",
    "read_entries",
    "remove_entry",
    "replace_entry",
]


class LedgerLocked(RuntimeError):
    """Raised when the ledger write lock can't be acquired in time."""


@contextmanager
def _ledger_lock(ledger_path: Path, *, timeout_seconds: float = 10.0):
    """Serialize read-modify-write cycles on a ledger tree.

    The web process (transaction edit) and the scheduler/CLI (Monarch sync,
    invoice payment posting, manual add) all mutate beancount files under the
    same ledger directory. ``append_to_ledger`` historically just appended
    after a backup with no lock, so a web edit could interleave with a
    concurrent sync and one mutation be lost.

    Holds an exclusive flock on ``{ledger_dir}/.ledger.lock`` (a sibling
    anchor file, never a data file) for the duration of the context. Readers
    don't take the lock; atomic temp-file + ``os.replace`` writes keep each
    file individually consistent for them. Linux + macOS only.
    """
    lock_path = Path(ledger_path).parent / ".ledger.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(
        lock_path,
        timeout_seconds=timeout_seconds,
        on_timeout=LedgerLocked,
    ):
        yield


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a staging file + ``os.replace``.

    A crash (or a half-written FUSE/rclone flush) mid-write must not leave a
    truncated ledger file.

    The staging name used to be ``.{name}.{pid}.tmp``, which is unique per
    *process* and not per call — and the writers here are not always separate
    processes. ``money/routes.py`` reaches the ledger through
    ``asyncio.to_thread`` at two sites, so two concurrent web requests are two
    threads of one process computing the identical staging path in the
    identical directory. Only the flock above this stood between that and a
    torn publish. ``atomic_write`` mints the name with ``mkstemp``, which is
    unique per call.
    """
    write_text_atomic(path, text)


def restore_snapshots(snapshots: dict[Path, bytes | None]) -> None:
    """Put each file back to the bytes it held, atomically; ``None`` removes it.

    Atomic because a half-written FUSE flush during a rollback would truncate a
    known-bad file with no backup-of-the-backup. A regular file keeps the mode
    it has now, the one the writer left it with; anything else at the name
    (a link swapped in by a task) gets 0644 rather than the link's 0777.
    """
    for path, original in snapshots.items():
        if original is None:
            path.unlink(missing_ok=True)
            continue
        mode = 0o644
        try:
            st = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(st.st_mode):
                mode = stat.S_IMODE(st.st_mode)
        write_bytes_atomic(path, original, mode=mode)


def check_or_restore(
    ledger_path: Path, snapshots: dict[Path, bytes | None],
) -> tuple[bool, list[str]]:
    """``bean-check`` the root ledger, restoring ``snapshots`` unless it passes.

    The caller holds :func:`_ledger_lock` and took ``snapshots`` (each touched
    file's bytes, ``None`` for one it created) before writing. A failed check
    and a check that could not run (a missing binary, a timeout) both restore,
    so a write is either validated or gone: a writer that left its change in
    place on failure let a retry book a payment twice (ISSUE-1025).
    """
    try:
        ok, errors = run_bean_check(ledger_path)
    except BaseException:
        restore_snapshots(snapshots)
        raise
    if not ok:
        restore_snapshots(snapshots)
    return ok, errors


# DOTALL so an escaped character before a line break still continues the string.
_QUOTED_RE = _re.compile(QUOTED_STRING, _re.DOTALL)
# A header runs to the first line break or `;` outside a string literal.
_HEADER_RE = _re.compile(r"(?:" + QUOTED_STRING + r'|[^"\n;])*', _re.DOTALL)


def _split_lines(text: str) -> list[str]:
    """``text`` as lines with their endings, broken at ``\n`` only.

    ``str.splitlines`` also breaks at ``\r``, ``\u2028`` and other separators
    a note can hold, which would put every later line out of step with the
    ``lineno`` beancount counts.
    """
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _header_line_count(text: str, start: int) -> int:
    """How many lines the transaction header beginning at ``start`` spans.

    One, unless a string in it holds a line break: the Monarch sync writes a
    note typed on two lines as a narration that spans two lines (ISSUE-1225).
    """
    end = _HEADER_RE.match(text, start).end()
    return text.count("\n", start, end) + 1


def backfill_ledger_ids(ledger_path: Path) -> dict:
    """Stamp an ``id:`` metadata line on every transaction that lacks one.

    Walks the whole include tree via ``load_file`` (so transactions in
    ``transactions/*.beancount`` and ``imports/*.beancount`` get ids too) and
    inserts ``id: "<uuid>"`` as the first line under each transaction header.
    The insertion is purely additive — every other byte (comments, blank
    lines, other postings, metadata) is preserved.

    Idempotent: transactions that already carry an ``id:`` are skipped.

    Safety: the whole pass runs under the ledger lock; each touched file is
    backed up and written atomically; the root ledger is re-validated with
    ``bean-check`` afterward and, on failure, every touched file is restored
    byte-for-byte from an in-memory snapshot (:func:`check_or_restore`).

    Returns ``{"status": "ok", "stamped": N, "files": [...]}`` or an error
    envelope with ``validation_errors`` on a failed re-check.
    """
    from beancount.core.data import Transaction

    from .bean_guard import load_ledger

    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return {"status": "error", "error": f"Ledger not found: {ledger_path}"}

    # Held from the load on: the line numbers below go stale if another
    # writer changes the file before the ids are inserted.
    with _ledger_lock(ledger_path):
        entries, load_errors, _ = load_ledger(ledger_path)
        if load_errors:
            return {
                "status": "error",
                "error": "Ledger has validation errors; fix before backfilling ids",
                "validation_errors": [str(e.message) for e in load_errors[:10]],
            }

        # filename -> list of header linenos needing an id
        targets: dict[str, list[int]] = {}
        for e in entries:
            if not isinstance(e, Transaction) or e.meta.get("id"):
                continue
            fn = e.meta.get("filename")
            ln = e.meta.get("lineno")
            if fn is None or ln is None:
                continue
            targets.setdefault(fn, []).append(int(ln))

        if not targets:
            return {"status": "ok", "stamped": 0, "files": []}

        snapshots: dict[Path, bytes | None] = {}
        stamped = 0
        try:
            for fn, linenos in targets.items():
                p = Path(fn)
                snapshots[p] = p.read_bytes()
                # Not read_text: its newline translation would turn a `\r` in a
                # note into a line beancount does not count.
                original = snapshots[p].decode("utf-8")
                backup_ledger(p)  # audit trail

                lines = _split_lines(original)
                offsets = [0]
                for line in lines:
                    offsets.append(offsets[-1] + len(line))
                # Descending so earlier insertions don't shift later linenos.
                for ln in sorted(linenos, reverse=True):
                    header_lines = _header_line_count(original, offsets[ln - 1])
                    lines.insert(ln - 1 + header_lines, f'  id: "{new_txn_id()}"\n')
                    stamped += 1
                _atomic_write(p, "".join(lines))
        except BaseException:
            restore_snapshots(snapshots)
            raise

        ok, errors = check_or_restore(ledger_path, snapshots)
        if not ok:
            return {
                "status": "error",
                "error": "Backfill produced an invalid ledger; rolled back",
                "validation_errors": errors[:10],
            }

        return {
            "status": "ok",
            "stamped": stamped,
            "files": [str(p) for p in snapshots],
        }


def _rewrite_header(
    line: str,
    *,
    has_payee: bool,
    new_date: str | None,
    new_payee: str | None,
    new_narration: str | None,
) -> str:
    """Rewrite a transaction header line in place, preserving the flag, the
    trailing tags / links / inline comment, and spacing outside the edited
    tokens.

    ``has_payee`` reflects the parsed entry: a two-string header is
    ``"payee" "narration"``; a one-string header is narration-only.
    """
    newline = "\n" if line.endswith("\n") else ""
    body = line[: -len(newline)] if newline else line

    # Date is the fixed-width leading token.
    if new_date:
        body = new_date + body[10:]

    spans = [m.span() for m in _QUOTED_RE.finditer(body)]
    # Apply right-to-left so earlier spans keep their offsets.
    edits: list[tuple[int, int, str]] = []
    if has_payee and len(spans) >= 2:
        if new_payee is not None:
            edits.append((*spans[0], quote_string(new_payee)))
        if new_narration is not None:
            edits.append((*spans[1], quote_string(new_narration)))
    elif spans:
        # Narration-only header. The single string is the narration.
        if new_narration is not None:
            edits.append((*spans[0], quote_string(new_narration)))
        if new_payee is not None:
            # Promote to a two-string header: insert the payee before narration.
            s, _e = spans[0]
            edits.append((s, s, quote_string(new_payee) + " "))

    for start, end, repl in sorted(edits, key=lambda x: x[0], reverse=True):
        body = body[:start] + repl + body[end:]

    return body + newline


def _split_posting(line: str) -> tuple[str, str, str, str] | None:
    """Split a posting line into (indent, account, separator, amount).

    Returns ``None`` for non-posting lines (metadata ``key:`` lines, comments,
    blanks). A posting account starts with an uppercase root segment.
    """
    newline = "\n" if line.endswith("\n") else ""
    body = line[: -len(newline)] if newline else line
    stripped = body.lstrip()
    if not stripped or stripped.startswith(";"):
        return None
    indent = body[: len(body) - len(stripped)]
    if not indent:
        return None  # col-0 line — not a posting
    # Metadata: lowercase key immediately followed by a colon.
    if _re.match(r"^[a-z][\w-]*:", stripped):
        return None
    parts = stripped.split(None, 1)
    account = parts[0]
    amount = parts[1] if len(parts) > 1 else ""
    return indent, account, newline, amount


def _norm_amount(s: str) -> str:
    return " ".join((s or "").split())


_UNITS_RE = _re.compile(r"([-+]?(?:[\d,]*\.\d+|[\d,]+\.?))\s+([A-Z][A-Z0-9'._-]*)")


def _split_comment(amount: str) -> tuple[str, str]:
    """A posting's amount text, and the rest from the gap before its `; comment` on."""
    idx = amount.find(";")
    if idx == -1:
        return amount.strip(), ""
    head = amount[:idx]
    gap = head[len(head.rstrip()):] or " "
    return head.strip(), gap + amount[idx:].rstrip()


def _units(text: str) -> tuple[Decimal, str] | None:
    """A posting's units as `(number, currency)`, its cost and price set aside.

    None for a blank leg, an arithmetic expression or anything else that is not
    a plain number and currency.
    """
    body = _split_comment(text or "")[0]
    for mark in ("{", "@"):
        body = body.split(mark, 1)[0]
    match = _UNITS_RE.fullmatch(body.strip())
    if match is None:
        return None
    try:
        return Decimal(match.group(1).replace(",", "")), match.group(2)
    except InvalidOperation:
        return None


def _same_amount(ledger_text: str, shown: str) -> bool:
    """Whether a posting's ledger amount is the one ``shown`` (ISSUE-1036).

    ``shown`` is what a caller sent, often bean-query's rendering as the web
    form has it: ` 10.00 USD` for the ledger's `10 USD`, `10.00 USD ; note`,
    `10.00 EUR @ 1.10 USD`, or ` 10.56 USD` for `10.555 USD` rounded to the
    display precision. Units are compared as numbers, and the ledger's number is
    rounded to the shown precision only when it carries more places. Anything
    that is not a plain amount on both sides falls back to comparing the text
    before any comment.
    """
    ledger, given = _units(ledger_text), _units(shown)
    if ledger is None or given is None:
        return (_norm_amount(_split_comment(ledger_text or "")[0])
                == _norm_amount(_split_comment(shown or "")[0]))
    if ledger[1] != given[1]:
        return False
    if ledger[0] == given[0]:
        return True
    places = given[0].as_tuple().exponent
    if not isinstance(places, int) or ledger[0].as_tuple().exponent >= places:
        return False
    return ledger[0].quantize(Decimal(1).scaleb(places)) == given[0]


def edit_transaction(
    ledger_path: Path,
    txn_id: str,
    *,
    old_account: str | None = None,
    old_position: str | None = None,
    new_date: str | None = None,
    new_payee: str | None = None,
    new_narration: str | None = None,
    new_account: str | None = None,
    new_position: str | None = None,
) -> dict:
    """Edit a transaction in place, located by its stable ``id:`` metadata.

    Performs a surgical text rewrite — the header (date / payee / narration)
    and the single posting identified by ``old_account`` (+ ``old_position``
    to pick the leg when an account repeats) are edited; every other line
    (other postings, ``id:``, comments, tags, links) is preserved. An
    ``edited: "<today>"`` metadata line is stamped so Monarch sync knows not
    to overwrite the change. Changing an account or amount without
    ``old_account`` is refused. An edit that changes nothing writes nothing
    and returns ``changed: False``.

    The whole read-modify-write runs under the ledger lock, so an append
    landing between the read and the write cannot be overwritten. The file
    is backed up and written atomically, then the root ledger is re-validated
    with ``bean-check``. If validation fails (e.g. an amount edit unbalanced
    the entry), the file is restored byte-for-byte and the validation errors
    are returned.
    """
    ledger_path = Path(ledger_path)
    if not ledger_path.exists():
        return {"status": "error", "error": f"Ledger not found: {ledger_path}"}
    with _ledger_lock(ledger_path):
        return _edit_transaction_locked(
            ledger_path,
            txn_id,
            old_account=old_account,
            old_position=old_position,
            new_date=new_date,
            new_payee=new_payee,
            new_narration=new_narration,
            new_account=new_account,
            new_position=new_position,
        )


def _edit_transaction_locked(
    ledger_path: Path,
    txn_id: str,
    *,
    old_account: str | None,
    old_position: str | None,
    new_date: str | None,
    new_payee: str | None,
    new_narration: str | None,
    new_account: str | None,
    new_position: str | None,
) -> dict:
    from datetime import date as _date

    from beancount.core.data import Transaction

    from .bean_guard import load_ledger

    entries, _load_errors, _ = load_ledger(ledger_path)
    matches = [
        e for e in entries
        if isinstance(e, Transaction) and e.meta.get("id") == txn_id
    ]
    if not matches:
        return {"status": "error", "error": f"Transaction not found: {txn_id}"}
    if len(matches) > 1:
        # A duplicated id (crashed/re-run backfill, hand-copied block) would
        # otherwise let us silently edit the first match. Refuse instead.
        return {
            "status": "error",
            "error": f"Ambiguous id {txn_id!r}: {len(matches)} transactions share it",
        }
    target = matches[0]

    # Without old_account no posting is selected, so the posting rewrite below
    # would be skipped while the edit still reported the new account (ISSUE-1007).
    if (new_account is not None or new_position is not None) and not old_account:
        return {
            "status": "error",
            "error": (
                "Changing a posting's account or amount needs --old-account "
                "(old_account) naming the posting to edit, plus --old-position "
                "when that account appears on more than one leg"
            ),
        }

    # The web form sends "" for a payee it showed empty; on a narration-only
    # header that would add an empty payee and make every save a change.
    if target.payee is None and new_payee == "":
        new_payee = None

    filename = target.meta.get("filename")
    lineno = target.meta.get("lineno")
    if filename is None or lineno is None:
        return {"status": "error", "error": f"Transaction {txn_id} has no source location"}

    file_path = Path(filename)
    # UTF-8 both ways — see `_atomic_write`; beancount files are UTF-8 and
    # an implicit reader would decode them with the locale's encoding. Decoded
    # from the bytes, since read_text's newline translation would turn a `\r`
    # in a note into a line beancount does not count.
    snapshot = file_path.read_bytes()
    original = snapshot.decode("utf-8")
    lines = _split_lines(original)
    header_idx = int(lineno) - 1
    if header_idx < 0 or header_idx >= len(lines):
        return {"status": "error", "error": f"Bad source line for {txn_id}"}
    # A header spanning several lines becomes one element, so the postings
    # and the `edited:` stamp below start after the whole of it.
    header_start = sum(len(line) for line in lines[:header_idx])
    header_end = header_idx + _header_line_count(original, header_start)
    lines[header_idx:header_end] = ["".join(lines[header_idx:header_end])]

    # Block body: indented lines following the header, up to a blank line / EOF.
    body_start = header_idx + 1
    body_end = body_start
    while body_end < len(lines):
        ln = lines[body_end]
        if ln.strip() == "" or not ln[:1].isspace():
            break
        body_end += 1

    old_summary = {
        "date": str(target.date),
        "payee": target.payee,
        "narration": target.narration,
        "account": old_account,
        "position": old_position,
    }

    # 1) Header.
    if new_date or new_payee is not None or new_narration is not None:
        lines[header_idx] = _rewrite_header(
            lines[header_idx],
            has_payee=target.payee is not None,
            new_date=new_date,
            new_payee=new_payee,
            new_narration=new_narration,
        )

    # 2) Posting (account / amount).
    posting_changed = old_account is not None and (
        (new_account is not None and new_account != old_account)
        or (new_position is not None and not _same_amount(old_position or "", new_position))
    )
    if posting_changed:
        # An exact amount match wins. A leg the ledger leaves blank (beancount
        # fills it in) is matched by account alone: callers such as the web
        # form send its filled-in amount, which is never in the text.
        exact_idx = None
        blank_idx = None
        for idx in range(body_start, body_end):
            split = _split_posting(lines[idx])
            if not split or split[1] != old_account:
                continue
            amount = split[3]
            if not old_position or _same_amount(amount, old_position):
                exact_idx = idx
                break
            if not _split_comment(amount)[0] and blank_idx is None:
                blank_idx = idx
        target_idx = exact_idx if exact_idx is not None else blank_idx
        if target_idx is not None:
            indent, account, newline, amount = _split_posting(lines[target_idx])
            # Cost basis ({...}) and price annotations (@ / @@) live in the
            # amount token. The surgical rewrite re-emits new_position verbatim,
            # so an amount edit would silently drop the lot — and the entry can
            # still balance, so bean-check wouldn't catch it. Refuse rather than
            # corrupt the lot. (Account-only edits keep the original amount and
            # are fine.) See ISSUE-107.
            amount_changing = (
                new_position is not None
                and not _same_amount(amount, new_position)
            )
            amount_body = _split_comment(amount)[0]
            if amount_changing and ("{" in amount_body or "@" in amount_body):
                return {
                    "status": "error",
                    "error": (
                        f"Posting {old_account!r} carries a cost/price annotation "
                        f"({amount!r}); editing its amount here would drop the lot. "
                        "Edit it directly in the ledger file."
                    ),
                }
            final_account = new_account or account
            body, comment = _split_comment(amount)
            if not amount_changing or (
                not body and _same_amount(old_position or "", new_position or "")
            ):
                # Same number, or a filled-in blank leg: keep the ledger's own
                # spelling and comment rather than the form's rendering.
                final_amount = amount.strip()
            else:
                final_amount = _norm_amount(new_position) + comment
            rebuilt = indent + final_account
            if final_amount:
                rebuilt += "  " + final_amount
            lines[target_idx] = rebuilt + newline
        else:
            return {
                "status": "error",
                "error": (
                    f"Posting {old_account!r} ({old_position!r}) not found "
                    f"on transaction {txn_id}"
                ),
            }

    # An edit that changes nothing must not stamp `edited:`: the stamp opts the
    # entry out of every later Monarch sync.
    if "".join(lines) == original:
        return {
            "status": "ok",
            "id": txn_id,
            "file": str(file_path),
            "changed": False,
            "old": old_summary,
            "new": old_summary,
        }

    # 3) Stamp / refresh edited metadata.
    today = _date.today().isoformat()
    edited_idx = None
    for idx in range(body_start, body_end):
        if _re.match(r"^\s+edited:", lines[idx]):
            edited_idx = idx
            break
    if edited_idx is not None:
        lines[edited_idx] = f'  edited: "{today}"\n'
    else:
        lines.insert(header_idx + 1, f'  edited: "{today}"\n')

    new_text = "".join(lines)

    backup_ledger(file_path)
    _atomic_write(file_path, new_text)
    ok, errors = check_or_restore(ledger_path, {file_path: snapshot})
    if not ok:
        return {
            "status": "error",
            "error": "Edit produced an invalid ledger; rolled back",
            "validation_errors": errors[:10],
        }

    return {
        "status": "ok",
        "id": txn_id,
        "file": str(file_path),
        "changed": True,
        "old": old_summary,
        "new": {
            "date": new_date or old_summary["date"],
            "payee": new_payee if new_payee is not None else old_summary["payee"],
            "narration": new_narration if new_narration is not None else old_summary["narration"],
            "account": new_account or old_account,
            "position": new_position if new_position is not None else old_position,
        },
    }


# -----------------------------------------------------------------------------
# Whole entries owned by the transaction store
# -----------------------------------------------------------------------------

_ID_LINE_RE = _re.compile(r'^[ \t]+id:[ \t]*"([^"\n]*)"[ \t]*$', _re.MULTILINE)


def _entry_end(lines: list[str], body_start: int) -> int:
    """The first line after an entry's indented body: a blank line, column 0, or EOF."""
    end = body_start
    while end < len(lines):
        line = lines[end]
        if line.strip() == "" or not line[:1].isspace():
            break
        end += 1
    return end


def _same_entry(old: str, new: str) -> bool:
    def lines_of(text: str) -> list[str]:
        return [line.rstrip() for line in text.strip("\n").split("\n")]

    return lines_of(old) == lines_of(new)


def entry_text(entry) -> str | None:
    """The text of a loaded entry, header to last indented line, as its file holds it.

    None when the entry names no source line or the file cannot be read.
    """
    filename, lineno = entry.meta.get("filename"), entry.meta.get("lineno")
    if filename is None or lineno is None:
        return None
    data = _read_ledger_bytes(Path(filename))
    if data is None:
        return None
    text = data.decode("utf-8")
    lines = _split_lines(text)
    header_idx = int(lineno) - 1
    if not 0 <= header_idx < len(lines):
        return None
    start = sum(len(line) for line in lines[:header_idx])
    body_start = header_idx + _header_line_count(text, start)
    return "".join(lines[header_idx:_entry_end(lines, body_start)])


def same_words(old: str | None, new: str | None) -> bool:
    """Whether two entry texts differ only in spacing, as ``bean-format`` leaves them."""
    if old is None or new is None:
        return False

    def lines_of(text: str) -> list[list[str]]:
        return [line.split() for line in text.strip().split("\n")]

    return lines_of(old) == lines_of(new)


def _rewrite_file(
    text: str, edits: dict[int, tuple[str, str | None]], statuses: dict[str, str],
) -> str:
    """``text`` with entries replaced or removed, every other byte kept.

    ``edits`` maps a header's 0-based line to ``(id, new text)``, ``None``
    for a removal. A removed entry takes one separating blank line with it:
    the one before it when there is one, else the one after.
    """
    lines = _split_lines(text)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    deleted: set[int] = set()
    replaced_at: dict[int, str] = {}
    for header_idx in sorted(edits):
        txn_id, new = edits[header_idx]
        body_start = header_idx + _header_line_count(text, offsets[header_idx])
        end = _entry_end(lines, body_start)
        if new is None:
            deleted.update(range(header_idx, end))
            before, after = header_idx - 1, end
            if before >= 0 and lines[before].strip() == "" and before not in deleted:
                deleted.add(before)
            elif after < len(lines) and lines[after].strip() == "":
                deleted.add(after)
            statuses[txn_id] = "removed"
            continue
        if _same_entry("".join(lines[header_idx:end]), new):
            statuses[txn_id] = "unchanged"
            continue
        replaced_at[header_idx] = new.rstrip("\n") + "\n"
        deleted.update(range(header_idx + 1, end))
        statuses[txn_id] = "replaced"
    out: list[str] = []
    for idx, line in enumerate(lines):
        if idx in replaced_at:
            out.append(replaced_at[idx])
        elif idx not in deleted:
            out.append(line)
    return "".join(out)


def apply_entry_changes(
    ledger_path: Path,
    *,
    replace: dict[str, str] | None = None,
    remove=(),
    append=(),
    open_accounts=(),
    force=(),
    open_marker: str | None = None,
    expect: dict[str, str] | None = None,
) -> dict:
    """Replace, remove and append whole entries in one checked write.

    ``replace`` maps an ``id:`` to the entry's full new text, which must carry
    that same id; the entry keeps its place in its file. ``remove`` lists ids
    whose entries are deleted. ``append`` lists ``(import_ref, text)`` pairs
    for the root ledger: when an entry carrying that ``import-ref:`` is already
    in the ledger (a crash between the write and the booking row), its id is
    adopted instead and nothing is appended. ``open_accounts`` are the
    accounts the new text posts to; any not opened yet gets an ``open``.
    With ``open_marker``, an added ``open`` carries that marker, and a marked
    ``open`` whose account nothing posts to once this change is written goes
    with it (``closed``). An ``open`` without the marker is never removed.

    An entry stamped ``edited:`` is refused (``diverged``), as is an id held
    by more than one entry (``ambiguous``) or by none (``missing``). Those are
    reported per id in ``entries`` and the rest is still written. An id in
    ``force`` is rewritten or removed even when stamped ``edited:``: the
    user's own reset, discarding their hand edit. ``expect`` maps an id to the
    text its writer booked: an entry that no longer reads so (:func:`same_words`)
    was changed in a way that left no ``edited:`` stamp, and is ``diverged``
    too. Under the
    ledger lock, with a backup per touched file, atomic writes, and one
    ``bean-check`` that puts every touched file back byte for byte on failure.
    """
    from beancount.core.data import Open, Transaction

    from .bean_guard import is_refusal, load_ledger
    from .ledger import OPENED_BY_KEY, ensure_accounts_open
    from .transactions import posting_accounts

    ledger_path = Path(ledger_path)
    replace = dict(replace or {})
    remove = [txn_id for txn_id in remove if txn_id not in replace]
    append = list(append)
    force = set(force)
    expect = expect or {}
    if not ledger_path.is_file():
        return {"status": "error", "error": f"Ledger not found: {ledger_path}"}
    for txn_id, text in replace.items():
        if _ID_LINE_RE.findall(text) != [txn_id]:
            return {
                "status": "error",
                "error": f"The new text for {txn_id!r} must carry that id and no other",
            }

    with _ledger_lock(ledger_path):
        entries, load_errors, _ = load_ledger(ledger_path)
        if any(is_refusal(error) for error in load_errors):
            return {"status": "error", "error": "The ledger could not be read"}
        by_id: dict[str, list] = {}
        by_ref: dict[str, list[str]] = {}
        for entry in entries:
            if not isinstance(entry, Transaction):
                continue
            txn_id = entry.meta.get("id")
            if not isinstance(txn_id, str):
                continue
            by_id.setdefault(txn_id, []).append(entry)
            ref = entry.meta.get("import-ref")
            if isinstance(ref, str):
                by_ref.setdefault(ref, []).append(txn_id)

        statuses: dict[str, str] = {}
        edits: dict[Path, dict[int, tuple[str, str | None]]] = {}
        wanted = [(txn_id, text) for txn_id, text in replace.items()]
        wanted += [(txn_id, None) for txn_id in remove]
        for txn_id, text in wanted:
            matches = by_id.get(txn_id, [])
            if len(matches) > 1:
                statuses[txn_id] = "ambiguous"
                continue
            target = matches[0] if matches else None
            filename = target.meta.get("filename") if target is not None else None
            lineno = target.meta.get("lineno") if target is not None else None
            if filename is None or lineno is None:
                statuses[txn_id] = "missing"
                continue
            if target.meta.get("edited") is not None and txn_id not in force:
                statuses[txn_id] = "diverged"
                continue
            if txn_id in expect and not same_words(entry_text(target), expect[txn_id]):
                statuses[txn_id] = "diverged"
                continue
            edits.setdefault(Path(filename), {})[int(lineno) - 1] = (txn_id, text)

        adopted: dict[str, str] = {}
        ambiguous_refs: list[str] = []
        appended: list[str] = []
        new_entries: list[str] = []
        for ref, text in append:
            holders = by_ref.get(ref, [])
            if len(holders) == 1:
                adopted[ref] = holders[0]
            elif holders:
                ambiguous_refs.append(ref)
            else:
                appended.append(ref)
                new_entries.append(text)

        closed: list[str] = []
        if open_marker and edits:
            changed = {txn_id for file_edits in edits.values() for txn_id, _ in file_edits.values()}
            used = set(posting_accounts(new_entries + list(replace.values())))
            for entry in entries:
                if isinstance(entry, Transaction):
                    if entry.meta.get("id") not in changed:
                        used.update(posting.account for posting in entry.postings)
                elif not isinstance(entry, Open):
                    for attr in ("account", "source_account"):
                        value = getattr(entry, attr, None)
                        if isinstance(value, str):
                            used.add(value)
            for entry in entries:
                if (
                    isinstance(entry, Open)
                    and entry.meta.get(OPENED_BY_KEY) == open_marker
                    and entry.account not in used
                    and entry.meta.get("filename") is not None
                    and entry.meta.get("lineno") is not None
                ):
                    key = f"open:{entry.account}"
                    edits.setdefault(Path(entry.meta["filename"]), {})[
                        int(entry.meta["lineno"]) - 1
                    ] = (key, None)
                    closed.append(entry.account)

        snapshots: dict[Path, bytes | None] = {}
        new_texts: dict[Path, str] = {}
        for path, file_edits in edits.items():
            data = _read_ledger_bytes(path)
            if data is None:
                for txn_id, _text in file_edits.values():
                    statuses[txn_id] = "missing"
                continue
            original = data.decode("utf-8")
            rewritten = _rewrite_file(original, file_edits, statuses)
            if rewritten != original:
                snapshots[path] = data
                new_texts[path] = rewritten

        for account in closed:
            statuses.pop(f"open:{account}", None)
        writes_text = bool(new_entries) or any(s == "replaced" for s in statuses.values())
        opens = (
            ensure_accounts_open(ledger_path, open_accounts, marker=open_marker)
            if open_accounts and writes_text else []
        )
        tail = "".join(f"\n{text}\n" for text in opens + new_entries)
        if tail:
            root = Path(os.path.abspath(ledger_path))
            if root not in new_texts:
                data = _read_ledger_bytes(root)
                snapshots[root] = data
                new_texts[root] = (data or b"").decode("utf-8")
            new_texts[root] += tail

        result = {
            "status": "ok",
            "entries": statuses,
            "adopted": adopted,
            "appended": appended,
            "ambiguous_refs": ambiguous_refs,
            # Each directive's first line is `<date> open <account>`, and an
            # account has no space.
            "opened": [directive.split("\n", 1)[0].rsplit(" ", 1)[1] for directive in opens],
            "closed": closed,
        }
        if not new_texts:
            return result
        try:
            for path, text in new_texts.items():
                backup_ledger(path)
                _atomic_write(path, text)
        except BaseException:
            restore_snapshots(snapshots)
            raise
        ok, errors = check_or_restore(ledger_path, snapshots)
        if not ok:
            return {
                **result,
                "status": "error",
                "error": "The change produced an invalid ledger; rolled back",
                "validation_errors": errors[:10],
                "appended": [],
                "opened": [],
            }
        return result


def _single_entry_result(result: dict, txn_id: str) -> dict:
    if result["status"] != "ok":
        return result
    status = result["entries"].get(txn_id)
    if status in ("replaced", "removed"):
        return {"status": "ok", "changed": True}
    if status == "unchanged":
        return {"status": "ok", "changed": False}
    if status == "diverged":
        return {"status": "diverged", "error": f"Transaction {txn_id} was edited by hand"}
    if status == "ambiguous":
        return {
            "status": "error",
            "error": f"Ambiguous id {txn_id!r}: more than one transaction carries it",
        }
    return {"status": "missing", "error": f"Transaction not found: {txn_id}"}


def replace_entry(ledger_path: Path, txn_id: str, text: str, *, open_accounts=()) -> dict:
    """Replace the entry carrying ``id: txn_id`` with ``text``, in its place.

    ``{"status": "ok", "changed": bool}``, ``{"status": "diverged"}`` for an
    entry stamped ``edited:``, ``{"status": "missing"}``, or an error.
    """
    result = apply_entry_changes(
        ledger_path, replace={txn_id: text}, open_accounts=open_accounts,
    )
    return _single_entry_result(result, txn_id)


def remove_entry(ledger_path: Path, txn_id: str, *, expect: str | None = None) -> dict:
    """Delete the entry carrying ``id: txn_id`` and one separating blank line.

    With ``expect``, only while it still reads as that text. Answers as
    :func:`replace_entry` does.
    """
    return _single_entry_result(
        apply_entry_changes(
            ledger_path, remove=[txn_id],
            expect={txn_id: expect} if expect is not None else None,
        ),
        txn_id,
    )


def read_entries(ledger_path: Path, txn_ids) -> dict[str, dict] | None:
    """The entries carrying these ids as the ledger holds them now. Writes nothing.

    ``{id: {"status", "accounts"}}``: ``status`` is ``present``, ``missing``
    or ``ambiguous`` (more than one entry carries the id), and ``accounts``
    the present entry's posting accounts in order, each once. A present
    entry also carries its header: ``payee`` (``""`` for none),
    ``narration`` and ``tags`` (sorted). None when the ledger is not there or
    refused to load.
    """
    from beancount.core.data import Transaction

    from .bean_guard import is_refusal, load_ledger

    ledger_path = Path(ledger_path)
    wanted = set(txn_ids)
    if not ledger_path.is_file():
        return None
    entries, load_errors, _ = load_ledger(ledger_path)
    if any(is_refusal(error) for error in load_errors):
        return None
    found: dict[str, list] = {txn_id: [] for txn_id in wanted}
    for entry in entries:
        if isinstance(entry, Transaction) and entry.meta.get("id") in wanted:
            found[entry.meta["id"]].append(entry)
    out: dict[str, dict] = {}
    for txn_id, matches in found.items():
        if len(matches) == 1:
            entry = matches[0]
            out[txn_id] = {
                "status": "present",
                "accounts": list(dict.fromkeys(p.account for p in entry.postings)),
                "payee": entry.payee or "",
                "narration": entry.narration or "",
                "tags": sorted(entry.tags or ()),
            }
        else:
            out[txn_id] = {"status": "ambiguous" if matches else "missing", "accounts": []}
    return out
