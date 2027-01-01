"""Mail from a stranger that the checks on strangers' mail let through to a task."""

from __future__ import annotations

AUTHSERV = "mx.test.example"


def answer_strangers(config, *users: str) -> None:
    """`users` answer strangers, on a server that checks senders, with no classifier."""
    config.email.authserv_id = AUTHSERV
    config.email.stranger_classifier = False
    for user in users:
        config.users[user].answer_unknown_senders = "on"


def sender_pass(sender: str) -> str:
    """The server's own stamp saying the mail is from `sender`."""
    return f"{AUTHSERV}; dmarc=pass header.from={sender.rpartition('@')[2]}"
