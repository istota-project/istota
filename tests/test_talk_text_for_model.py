"""What a model may read of a Talk message, through every reader (#1474).

`private_replies.text_for_model` is the one rule. The user's own Talk post is
untouched; a task that reads it back gets fixed text, or the address without
its token when nothing says which message it was.
"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from istota import db
from istota.commands import CommandContext, cmd_search
from istota.config import Config
from istota.context import build_talk_context
from istota.lib.url_redact import redact_one_use_links
from istota.nextcloud.talk import TalkClient
from istota.rooms import private_replies as pr
from istota.skills.nextcloud import main
from istota.webui import secret_links
from tests.support.rooms import plain_talk_room
from tests.test_nextcloud_skill_room_reach import _nc_env, db_path  # noqa: F401

TOKEN = "Zz0-_" * 8  # urlsafe base64 characters, as a real one has
ORIGIN = "https://bot.example.com"

KINDS = [
    ("private-secret_link:9:1", pr.SECRET_LINK_SNAPSHOT),
    ("private-draft_review:9:4", pr.DRAFT_REVIEW_SNAPSHOT),
    ("private-job_approval:7", pr.JOB_APPROVAL_SNAPSHOT),
]
ORDINARY = "see https://video.example.com/watch?v=abc123&t=42#top"


def _body(language="en"):
    address = secret_links.address(ORIGIN, TOKEN, language=language)
    return f"Please approve this for alice: {address}\nIt works once."


def _message(message_id, text, reference=None):
    message = {"id": message_id, "actorId": "istota", "message": text, "timestamp": 1}
    return {**message, "referenceId": reference} if reference is not None else message


def _entry(message_id, subline, token="dm-alice"):
    return {"title": "istota in dm-alice", "subline": subline,
            "attributes": {"conversation": token, "messageId": str(message_id)}}


def _store_notice(db_path, reference, *, talk_id=5, cached=False):  # noqa: F811
    """The notice as the daemon leaves it: a stamped room row, or the poll's cache."""
    with db.get_db(db_path) as conn:
        if cached:
            db.upsert_talk_messages(conn, "dm-alice", [{
                **_message(talk_id, _body(), reference), "actorDisplayName": "istota",
                "actorType": "users", "messageType": "comment", "messageParameters": {},
            }])
        else:
            db.add_message(conn, "dm-alice", role="system", body=_body(), origin_surface="talk",
                           external_ids={"talk": str(talk_id)}, delivery_reference=reference)


@pytest.fixture(autouse=True)
def room(db_path):  # noqa: F811
    with db.get_db(db_path) as conn:
        plain_talk_room(conn, "alice", token="dm-alice", name="dm-alice")


def _run(capsys, argv, *, history=(), entries=()):
    """The CLI over the real client's search, against a server that pages."""
    async def get(url, *, params, **_):
        start, size = int(params.get("cursor", 0)), min(int(params["limit"]), 2)
        page = list(entries)[start:start + size]
        data = {"entries": page, "isPaginated": len(page) == size, "cursor": start + size}
        return httpx.Response(200, request=httpx.Request("GET", url), json={
            "ocs": {"meta": {"status": "ok", "statuscode": 200}, "data": data}})

    talk = TalkClient(Config())
    talk._ensure_open = AsyncMock(return_value=SimpleNamespace(get=get))
    talk.fetch_chat_history = AsyncMock(return_value=list(history))
    with patch("istota.skills.nextcloud._talk_run",
               side_effect=lambda factory: asyncio.run(factory(talk))):
        try:
            main(argv)
        except SystemExit as e:
            assert e.code in (0, None)
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("reference,snapshot", KINDS)
def test_talk_read_gives_the_fixed_text(capsys, reference, snapshot):
    out = _run(capsys, ["talk", "read", "dm-alice"],
               history=[_message(5, _body(), reference), _message(6, ORDINARY)])
    notice, ordinary = (m["message"] for m in out["messages"])
    assert snapshot in notice
    assert TOKEN not in notice and "alice:" not in notice
    assert ORDINARY in ordinary


