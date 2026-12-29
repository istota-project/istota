"""The developer scope a test hands the mount builders, the resolver and the hook."""

from __future__ import annotations

from pathlib import Path

from istota import executor
from istota.sandbox.developer_scope import DeveloperScope, developer_scope


def scope_for(
    config, user_id: str, allowed: bool = True, withheld_scopes=frozenset(),
) -> DeveloperScope | None:
    """The scope ``config`` gives ``user_id``, or None where the case says it has none."""
    return developer_scope(config, None, user_id, withheld_scopes) if allowed else None


def cache_dir_for(config, user_id: str) -> Path | None:
    """The package cache of an ordinary task of ``user_id``."""
    return executor.resolve_sandbox_cache_dir(
        config, user_id, developer=scope_for(config, user_id),
    )
