"""Who reads a Talk conversation, as types a write into one has to be given (#1505).

A conversation token says nothing about its readers, so a verb that forgot to
ask (#1501) looked like one that had. These two are what asking answers. Python
cannot stop anybody constructing one, so `tests/test_conversation_types.py`
holds where each is built.

A caller whose token came from argparse holds an `Any`, which every type check
passes. The two `*_token` functions therefore check again when the write runs.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PrivateConversation:
    """Nobody but the task's user and the bot reads it."""

    token: str


@dataclass(frozen=True)
class AskedConversation:
    """The room the task was asked in, whoever else reads it. The task runs at
    that room's reach, so it may post there; changing the room is not its to do."""

    token: str


#: Where a task may post.
PostableConversation = PrivateConversation | AskedConversation


def postable_token(conversation: PostableConversation) -> str:
    if not isinstance(conversation, (PrivateConversation, AskedConversation)):
        raise TypeError("nobody checked who reads this conversation")
    return conversation.token


def private_token(conversation: PrivateConversation) -> str:
    if not isinstance(conversation, PrivateConversation):
        raise TypeError("nobody checked that this conversation is private")
    return conversation.token
