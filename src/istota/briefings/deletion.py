"""Deleting a person's briefing: its schedule and its content blocks (#1414).

The schedule is a ``briefing_configs`` row in the framework database, the
blocks are in the owner's module database, and no transaction spans the two.
Both are deleted under their own write lock before either is committed, so a
store that is locked or cannot be written deletes nothing. The schedule is
committed first: a failure after that leaves blocks with no schedule, which the
settings page lists and can delete, and never a schedule that runs empty. The
last edition's digest goes in the framework transaction (#1416).

Past editions stay (`briefings.db.delete_briefing_definitions`), and so do
shared blocks, which only a source's config names. A tool that manages the
schedule alone (``istota briefings schedule delete``, the briefings_config
skill's ``schedule remove``) does not come here and says that the blocks stay.
"""

import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from istota import user_briefings
from istota.briefings import db as bdb
from istota.briefings._migrate import _briefing_sentinel
from istota.lib import sqlite_util

logger = logging.getLogger(__name__)

# The framework write lock is held while this waits, so it is short.
BLOCKS_BUSY_TIMEOUT_MS = 5_000


class DeleteFailed(Exception):
    """Nothing was deleted."""

    def __init__(self):
        super().__init__("The briefing could not be deleted. Nothing was deleted. Try again.")


class BlocksLeft(Exception):
    """The schedule is gone and its blocks are not."""

    def __init__(self):
        super().__init__("The schedule is deleted, but the content blocks could not be. "
                         "The briefing is still in the owner's list and can be deleted again.")


class StillScheduled(Exception):
    """A content-only delete of a briefing that has a schedule."""


@contextmanager
def _framework(config):
    with sqlite_util.open_db(config.db_path, busy_timeout_ms=None, foreign_keys=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


@contextmanager
def _blocks(config, user_id):
    """The owner's module database under its write lock, or None if there is none."""
    path = Path(config.module_db_path(user_id, "briefings"))
    if not path.exists():
        yield None
        return
    with bdb.connect(path, busy_timeout_ms=BLOCKS_BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _delete_blocks(conn, name):
    bdb.delete_briefing_definitions(conn, name)
    # An older briefing's one-time content seed that never ran must not run for
    # a new briefing of the same name.
    bdb.meta_set(conn, _briefing_sentinel(name), "1")


def _commit_blocks(conn):
    conn.commit()


def delete_scheduled(config, user_id: str, briefing_id: int, *, cancel_queued: bool = False) -> bool:
    """Delete ``user_id``'s briefing by id, blocks included; False if it is not theirs.

    ``cancel_queued`` is an administrator's delete: it cancels the briefing's
    queued and retrying tasks in the schedule's transaction, as a hold does
    (#1265). Raises ``DeleteFailed`` or ``BlocksLeft``, never both databases'
    own errors.
    """
    scheduled = True
    try:
        with _framework(config) as conn:
            current = user_briefings.get_briefing_by_id(conn, briefing_id)
            if current is None or current.user_id != user_id:
                return False
            with _blocks(config, user_id) as blocks:
                user_briefings.delete_briefing(config.db_path, user_id, current.name, conn=conn)
                if cancel_queued:
                    user_briefings.cancel_queued_tasks(conn, user_id, current.name)
                if blocks is not None:
                    _delete_blocks(blocks, current.name)
                conn.commit()
                scheduled = False
                if blocks is not None:
                    _commit_blocks(blocks)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("briefing delete failed user=%s id=%s schedule=%s error=%s",
                       user_id, briefing_id, "kept" if scheduled else "deleted", type(exc).__name__)
        raise (DeleteFailed if scheduled else BlocksLeft)() from None
    return True


def delete_content_only(config, user_id: str, name: str) -> bool:
    """Delete the blocks of a briefing that has no schedule; False if there are none.

    The framework lock is held so a schedule cannot appear between the check
    and the delete and be left without its blocks.
    """
    try:
        with _framework(config) as conn:
            if user_briefings.get_briefing(config.db_path, user_id, name, conn=conn) is not None:
                raise StillScheduled(name)
            with _blocks(config, user_id) as blocks:
                if blocks is None or not bdb.list_blocks(blocks, name, with_sources=False):
                    return False
                user_briefings.clear_digest(conn, user_id, name)
                _delete_blocks(blocks, name)
                conn.commit()
                _commit_blocks(blocks)
    except (sqlite3.Error, OSError) as exc:
        logger.warning("briefing content delete failed user=%s error=%s", user_id, type(exc).__name__)
        raise DeleteFailed() from None
    return True