@pytest.mark.parametrize("language", ["en", "de"])
def test_talk_read_takes_the_token_out_of_a_message_with_no_reference(capsys, language):
    out = _run(capsys, ["talk", "read", "dm-alice"], history=[_message(5, _body(language))])
    text = out["messages"][0]["message"]
    assert TOKEN not in text
    assert "/istota/secret?" in text and "It works once." in text


@pytest.mark.parametrize("cached", [False, True], ids=["room-row", "poll-cache"])
@pytest.mark.parametrize("reference,snapshot", KINDS)
def test_talk_search_leaves_a_notice_out(capsys, db_path, reference, snapshot, cached):  # noqa: F811
    # The hit alone would say a guessed part of the token is right, so a
    # preview cut inside the token must not come back either.
    _store_notice(db_path, reference, cached=cached)
    out = _run(capsys, ["talk", "search", "approve", "--token", "dm-alice"],
               entries=[_entry(5, _body()), _entry(5, f"…{TOKEN[8:]}"), _entry(6, ORDINARY)])
    assert TOKEN[8:] not in json.dumps(out)
    assert [r["message_id"] for r in out["results"]] == ["6"]
    assert ORDINARY in out["results"][0]["text"]


def test_talk_search_without_a_record_still_leaves_the_link_out(capsys):
    out = _run(capsys, ["talk", "search", "approve"],
               entries=[_entry(5, _body()), _entry(5, f"…secret?token={TOKEN[:20]}…")])
    assert out["results"] == [] and out["count"] == 0


@pytest.mark.parametrize("scope", [[], ["--token", "dm-alice"]], ids=["all", "one-room"])
def test_talk_search_fills_its_limit_past_a_notice(capsys, scope):
    # A missing place would say the query is in the notice, so the answer has to
    # be the one a query the notice does not hold would give, however many pages.
    elsewhere = [_entry(i, "x", token="dm-bob") for i in range(20, 24)]
    out = _run(capsys, ["talk", "search", "see", "--limit", "1", *scope],
               entries=[_entry(5, _body()), *elsewhere, _entry(6, ORDINARY)])
    assert [r["message_id"] for r in out["results"]] == ["6"]


def test_talk_search_returns_nothing_when_the_registry_cannot_be_read(capsys):
    with patch("istota.db.talk_message_reference", side_effect=RuntimeError):
        out = _run(capsys, ["talk", "search", "see"], entries=[_entry(6, ORDINARY)])
    assert out["results"] == []


@pytest.mark.parametrize("reference,snapshot", KINDS)
def test_a_notification_quoting_a_notice_gives_the_fixed_text(capsys, db_path, reference, snapshot):  # noqa: F811
    _store_notice(db_path, reference)
    items = [{"notification_id": 1, "app": "spreed", "object_type": "chat",
              "object_id": "dm-alice/5", "subject": "New message", "message": _body()}]
    with patch("istota.skills.nextcloud.notify_mod.list_notifications", return_value=items):
        out = _run(capsys, ["notify", "list"])
    text = json.dumps(out)
    assert TOKEN not in text and snapshot in text


async def _search_reply(db_path, make_config, entries):  # noqa: F811
    config = make_config(db_path=db_path)
    client = MagicMock(search_messages=AsyncMock(return_value={"entries": entries}))
    with (
        db.get_db(db_path) as conn,
        patch("istota.async_runtime.get_talk_client", return_value=client),
        patch("istota.commands._search_memory", return_value=[]),
        patch("istota.commands._resolve_room_names", new=AsyncMock(return_value={})),
    ):
        ctx = CommandContext(config=config, conn=conn, user_id="alice",
                             conversation_token="dm-alice", args="approve", surface="talk")
        return await cmd_search(ctx), ctx.result_data


