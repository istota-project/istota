"""The environment of a child that needs none of the daemon's.

The stack loads its secrets into the daemon's environment, and a child inherits
that unless it is given one. `clean_env` is built from nothing: a search path,
a UTF-8 locale, and the variables the caller names. A child that parses a file
somebody else made (`credentials/kdbx_worker`, `sandbox/decode_worker`,
`relics/check`, the whisper runner) is spawned with it.

Every caller passes a literal allowlist. A name that holds a credential belongs
in none of them; `tests/test_child_env.py` checks the ones in the tree.

stdlib-only leaf.
"""

from __future__ import annotations

import os
from collections.abc import Iterable


def clean_env(allow: Iterable[str] = (), **fixed: str) -> dict[str, str]:
    """`PATH` and `LANG`, the variables of `allow` this process has set, then `fixed`."""
    env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
    for name in allow:
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    env.update(fixed)
    return env
