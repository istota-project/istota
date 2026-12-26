"""Daemon-private staging directories under `config.temp_dir`.

A daemon-side reader that needs a file path (`pdftotext`, an extractor's
bind) writes the bytes into `{temp_dir}/<name>/` rather than into the user's
work directory `{temp_dir}/{user_id}`, which is bound read-write into that
user's tasks: a task could swap a file there for a symlink while the daemon,
which is not sandboxed, was about to read it. No task binds these
directories. The name is one component starting with a dot, which keeps it
off every user's own directory name, and a configured user who has it anyway
is refused. Callers: `webui/daemon_requests.py` (`.health-extract` for
`health/extract_requests.py`, `.avatar-upload` for `webui/avatar_requests.py`) and
`money/convert_requests.py` (`.money-convert`).
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from istota.config import Config


def _is_staging_name(name: str) -> bool:
    return name.startswith(".") and name not in (".", "..") and "/" not in name


def staging_dir(config: "Config", name: str) -> Path:
    """`{temp_dir}/<name>`, made 0700 if missing. Raises `RuntimeError` when a
    configured user is named `name`."""
    if not _is_staging_name(name):
        raise ValueError(f"not a staging directory name: {name!r}")
    if name in (getattr(config, "users", None) or {}):
        raise RuntimeError(f"a user is named {name!r}; refusing to stage")
    root = Path(getattr(config, "temp_dir", None) or tempfile.gettempdir()).resolve()
    staging = root / name
    staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    return staging
