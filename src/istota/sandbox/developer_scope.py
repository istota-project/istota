"""Whether a task may do development, and where: the one answer every seam reads.

``build_task_runtime`` computes the scope once per task and hands it to the
developer skill's hook, the package cache, the mount plan and the native
brain's roots. They must not each decide it: a package cache derived inside the
user's repository tree is safe only under the bind that covers it (ISSUE-320).

:func:`may_develop` is the half that is about the user alone, for a caller with
no task: the broker's bindings, the settings page, the cache sweeper.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from istota.config import Config


@dataclass(frozen=True)
class Owner:
    """Who a repository tree or a forge account belongs to."""

    kind: Literal["user", "group"]
    id: str


@dataclass(frozen=True)
class DeveloperScope:
    owner: Owner
    root: Path  # {repos_dir}/{user_id}, as written


def may_develop(config: Config, conn: sqlite3.Connection | None, user_id: str) -> bool:
    """Whether development is on here and ``user_id`` holds the ``develop`` permission."""
    from istota import permissions

    return bool(config.developer.enabled) and permissions.may(conn, config, user_id, "develop")


def may_use_operator_account(
    config: Config, conn: sqlite3.Connection | None, user_id: str,
) -> bool:
    """Whether the forge tokens in ``[developer]`` are for ``user_id``: admins alone.

    ``develop`` gives a person their own work, never the operator's account.
    """
    return config.is_admin(user_id) and may_develop(config, conn, user_id)


def developer_scope(
    config: Config,
    conn: sqlite3.Connection | None,
    user_id: str,
    withheld_scopes: Collection[str] = frozenset(),
) -> DeveloperScope | None:
    """The tree a task of ``user_id`` may develop in, or None for no development."""
    from istota.executor import get_user_repos_dir

    if "developer" in withheld_scopes or not may_develop(config, conn, user_id):
        return None
    root = get_user_repos_dir(config, user_id)
    if root is None:
        return None
    return DeveloperScope(Owner("user", user_id), root)
