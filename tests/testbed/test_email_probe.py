"""The probe of the bot's mail server (`istota.mail.probe`), against a real one.

Maddy delivers every address at `bot.test` to the bot's mailbox and does not
check who a signed-in user writes as, so catch-all works and both sender tests
pass. It rewrites the recipient before it adds `Delivered-To`, which therefore
names the bot for every mail, so no header holds the address. What only a real
server shows: that such a header is not taken for the recipient's, that the UID
range and the token search find the mails, and that they are gone after.
"""

from __future__ import annotations

import json

import pytest

from istota.mail import probe
from istota.skills.email import imap_session

pytestmark = pytest.mark.testbed


def _subjects(wire) -> list[str]:
    from istota.mail.support import get_email_config

    found = []
    with imap_session(get_email_config(wire.config)) as mailbox:
        for info in mailbox.folder.list():
            if "\\Noselect" in info.flags:
                continue
            mailbox.folder.set(info.name)
            found += [msg.subject for msg in mailbox.fetch(mark_seen=False)]
    return found


def test_the_probe_reads_the_server_right_and_leaves_nothing(wire):
    # Somebody else's mail, with a subject that starts the same.
    subject = f"{probe.SUBJECT} on Friday"
    wire.send(from_addr="stranger@ext.test", subject=subject)

    stages = []
    result = probe.run_probe(wire.config, progress=stages.append)

    assert result["ok"], result
    assert result["catchall"]["state"] == "yes", result
    assert result["send_as"]["state"] == "full", result
    assert result["recipient_header"]["state"] == "none", result
    assert stages == ["signing_in", "sending", "waiting", "cleaning_up"]
    assert "password" not in json.dumps(result).lower()
    assert _subjects(wire) == [subject]

    # The poll then sees one mail, the stranger's.
    wire.poll()
    assert [row["subject"] for row in wire.processed()] == [subject]
