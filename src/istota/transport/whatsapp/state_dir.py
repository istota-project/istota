"""Where the WhatsApp surface keeps what it shares with the Baileys sidecar.

One directory, `{db_path.parent}/whatsapp`, holding the sidecar's socket, the
paired session with its archives, and the media staging directory. On the
compose stack it is the `whatsapp` volume, mounted at this path in the daemon,
the web process and the sidecar, so the sidecar is given those three things and
nothing else under `/data`: not the master key, not the web token key, not a
database (ISSUE-1216). Before that the three sat directly beside `istota.db`
and the sidecar mounted the whole state directory to reach them.

`MOVED_MARKER` is written here once `state_move.settle` has moved an older
install's copies in, or found nothing to move. The sidecar refuses to start
until it exists, since a sidecar running first would pair a fresh session at
the new path and the move would then refuse over it. `index.js` spells the
name as well; `tests/test_whatsapp_sidecar_vendoring.py` holds the two equal.

A leaf: nothing here imports the rest of the surface, so `media` and
`baileys_bridge` can both take the directory from it.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...config import Config

STATE_DIR_NAME = "whatsapp"
MOVED_MARKER = ".moved-from-state-root"


def state_dir(config: "Config") -> Path:
    return Path(config.db_path).parent / STATE_DIR_NAME
