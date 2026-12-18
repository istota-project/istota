"""The email addresses a person wrote in free text.

`addresses_in_text` finds addr-specs inside a sentence, an angle-bracketed
address or a ``mailto:`` link. The tree's other address patterns are anchored
validators for one value. Its one caller decides which recipient the user named
for a fresh send (`mail.thread_grants.own_send_address`), so it errs toward
finding nothing: an address it misses is held for approval, and one it
invents could clear a send.

ASCII only, one bounded pattern, stdlib only.
"""

import re

# A local part cut from a longer run, or a domain cut short, would be a
# different mailbox, so both ends refuse to start or stop inside a word, and
# the end refuses to stop before a dot that another label follows.
_ADDRESS = re.compile(
    r"(?<![\w.%+-])"
    r"[A-Za-z0-9._%+-]{1,64}"
    r"@"
    r"(?:[A-Za-z0-9-]{1,63}\.){1,10}"
    r"[A-Za-z]{2,63}"
    r"(?![\w-]|\.[\w-])"
)


def addresses_in_text(text: str) -> list[str]:
    """Each address in ``text``, lowercased, deduplicated, in order of appearance.

    A sentence-ending dot is never taken: the top-level domain is letters only.
    """
    found: list[str] = []
    for match in _ADDRESS.finditer(text or ""):
        address = match.group(0).lower()
        if address not in found:
            found.append(address)
    return found
