"""The operator persona: one character per installation, kept at the file root.

The operator's copy is ``{root}/PERSONA.md``, beside ``Users/`` and
``Channels/``. Its upstream is the repo's ``config/persona.md``, and the sync
follows Debian's conffile rule: an unedited copy is replaced by each new
shipped version, an edited one is kept and the new shipped text is written
beside it as ``PERSONA.md.shipped`` for the operator to merge.

**"Unedited" means the digest matches any version ever shipped**, not the
current one and not a recorded hash. Two consequences are deliberate: losing
the state row can never turn an edit into "unedited" and overwrite it, and a
copy left at an older shipped version (what most per-user copies on a long-lived
deployment hold) still reads as unedited. The cost is the one dpkg accepts: a
file edited back to exactly some earlier shipped version is upgraded.

State lives in the reserved ``shared_kv`` namespace ``_operator_persona``: the
shipped digest the last sync saw (whether the shipped text moved since, which
decides ``.shipped``) and the last good copy of the operator file, which the
prompt path falls back to while the mount is unreadable so a restart during an
outage does not change the character. Only the sync writes it; the prompt path
reads it.

Nothing here raises. Log lines name the action and reason, never the text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from istota import db, storage
from istota.lib.sqlite_util import connect_read_only
from istota.lib.workspace_marker import mount_problem
from istota.lib.timestamps import iso_now

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger("istota.prompts.persona")

PERSONA_FILENAME = "PERSONA.md"
SHIPPED_SUFFIX = ".shipped"
RETIRED_SUFFIX = ".retired"
#: The shipped file is about 6 KB; this bounds a runaway edit.
PERSONA_MAX_BYTES = 64 * 1024

KV_NAMESPACE = "_operator_persona"
KV_KEY = "state"
_WRITTEN_BY = "persona:sync"

ACTION_NO_WORKSPACE = "no_workspace"
ACTION_ROOT_UNAVAILABLE = "root_unavailable"
ACTION_WROTE = "wrote"
ACTION_UPGRADED = "upgraded"
ACTION_KEPT_EDITED = "kept_edited"
ACTION_WROTE_SHIPPED_BESIDE = "wrote_shipped_beside"
ACTION_UNCHANGED = "unchanged"
ACTION_EMPTY = "empty"
ACTION_REFUSED = "refused"


def persona_digest(text: str) -> str:
    """sha256 of ``text`` with CRLF folded and surrounding whitespace stripped.

    So an editor's trailing newline, a CRLF save or a leading BOM reads as
    unedited. None of the shipped versions carries a BOM or a CR, so this
    folds nothing out of the digests below.
    """
    normalised = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    normalised = normalised.strip()
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


#: Every version of ``config/persona.md`` ever shipped, newest first, from
#: ``git log --follow -- config/persona.md``. Append the new digest whenever
#: the shipped persona changes; ``tests/test_persona.py`` fails until you do.
#: Never remove one: an older version is what an unedited copy may still hold.
SHIPPED_PERSONA_DIGESTS: frozenset[str] = frozenset({
    "3f8635bfd18f8a3294e53dc1907f4195bb4d3688f643cc8e2615a4334b3b1b84",  # 39c8221a
    "7112b68b8a0334fbb06d4cd1d262ea9b1c8f3f361b04041be850ee3327065a5e",  # 322d2187
    "e74d7fb452601886dec062c778eac21e47285d3f2d029f6a9cd2948eab6271ed",  # 71ea941b
    "2ea87837821670c3ffc78c0a68fb6851ab2868956d304539922f40972205cee1",  # c60fe3c3
    "90ad3f56d2967cc7c0b83136056fac38b3c5aa01cd7e0802c6de9e9278eec760",  # 7c956fa1
    "77fe108632a4ca6586e5d869120f235d86ecea9d8f8131c68e5be9b8458f634a",  # e38175ea
    "59f39c84c1664d78581c66b6d6791588ee54ab9cf55cbc829b3bdd0203a3f730",  # cb483960
    "98693ae5dd735d2009d912723d793cbc6851be53b02859aee96f7d2f64daf392",  # 5770a856
    "d8146b0fe6347d1ca165c4b62f3b685c70ab3f523ccf84b461315ae25ff5a35f",  # 259379a3
    "8054c400a69ddde1bd4695ec2cded7ca12ea36d1a7fb3da5ffc3b17e1f3349cd",  # 0679cb18
    "031b274e68bde658005fcd22a8d3d677c972f6ab63df8780a5b9febd6848285c",  # 1cb9b56a
    "d6a984f5c335920ebc39915cd6252f0b6718f9d02ef43064bed32d959c61c182",  # 7bde8f3e
    "16adb3691243b8e80f3605afa7f9e3b6b6773b5bdd2c8a9b5fdec733be91ae49",  # 0057dd79
    "5c5add4d1205922495df299b7360a2e34942948745efad53d0f6da3f7542ad77",  # 7d1aad3d
})


def is_shipped(text: str) -> bool:
    """Whether ``text`` is some shipped version, i.e. an unedited copy."""
    return persona_digest(text) in SHIPPED_PERSONA_DIGESTS


def shipped_persona_path(config: "Config") -> Path:
    return config.skills_dir.parent / "persona.md"


def operator_persona_path(config: "Config") -> Path | None:
    """``{root}/PERSONA.md``, or None on a deployment with no file root."""
    if not config.has_workspace:
        return None
    return Path(config.workspace_path) / PERSONA_FILENAME


@dataclass(frozen=True)
class SyncResult:
    action: str
    detail: str = ""


def read_operator_file(path: Path) -> tuple[str | None, str | None, bool]:
    """``(text, refusal, present)`` for the operator file.

    ``read_regular_file`` answers ``("", None)`` for a missing file and for an
    empty one alike; the sync treats those differently (write the shipped text,
    or leave the operator's choice alone), so a second look tells them apart.
    """
    text, reason = storage.read_regular_file(path, max_bytes=PERSONA_MAX_BYTES)
    if reason is not None:
        return None, reason, True
    if text:
        return text, None, True
    try:
        os.lstat(path)
    except FileNotFoundError:
        return "", None, False
    except OSError:
        return None, "unreadable", True
    return "", None, True


def _write_new(path: Path, text: str) -> bool:
    """``write_regular_file`` for a file that was absent, undone on failure.

    Its ``O_CREAT`` probe leaves a zero-byte file behind when the write that
    follows fails, and an empty ``PERSONA.md`` is the operator choosing the
    shipped persona, so the next sync would leave it alone for good.
    """
    if storage.write_regular_file(path, text):
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISREG(st.st_mode) and st.st_size == 0:
        storage.remove_regular_file(path)
    return False


def _db_timeout_ms(config: "Config") -> int | None:
    return config.scheduler.main_loop_read_timeout_ms or None


def _read_state(config: "Config") -> dict | None:
    """The state row, ``{}`` when absent, None when it could not be read.

    No database counts as unread rather than as an empty row: "never recorded"
    is what lets the sync write ``.shipped`` beside an edit, and an unread row
    must not re-raise a gap the operator already merged.
    """
    if not db.database_present(config.db_path):
        return None
    # A pure read, and the dry run must write nothing: a read-write open is
    # the last one out on a stopped deployment and would checkpoint its WAL.
    conn = None
    try:
        conn = connect_read_only(config.db_path)
        conn.row_factory = sqlite3.Row
        row = db.shared_kv_get(conn, KV_NAMESPACE, KV_KEY)
    except Exception as exc:  # noqa: BLE001 - never raises
        logger.debug("operator_persona_state_unread err=%s", type(exc).__name__)
        return None
    finally:
        if conn is not None:
            conn.close()
    if row is None:
        return {}
    try:
        value = json.loads(row["value"])
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_state(config: "Config", state: dict) -> None:
    if not db.database_present(config.db_path):
        return
    try:
        with db.get_db(config.db_path, busy_timeout_ms=_db_timeout_ms(config)) as conn:
            db.shared_kv_set(conn, KV_NAMESPACE, KV_KEY, json.dumps(state), _WRITTEN_BY)
    except Exception as exc:  # noqa: BLE001 - a record, not the file step
        logger.warning("operator_persona_state_unwritten err=%s", type(exc).__name__)


def read_last_good(config: "Config") -> str | None:
    """The operator copy as the last sync read it, or None. Never writes."""
    state = _read_state(config)
    if not state:
        return None
    text = state.get("last_good_text")
    if isinstance(text, str) and text.strip():
        return text
    return None


def _root_is_directory(root: Path) -> bool:
    try:
        return stat.S_ISDIR(os.stat(root).st_mode)
    except OSError:
        return False


def _workspace_mount_problem(config: "Config") -> str | None:
    """Why a configured workspace mount cannot be written to now, or None.

    A mount that went away leaves its mountpoint behind as an empty local
    directory, which passes ``_root_is_directory`` (ISSUE-1152).
    """
    mount = getattr(config, "workspace_mount_path", None)
    if mount is None:
        return None
    try:
        resolved = Path(mount).resolve()
    except (OSError, RuntimeError, ValueError):
        resolved = Path(mount)
    return mount_problem(resolved, bool(getattr(config, "storage_is_nextcloud", False)))


def sync_operator_persona(config: "Config", *, dry_run: bool = False) -> SyncResult:
    """Apply the conffile rule to ``{root}/PERSONA.md`` and record the last good copy.

    ``dry_run`` decides the action and writes nothing: no file, no
    ``.shipped``, no stale-file removal, no state row.
    """
    path = operator_persona_path(config)
    if path is None:
        return SyncResult(ACTION_NO_WORKSPACE, "no file root")
    root = path.parent
    # Never create the root: on an offline FUSE mount that would write into
    # the mountpoint underneath.
    if not _root_is_directory(root):
        logger.warning("operator_persona_sync action=root_unavailable")
        return SyncResult(ACTION_ROOT_UNAVAILABLE, f"{root} is not a directory")
    problem = _workspace_mount_problem(config)
    if problem is not None:
        logger.warning("operator_persona_sync action=root_unavailable reason=mount")
        return SyncResult(ACTION_ROOT_UNAVAILABLE, problem)

    try:
        shipped_text = shipped_persona_path(config).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        logger.warning(
            "operator_persona_sync action=refused reason=shipped_unreadable err=%s",
            type(exc).__name__,
        )
        return SyncResult(ACTION_REFUSED, "shipped persona unreadable")
    shipped_digest = persona_digest(shipped_text)
    beside = root / (PERSONA_FILENAME + SHIPPED_SUFFIX)

    state = _read_state(config)
    recorded_shipped = (state or {}).get("shipped_digest")

    text, reason, present = read_operator_file(path)
    if reason is not None:
        logger.warning("operator_persona_sync action=refused reason=%s", reason)
        return SyncResult(ACTION_REFUSED, f"{PERSONA_FILENAME} refused: {reason}")

    # The text now on disk, when the step below leaves a good copy there.
    good_text: str | None = None
    # A failed write must not advance the recorded shipped digest, or the
    # next sync would read "nothing moved" and never retry it.
    file_step_done = True
    clear_last_good = False

    if not present:
        action = ACTION_WROTE
        if not dry_run:
            if _write_new(path, shipped_text):
                good_text = shipped_text
            else:
                file_step_done = False
    elif not text.strip():
        action = ACTION_EMPTY
        # The operator chose the shipped persona, so an outage must not bring
        # back the edit this replaced: the last good copy is cleared.
        clear_last_good = True
    elif is_shipped(text):
        action = ACTION_UPGRADED if persona_digest(text) != shipped_digest else ACTION_UNCHANGED
        if not dry_run:
            if action == ACTION_UPGRADED:
                if storage.write_regular_file(path, shipped_text):
                    good_text = shipped_text
                else:
                    file_step_done = False
            else:
                good_text = text
            if file_step_done:
                # The gap `.shipped` described has closed.
                storage.remove_regular_file(beside)
    else:
        beside_present = os.path.lexists(beside)
        beside_text, _reason, _ = (
            read_operator_file(beside) if beside_present else (None, None, False)
        )
        moved = recorded_shipped is not None and recorded_shipped != shipped_digest
        # Only a row that was read and holds no digest is a first sync.
        first = state is not None and recorded_shipped is None and not beside_present
        # A `.shipped` holding other text than the current shipped persona
        # (an older version, a lost row, a failed write) is refreshed.
        stale = beside_text is not None and persona_digest(beside_text) != shipped_digest
        if moved or first or stale:
            action = ACTION_WROTE_SHIPPED_BESIDE
            if not dry_run:
                written = (
                    storage.write_regular_file(beside, shipped_text)
                    if beside_present
                    else _write_new(beside, shipped_text)
                )
                if written:
                    logger.warning(
                        "operator_persona_sync action=wrote_shipped_beside "
                        "reason=edited_copy_and_shipped_%s",
                        "moved" if moved else ("stale" if stale else "unrecorded"),
                    )
                else:
                    file_step_done = False
        else:
            action = ACTION_KEPT_EDITED
        good_text = text

    if dry_run:
        return SyncResult(action, "dry run")
    if not file_step_done:
        logger.warning("operator_persona_sync action=refused reason=write_failed step=%s", action)
        return SyncResult(ACTION_REFUSED, f"write failed while {action}")

    if state is not None:
        new_state = dict(state)
        new_state["shipped_digest"] = shipped_digest
        if clear_last_good:
            new_state["last_good_text"] = ""
            new_state["last_good_digest"] = None
        elif good_text is not None and good_text.strip():
            digest = persona_digest(good_text)
            if new_state.get("last_good_digest") != digest:
                new_state["last_good_text"] = good_text
                new_state["last_good_digest"] = digest
        if new_state != state:
            new_state["updated_at"] = iso_now()
            _write_state(config, new_state)

    if action not in (ACTION_UNCHANGED, ACTION_KEPT_EDITED):
        logger.info("operator_persona_sync action=%s", action)
    return SyncResult(action)
