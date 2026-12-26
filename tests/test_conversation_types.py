"""Who reads a conversation is a type a Talk write has to be given (#1505, #1501).

Python lets anybody construct `PrivateConversation`, and lets an argparse value
through every annotation, so three things are held here: where the types are
built, that every Talk write in the skill goes through the two functions that
take one, and that those refuse a bare token when they run.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from pathlib import Path
from unittest.mock import patch

import pytest

from istota.config import Config
from istota.nextcloud import compat, shares
from istota.nextcloud.talk import TalkClient
from istota.rooms.conversations import AskedConversation, PrivateConversation
from istota.skills import nextcloud as skill

SRC = Path(__file__).resolve().parents[1] / "src" / "istota"
SKILL = SRC / "skills" / "nextcloud"

#: class -> the functions that establish it, as `module:function`.
BUILT_IN = {
    "PrivateConversation": {"skills/nextcloud/__init__.py:_private_conversation"},
    "AskedConversation": {"skills/nextcloud/__init__.py:_postable_conversation"},
}

#: `TalkClient`'s writes into a conversation that exists, and the wrapper each takes.
WRITES = {
    "send_message": "_post_into",
    "edit_message": "_post_into",
    "delete_message": "_post_into",
    "add_reaction": "_post_into",
    "share_file": "_post_into",
    "add_participant": "_change_conversation",
    "rename_conversation": "_change_conversation",
    "set_conversation_description": "_change_conversation",
    "leave_conversation": "_change_conversation",
    "delete_conversation": "_change_conversation",
}

#: The rest of the client: reads, the bot's own session and marker, and a new room.
NOT_A_WRITE_INTO_ONE = {
    "aclose", "create_conversation", "search_mentions", "search_messages",
    "mark_conversation_read", "list_conversations", "poll_messages",
    "get_latest_message_id", "fetch_chat_history", "get_signaling_settings",
    "join_room_session", "get_participants", "get_conversation_info",
    "fetch_full_history", "fetch_messages_since", "download_attachment",
}


def _called(node: ast.Call) -> str:
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _calls(tree: ast.AST) -> list[tuple[ast.Call, list[ast.AST]]]:
    """Every call with the nodes around it, outermost first."""
    found = []

    def walk(node, around):
        if isinstance(node, ast.Call):
            found.append((node, around))
        for child in ast.iter_child_nodes(node):
            walk(child, [*around, node])

    walk(tree, [])
    return found


def _functions(around: list[ast.AST]) -> list[str]:
    return [n.name for n in around if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _construction_sites() -> dict[str, set[str]]:
    sites: dict[str, set[str]] = {name: set() for name in BUILT_IN}
    for path in sorted(SRC.rglob("*.py")):
        source = path.read_text()
        if not any(name in source for name in BUILT_IN):
            continue
        for call, around in _calls(ast.parse(source)):
            if _called(call) in sites:
                where = (_functions(around) or ["<module>"])[-1]
                sites[_called(call)].add(f"{path.relative_to(SRC)}:{where}")
    return sites


def test_the_types_are_built_only_where_the_readers_are_checked():
    assert _construction_sites() == BUILT_IN


def _skill_writes() -> list[tuple[str, str, list[str]]]:
    """``(method, enclosing function, names of the calls around it)``."""
    found = []
    for path in sorted(SKILL.rglob("*.py")):
        for call, around in _calls(ast.parse(path.read_text())):
            if _called(call) in WRITES and isinstance(call.func, ast.Attribute):
                calls = [_called(n) for n in around if isinstance(n, ast.Call)]
                found.append((_called(call), _functions(around)[0], calls))
    return found


def test_every_talk_write_in_the_skill_takes_a_checked_conversation():
    writes = _skill_writes()
    assert {"send_message", "share_file", "rename_conversation"} <= {m for m, _, _ in writes}
    unchecked = [
        (method, function) for method, function, around in writes
        # The conversation it writes to is the one it has just made.
        if function != "cmd_talk_create" and WRITES[method] not in around
    ]
    assert unchecked == []


def test_every_client_method_is_placed():
    """A new `TalkClient` method fails here until somebody says what it does."""
    methods = {
        name for name, value in vars(TalkClient).items()
        if inspect.iscoroutinefunction(value) and not name.startswith("_")
    }
    assert methods == set(WRITES) | NOT_A_WRITE_INTO_ONE


class _Client:
    def __init__(self):
        self.posted = []

    async def write(self, token):
        self.posted.append(token)


@pytest.fixture
def client():
    double = _Client()
    with patch.object(skill, "_talk_run", side_effect=lambda f: asyncio.run(f(double))):
        yield double


def test_a_bare_token_is_refused_when_the_write_runs(client):
    for write in (skill._post_into, skill._change_conversation):
        with pytest.raises(TypeError):
            write("grp", lambda c, token: c.write(token))
    with pytest.raises(TypeError):
        shares.create_talk_share(Config(), "grp", path="/a.txt")
    assert client.posted == []


def test_the_asked_room_can_be_posted_into_and_not_changed(client):
    asked = AskedConversation("grp")
    skill._post_into(asked, lambda c, token: c.write(token))
    with pytest.raises(TypeError):
        skill._change_conversation(asked, lambda c, token: c.write(token))
    skill._change_conversation(PrivateConversation("dm"), lambda c, token: c.write(token))
    assert client.posted == ["grp", "dm"]


def test_the_general_share_functions_refuse_a_conversation():
    talk = shares.SHARE_TYPES["talk"]
    with patch("istota.nextcloud.shares.ocs_post") as post, \
            patch("istota.nextcloud.compat.ocs_post") as legacy:
        with pytest.raises(ValueError, match="create_talk_share"):
            shares.create_share(Config(), path="/a.txt", share_type=talk, share_with="grp")
        with pytest.raises(ValueError, match="create_talk_share"):
            compat.ocs_create_share(Config(), "/a.txt", talk, share_with="grp")
    post.assert_not_called()
    legacy.assert_not_called()
