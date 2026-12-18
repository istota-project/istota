"""A task's prompt with its attachments' file names cut out.

A web send with no typed text stores a stand-in prompt that lists its files,
and a file name is somebody's choice of words, not what the user typed. The
checks that read "the user's own words" out of `tasks.prompt` cut the names
first: relay's recipient and quote tests (`relay.requests`) and the address
the user named for a fresh send (`mail.thread_grants.own_send_address`).

stdlib only.
"""

import re


def cut_attachment_names(text: str, attachments) -> str:
    """``text`` with each attachment's base name replaced by a space, any case."""
    for path in attachments or []:
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        if name:
            text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    return text