@pytest.mark.parametrize("reference,snapshot", KINDS)
async def test_the_search_command_shows_the_fixed_text(db_path, make_config, reference, snapshot):  # noqa: F811
    _store_notice(db_path, reference)
    text, data = await _search_reply(db_path, make_config, [_entry(5, _body()), _entry(6, ORDINARY)])
    assert snapshot in text
    assert TOKEN not in text and TOKEN not in json.dumps(data)
    assert "watch?v=abc123" in text


async def test_the_search_command_without_a_record_takes_the_token_out(db_path, make_config):  # noqa: F811
    text, data = await _search_reply(db_path, make_config, [_entry(5, _body())])
    assert "Please approve" in text
    assert TOKEN not in text and TOKEN not in json.dumps(data)


def test_history_takes_the_token_out_of_a_post_with_no_reference():
    history = build_talk_context(
        [{**_message(5, _body()), "actorDisplayName": "istota", "actorType": "users",
          "messageType": "comment", "messageParameters": {}},
         {**_message(6, ORDINARY), "actorId": "alice", "actorDisplayName": "Alice",
          "actorType": "users", "messageType": "comment", "messageParameters": {}}],
        bot_username="istota",
        task_metadata={},
    )
    text = "\n".join(m.content for m in history)
    assert TOKEN not in text and ORDINARY in text


def test_a_quote_and_a_linked_transcript_follow_the_rule(db_path):  # noqa: F811
    assert TOKEN not in pr.reply_snapshot(_body(), None)
    _store_notice(db_path, KINDS[0][0])
    with db.get_db(db_path) as conn:
        db.add_message(conn, "dm-alice", role="user", body=_body(), origin_surface="talk")
        block = pr.transcript_context(
            conn, SimpleNamespace(bot_name="Istota"), "dm-alice", heading="H", intro="I")
    assert TOKEN not in block and pr.SECRET_LINK_SNAPSHOT in block


@pytest.mark.parametrize("text", [
    f"{ORIGIN}/istota/secret?token={TOKEN}",
    f"[open]({ORIGIN}/istota/secret?token={TOKEN}&lang=de).",
    f"{ORIGIN}/istota/secret?lang=de&token={TOKEN}",
    f"{ORIGIN}/istota/auth/set-password?token={TOKEN}",
    f"bot.example.com/istota/secret?token={TOKEN}, then",
    f"…cret?token={TOKEN}",
    f"...-password?token={TOKEN}",
    f"…oken={TOKEN}",
    f"{ORIGIN}/istota/relics/0123456789abcdef/?k={TOKEN}",
    f"my page: {ORIGIN}/istota/relics/0123456789abcdef/?x=1&k={TOKEN}.",
])
def test_one_use_links_lose_their_token(text):
    assert TOKEN not in redact_one_use_links(text)


@pytest.mark.parametrize("text", [
    "", ORDINARY,
    f"{ORIGIN}/istota/chat?room=rm_1",
    f"{ORIGIN}/istota/relics/0123456789abcdef/",
    f"{ORIGIN}/istota/chat?k=abc",
    "https://shop.example.com/pay?token=abc",
    "https://cloud.example.com/call/abc#message_12",
    f"{ORIGIN}/istota/chat/?room_token=rm_1&msg=5",
    "docs: `GET …/v1/items?page_token=CAUQAA&limit=5`",
    "...https://shop.example.com/pay?token=abc",
])
def test_other_addresses_are_unchanged(text):
    assert redact_one_use_links(text) == text


@pytest.mark.parametrize("unit", ["/istota/", "/istota/a?", "/istota/?token=", "…", "...token=", "/istota/x?token=." ])
def test_a_long_hostile_message_is_read_quickly(unit):
    started = time.monotonic()
    redact_one_use_links(unit * 20_000)
    assert time.monotonic() - started < 5
