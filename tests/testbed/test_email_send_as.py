"""Sending as an alias (`istota.mail.send`, `[email] send_as`), against a real server.

What only a real one shows: that it takes the envelope sender each level names,
what stands in the message the recipient has, and that the answer finds the alias.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from istota import db
from istota.mail import aliases
from istota.mail.send import OutboundMail, Sent, bot_sender, deliver
from istota.mail.support import get_email_config
from testbed.services import mail

from .conftest import USER_ID

pytestmark = pytest.mark.testbed

SUPPORT = "support@shop.test"


@pytest.mark.parametrize("level", ["header", "full"])
def test_a_mail_sent_as_an_alias_and_its_answer(wire, level):
    config = wire.config
    config.email.catchall_domain, config.email.send_as = True, level
    with db.get_db(config.db_path) as conn:
        alias = aliases.mint_alias(conn, config, USER_ID, "shop")

    with wire.outbox() as outbox:
        before = outbox.latest_uid()
    sent = deliver(
        config, user_id=USER_ID, origin="approved", limited=False,
        sender=replace(bot_sender(get_email_config(config)), from_addr=alias.alias),
        mail=OutboundMail(to=(SUPPORT,), subject="An invoice", body="Please resend it."),
    )
    assert isinstance(sent, Sent)

    with wire.outbox() as outbox:
        [received] = outbox.wait_for_new(before, timeout=30)
    assert received.sender == alias.alias
    envelope = alias.alias if level == "full" else mail.BOT_ADDRESS
    assert received.headers["Return-Path"] == f"<{envelope}>"
    shown = "\n".join(f"{name}: {value}" for name, value in received.headers.items())
    assert (mail.BOT_ADDRESS in shown) is (level == "header")
    assert config.bot_name not in shown and config.bot_name not in received.body_text

    # An answer to it, sent to the bot's own address by whoever read the first one.
    for to_addr in (alias.alias, mail.BOT_ADDRESS):
        wire.send(from_addr=SUPPORT, to_addr=to_addr, subject="Re: An invoice",
                  in_reply_to=received.message_id, references=received.message_id)
    wire.poll()
    assert wire.tasks() == []
    assert wire.probe.query("SELECT 1 FROM rooms WHERE token LIKE 'email-thread-%'") == []
    assert [r["routing_method"] for r in wire.processed()][0] == "alias"
