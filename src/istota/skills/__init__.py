"""Skills modules for istota - wrappers for external tools."""

import os as _os

# Every skill CLI enters this package before its own module. The proxy passes
# this fd through one exec only; tools the skill later execs must not inherit it.
if "ISTOTA_CRED_FD" in _os.environ:
    try:
        _os.set_inheritable(int(_os.environ["ISTOTA_CRED_FD"]), False)
    except (OSError, ValueError, OverflowError):
        # Resolution reports the invalid channel as a refusal before dispatch.
        pass

# Takes the socket out of the environment, for the same tools. `client.SOCKET_VAR` and
# `STRICT_VAR`, spelled out so that a command without a checkpoint loads nothing for it.
if "ISTOTA_OUTBOUND_SOCKET" in _os.environ or "ISTOTA_OUTBOUND_STRICT" in _os.environ:
    from istota.outbound.lookups import watch as _watch

    _watch()
